"""SILVERM F-move-triggered delta hedge — SELL-first order ladder.

Every 1 min (Mon–Fri 09–23 IST):
  1. Read SILVERM front-month FUT LTP as F_now.
  2. Compare to F_anchor (persisted per day; set on first tick with open book).
  3. If |F_now - F_anchor| >= SILVERM_HEDGE_TRIGGER_INR (default ₹1500):
       a. Compute current book δ across all open SILVERM legs — options and
          futures both (FUT is δ=+1/unit).
       b. If |δ_kg| ≤ MAX_RESIDUAL_KG → advance anchor, no order.
       c. Run the shared ladder (`app.hedge_ladder`): SELL the deficit-side
          option, then BUY the opposite type if margin blocks the short, then
          futures. Each rung LIMIT → MARKET after 20s.
       d. On fill: anchor ← F_now, hedges_today += 1.

Ladder order, and the granularity trade-off it accepts:
  Selling is the priority rung everywhere in this codebase because it earns
  premium rather than spending it, and because a margin-blocked SELL is the
  one failure the fallback rungs exist to catch.

  The cost on silver specifically: an ATM short is ~2.5 kg of δ per lot and a
  FUT lot is a full 5 kg, against a residual tolerance historically set at
  1.0 kg. One SELL therefore overshoots and can flip δ's sign. An earlier
  design BUILT long OTM wings first for exactly this reason — 1–1.5 kg/lot,
  finer than anything else available, plus long γ at the tail on a book that
  is already short-vol. That granularity argument is still true; it was
  deliberately traded away for ladder uniformity across tickers.

  Two mitigations keep the overshoot bounded: MAX_RESIDUAL_KG is widened to
  ~2.6 kg so a single ATM short lands inside the band rather than outside it,
  and SILVERM_HEDGE_ALLOW_FUTURES can disable the futures rung entirely — at
  5 kg/lot it is the rung most likely to leave the book worse than unhedged.

Guards: emergency stop, session invalid, freeze in the last
`SILVERM_HEDGE_FREEZE_BEFORE_MIN` before STRADDLE_SQUAREOFF_TIME (its own
setting; it used to borrow NG_HEDGE_FREEZE_BEFORE_MIN), cooldown between
hedges, per-day cap.

State: `data/silverm_hedge_state.json` — resets on date rollover.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Any

log = logging.getLogger(__name__)

_LOG_PREFIX = "[silverm_hedge]"
_UNDERLYING = "SILVERM"
_EXCHANGE = "MCX"


def _matches(tradingsymbol: str) -> bool:
    """Prefix = SILVERM AND next char a digit — prevents SILVERMIC collision."""
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _freeze_min(settings: Any) -> int:
    """Minutes before STRADDLE_SQUAREOFF_TIME with no new SILVERM hedges."""
    v = getattr(settings, "SILVERM_HEDGE_FREEZE_BEFORE_MIN", None)
    if v is None:                      # settings stand-ins built before the key existed
        v = getattr(settings, "NG_HEDGE_FREEZE_BEFORE_MIN", 20)
    return int(v)


def _state_path(settings: Any) -> str:
    return getattr(settings, "SILVERM_HEDGE_STATE_PATH",
                   "data/silverm_hedge_state.json")


def _load_state(settings: Any) -> dict:
    from app.config import IST
    today = datetime.now(IST).date().isoformat()
    blank = {
        "date": today,
        "F_anchor": None,
        "hedges_today": 0,
        "last_hedge_at": None,
    }
    path = _state_path(settings)
    if not os.path.exists(path):
        return blank
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as exc:
        log.warning("%s state unreadable (%s) — starting fresh", _LOG_PREFIX, exc)
        return blank
    if data.get("date") != today:
        log.info("%s state from %s — resetting for %s",
                 _LOG_PREFIX, data.get("date"), today)
        return blank
    return {**blank, **data}


def _save_state(settings: Any, s: dict) -> None:
    path = _state_path(settings)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump(s, f, indent=2)
    except Exception as exc:
        log.error("%s failed to save state %s: %s", _LOG_PREFIX, path, exc)


def _telegram(settings: Any, text: str) -> None:
    try:
        from app.commodity_agents.notify import send_telegram
        send_telegram(settings, text)
    except Exception as exc:
        log.warning("%s telegram failed: %s", _LOG_PREFIX, exc)


@dataclass
class BookDelta:
    total_kg: float
    per_leg: list            # (sym, inst, qty, δ_unit) — option legs that priced
    hedge_expiry: Any        # option month new hedges go into (None = no live month)
    hedge_F: float           # F of the future that month settles into
    hedge_T: float           # years to hedge_expiry's close
    priced: bool             # at least one leg (option or FUT) contributed


def book_delta(kite: Any, session: Any, settings: Any, opts: list, futs: list,
               now: datetime, quotes: dict, prefix: str) -> BookDelta:
    """Book δ in kg with every option leg priced on its OWN month.

    A SILVERM book often spans two option months (Nov shorts + Dec shorts).
    Each month expires on its own date and settles into its own future — Nov
    options into SILVERM26NOVFUT, Dec into SILVERM27FEBFUT, ₹5,000/kg apart on
    2026-11-21. Pricing the whole book off the first leg's month gave Nov legs
    35 days of life and the Feb future: the 148000/150000/151000/152000 CEs all
    read deep ITM and the book read −15 kg against a true −2 kg.

    `quotes` must already hold each option leg (last_price; depth is optional);
    the futures each month settles into are fetched here if missing.

    Legs past their close count at intrinsic δ (±1 ITM, 0 OTM). New hedges go
    into the front month (nearest held month still open).
    """
    from app.expiry_resolver import resolve_underlying_future
    from app.greeks import compute_delta
    from app.orders import throttled_quote_call
    from app.storage import Instrument

    lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
    close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))

    insts: dict[str, Any] = {}
    for p in opts:
        sym = p["tradingsymbol"]
        inst = session.query(Instrument).filter_by(tradingsymbol=sym).first()
        if inst is None or inst.expiry is None:
            log.warning("%s no instrument row for %s — skip leg", prefix, sym)
            continue
        insts[sym] = inst

    fut_of: dict[Any, str] = {}
    for exp in sorted({i.expiry for i in insts.values()}):
        fi = resolve_underlying_future(session, _UNDERLYING, _EXCHANGE, exp)
        if fi is not None:
            fut_of[exp] = fi.tradingsymbol
    missing = [f"{_EXCHANGE}:{s}" for s in set(fut_of.values())
               if f"{_EXCHANGE}:{s}" not in quotes]
    if missing:
        try:
            quotes = {**quotes, **(throttled_quote_call(kite.ltp, missing) or {})}
        except Exception as exc:
            log.warning("%s settlement-future quote failed: %s", prefix, exc)
    F_of = {exp: float((quotes.get(f"{_EXCHANGE}:{s}") or {}).get("last_price") or 0)
            for exp, s in fut_of.items()}

    def T_of(exp: Any) -> float:
        dt = datetime.combine(exp, dtime(close_h, close_m), tzinfo=now.tzinfo)
        return (dt - now).total_seconds() / 31_557_600.0

    total = 0.0
    per_leg: list[tuple] = []
    priced = False
    for p in opts:
        sym = p["tradingsymbol"]
        inst = insts.get(sym)
        if inst is None:
            continue
        F = F_of.get(inst.expiry, 0.0)
        if F <= 0:
            log.warning("%s no settlement-future price for %s — skip leg", prefix, sym)
            continue
        T = T_of(inst.expiry)
        K = float(inst.strike or 0)
        is_ce = inst.instrument_type == "CE"
        if T <= 0:
            d_unit = (1.0 if F > K else 0.0) if is_ce else (-1.0 if F < K else 0.0)
        else:
            ltp = float((quotes.get(f"{_EXCHANGE}:{sym}") or {}).get("last_price") or 0)
            if ltp <= 0:
                log.warning("%s LTP missing for %s — skip leg", prefix, sym)
                continue
            res = compute_delta(inst, ltp, F, T)
            if res.delta is not None:
                d_unit = res.delta
            elif is_ce and F > K:
                d_unit = 0.95
            elif not is_ce and F < K:
                d_unit = -0.95
            else:
                log.warning("%s δ failed for %s (%s) — skip", prefix, sym,
                            res.rejection_reason)
                continue
        leg_kg = int(p["quantity"]) * d_unit * lot_units
        total += leg_kg
        priced = True
        per_leg.append((sym, inst, int(p["quantity"]), d_unit))
        log.info("%s %s qty=%+d F=%.0f(%s) T=%.2fd δ_unit=%+.4f → %+.3f kg",
                 prefix, sym, p["quantity"], F, fut_of.get(inst.expiry),
                 T * 365.25, d_unit, leg_kg)

    for p in futs:
        leg_kg = int(p["quantity"]) * 1.0 * lot_units
        total += leg_kg
        priced = True
        log.info("%s FUT %s qty=%+d → %+.3f kg", prefix, p["tradingsymbol"],
                 p["quantity"], leg_kg)

    # New hedges go into the FRONT month only — the nearest held month that
    # hasn't closed — even when the book also holds a later month. On
    # 2026-11-20 hedges went into Dec because the first leg Kite listed was Dec.
    hedge_expiry, hedge_F, hedge_T = None, 0.0, 0.0
    live = [e for e in sorted(F_of) if F_of[e] > 0 and T_of(e) > 0]
    if live:
        hedge_expiry = live[0]
        hedge_F, hedge_T = F_of[hedge_expiry], T_of(hedge_expiry)
    return BookDelta(total, per_leg, hedge_expiry, hedge_F, hedge_T, priced)


def roll_config(settings: Any):
    """SILVERM deep-ITM roll config for this tick, or None while it is off."""
    from app import itm_roll
    return itm_roll.config(settings, slug="silverm_roll")


def try_roll(kite: Any, session: Any, settings: Any, bd: BookDelta, tol: float,
             now: datetime, prefix: str):
    """Rung 0 for both SILVERM hedges: buy back deep-ITM losing shorts.

    Returns itm_roll's RollResult, or None when the rung is off / nothing rolls.
    Quotes only the candidate legs for depth (the hedge ticks fetch LTP only).
    """
    from app import itm_roll
    from app.orders import throttled_quote_call

    cfg = roll_config(settings)
    if cfg is None or bd.hedge_expiry is None:
        return None
    sgn = 1.0 if bd.total_kg > 0 else -1.0
    cand = [r for r in bd.per_leg
            if r[2] < 0 and abs(r[3]) >= cfg.itm_delta and sgn * r[2] * r[3] > 0]
    if not cand:
        return None
    try:
        depth = throttled_quote_call(kite.quote, [f"{_EXCHANGE}:{r[0]}" for r in cand]) or {}
    except Exception as exc:
        log.warning("%s [ROLL] depth quote failed: %s — normal ladder", prefix, exc)
        return None
    return itm_roll.try_roll(
        kite=kite, session=session, settings=settings, cfg=cfg,
        underlying=_UNDERLYING, exchange=_EXCHANGE, opt_expiry=bd.hedge_expiry,
        F=bd.hedge_F, T=bd.hedge_T,
        lot_units=settings.MCX_LOT_UNITS.get(_UNDERLYING, 5),
        total_delta=bd.total_kg, tol=tol,
        legs=itm_roll.legs_from(cand, depth, _EXCHANGE), prefix=prefix, now=now,
    )


def run_silverm_hedge_job(settings: Any, session_factory: Any) -> None:
    """One 1-min wake-up. All exceptions swallowed so the scheduler survives."""
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


def _run_impl(settings: Any, session_factory: Any) -> None:
    """One tick, mirrored by the Guardian's silverm rule in shadow (Aegis Phase 2).

    The trace records what the tick saw and stamps an outcome at every exit;
    `guardian.shadow` decides from it and logs any difference. No Kite call.
    """
    trace: dict = {"outcome": "exception"}      # overwritten at every exit
    from app import guardian
    _tok = guardian.begin("silverm", trace)
    try:
        _run_traced(settings, session_factory, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
    finally:
        try:
            from app import guardian
            guardian.end(_tok)
            guardian.shadow("silverm", trace, settings)
        except Exception:
            log.exception("%s guardian shadow failed", _LOG_PREFIX)


def _run_traced(settings: Any, session_factory: Any, trace: dict) -> None:
    from app import hedge_ladder, hedge_tunables, state
    from app.config import IST
    from app.expiry_resolver import resolve_future_for_legs
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call
    from app.storage import ClosedTrade, Instrument, Order, Position

    trace.update(
        enabled=state.is_silverm_hedge_enabled(getattr(settings, "SILVERM_HEDGE_ENABLED", False)),
        estop=state.is_emergency_stop(),
        session_invalid=state.get_session_invalid(),
    )
    if not state.is_silverm_hedge_enabled(
        getattr(settings, "SILVERM_HEDGE_ENABLED", False)
    ):
        trace["outcome"] = "disabled"
        return
    if state.is_emergency_stop():
        log.debug("%s emergency stop — skipping", _LOG_PREFIX)
        trace["outcome"] = "estop"
        return
    if state.get_session_invalid():
        log.debug("%s session invalid — skipping", _LOG_PREFIX)
        trace["outcome"] = "session_invalid"
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.warning("%s kite unavailable: %s", _LOG_PREFIX, exc)
        trace["outcome"] = "kite_unavailable"
        return

    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        trace["outcome"] = "positions_failed"
        return

    now = datetime.now(IST)
    # Live thresholds: /control override first, .env default behind it. One pass
    # per tick, then threaded through so a mid-tick edit cannot split one
    # hedge decision across two config generations.
    tun = hedge_tunables.all_effective(settings, "silverm")
    trace.update(now=now, tun=dict(tun))

    opts = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and p.get("quantity", 0) != 0
        and _matches(p.get("tradingsymbol") or "")
        and (p["tradingsymbol"].endswith("CE") or p["tradingsymbol"].endswith("PE"))
    ]
    # Futures carry δ=+1 per unit. They count toward the book's delta but are
    # never a hedge target here: one lot is 5 kg against a ~1 kg tolerance, so
    # hedging *with* silver futures overshoots and ping-pongs. Leaving them out
    # of the sum entirely is worse — the book reads flat while 5 kg/lot is live.
    futs = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and p.get("quantity", 0) != 0
        and _matches(p.get("tradingsymbol") or "")
        and p["tradingsymbol"].endswith("FUT")
    ]
    trace.update(legs=len(opts) + len(futs), opts=len(opts))
    if not opts and not futs:
        log.debug("%s no SILVERM legs open — nothing to hedge", _LOG_PREFIX)
        trace["outcome"] = "no_legs"
        return
    if not opts:
        log.warning("%s only FUT legs open (no options) — nothing to hedge into",
                    _LOG_PREFIX)
        trace["outcome"] = "no_options"
        return

    with session_factory() as session:
        fut_inst = resolve_future_for_legs(
            session, _UNDERLYING, _EXCHANGE,
            [p["tradingsymbol"] for p in opts],
        )
        if fut_inst is None:
            log.warning("%s no FUT instrument — skipping", _LOG_PREFIX)
            trace["outcome"] = "no_future"
            return
        fut_full = f"{_EXCHANGE}:{fut_inst.tradingsymbol}"
        from app import tick_trigger
        tick_trigger.watch(_UNDERLYING, getattr(fut_inst, "instrument_token", None),
                           fut_inst.tradingsymbol)

        # Batch: FUT + all open option legs in one quote call.
        leg_fulls = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in opts]
        try:
            ltp_resp = throttled_quote_call(kite.ltp, [fut_full] + leg_fulls)
        except Exception as exc:
            log.warning("%s ltp batch failed: %s", _LOG_PREFIX, exc)
            trace["outcome"] = "ltp_failed"
            return
        F_now = float(ltp_resp.get(fut_full, {}).get("last_price") or 0)
        if F_now <= 0:
            log.warning("%s F invalid (%s) — skipping", _LOG_PREFIX, F_now)
            trace["outcome"] = "f_invalid"
            return

        hedge_state = _load_state(settings)
        trace.update(state=dict(hedge_state), F_now=F_now, fut_symbol=fut_inst.tradingsymbol,
                     freeze_at=settings.STRADDLE_SQUAREOFF_TIME,
                     freeze_min=_freeze_min(settings),)
        F_anchor = hedge_state.get("F_anchor")
        # The anchor is a price on one contract. When the book rolls to a new
        # option month the resolved future rolls with it, and the basis between
        # the two months would read as a move that never happened.
        if hedge_state.get("fut_symbol") != fut_inst.tradingsymbol:
            if F_anchor is not None:
                log.info("%s futures contract rolled %s → %s — re-anchoring",
                         _LOG_PREFIX, hedge_state.get("fut_symbol"),
                         fut_inst.tradingsymbol)
            F_anchor = None
            hedge_state["fut_symbol"] = fut_inst.tradingsymbol

        # First-tick anchor: no baseline yet, so we can't judge a move.
        if F_anchor is None:
            hedge_state["F_anchor"] = F_now
            _save_state(settings, hedge_state)
            log.info("%s anchored at F=%.0f (first tick with open book today)",
                     _LOG_PREFIX, F_now)
            _telegram(
                settings,
                f"<b>[SILVERM hedge]</b> anchored at F=₹{F_now:,.0f}/kg\n"
                f"Trigger: any ±₹{tun['trigger_inr']:.0f}/kg move "
                f"→ BUY OTM wing sized to |δ| ≤ {tun['max_residual_kg']} kg.",
            )
            trace["outcome"] = "anchor"
            return

        # Freeze near the 23:20 squareoff.
        freeze_min = _freeze_min(settings)
        if freeze_min > 0 and settings.STRADDLE_SQUAREOFF_TIME:
            try:
                sq_h, sq_m = (int(x) for x in settings.STRADDLE_SQUAREOFF_TIME.split(":"))
                freeze_from = (
                    datetime.combine(now.date(), dtime(sq_h, sq_m), tzinfo=IST)
                    - timedelta(minutes=freeze_min)
                )
                if now >= freeze_from:
                    log.info("%s [FREEZE] within %d min of %s — holding (F=%.0f, anchor=%.0f)",
                             _LOG_PREFIX, freeze_min, settings.STRADDLE_SQUAREOFF_TIME,
                             F_now, F_anchor)
                    trace["outcome"] = "freeze"
                    return
            except ValueError:
                log.warning("%s [FREEZE] bad STRADDLE_SQUAREOFF_TIME=%r",
                            _LOG_PREFIX, settings.STRADDLE_SQUAREOFF_TIME)

        # Per-day cap
        daily_cap = int(tun["max_hedges_per_day"])
        if daily_cap > 0 and int(hedge_state.get("hedges_today", 0)) >= daily_cap:
            log.info("%s daily cap %d reached — holding", _LOG_PREFIX, daily_cap)
            trace["outcome"] = "daily_cap"
            return

        # Cooldown
        cooldown_min = int(tun["cooldown_min"])
        last_hedge_at = hedge_state.get("last_hedge_at")
        if cooldown_min > 0 and last_hedge_at:
            try:
                since = (now - datetime.fromisoformat(last_hedge_at)).total_seconds() / 60.0
                if since < cooldown_min:
                    log.info("%s [COOLDOWN] last hedge %.1f min ago (< %d) — holding",
                             _LOG_PREFIX, since, cooldown_min)
                    trace["outcome"] = "cooldown"
                    return
            except (ValueError, TypeError):
                log.warning("%s [COOLDOWN] unparseable last_hedge_at=%r",
                            _LOG_PREFIX, last_hedge_at)

        # Trigger: has F moved trigger threshold from anchor?
        move = F_now - F_anchor
        trigger = float(tun["trigger_inr"])
        log.info("%s F=%.0f anchor=%.0f move=%+.0f (trigger ±%.0f)",
                 _LOG_PREFIX, F_now, F_anchor, move, trigger)
        if abs(move) < trigger:
            trace["outcome"] = "below_trigger"
            return

        # ── Compute book δ ──────────────────────────────────────────────────
        # Each leg on its own month (T, settlement future) — see book_delta().
        lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
        bd = book_delta(kite, session, settings, opts, futs, now, ltp_resp, _LOG_PREFIX)
        if not bd.priced:
            log.warning("%s no leg deltas computed — skipping", _LOG_PREFIX)
            trace["outcome"] = "no_priced_legs"
            return
        # Hedges go into the front month only. On its expiry day (≤ 1 day left)
        # this engine stands down as it always has — Kite blocks BUY-to-open and
        # the expiry-day ladder (silverm_expiry_ladder) owns that day.
        trace.update(T=bd.hedge_T if bd.hedge_expiry is not None else None,
                     total_delta=bd.total_kg)
        if bd.hedge_expiry is None or bd.hedge_T <= 1.0 / 365:
            log.info("%s front month %s has ≤ 1 day left — skipping near expiry "
                     "(δ=%+.2f kg)", _LOG_PREFIX, bd.hedge_expiry, bd.total_kg)
            trace["outcome"] = "near_expiry"
            return
        total_delta_kg = bd.total_kg
        opt_expiry, T = bd.hedge_expiry, bd.hedge_T

        log.info("%s F move ±%.0f BREACHED (%+.0f from %.0f) | net δ=%+.3f kg",
                 _LOG_PREFIX, trigger, move, F_anchor, total_delta_kg)

        # Near-neutral book — nothing worth hedging. Advance anchor so we
        # don't log the same "over trigger" line every minute.
        max_residual = float(tun["max_residual_kg"])
        if abs(total_delta_kg) <= max_residual:
            log.info("%s [SKIP] |δ|=%.3fkg ≤ %.3fkg residual — advancing anchor to F=%.0f",
                     _LOG_PREFIX, abs(total_delta_kg), max_residual, F_now)
            hedge_state["F_anchor"] = F_now
            _save_state(settings, hedge_state)
            trace["outcome"] = "near_neutral"
            return

        # Rung 0 (off unless silverm_roll is enabled): buy back deep-ITM losing
        # shorts instead of adding new ones.
        rr = try_roll(kite, session, settings, bd, max_residual, now, _LOG_PREFIX)
        if rr is not None and rr.dry_run:
            trace["outcome"] = "roll_dry_run"
            return
        if rr is not None and rr.ok:
            hedge_state["F_anchor"] = F_now
            hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
            hedge_state["last_hedge_at"] = now.isoformat()
            _save_state(settings, hedge_state)
            trace["outcome"] = "hedged:roll"
            return
        # None (nothing deep ITM / rung off) or every buy-back failed → ladder.

        # ── Order ladder ────────────────────────────────────────────────────
        # SELL the deficit-side option first (earns premium), then BUY the
        # opposite type if margin blocks it, then futures. δ>0 means the book is
        # long, so the deficit side is CE.
        residual_target = max_residual
        excess = abs(total_delta_kg) - residual_target
        if excess <= 0:
            excess = abs(total_delta_kg)

        if settings.DRY_RUN:
            side_hint = "CE" if total_delta_kg > 0 else "PE"
            log.info("%s DRY_RUN — order not placed (would SELL %s)",
                     _LOG_PREFIX, side_hint)
            _telegram(
                settings,
                f"<b>[SILVERM hedge · DRY]</b> would SELL {side_hint}\n"
                f"F: {F_anchor:.0f} → {F_now:.0f} ({move:+.0f})\n"
                f"δ: {total_delta_kg:+.2f} kg",
            )
            trace["outcome"] = "dry_run"
            return

        result = hedge_ladder.execute(
            kite=kite,
            session=session,
            settings=settings,
            name=_UNDERLYING,
            exchange=_EXCHANGE,
            opt_expiry=opt_expiry,
            F=bd.hedge_F,       # the future opt_expiry settles into, not the move window's
            T=T,
            lot_units=lot_units,
            total_delta=total_delta_kg,
            excess=excess,
            max_lots=int(tun["max_lots_per_step"]),
            prefix=_LOG_PREFIX,
            allow_futures=bool(
                getattr(settings, "SILVERM_HEDGE_ALLOW_FUTURES", True)
            ),
        )
        if not result.ok:
            log.error("%s hedge failed on all rungs (mode=%s) — anchor NOT advanced",
                      _LOG_PREFIX, result.mode)
            _telegram(
                settings,
                f"<b>[SILVERM hedge · FAILED]</b>\n"
                f"F: {F_anchor:.0f} → {F_now:.0f} ({move:+.0f})\n"
                f"δ: {total_delta_kg:+.2f} kg | mode: {result.mode}\n"
                f"Tried: SELL → BUY opposite → futures. Manual attention.",
            )
            trace["outcome"] = "all_failed"
            return

        projected_kg = total_delta_kg + result.added_delta

        # Mirror to Position table so EOD squareoff sees the change. If no
        # Position row exists (fresh strike), squareoff still closes via
        # kite.positions().
        signed_qty = result.qty if result.side == "BUY" else -result.qty
        pos = (
            session.query(Position)
            .join(Order, Position.order_id == Order.id)
            .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
            .filter(
                Position.tradingsymbol == result.instrument.tradingsymbol,
                Position.exchange == _EXCHANGE,
                ClosedTrade.id == None,  # noqa: E711
                Order.dry_run == False,  # noqa: E712
            )
            .first()
        )
        if pos is not None:
            old_qty = pos.quantity
            pos.quantity = old_qty + signed_qty
            pos.last_updated_at = now
            session.commit()
            log.info("%s Position.id=%d qty %d→%d (%s %d)",
                     _LOG_PREFIX, pos.id, old_qty, pos.quantity,
                     result.side, result.qty)
        else:
            log.warning(
                "%s no open Position row for %s — squareoff will still close it "
                "via kite.positions",
                _LOG_PREFIX, result.instrument.tradingsymbol,
            )

        # Advance state on successful fill.
        hedge_state["F_anchor"] = F_now
        hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
        hedge_state["last_hedge_at"] = now.isoformat()
        _save_state(settings, hedge_state)

        _telegram(
            settings,
            f"<b>[SILVERM hedge]</b> {result.action_desc} ({result.mode})\n"
            f"rung: {result.rung}\n"
            f"F: {F_anchor:.0f} → {F_now:.0f} ({move:+.0f})\n"
            f"δ before: {total_delta_kg:+.2f} kg → est after: {projected_kg:+.2f} kg\n"
            f"hedge #{hedge_state['hedges_today']} today | oid: {result.order_id}\n"
            f"new anchor: {F_now:.0f}",
        )
        trace["outcome"] = "hedged:ladder"
