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
`SILVERM_HEDGE_FREEZE_BEFORE_MIN` before STRADDLE_SQUAREOFF_TIME (falls back
to NG_HEDGE_FREEZE_BEFORE_MIN), cooldown between hedges, per-day cap.

State: `data/silverm_hedge_state.json` — resets on date rollover.
"""
from __future__ import annotations

import json
import logging
import os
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


def run_silverm_hedge_job(settings: Any, session_factory: Any) -> None:
    """One 1-min wake-up. All exceptions swallowed so the scheduler survives."""
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


def _run_impl(settings: Any, session_factory: Any) -> None:
    from app import hedge_ladder, hedge_tunables, state
    from app.config import IST
    from app.expiry_resolver import resolve_future_for_legs
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call
    from app.storage import ClosedTrade, Instrument, Order, Position

    if not state.is_silverm_hedge_enabled(
        getattr(settings, "SILVERM_HEDGE_ENABLED", False)
    ):
        return
    if state.is_emergency_stop():
        log.debug("%s emergency stop — skipping", _LOG_PREFIX)
        return
    if state.get_session_invalid():
        log.debug("%s session invalid — skipping", _LOG_PREFIX)
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.warning("%s kite unavailable: %s", _LOG_PREFIX, exc)
        return

    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        return

    now = datetime.now(IST)
    # Live thresholds: /control override first, .env default behind it. One pass
    # per tick, then threaded through so a mid-tick edit cannot split one
    # hedge decision across two config generations.
    tun = hedge_tunables.all_effective(settings, "silverm")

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
    if not opts and not futs:
        log.debug("%s no SILVERM legs open — nothing to hedge", _LOG_PREFIX)
        return
    if not opts:
        log.warning("%s only FUT legs open (no options) — nothing to hedge into",
                    _LOG_PREFIX)
        return

    with session_factory() as session:
        fut_inst = resolve_future_for_legs(
            session, _UNDERLYING, _EXCHANGE,
            [p["tradingsymbol"] for p in opts],
        )
        if fut_inst is None:
            log.warning("%s no FUT instrument — skipping", _LOG_PREFIX)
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
            return
        F_now = float(ltp_resp.get(fut_full, {}).get("last_price") or 0)
        if F_now <= 0:
            log.warning("%s F invalid (%s) — skipping", _LOG_PREFIX, F_now)
            return

        hedge_state = _load_state(settings)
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
            return

        # Freeze near the 23:20 squareoff.
        freeze_min = int(getattr(settings, "NG_HEDGE_FREEZE_BEFORE_MIN", 20))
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
                    return
            except ValueError:
                log.warning("%s [FREEZE] bad STRADDLE_SQUAREOFF_TIME=%r",
                            _LOG_PREFIX, settings.STRADDLE_SQUAREOFF_TIME)

        # Per-day cap
        daily_cap = int(tun["max_hedges_per_day"])
        if daily_cap > 0 and int(hedge_state.get("hedges_today", 0)) >= daily_cap:
            log.info("%s daily cap %d reached — holding", _LOG_PREFIX, daily_cap)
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
            return

        # ── Compute book δ ──────────────────────────────────────────────────
        from app.greeks import compute_delta

        lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
        close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))

        # Sample expiry from first open leg (assumed uniform per straddle).
        first_inst = session.query(Instrument).filter_by(
            tradingsymbol=opts[0]["tradingsymbol"]
        ).first()
        if first_inst is None or first_inst.expiry is None:
            log.warning("%s no instrument row for %s — skipping",
                        _LOG_PREFIX, opts[0]["tradingsymbol"])
            return
        opt_expiry = first_inst.expiry
        expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=IST)
        T = (expiry_dt - now).total_seconds() / 31_557_600.0
        if T <= 1.0 / 365:
            log.info("%s T=%.4fy too small — skipping near expiry", _LOG_PREFIX, T)
            return

        total_delta_kg = 0.0
        per_leg_ok = False
        for p in opts:
            sym = p["tradingsymbol"]
            inst = session.query(Instrument).filter_by(tradingsymbol=sym).first()
            if inst is None:
                log.warning("%s no instrument row for %s — skip leg", _LOG_PREFIX, sym)
                continue
            ltp = float(ltp_resp.get(f"{_EXCHANGE}:{sym}", {}).get("last_price") or 0)
            if ltp <= 0:
                log.warning("%s LTP missing for %s — skip leg", _LOG_PREFIX, sym)
                continue
            res = compute_delta(inst, ltp, F_now, T)
            if res.delta is None:
                strike = float(inst.strike or 0)
                if inst.instrument_type == "CE" and F_now > strike:
                    d_unit = 0.95
                elif inst.instrument_type == "PE" and F_now < strike:
                    d_unit = -0.95
                else:
                    log.warning("%s δ failed for %s (%s) — skip", _LOG_PREFIX, sym,
                                res.rejection_reason)
                    continue
                log.warning("%s δ solver failed for %s (deep ITM) — using approx %+.2f",
                            _LOG_PREFIX, sym, d_unit)
            else:
                d_unit = res.delta
            leg_kg = int(p["quantity"]) * d_unit * lot_units
            total_delta_kg += leg_kg
            per_leg_ok = True
            log.info("%s %s %s qty=%+d @ %.1f δ_unit=%+.4f → contrib=%+.3f kg",
                     _LOG_PREFIX, inst.instrument_type, sym, p["quantity"],
                     ltp, d_unit, leg_kg)

        for p in futs:
            leg_kg = int(p["quantity"]) * 1.0 * lot_units
            total_delta_kg += leg_kg
            per_leg_ok = True
            log.info("%s FUT %s qty=%+d δ_unit=+1.0000 → contrib=%+.3f kg",
                     _LOG_PREFIX, p["tradingsymbol"], p["quantity"], leg_kg)

        if not per_leg_ok:
            log.warning("%s no leg deltas computed — skipping", _LOG_PREFIX)
            return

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
            return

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
            return

        result = hedge_ladder.execute(
            kite=kite,
            session=session,
            settings=settings,
            name=_UNDERLYING,
            exchange=_EXCHANGE,
            opt_expiry=opt_expiry,
            F=F_now,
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

