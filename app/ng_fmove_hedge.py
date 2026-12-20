"""NATURALGAS F-move-triggered delta hedge — sells ATM options.

The second NG trigger. `app/ng_delta_hedge.py` + `app/hedge_core.py` hedge when
|net δ| escapes a band; this one fires on **futures-price movement from the last
hedge fill**, regardless of where δ happens to sit. Mirrors
`app/crudeoilm_fmove_hedge.py` step for step. Every 1 min:

  1. Read NATURALGAS front-month FUT LTP as F_now.
  2. Compare to F_anchor (persisted per day; set on first tick with open book).
  3. If |F_now - F_anchor| >= NG_FMOVE_HEDGE_TRIGGER_INR (default ₹3/mmBtu):
       a. Compute current portfolio δ across all open NATURALGAS legs.
       b. If |δ| < MIN_DELTA_UNITS → advance anchor, no order.
       c. If |δ| shrunk vs last-hedge δ → advance anchor, no order (favourable).
       d. Else pick ATM option of the correct type (SELL CE if δ>0, SELL PE if
          δ<0), size lots to zero δ, clamped to MAX_LOTS_PER_TICK.
       e. Run the shared ladder (`app.hedge_ladder`): SELL that option, and on
          a margin rejection fall back to BUY-opposite, then futures.
       f. On fill: anchor ← F_now, δ_anchor ← δ_now, hedges_today += 1.

Why SELL options first and not FUT: same reasoning as CRUDEOILM — collects
premium, uses margin only, no cash out. Trade-off is more short γ on every
hedge. Futures are the last rung precisely because they are the one instrument
that still clears when margin is exhausted.

**NG granularity caveat.** One NG lot is 1250 mmBtu, so one ATM lot carries
~625 mmBtu of δ — against a band engine whose whole band is 300–2000 mmBtu.
Sizing lots to *zero* δ therefore overshoots on small breaches and can flip the
book's δ sign. `MIN_DELTA_UNITS` defaults to 625 (one ATM lot) precisely so this
engine never fires on a drift a single lot would overshoot; the band engine
still catches those. Do not lower it below ~625 without re-reading the
granularity rule in docs/claude/delta-hedge.md.

**Running both NG engines at once double-hedges the same book.** They share no
state: the band engine writes `data/ng_hedge_state.json`, this one writes its
own, and neither knows the other placed an order. Enable one.

Guards: emergency stop, session invalid, MCX-hours-only, freeze in the last
`NG_HEDGE_FREEZE_BEFORE_MIN` before `STRADDLE_SQUAREOFF_TIME`, cooldown min
between hedges, per-day hedge cap.

State: `data/ng_fmove_hedge_state.json` — resets on date rollover.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from typing import Any

log = logging.getLogger(__name__)

_LOG_PREFIX = "[ng_fmove]"
_UNDERLYING = "NATURALGAS"
_EXCHANGE = "MCX"

SLUG = "ng_fmove"   # app/hedge_tunables.py registry key


def _matches(tradingsymbol: str) -> bool:
    """Prefix = NATURALGAS AND next char a digit. Same rule as delta_hedge.

    The prefix alone already excludes NATGASMINI (different name entirely); the
    digit check is what would stop any future NATURALGAS-prefixed sibling from
    being swept into this book.
    """
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _state_path(settings: Any) -> str:
    return getattr(settings, "NG_FMOVE_HEDGE_STATE_PATH",
                   "data/ng_fmove_hedge_state.json")


def _load_state(settings: Any) -> dict:
    from app.config import IST
    today = datetime.now(IST).date().isoformat()
    blank = {
        "date": today,
        "F_anchor": None,
        "delta_anchor": None,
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


def run_ng_fmove_hedge_job(settings: Any, session_factory: Any) -> None:
    """One 1-min wake-up. All exceptions swallowed so the scheduler survives."""
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


def _run_impl(settings: Any, session_factory: Any) -> None:
    """One tick, mirrored by the Guardian's ng_fmove rule in shadow (Aegis Phase 2).

    The trace records what the tick saw and stamps an outcome at every exit;
    `guardian.shadow` decides from it and logs any difference. No Kite call.
    """
    trace: dict = {"outcome": "exception"}      # overwritten at every exit
    from app import guardian
    _tok = guardian.begin("ng_fmove", trace)
    try:
        _run_traced(settings, session_factory, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
    finally:
        try:
            from app import guardian
            guardian.end(_tok)
            guardian.shadow("ng_fmove", trace, settings)
        except Exception:
            log.exception("%s guardian shadow failed", _LOG_PREFIX)


def _run_traced(settings: Any, session_factory: Any, trace: dict) -> None:
    from app import feed_health, hedge_ladder, hedge_tunables, itm_roll, state
    from app.config import IST
    from app.expiry_resolver import resolve_future_for_legs
    from app.greeks import compute_delta
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call
    from app.storage import ClosedTrade, Instrument, Order, Position

    trace.update(
        enabled=state.is_ng_fmove_hedge_enabled(getattr(settings, "NG_FMOVE_HEDGE_ENABLED", False)),
        estop=state.is_emergency_stop(),
        session_invalid=state.get_session_invalid(),
    )
    if not state.is_ng_fmove_hedge_enabled(
        getattr(settings, "NG_FMOVE_HEDGE_ENABLED", False)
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
    # Live thresholds: /control override first, .env default behind it. Resolved
    # in one pass per tick so a mid-tick edit cannot split one hedge decision
    # across two generations of the config.
    tun = hedge_tunables.all_effective(settings, SLUG)
    trace.update(now=now, tun=dict(tun))

    opts = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and p.get("quantity", 0) != 0
        and _matches(p.get("tradingsymbol") or "")
        and (p["tradingsymbol"].endswith("CE") or p["tradingsymbol"].endswith("PE"))
    ]
    futs = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and p.get("quantity", 0) != 0
        and _matches(p.get("tradingsymbol") or "")
        and p["tradingsymbol"].endswith("FUT")
    ]
    trace.update(legs=len(opts) + len(futs), opts=len(opts))
    if not opts:
        log.debug("%s no NATURALGAS options open — nothing to hedge", _LOG_PREFIX)
        trace["outcome"] = "no_legs"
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

        # Batch: FUT + all option legs in one quote call
        leg_fulls = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in opts]
        try:
            ltp_resp = throttled_quote_call(kite.quote, [fut_full] + leg_fulls)
        except Exception as exc:
            log.warning("%s quote batch failed: %s", _LOG_PREFIX, exc)
            trace["outcome"] = "ltp_failed"
            return

        hedge_state = _load_state(settings)
        trace["state"] = dict(hedge_state)

        # On an Indian-market holiday MCX runs the evening session only, but
        # Kite keeps answering through the dead morning with the previous
        # close. Anchoring on that turns the session gap into a phantom move.
        feed = feed_health.assess(
            settings, ltp_resp.get(fut_full) or {}, hedge_state, now, _LOG_PREFIX
        )
        # Persist the liveness stamp on every tick: the quiet-tape paths below
        # return without saving, so an unsaved `feed_last_live_at` aged into a
        # phantom 15-min "gap" and re-anchored F four times an hour.
        _save_state(settings, hedge_state)
        trace.update(feed_live=feed.live, feed_reanchor=feed.should_reanchor, F_now=feed.F,
                     fut_symbol=fut_inst.tradingsymbol,
                     freeze_at=settings.STRADDLE_SQUAREOFF_TIME,
                     freeze_min=int(getattr(settings, "NG_HEDGE_FREEZE_BEFORE_MIN", 20)),)
        if not feed.live:
            trace["outcome"] = "feed_dead"
            return
        F_now = feed.F

        F_anchor = hedge_state.get("F_anchor")
        if feed.should_reanchor:
            F_anchor = None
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
            log.info("%s anchored at F=%.2f (first tick with open book today)",
                     _LOG_PREFIX, F_now)
            _telegram(
                settings,
                f"<b>[NATURALGAS fmove-hedge]</b> anchored at F=₹{F_now:,.2f}/mmBtu\n"
                f"Trigger: any ±₹{tun['trigger_inr']:.2f} "
                f"move from here, hedge with SELL ATM option.",
            )
            trace["outcome"] = "anchor"
            return

        # Freeze near the 23:20 squareoff — hedges placed at 23:15 pay spread
        # for delta that gets flattened minutes later.
        freeze_min = int(getattr(settings, "NG_HEDGE_FREEZE_BEFORE_MIN", 20))
        if freeze_min > 0 and settings.STRADDLE_SQUAREOFF_TIME:
            try:
                sq_h, sq_m = (int(x) for x in settings.STRADDLE_SQUAREOFF_TIME.split(":"))
                freeze_from = (
                    datetime.combine(now.date(), dtime(sq_h, sq_m), tzinfo=IST)
                    - timedelta(minutes=freeze_min)
                )
                if now >= freeze_from:
                    log.info("%s [FREEZE] within %d min of %s — holding (F=%.2f, anchor=%.2f)",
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
        log.info("%s F=%.2f anchor=%.2f move=%+.2f (trigger ±%.2f)",
                 _LOG_PREFIX, F_now, F_anchor, move, trigger)
        if abs(move) < trigger:
            trace["outcome"] = "below_trigger"
            return

        # ── Compute portfolio δ ─────────────────────────────────────────────
        lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 1250)
        close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))

        # Sample expiry from first open leg (assumed uniform — matches how the
        # scheduled straddle books legs)
        first_inst = session.query(Instrument).filter_by(
            tradingsymbol=opts[0]["tradingsymbol"]
        ).first()
        if first_inst is None or first_inst.expiry is None:
            log.warning("%s no instrument row for %s — skipping",
                        _LOG_PREFIX, opts[0]["tradingsymbol"])
            trace["outcome"] = "no_instrument"
            return
        opt_expiry = first_inst.expiry
        expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=IST)
        T = (expiry_dt - now).total_seconds() / 31_557_600.0
        trace["T"] = T
        if T <= 1.0 / 365:
            log.info("%s T=%.4fy too small — skipping near expiry", _LOG_PREFIX, T)
            trace["outcome"] = "near_expiry"
            return

        total_delta = 0.0
        # Futures legs contribute δ=+1/unit but are never hedged into.
        for fp in futs:
            fd = int(fp["quantity"]) * 1.0 * lot_units
            total_delta += fd
            log.info("%s FUT leg %s qty=%+d δ=%+.1f",
                     _LOG_PREFIX, fp["tradingsymbol"], fp["quantity"], fd)
        # NATGASMINI futures (the vega guard hedges with them) are the same
        # underlying; _matches() alone would leave them out of the book.
        from app.hedge_core import _matches_underlying
        mini_units = settings.MCX_LOT_UNITS.get("NATGASMINI", 250)
        for fp in positions:
            sym_ = fp.get("tradingsymbol") or ""
            if (fp.get("exchange") == _EXCHANGE and fp.get("quantity", 0) != 0
                    and _matches_underlying(sym_, "NATGASMINI") and sym_.endswith("FUT")):
                fd = int(fp["quantity"]) * 1.0 * mini_units
                total_delta += fd
                log.info("%s mini FUT leg %s qty=%+d δ=%+.1f",
                         _LOG_PREFIX, sym_, fp["quantity"], fd)

        per_leg_ok = False
        per_leg: list[tuple] = []   # (sym, inst, qty, δ_unit) for the ITM roll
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
                # Deep-ITM near expiry fallback.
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
            leg_d = int(p["quantity"]) * d_unit * lot_units
            total_delta += leg_d
            per_leg_ok = True
            per_leg.append((sym, inst, int(p["quantity"]), d_unit))
            log.info("%s %s %s qty=%+d @ %.2f δ_unit=%+.4f → δ=%+.1f",
                     _LOG_PREFIX, inst.instrument_type, sym, p["quantity"],
                     ltp, d_unit, leg_d)

        if not per_leg_ok:
            log.warning("%s no leg deltas computed — skipping", _LOG_PREFIX)
            trace["outcome"] = "no_priced_legs"
            return

        log.info("%s F move ±%.2f BREACHED (%+.2f from %.2f) | net δ=%+.1f mmBtu",
                 _LOG_PREFIX, trigger, move, F_anchor, total_delta)

        # Near-neutral book — nothing worth hedging. Advance anchor so we
        # don't log the same "over trigger" line every minute.
        #
        # On NG this gate is load-bearing, not cosmetic: one ATM lot is ~625
        # mmBtu, so firing below that guarantees an overshoot that flips the
        # sign of δ. Default MIN_DELTA_UNITS is exactly one ATM lot.
        trace["total_delta"] = total_delta
        min_delta = float(tun["min_delta_units"])
        if abs(total_delta) < min_delta:
            log.info("%s [SKIP] |δ|=%.1f < %.1f min — advancing anchor to F=%.2f",
                     _LOG_PREFIX, abs(total_delta), min_delta, F_now)
            hedge_state["F_anchor"] = F_now
            hedge_state["delta_anchor"] = total_delta
            _save_state(settings, hedge_state)
            trace["outcome"] = "near_neutral"
            return

        # Direction gate: only hedge when δ is drifting AWAY from zero.
        # Compare |δ_now| to |δ_at_last_hedge| (or δ_anchor if no hedge yet).
        delta_prev = hedge_state.get("delta_anchor")
        if delta_prev is None:
            # First evaluation this session — treat as growing so we take the hedge.
            delta_prev = 0.0
        growing = abs(total_delta) > abs(delta_prev)
        if not growing:
            log.info("%s [SKIP] |δ|=%.1f <= |δ_prev|=%.1f (reverting) — "
                     "advancing anchor without ordering",
                     _LOG_PREFIX, abs(total_delta), abs(delta_prev))
            hedge_state["F_anchor"] = F_now
            hedge_state["delta_anchor"] = total_delta
            _save_state(settings, hedge_state)
            trace["outcome"] = "reverting"
            return

        # ── Order ladder ────────────────────────────────────────────────────
        # SELL the deficit-side option first (earns premium), BUY the opposite
        # type when margin blocks the short, futures last. δ > 0 → SELL CE;
        # δ < 0 → SELL PE (short PE carries +δ).
        max_lots = int(tun["max_lots_per_tick"])

        from app import vega_guard
        trace["vega_blocked"] = bool(vega_guard.sells_blocked(settings, _UNDERLYING))
        if trace["vega_blocked"]:
            log.info("%s [VEGA] IV episode open — SELL ladder suppressed; the band "
                     "engine's buy-only rebalance owns δ until it ends", _LOG_PREFIX)
            trace["outcome"] = "vega_guard"
            return

        # First rung: roll deep-ITM losing shorts instead of adding new ones.
        roll_cfg = itm_roll.config(settings)
        if roll_cfg is not None:
            rr = itm_roll.try_roll(
                kite=kite, session=session, settings=settings, cfg=roll_cfg,
                underlying=_UNDERLYING, exchange=_EXCHANGE, opt_expiry=opt_expiry,
                F=F_now, T=T, lot_units=lot_units, total_delta=total_delta,
                tol=min_delta, legs=itm_roll.legs_from(per_leg, ltp_resp, _EXCHANGE),
                prefix=_LOG_PREFIX, now=now,
            )
            if rr is not None and rr.dry_run:
                trace["outcome"] = "roll_dry_run"
                return
            if rr is not None and rr.ok:
                hedge_state["F_anchor"] = F_now
                hedge_state["delta_anchor"] = rr.delta_after
                hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
                hedge_state["last_hedge_at"] = now.isoformat()
                _save_state(settings, hedge_state)
                trace["outcome"] = "hedged:roll"
                return
            # None (nothing deep ITM) or every buy-back failed → normal ladder.

        if settings.DRY_RUN:
            side_hint = "CE" if total_delta > 0 else "PE"
            log.info("%s DRY_RUN — order not placed (would SELL %s)",
                     _LOG_PREFIX, side_hint)
            _telegram(
                settings,
                f"<b>[NATURALGAS fmove-hedge · DRY]</b> would SELL {side_hint}\n"
                f"F: {F_anchor:.2f} → {F_now:.2f} ({move:+.2f})\n"
                f"δ: {total_delta:+.1f}",
            )
            trace["outcome"] = "dry_run"
            return

        result = hedge_ladder.execute(
            kite=kite, session=session, settings=settings,
            name=_UNDERLYING, exchange=_EXCHANGE, opt_expiry=opt_expiry,
            F=F_now, T=T, lot_units=lot_units,
            total_delta=total_delta, excess=abs(total_delta),
            max_lots=max_lots, prefix=_LOG_PREFIX,
            lot_rounding="round",
        )
        if not result.ok:
            log.error("%s hedge failed on all rungs (mode=%s) — anchor NOT advanced",
                      _LOG_PREFIX, result.mode)
            _telegram(
                settings,
                f"<b>[NATURALGAS fmove-hedge · FAILED]</b>\n"
                f"F: {F_anchor:.2f} → {F_now:.2f} ({move:+.2f})\n"
                f"δ: {total_delta:+.1f} | mode: {result.mode}\n"
                f"Tried: SELL → BUY opposite → futures. Manual attention.",
            )
            trace["outcome"] = "all_failed"
            return

        projected = total_delta + result.added_delta

        # Mirror to Position table so EOD squareoff and portfolio-δ views
        # see the new leg. If no Position row exists (fresh strike), squareoff
        # still closes via kite.positions().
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

        # Advance state on successful fill
        hedge_state["F_anchor"] = F_now
        hedge_state["delta_anchor"] = projected  # what we expect δ to be after the fill
        hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
        hedge_state["last_hedge_at"] = now.isoformat()
        _save_state(settings, hedge_state)

        _telegram(
            settings,
            f"<b>[NATURALGAS fmove-hedge]</b> {result.action_desc} ({result.mode})\n"
            f"rung: {result.rung}\n"
            f"F: {F_anchor:.2f} → {F_now:.2f} ({move:+.2f})\n"
            f"δ before: {total_delta:+.1f} → est after: {projected:+.1f}\n"
            f"hedge #{hedge_state['hedges_today']} today | oid: {result.order_id}\n"
            f"new anchor: {F_now:.2f}",
        )
        trace["outcome"] = "hedged:ladder"
