"""SILVERM EXPIRY-DAY ladder — SELLs 1 ATM-opposite-side lot per ±TRIGGER F move.

Companion to `app/silverm_delta_hedge.py`, which BUYS OTM wings but no-ops on
expiry day (T ≤ 24h means wings are near-worthless). This module is the
expiry-day fallback the user chose: "sell into strength" ladder — on each
±SILVERM_LADDER_TRIGGER_INR move from the last anchor, sell 1 additional lot
of the CURRENT ATM on the OTM (winning) side:

  - F moves UP   → SELL 1 lot new-ATM PE  (adds +δ to offset short-CE going ITM)
  - F moves DOWN → SELL 1 lot new-ATM CE  (adds −δ to offset short-PE going ITM)

Why SELL (not BUY) here: expiry-day wings decay to zero within hours, so paying
premium is throwaway. Selling collects theta while nominally rebalancing δ. The
trade-off is short γ compounding on whipsaws — SEE the sim run in the design
discussion; ladder pays off on trending expiries, hurts on chop.

**Hard date gate.** Settings.SILVERM_LADDER_ACTIVE_DATE must equal today's
IST date (YYYY-MM-DD) for the job to fire. Empty string = never fires. This
prevents silent re-arm on future expiries — the user must explicitly set the
date each time they want this active.

Guards: emergency stop, session invalid, ACTIVE_DATE == today, live toggle,
freeze in the last SILVERM_LADDER_FREEZE_BEFORE_MIN before STRADDLE_SQUAREOFF_TIME,
cooldown, per-day cap (default 3), book |δ| skip guard (default 8 kg).

State: `data/silverm_ladder_state.json` — resets on date rollover.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from typing import Any

log = logging.getLogger(__name__)

_LOG_PREFIX = "[silverm_ladder]"
_UNDERLYING = "SILVERM"
_EXCHANGE = "MCX"


def _matches(tradingsymbol: str) -> bool:
    """Prefix = SILVERM AND next char a digit — prevents SILVERMIC collision."""
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _state_path(settings: Any) -> str:
    return getattr(settings, "SILVERM_LADDER_STATE_PATH",
                   "data/silverm_ladder_state.json")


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


def run_silverm_ladder_job(settings: Any, session_factory: Any) -> None:
    """One 1-min wake-up. All exceptions swallowed so the scheduler survives."""
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


def _run_impl(settings: Any, session_factory: Any) -> None:
    from app import guardian
    trace: dict = {"outcome": "exception"}
    _tok = guardian.begin("silverm_ladder", trace)
    try:
        _run_traced(settings, session_factory, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
    finally:
        guardian.end(_tok)
        guardian.shadow("silverm_ladder", trace, settings)


def _run_traced(settings: Any, session_factory: Any, trace: dict) -> None:
    from app import state
    from app.config import IST
    from app.delta_hedge import _limit_then_market
    from app.expiry_resolver import resolve_future_for_legs
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call
    from app.storage import ClosedTrade, Instrument, Order, Position

    if not state.is_silverm_ladder_enabled(
        getattr(settings, "SILVERM_LADDER_ENABLED", False)
    ):
        trace["outcome"] = 'disabled'
        return
    trace.update(estop=state.is_emergency_stop(), session_invalid=state.get_session_invalid())
    if state.is_emergency_stop():
        log.debug("%s emergency stop — skipping", _LOG_PREFIX)
        trace["outcome"] = 'estop'
        return
    if state.get_session_invalid():
        log.debug("%s session invalid — skipping", _LOG_PREFIX)
        trace["outcome"] = 'session_invalid'
        return

    # Hard date gate — critical. Must match TODAY exactly. Empty = never fires.
    now = datetime.now(IST)
    active_date_s = getattr(settings, "SILVERM_LADDER_ACTIVE_DATE", "") or ""
    if not active_date_s:
        log.debug("%s SILVERM_LADDER_ACTIVE_DATE empty — never fires", _LOG_PREFIX)
        trace["outcome"] = 'disabled'
        return
    today_s = now.date().isoformat()
    if active_date_s != today_s:
        log.debug("%s ACTIVE_DATE=%s ≠ today=%s — skipping",
                  _LOG_PREFIX, active_date_s, today_s)
        trace["outcome"] = 'disabled'
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.warning("%s kite unavailable: %s", _LOG_PREFIX, exc)
        trace["outcome"] = 'kite_unavailable'
        return

    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        trace["outcome"] = 'positions_failed'
        return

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
    trace.update(now=now, opts=len(opts))
    if not opts:
        log.debug("%s no SILVERM options open — nothing to rebalance", _LOG_PREFIX)
        trace["outcome"] = 'no_options'
        return

    with session_factory() as session:
        fut_inst = resolve_future_for_legs(
            session, _UNDERLYING, _EXCHANGE,
            [p["tradingsymbol"] for p in opts],
        )
        if fut_inst is None:
            log.warning("%s no FUT instrument — skipping", _LOG_PREFIX)
            trace["outcome"] = 'no_future'
            return
        fut_full = f"{_EXCHANGE}:{fut_inst.tradingsymbol}"
        leg_fulls = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in opts]
        try:
            ltp_resp = throttled_quote_call(kite.ltp, [fut_full] + leg_fulls)
        except Exception as exc:
            log.warning("%s ltp batch failed: %s", _LOG_PREFIX, exc)
            trace["outcome"] = 'ltp_failed'
            return
        F_now = float(ltp_resp.get(fut_full, {}).get("last_price") or 0)
        if F_now <= 0:
            log.warning("%s F invalid (%s) — skipping", _LOG_PREFIX, F_now)
            trace["outcome"] = 'f_invalid'
            return

        ladder_state = _load_state(settings)
        trace.update(state=dict(ladder_state), F_now=F_now, fut_symbol=fut_inst.tradingsymbol, p={
            "freeze_min": int(getattr(settings, "SILVERM_LADDER_FREEZE_BEFORE_MIN", 30)),
            "squareoff": settings.STRADDLE_SQUAREOFF_TIME,
            "cap": getattr(settings, "SILVERM_LADDER_MAX_HEDGES_PER_DAY", 0),
            "cooldown_min": getattr(settings, "SILVERM_LADDER_COOLDOWN_MIN", 0),
            "trigger": getattr(settings, "SILVERM_LADDER_TRIGGER_INR", None),
            "skew_cap": getattr(settings, "SILVERM_LADDER_SKIP_IF_BOOK_DELTA_KG", None),
            "min_prem": getattr(settings, "SILVERM_LADDER_MIN_PREMIUM_PER_KG", 0)})
        F_anchor = ladder_state.get("F_anchor")
        # The anchor is a price on one contract. When the book rolls to a new
        # option month the resolved future rolls with it, and the basis between
        # the two months would read as a move that never happened.
        if ladder_state.get("fut_symbol") != fut_inst.tradingsymbol:
            if F_anchor is not None:
                log.info("%s futures contract rolled %s → %s — re-anchoring",
                         _LOG_PREFIX, ladder_state.get("fut_symbol"),
                         fut_inst.tradingsymbol)
            F_anchor = None
            ladder_state["fut_symbol"] = fut_inst.tradingsymbol

        # First-tick anchor.
        if F_anchor is None:
            ladder_state["F_anchor"] = F_now
            _save_state(settings, ladder_state)
            log.info("%s anchored at F=%.0f (first tick, expiry day)",
                     _LOG_PREFIX, F_now)
            _telegram(
                settings,
                f"<b>[SILVERM ladder]</b> anchored at F=₹{F_now:,.0f}/kg\n"
                f"Trigger: ±₹{settings.SILVERM_LADDER_TRIGGER_INR:.0f}/kg → "
                f"SELL 1 lot new-ATM PE (up) or CE (down).\n"
                f"Cap: {settings.SILVERM_LADDER_MAX_HEDGES_PER_DAY} fires today, "
                f"cooldown {settings.SILVERM_LADDER_COOLDOWN_MIN}min.",
            )
            trace["outcome"] = 'anchor'
            return

        # Freeze before squareoff.
        freeze_min = int(getattr(settings, "SILVERM_LADDER_FREEZE_BEFORE_MIN", 30))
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
                    trace["outcome"] = 'freeze'
                    return
            except ValueError:
                log.warning("%s [FREEZE] bad STRADDLE_SQUAREOFF_TIME=%r",
                            _LOG_PREFIX, settings.STRADDLE_SQUAREOFF_TIME)

        # Per-day cap.
        daily_cap = int(settings.SILVERM_LADDER_MAX_HEDGES_PER_DAY)
        if daily_cap > 0 and int(ladder_state.get("hedges_today", 0)) >= daily_cap:
            log.info("%s daily cap %d reached — holding", _LOG_PREFIX, daily_cap)
            trace["outcome"] = 'daily_cap'
            return

        # Cooldown.
        cooldown_min = int(settings.SILVERM_LADDER_COOLDOWN_MIN)
        last_hedge_at = ladder_state.get("last_hedge_at")
        if cooldown_min > 0 and last_hedge_at:
            try:
                since = (now - datetime.fromisoformat(last_hedge_at)).total_seconds() / 60.0
                if since < cooldown_min:
                    log.info("%s [COOLDOWN] last fire %.1f min ago (< %d) — holding",
                             _LOG_PREFIX, since, cooldown_min)
                    trace["outcome"] = 'cooldown'
                    return
            except (ValueError, TypeError):
                log.warning("%s [COOLDOWN] unparseable last_hedge_at=%r",
                            _LOG_PREFIX, last_hedge_at)

        # Trigger check.
        move = F_now - F_anchor
        trigger = float(settings.SILVERM_LADDER_TRIGGER_INR)
        log.info("%s F=%.0f anchor=%.0f move=%+.0f (trigger ±%.0f)",
                 _LOG_PREFIX, F_now, F_anchor, move, trigger)
        if abs(move) < trigger:
            trace["outcome"] = 'below_trigger'
            return

        # Book |δ| safety gate — skip if already too skewed.
        # Front month only, every leg priced on its own month — a Nov+Dec book
        # used to take the first-listed leg's month (Dec) for both the δ and
        # the strike it sold. See silverm_delta_hedge.book_delta.
        from app.silverm_delta_hedge import book_delta
        bd = book_delta(kite, session, settings, opts, futs, now, ltp_resp, _LOG_PREFIX)
        trace.update(month=bd.hedge_expiry is not None, book_delta=bd.total_kg)
        if bd.hedge_expiry is None:
            log.warning("%s no open option month — skipping", _LOG_PREFIX)
            trace["outcome"] = 'no_month'
            return
        opt_expiry = bd.hedge_expiry
        book_delta_kg = bd.total_kg
        lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
        skew_cap = float(settings.SILVERM_LADDER_SKIP_IF_BOOK_DELTA_KG)
        if abs(book_delta_kg) > skew_cap:
            log.warning("%s [SKEW-SKIP] |book δ|=%.2fkg > %.2f cap — alert-only, no fire "
                        "(F=%.0f move=%+.0f)",
                        _LOG_PREFIX, book_delta_kg, skew_cap, F_now, move)
            _telegram(
                settings,
                f"<b>[SILVERM ladder · ALERT]</b> skew too large\n"
                f"F=₹{F_now:,.0f} anchor=₹{F_anchor:,.0f} move={move:+.0f}\n"
                f"Book |δ|={book_delta_kg:+.2f} kg > {skew_cap} cap\n"
                f"Manual intervention needed — ladder will not fire.",
            )
            # Do NOT advance anchor here — leave the trigger armed for a later
            # manual close that brings |δ| back below the cap.
            trace["outcome"] = 'skew_cap'
            return

        # ── Pick side + new-ATM strike ──────────────────────────────────────
        direction = "UP" if move > 0 else "DOWN"
        opt_type = "PE" if move > 0 else "CE"
        # Round to nearest ₹1000 strike (SILVERM chain granularity)
        K_new = int(round(bd.hedge_F / 1000.0) * 1000)

        # Find the option
        new_inst = (
            session.query(Instrument)
            .filter(
                Instrument.name == _UNDERLYING,
                Instrument.instrument_type == opt_type,
                Instrument.exchange == _EXCHANGE,
                Instrument.expiry == opt_expiry,
                Instrument.strike == K_new,
            )
            .first()
        )
        if new_inst is None:
            log.warning("%s no %s instrument at K=%d for expiry %s — skipping",
                        _LOG_PREFIX, opt_type, K_new, opt_expiry)
            trace["outcome"] = 'no_instrument'
            return

        # Get its LTP + premium check
        new_full = f"{_EXCHANGE}:{new_inst.tradingsymbol}"
        try:
            new_ltp = float(kite.ltp([new_full]).get(new_full, {}).get("last_price") or 0)
        except Exception as exc:
            log.warning("%s LTP fetch for %s failed: %s", _LOG_PREFIX, new_inst.tradingsymbol, exc)
            trace["outcome"] = 'ltp_failed'
            return
        if new_ltp <= 0:
            log.warning("%s LTP zero for %s — skipping", _LOG_PREFIX, new_inst.tradingsymbol)
            trace["outcome"] = 'ltp_failed'
            return
        trace["premium"] = new_ltp
        min_prem = float(settings.SILVERM_LADDER_MIN_PREMIUM_PER_KG)
        if new_ltp < min_prem:
            log.info("%s [DUST-SKIP] premium ₹%.1f < ₹%.0f — advancing anchor, no fire",
                     _LOG_PREFIX, new_ltp, min_prem)
            # This one's advanced because we can't get useful premium — no point
            # re-triggering on the same move.
            ladder_state["F_anchor"] = F_now
            _save_state(settings, ladder_state)
            trace["outcome"] = 'dust'
            return

        log.info("%s FIRE %s: SELL 1 lot %s (ltp=₹%.1f) | book δ=%+.2f kg (safe) | move %+.0f",
                 _LOG_PREFIX, direction, new_inst.tradingsymbol, new_ltp, book_delta_kg, move)

        if settings.DRY_RUN:
            log.info("%s DRY_RUN — order not placed", _LOG_PREFIX)
            _telegram(
                settings,
                f"<b>[SILVERM ladder · DRY]</b> would SELL 1 lot {new_inst.tradingsymbol} @ ₹{new_ltp:.1f}\n"
                f"F: {F_anchor:.0f} → {F_now:.0f} ({move:+.0f}) | book δ={book_delta_kg:+.2f}kg\n"
                f"Credit ≈ ₹{new_ltp * lot_units:,.0f}",
            )
            trace["outcome"] = 'dry_run'
            return

        qty = 1 * new_inst.lot_size  # MCX opt lot_size = 1
        oid, mode = _limit_then_market(kite, new_inst, "SELL", qty, settings)
        if oid is None:
            log.error("%s SELL failed (mode=%s) — anchor NOT advanced",
                      _LOG_PREFIX, mode)
            _telegram(
                settings,
                f"<b>[SILVERM ladder · FAILED]</b>\n"
                f"F: {F_anchor:.0f} → {F_now:.0f} ({move:+.0f})\n"
                f"Wanted: SELL 1 lot {new_inst.tradingsymbol} | mode: {mode}\n"
                f"Manual attention required.",
            )
            trace["outcome"] = 'all_failed'
            return

        # Mirror to Position table so EOD squareoff sees the new short.
        pos = (
            session.query(Position)
            .join(Order, Position.order_id == Order.id)
            .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
            .filter(
                Position.tradingsymbol == new_inst.tradingsymbol,
                Position.exchange == _EXCHANGE,
                ClosedTrade.id == None,  # noqa: E711
                Order.dry_run == False,  # noqa: E712
            )
            .first()
        )
        if pos is not None:
            old_qty = pos.quantity
            pos.quantity = old_qty - qty  # SELL reduces (further negative)
            pos.last_updated_at = now
            session.commit()
            log.info("%s Position.id=%d qty %d→%d (SELL %d)",
                     _LOG_PREFIX, pos.id, old_qty, pos.quantity, qty)
        else:
            log.warning(
                "%s no open Position row for %s — squareoff will still close it "
                "via kite.positions",
                _LOG_PREFIX, new_inst.tradingsymbol,
            )

        # Advance state on successful fill.
        ladder_state["F_anchor"] = F_now
        ladder_state["hedges_today"] = int(ladder_state.get("hedges_today", 0)) + 1
        ladder_state["last_hedge_at"] = now.isoformat()
        _save_state(settings, ladder_state)

        credit = new_ltp * lot_units
        _telegram(
            settings,
            f"<b>[SILVERM ladder]</b> SELL 1 lot {new_inst.tradingsymbol} ({mode})\n"
            f"F: {F_anchor:.0f} → {F_now:.0f} ({move:+.0f}) | credit ≈ ₹{credit:,.0f}\n"
            f"Book δ before: {book_delta_kg:+.2f} kg\n"
            f"Fire #{ladder_state['hedges_today']}/{daily_cap} today | oid: {oid}\n"
            f"New anchor: {F_now:.0f}",
        )
        trace["outcome"] = "hedged:sell"
