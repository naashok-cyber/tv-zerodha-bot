"""GOLDM delta-hedge cron — MCX hours, 1-min cadence, price-movement triggered.

Fires on **front-month FUT movement** rather than net-delta magnitude. Every
minute (cron :45):

  1. Read GOLDM front-month FUT LTP as F_now
  2. Compare to F_at_last_checkpoint (persisted per day)
  3. If |F_now - F_checkpoint| >= GOLDM_HEDGE_TRIGGER_INR (default ₹500):
       a. Compute portfolio δ across all open GOLDM legs (options + FUT)
       b. If |δ| < GOLDM_HEDGE_MIN_DELTA_UNITS → advance checkpoint, no order
       c. Run the fallback ladder:
            Tier 1 · SELL ATM opt (walk ±3 OTM)                       [always]
            Tier 2 · BUY option — ITM-only on expiry day, ATM+3 OTM
                     otherwise. Optionally a second BUY at a neighboring
                     strike to shave residual δ.                       [gated]
            Tier 3 · GOLDM SEP FUT (SELL if δ>0, BUY if δ<0)           [gated]
       d. On first success: advance checkpoint, bump hedges_today, cooldown.
       e. Tiers 2 and 3 are live-armed on /control (see is_goldm_hedge_fallback_*).
       f. Any successful tier counts against GOLDM_HEDGE_MAX_HEDGES_PER_DAY.
  4. Telegram-notify tier used, δ before/after, credit or debit.

Why the ladder:
  - Tier 1 pays for the hedge with premium (short vega, short γ). Cheapest
    when the option book is liquid.
  - Tier 2 is the "spend to cover" path — long option adds gamma back to a
    short-γ book, and locks no margin, so it clears exactly when Tier 1's
    short was margin-blocked. Useful on expiry day too: Kite blocks
    BUY-to-open OTM but ITM strikes (synthetic FUT, δ ≈ 1) still fill.
  - Tier 3 uses SEP FUT — δ = ±10/lot exactly, no γ/θ/vega. Last rung because
    it is the coarsest instrument and the margin-heaviest, but it is also the
    one that still works when both option rungs are stale or illiquid.

State: data/goldm_hedge_state.json — {date, F_checkpoint, hedges_today,
last_hedge_at}. Resets on date rollover. Checkpoint gets set on first tick
that sees an open GOLDM book, then updates only after a successful hedge or
after the near-neutral skip.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Any, Optional

log = logging.getLogger(__name__)

_LOG_PREFIX = "[goldm_hedge]"
_UNDERLYING = "GOLDM"
_EXCHANGE = "MCX"
_STRIKE_STEP = 1000  # ₹1000 between GOLDM option strikes


def _matches_goldm(tradingsymbol: str) -> bool:
    """Prefix must be GOLDM and next char a digit (expiry). Prevents matching
    hypothetical GOLDM-adjacent symbols and avoids partial-name collisions."""
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _load_state(settings: Any) -> dict:
    from app.config import IST as _IST
    today = datetime.now(_IST).date().isoformat()
    path = getattr(settings, "GOLDM_HEDGE_STATE_PATH", "")
    blank = {"date": today, "F_checkpoint": None, "hedges_today": 0, "last_hedge_at": None}
    if not path or not os.path.exists(path):
        return blank
    try:
        with open(path) as f:
            state = json.load(f)
    except Exception as exc:
        log.warning("%s state unreadable (%s) — starting fresh", _LOG_PREFIX, exc)
        return blank
    if state.get("date") != today:
        log.info("%s state from %s — resetting for %s",
                 _LOG_PREFIX, state.get("date"), today)
        return blank
    return {**blank, **state}


def _save_state(settings: Any, state: dict) -> None:
    path = getattr(settings, "GOLDM_HEDGE_STATE_PATH", "")
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as exc:
        log.error("%s failed to save state %s: %s", _LOG_PREFIX, path, exc)


def _telegram(settings: Any, text: str) -> None:
    try:
        from app.commodity_agents.notify import send_telegram
        send_telegram(settings, text)
    except Exception as exc:
        log.warning("%s telegram send failed: %s", _LOG_PREFIX, exc)


def run_goldm_hedge_job(settings: Any, session_factory: Any) -> None:
    """One wake-up. All exceptions swallowed — must never crash scheduler."""
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


# ── Tier helpers ─────────────────────────────────────────────────────────────
#
# Each _try_* helper returns (fill_delta_added, message_lines) on success, or
# (None, reason_string) on skip/failure. The caller decides whether a `None`
# means "advance to next tier" or "give up".
#
# All order placements go through `_limit_then_market` — LIMIT at top-of-book
# first, escalate to MARKET after NG_DELTA_HEDGE_LIMIT_WAIT_SEC. Reused across
# all tiers so LIMIT-first-with-escalate remains consistent.


def _sample_option_expiry(
    session: Any, goldm_opts: list, opt_expiry_hint: Any = None
) -> tuple[Any, Optional[Any]]:
    """Return (expiry_date_or_None, first_option_Instrument_row_or_None).

    We sample from the open book so the fallback tiers pick options in the
    same expiry the shorts sit in. If there are no options in the book, expiry
    can't be inferred from positions — the caller falls back to the nearest
    front-week option-expiry Instrument (used only by Tier 3 when the book is
    FUT-only).
    """
    from app.storage import Instrument
    if goldm_opts:
        first_opt_inst = (
            session.query(Instrument)
            .filter_by(tradingsymbol=goldm_opts[0]["tradingsymbol"])
            .first()
        )
        if first_opt_inst is not None and first_opt_inst.expiry is not None:
            return first_opt_inst.expiry, first_opt_inst
    if opt_expiry_hint is not None:
        return opt_expiry_hint, None
    front = (
        session.query(Instrument)
        .filter(
            Instrument.name == _UNDERLYING,
            Instrument.instrument_type.in_(("CE", "PE")),
            Instrument.exchange == _EXCHANGE,
            Instrument.expiry != None,  # noqa: E711
        )
        .order_by(Instrument.expiry.asc())
        .first()
    )
    if front is None or front.expiry is None:
        return None, None
    return front.expiry, front


def _pick_hedge_option(
    kite: Any,
    session: Any,
    opt_type: str,
    opt_expiry: Any,
    strike_walk: list[int],
    F_now: float,
    T_opt: float,
    min_prem: float,
    min_oi: int,
    exclude_strikes: Optional[set[int]] = None,
) -> Optional[dict]:
    """Walk `strike_walk` and return the first strike that clears all filters.

    Filters: exists in Instrument table · quote succeeds · ltp ≥ min_prem ·
    oi ≥ min_oi · δ computable and |δ| ≥ 0.05. Returns
    {"inst", "ltp", "delta", "oi"} on hit, None on empty walk.
    """
    from app.greeks import compute_delta
    from app.orders import throttled_quote_call
    from app.storage import Instrument

    exclude_strikes = exclude_strikes or set()
    for K in strike_walk:
        if K in exclude_strikes:
            continue
        cand_inst = (
            session.query(Instrument)
            .filter(
                Instrument.name == _UNDERLYING,
                Instrument.instrument_type == opt_type,
                Instrument.exchange == _EXCHANGE,
                Instrument.expiry == opt_expiry,
                Instrument.strike == K,
            )
            .first()
        )
        if cand_inst is None:
            log.debug("%s no %s@%d for expiry %s", _LOG_PREFIX, opt_type, K, opt_expiry)
            continue
        cand_full = f"{_EXCHANGE}:{cand_inst.tradingsymbol}"
        try:
            q = throttled_quote_call(kite.quote, [cand_full]).get(cand_full) or {}
        except Exception as exc:
            log.warning("%s quote %s failed: %s", _LOG_PREFIX, cand_inst.tradingsymbol, exc)
            continue
        cand_ltp = float(q.get("last_price") or 0)
        cand_oi = int(q.get("oi") or 0)
        if cand_ltp < min_prem:
            log.debug("%s skip %s: ltp %.1f < %.1f min", _LOG_PREFIX,
                      cand_inst.tradingsymbol, cand_ltp, min_prem)
            continue
        if cand_oi < min_oi:
            log.debug("%s skip %s: OI %d < %d min", _LOG_PREFIX,
                      cand_inst.tradingsymbol, cand_oi, min_oi)
            continue
        cand_res = compute_delta(cand_inst, cand_ltp, F_now, T_opt)
        if cand_res.delta is None or abs(cand_res.delta) < 0.05:
            log.debug("%s skip %s: δ unusable", _LOG_PREFIX, cand_inst.tradingsymbol)
            continue
        return {
            "inst": cand_inst,
            "ltp": cand_ltp,
            "delta": cand_res.delta,
            "oi": cand_oi,
        }
    return None


def _mirror_position(
    session: Any, symbol: str, qty_signed: int, now: datetime
) -> None:
    """Adjust the Position row for a filled hedge order so EOD squareoff picks
    it up. Silent no-op if the row doesn't exist yet — kite.positions() is
    authoritative for squareoff and will still see it."""
    from app.storage import ClosedTrade, Order, Position
    pos = (
        session.query(Position)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(
            Position.tradingsymbol == symbol,
            Position.exchange == _EXCHANGE,
            ClosedTrade.id == None,  # noqa: E711
            Order.dry_run == False,  # noqa: E712
        )
        .first()
    )
    if pos is None:
        log.warning(
            "%s no open Position row for %s — squareoff will still close via kite.positions",
            _LOG_PREFIX, symbol,
        )
        return
    old_qty = pos.quantity
    pos.quantity = old_qty + qty_signed
    pos.last_updated_at = now
    session.commit()
    log.info("%s Position.id=%d qty %d→%d (%+d)",
             _LOG_PREFIX, pos.id, old_qty, pos.quantity, qty_signed)


def _try_tier1_sell_option(
    kite: Any,
    session: Any,
    settings: Any,
    goldm_opts: list,
    total_delta: float,
    F_now: float,
    lot_units: int,
    now: datetime,
    close_h: int,
    close_m: int,
    tun: dict,
) -> tuple[Optional[dict], str]:
    """Return ({"leg","lots","delta_added","credit","oid","mode"}, "OK")
    on success, else (None, reason). reason is one of:
      NO_OPTIONS_IN_BOOK · CANT_RESOLVE_EXPIRY · EXPIRY_TOO_CLOSE ·
      NO_USABLE_STRIKE · DIRECTION_MISMATCH · ORDER_REJECTED.
    """
    if not goldm_opts:
        return None, "NO_OPTIONS_IN_BOOK"

    opt_expiry, first_opt_inst = _sample_option_expiry(session, goldm_opts)
    if opt_expiry is None:
        return None, "CANT_RESOLVE_EXPIRY"

    from app.config import IST
    opt_expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=IST)
    T_opt = (opt_expiry_dt - now).total_seconds() / 31_557_600.0
    min_T = float(getattr(settings, "GOLDM_HEDGE_OPT_MIN_T_YEARS", 4.0 / (365.25 * 24)))
    if T_opt <= min_T:
        return None, "EXPIRY_TOO_CLOSE"

    opt_type = "CE" if total_delta > 0 else "PE"
    strike_steps = int(getattr(settings, "GOLDM_HEDGE_OPT_STRIKE_STEPS", 3))
    min_prem = float(getattr(settings, "GOLDM_HEDGE_OPT_MIN_PREMIUM_PER_UNIT", 100.0))
    min_oi = int(getattr(settings, "GOLDM_HEDGE_OPT_MIN_OI", 200))
    atm_strike = int(round(F_now / _STRIKE_STEP) * _STRIKE_STEP)
    if opt_type == "CE":
        walk = [atm_strike + i * _STRIKE_STEP for i in range(strike_steps + 1)]
    else:
        walk = [atm_strike - i * _STRIKE_STEP for i in range(strike_steps + 1)]

    picked = _pick_hedge_option(
        kite, session, opt_type, opt_expiry, walk, F_now, T_opt, min_prem, min_oi,
    )
    if picked is None:
        return None, "NO_USABLE_STRIKE"

    delta_per_lot = -picked["delta"] * lot_units
    if delta_per_lot * total_delta >= 0:
        log.error("%s T1 direction mismatch: δ=%+.2f δ/lot=%+.2f",
                  _LOG_PREFIX, total_delta, delta_per_lot)
        return None, "DIRECTION_MISMATCH"
    raw_lots = abs(total_delta) / abs(delta_per_lot)
    lots = max(1, round(raw_lots))
    max_lots = int(tun["max_lots_per_tick"])
    lots = min(lots, max_lots)
    added_delta = lots * delta_per_lot
    credit = picked["ltp"] * lot_units * lots

    log.info("%s [T1] PLAN: SELL %d lot %s (δ/lot=%+.2f, adds %+.1f) | credit ≈ ₹%.0f",
             _LOG_PREFIX, lots, picked["inst"].tradingsymbol, delta_per_lot, added_delta, credit)

    if settings.DRY_RUN:
        return {
            "tier": "T1",
            "leg": picked["inst"].tradingsymbol,
            "side": "SELL",
            "lots": lots,
            "delta_added": added_delta,
            "credit": credit,
            "oid": "DRY",
            "mode": "DRY",
        }, "OK"

    from app.delta_hedge import _limit_then_market
    qty = lots * picked["inst"].lot_size  # MCX opt lot_size=1
    oid, mode = _limit_then_market(kite, picked["inst"], "SELL", qty, settings)
    if oid is None:
        log.error("%s [T1] order rejected (mode=%s)", _LOG_PREFIX, mode)
        return None, "ORDER_REJECTED"

    _mirror_position(session, picked["inst"].tradingsymbol, -qty, now)
    return {
        "tier": "T1",
        "leg": picked["inst"].tradingsymbol,
        "side": "SELL",
        "lots": lots,
        "delta_added": added_delta,
        "credit": credit,
        "oid": oid,
        "mode": mode,
    }, "OK"


def _try_fut(
    kite: Any,
    session: Any,
    settings: Any,
    fut_inst: Any,
    total_delta: float,
    lot_units: int,
    now: datetime,
    tun: dict,
) -> tuple[Optional[dict], str]:
    """Hedge with GOLDM SEP FUT. SELL if book δ>0 (adds -), BUY if δ<0.
    lots = round(|δ| / lot_units). Cap max_lots_per_tick."""
    if fut_inst is None:
        return None, "NO_FUT_INSTRUMENT"

    side = "SELL" if total_delta > 0 else "BUY"
    delta_per_lot_signed = (-1.0 if side == "SELL" else 1.0) * lot_units
    raw_lots = abs(total_delta) / float(lot_units)
    lots = max(1, round(raw_lots))
    max_lots = int(tun["max_lots_per_tick"])
    lots = min(lots, max_lots)
    added_delta = lots * delta_per_lot_signed
    qty = lots * fut_inst.lot_size  # MCX FUT lot_size=1

    log.info("%s [T2] PLAN: %s %d lot %s (adds %+.1f)",
             _LOG_PREFIX, side, lots, fut_inst.tradingsymbol, added_delta)

    if settings.DRY_RUN:
        return {
            "tier": "T3",
            "leg": fut_inst.tradingsymbol,
            "side": side,
            "lots": lots,
            "delta_added": added_delta,
            "credit": 0.0,
            "oid": "DRY",
            "mode": "DRY",
        }, "OK"

    from app.delta_hedge import _limit_then_market
    oid, mode = _limit_then_market(kite, fut_inst, side, qty, settings)
    if oid is None:
        log.error("%s [T2] order rejected (mode=%s)", _LOG_PREFIX, mode)
        return None, f"ORDER_REJECTED:{mode}"

    signed_qty = qty if side == "BUY" else -qty
    _mirror_position(session, fut_inst.tradingsymbol, signed_qty, now)
    return {
        "tier": "T3",
        "leg": fut_inst.tradingsymbol,
        "side": side,
        "lots": lots,
        "delta_added": added_delta,
        "credit": 0.0,
        "oid": oid,
        "mode": mode,
    }, "OK"


def _buy_option_walk(
    F_now: float,
    opt_type: str,
    strike_steps: int,
    is_expiry_day: bool,
) -> list[int]:
    """Return candidate strikes for Tier 3.

    Non-expiry day: ATM → ATM+N OTM (long PE walks DOWN, long CE walks UP —
    OTM in the option's own sense).
    Expiry day: ATM → ATM+N ITM (deep ITM ≈ synthetic FUT, δ ≈ ±1). Long PE
    walks UP (strike above F is ITM), long CE walks DOWN.
    """
    atm = int(round(F_now / _STRIKE_STEP) * _STRIKE_STEP)
    if not is_expiry_day:
        if opt_type == "PE":
            return [atm - i * _STRIKE_STEP for i in range(strike_steps + 1)]
        return [atm + i * _STRIKE_STEP for i in range(strike_steps + 1)]
    # Expiry day: walk ITM.
    if opt_type == "PE":
        return [atm + i * _STRIKE_STEP for i in range(strike_steps + 1)]
    return [atm - i * _STRIKE_STEP for i in range(strike_steps + 1)]


def _try_buy_option(
    kite: Any,
    session: Any,
    settings: Any,
    goldm_opts: list,
    total_delta: float,
    F_now: float,
    lot_units: int,
    now: datetime,
    close_h: int,
    close_m: int,
    tun: dict,
) -> tuple[list[dict], str]:
    """BUY option(s) to close δ toward zero. Optionally places a 2nd BUY at
    a neighboring strike to shave residual δ.

    Returns (list_of_fills, reason). Empty list + reason on total failure;
    non-empty list = at least the first buy filled.
    """
    from app.config import IST
    opt_expiry, _ = _sample_option_expiry(session, goldm_opts)
    if opt_expiry is None:
        return [], "CANT_RESOLVE_EXPIRY"

    opt_expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=IST)
    T_opt = (opt_expiry_dt - now).total_seconds() / 31_557_600.0
    if T_opt <= 0:
        return [], "EXPIRY_PASSED"

    is_expiry_day = (opt_expiry == now.date())

    # BUY PE if book is long δ (adds -δ); BUY CE if book is short δ (adds +δ).
    opt_type = "PE" if total_delta > 0 else "CE"
    strike_steps = int(getattr(settings, "GOLDM_HEDGE_OPT_STRIKE_STEPS", 3))
    # Tier 3 uses looser filters than Tier 1: BUY orders don't collect
    # premium, so the ₹100/10g floor (a SELL-only threshold to avoid dust
    # sells) shouldn't gate them. OI floor kept.
    min_prem_t3 = 5.0
    min_oi = int(getattr(settings, "GOLDM_HEDGE_OPT_MIN_OI", 200))

    walk = _buy_option_walk(F_now, opt_type, strike_steps, is_expiry_day)
    picked = _pick_hedge_option(
        kite, session, opt_type, opt_expiry, walk, F_now, T_opt, min_prem_t3, min_oi,
    )
    if picked is None:
        return [], "NO_USABLE_STRIKE"

    # BUY: 1 lot adds (+picked.delta * lot_units) of δ signed.
    delta_per_lot = picked["delta"] * lot_units
    if delta_per_lot * total_delta >= 0:
        log.error("%s [T3] direction mismatch: δ=%+.2f δ/lot=%+.2f",
                  _LOG_PREFIX, total_delta, delta_per_lot)
        return [], "DIRECTION_MISMATCH"

    raw_lots = abs(total_delta) / abs(delta_per_lot)
    lots1 = max(1, round(raw_lots))
    max_lots = int(tun["max_lots_per_tick"])
    lots1 = min(lots1, max_lots)
    added_delta_1 = lots1 * delta_per_lot
    debit_1 = picked["ltp"] * lot_units * lots1

    log.info("%s [T3] PLAN #1: BUY %d lot %s (δ/lot=%+.2f, adds %+.1f) | debit ≈ ₹%.0f",
             _LOG_PREFIX, lots1, picked["inst"].tradingsymbol, delta_per_lot, added_delta_1, debit_1)

    fills: list[dict] = []

    if settings.DRY_RUN:
        fills.append({
            "tier": "T2", "leg": picked["inst"].tradingsymbol, "side": "BUY",
            "lots": lots1, "delta_added": added_delta_1, "debit": debit_1,
            "oid": "DRY", "mode": "DRY",
        })
    else:
        from app.delta_hedge import _limit_then_market
        qty1 = lots1 * picked["inst"].lot_size
        oid1, mode1 = _limit_then_market(kite, picked["inst"], "BUY", qty1, settings)
        if oid1 is None:
            log.error("%s [T3] first BUY rejected (mode=%s)", _LOG_PREFIX, mode1)
            return [], f"ORDER_REJECTED:{mode1}"
        _mirror_position(session, picked["inst"].tradingsymbol, +qty1, now)
        fills.append({
            "tier": "T2", "leg": picked["inst"].tradingsymbol, "side": "BUY",
            "lots": lots1, "delta_added": added_delta_1, "debit": debit_1,
            "oid": oid1, "mode": mode1,
        })

    # ── Optional 2nd BUY to shave residual δ ─────────────────────────────
    # Residual = book δ after first fill. If still > min_delta and lots budget
    # remains, pick a *neighboring* strike (next step in the walk, excluding
    # the one already used) and buy just enough to close the gap.
    residual = total_delta + added_delta_1
    min_delta = float(tun["min_delta_units"])
    lots_used = lots1
    if abs(residual) < min_delta or lots_used >= max_lots:
        return fills, "OK"

    picked2 = _pick_hedge_option(
        kite, session, opt_type, opt_expiry, walk, F_now, T_opt, min_prem_t3, min_oi,
        exclude_strikes={int(picked["inst"].strike or 0)},
    )
    if picked2 is None:
        log.info("%s [T3] no 2nd-lot strike for residual trim — settling for |δ|=%.1f",
                 _LOG_PREFIX, abs(residual))
        return fills, "OK"

    delta_per_lot_2 = picked2["delta"] * lot_units
    if delta_per_lot_2 * residual >= 0:
        log.info("%s [T3] 2nd strike δ wrong sign — skipping residual trim", _LOG_PREFIX)
        return fills, "OK"

    raw_lots_2 = abs(residual) / abs(delta_per_lot_2)
    lots2 = max(1, round(raw_lots_2))
    lots2 = min(lots2, max_lots - lots_used)
    if lots2 < 1:
        return fills, "OK"
    added_delta_2 = lots2 * delta_per_lot_2
    debit_2 = picked2["ltp"] * lot_units * lots2

    log.info("%s [T3] PLAN #2: BUY %d lot %s (δ/lot=%+.2f, adds %+.1f, residual %+.1f) | debit ≈ ₹%.0f",
             _LOG_PREFIX, lots2, picked2["inst"].tradingsymbol, delta_per_lot_2,
             added_delta_2, residual, debit_2)

    if settings.DRY_RUN:
        fills.append({
            "tier": "T2", "leg": picked2["inst"].tradingsymbol, "side": "BUY",
            "lots": lots2, "delta_added": added_delta_2, "debit": debit_2,
            "oid": "DRY", "mode": "DRY",
        })
        return fills, "OK"

    from app.delta_hedge import _limit_then_market
    qty2 = lots2 * picked2["inst"].lot_size
    oid2, mode2 = _limit_then_market(kite, picked2["inst"], "BUY", qty2, settings)
    if oid2 is None:
        log.warning("%s [T3] 2nd BUY rejected (%s) — accepting single-strike fill", _LOG_PREFIX, mode2)
        return fills, "OK"

    _mirror_position(session, picked2["inst"].tradingsymbol, +qty2, now)
    fills.append({
        "tier": "T2", "leg": picked2["inst"].tradingsymbol, "side": "BUY",
        "lots": lots2, "delta_added": added_delta_2, "debit": debit_2,
        "oid": oid2, "mode": mode2,
    })
    return fills, "OK"


# ── Main tick ────────────────────────────────────────────────────────────────


def _run_impl(settings: Any, session_factory: Any) -> None:
    """One tick, with what it saw and did handed to the Guardian in shadow.

    The trace is filled as the tick goes (state as read, F, thresholds, book
    δ) and stamped with an outcome at every exit. The Guardian's GOLDM rule
    decides from the same trace and the two answers land side by side in the
    ledger (Aegis Phase 2). The rule trades nothing and costs no Kite call.
    """
    trace: dict = {"outcome": "exception"}       # overwritten at every exit
    from app import guardian
    _tok = guardian.begin("goldm", trace)
    try:
        _run_traced(settings, session_factory, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
    finally:
        try:
            from app import guardian
            guardian.end(_tok)
            guardian.shadow("goldm", trace, settings)
        except Exception:
            log.exception("%s guardian shadow failed", _LOG_PREFIX)


def _run_traced(settings: Any, session_factory: Any, trace: dict) -> None:
    from app import hedge_tunables, state
    from app.config import IST
    from app.expiry_resolver import resolve_future_for_legs
    from app.greeks import compute_delta
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call
    from app.storage import Instrument

    trace.update(
        enabled=state.is_goldm_hedge_enabled(getattr(settings, "GOLDM_HEDGE_ENABLED", False)),
        estop=state.is_emergency_stop(),
        session_invalid=state.get_session_invalid(),
    )
    if not state.is_goldm_hedge_enabled(getattr(settings, "GOLDM_HEDGE_ENABLED", False)):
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
    tun = hedge_tunables.all_effective(settings, "goldm")
    trace.update(now=now, tun=dict(tun), close=settings.SESSION_CLOSE_MCX)

    goldm_opts = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and p.get("quantity", 0) != 0
        and _matches_goldm(p.get("tradingsymbol") or "")
        and (p["tradingsymbol"].endswith("CE") or p["tradingsymbol"].endswith("PE"))
    ]
    goldm_futs = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and p.get("quantity", 0) != 0
        and _matches_goldm(p.get("tradingsymbol") or "")
        and p["tradingsymbol"].endswith("FUT")
    ]

    trace["legs"] = len(goldm_opts) + len(goldm_futs)
    if not goldm_opts and not goldm_futs:
        log.debug("%s no open GOLDM legs — nothing to hedge", _LOG_PREFIX)
        trace["outcome"] = "no_legs"
        return

    with session_factory() as session:
        fut_inst = resolve_future_for_legs(
            session, _UNDERLYING, _EXCHANGE,
            [p["tradingsymbol"] for p in goldm_opts],
        )
        if fut_inst is None:
            log.warning("%s no futures instrument — skipping", _LOG_PREFIX)
            trace["outcome"] = "no_future"
            return
        fut_full = f"{_EXCHANGE}:{fut_inst.tradingsymbol}"
        from app import tick_trigger
        tick_trigger.watch(_UNDERLYING, getattr(fut_inst, "instrument_token", None),
                           fut_inst.tradingsymbol)

        try:
            F_now = float(throttled_quote_call(kite.ltp, [fut_full])[fut_full]["last_price"])
        except Exception as exc:
            log.warning("%s F fetch failed: %s", _LOG_PREFIX, exc)
            trace["outcome"] = "f_fetch_failed"
            return
        if F_now <= 0:
            log.warning("%s F invalid (%s) — skipping", _LOG_PREFIX, F_now)
            trace["outcome"] = "f_invalid"
            return

        hedge_state = _load_state(settings)
        trace.update(state=dict(hedge_state), F_now=F_now, fut_symbol=fut_inst.tradingsymbol)
        F_checkpoint = hedge_state.get("F_checkpoint")
        # The checkpoint is a price on one contract. When the book rolls to a
        # new option month the resolved future rolls with it, and the basis
        # between the two months would read as a move that never happened.
        if hedge_state.get("fut_symbol") != fut_inst.tradingsymbol:
            if F_checkpoint is not None:
                log.info("%s futures contract rolled %s → %s — re-anchoring",
                         _LOG_PREFIX, hedge_state.get("fut_symbol"),
                         fut_inst.tradingsymbol)
            F_checkpoint = None
            hedge_state["fut_symbol"] = fut_inst.tradingsymbol

        if F_checkpoint is None:
            hedge_state["F_checkpoint"] = F_now
            _save_state(settings, hedge_state)
            log.info("%s checkpoint anchored at F=%.2f (first tick with open book today)",
                     _LOG_PREFIX, F_now)
            _telegram(
                settings,
                f"<b>[GOLDM hedge]</b> anchored at F=₹{F_now:,.0f}\n"
                f"Trigger: any ₹{tun['trigger_inr']:.0f} move from here",
            )
            trace["outcome"] = "anchor"
            return

        # Freeze near MCX close.
        freeze_min = int(tun["freeze_before_min"])
        close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))
        if freeze_min > 0:
            freeze_from = (
                datetime.combine(now.date(), dtime(close_h, close_m), tzinfo=IST)
                - timedelta(minutes=freeze_min)
            )
            if now >= freeze_from:
                log.info(
                    "%s [FREEZE] within %d min of %s close — holding (F=%.2f, checkpoint=%.2f)",
                    _LOG_PREFIX, freeze_min, settings.SESSION_CLOSE_MCX, F_now, F_checkpoint,
                )
                trace["outcome"] = "freeze"
                return

        # Daily hedge cap (counts all tiers).
        daily_cap = int(tun["max_hedges_per_day"])
        if daily_cap > 0 and int(hedge_state.get("hedges_today", 0)) >= daily_cap:
            log.info("%s daily cap %d reached — holding", _LOG_PREFIX, daily_cap)
            trace["outcome"] = "daily_cap"
            return

        # Cooldown.
        cooldown_min = int(tun.get("cooldown_min",
                                    getattr(settings, "GOLDM_HEDGE_COOLDOWN_MIN", 2)))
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

        move = F_now - F_checkpoint
        trigger = float(tun["trigger_inr"])
        log.info(
            "%s F=%.2f checkpoint=%.2f move=%+.2f (trigger ±%.0f)",
            _LOG_PREFIX, F_now, F_checkpoint, move, trigger,
        )
        if abs(move) < trigger:
            trace["outcome"] = "below_trigger"
            return

        # ── Compute current portfolio δ ─────────────────────────────────
        lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 10)

        leg_fulls = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in goldm_opts]
        try:
            ltp_resp = throttled_quote_call(kite.ltp, leg_fulls) if leg_fulls else {}
        except Exception as exc:
            log.warning("%s ltp batch failed: %s", _LOG_PREFIX, exc)
            trace["outcome"] = "ltp_failed"
            return

        total_delta = 0.0
        for fp in goldm_futs:
            fd = int(fp["quantity"]) * 1.0 * lot_units
            total_delta += fd
            log.info("%s FUT leg %s qty=%+d δ=%+.1f",
                     _LOG_PREFIX, fp["tradingsymbol"], fp["quantity"], fd)

        for p in goldm_opts:
            sym = p["tradingsymbol"]
            inst = session.query(Instrument).filter_by(tradingsymbol=sym).first()
            if inst is None:
                log.warning("%s no instrument row for %s — skip leg", _LOG_PREFIX, sym)
                continue
            ltp = ltp_resp.get(f"{_EXCHANGE}:{sym}", {}).get("last_price") or 0
            if ltp <= 0:
                log.warning("%s LTP missing for %s — skip leg", _LOG_PREFIX, sym)
                continue
            expiry_dt = datetime.combine(inst.expiry, dtime(close_h, close_m), tzinfo=IST)
            T = (expiry_dt - now).total_seconds() / 31_557_600.0
            if T <= 0:
                log.warning("%s %s already expired — skip leg", _LOG_PREFIX, sym)
                continue
            res = compute_delta(inst, float(ltp), F_now, T)
            if res.delta is None:
                strike = float(inst.strike or 0)
                if inst.instrument_type == "CE" and F_now > strike:
                    approx = 0.95
                elif inst.instrument_type == "PE" and F_now < strike:
                    approx = -0.95
                else:
                    log.warning("%s δ failed for %s and not deep-ITM — skip", _LOG_PREFIX, sym)
                    continue
                log.warning("%s δ solver failed for %s (deep ITM) — using approx %+.2f",
                            _LOG_PREFIX, sym, approx)
                d_unit = approx
            else:
                d_unit = res.delta
            leg_d = int(p["quantity"]) * d_unit * lot_units
            total_delta += leg_d
            log.info("%s %s %s qty=%+d @ %.2f δ_unit=%+.4f → δ=%+.1f",
                     _LOG_PREFIX, inst.instrument_type, sym, p["quantity"], ltp, d_unit, leg_d)

        trace["total_delta"] = total_delta
        log.info(
            "%s F move ±%.0f BREACHED (%+.0f from %.2f) | net δ=%+.2f",
            _LOG_PREFIX, trigger, move, F_checkpoint, total_delta,
        )

        # ── Near-neutral skip: no tier fires, checkpoint advances ────────
        min_delta = float(tun["min_delta_units"])
        if abs(total_delta) < min_delta:
            log.info(
                "%s [SKIP] |δ|=%.1f < %.1f threshold — F moved but book already "
                "near-neutral. Advancing checkpoint to F=%.2f without ordering.",
                _LOG_PREFIX, abs(total_delta), min_delta, F_now,
            )
            hedge_state["F_checkpoint"] = F_now
            _save_state(settings, hedge_state)
            trace["outcome"] = "near_neutral"
            return

        # ── Fallback ladder: T1 → T2 → T3 ────────────────────────────────
        t2_armed = state.is_goldm_hedge_fallback_buyopt_enabled(
            settings.GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED
        )
        t3_armed = state.is_goldm_hedge_fallback_fut_enabled(
            settings.GOLDM_HEDGE_FALLBACK_FUT_ENABLED
        )
        trace["armed"] = {"T2": bool(t2_armed), "T3": bool(t3_armed)}

        # Tier 1.
        t1_result, t1_reason = _try_tier1_sell_option(
            kite, session, settings, goldm_opts, total_delta, F_now, lot_units,
            now, close_h, close_m, tun,
        )
        if t1_result is not None:
            _finalize_hedge(
                settings, hedge_state, F_checkpoint, F_now, move, total_delta,
                [t1_result], now, tier_label="Tier 1 · SELL opt",
            )
            trace["outcome"] = "hedged:T1"
            return
        log.warning("%s [T1] failed: %s", _LOG_PREFIX, t1_reason)

        # Tier 2 (BUY option).
        if t2_armed:
            t2_fills, t2_reason = _try_buy_option(
                kite, session, settings, goldm_opts, total_delta, F_now, lot_units,
                now, close_h, close_m, tun,
            )
            if t2_fills:
                _finalize_hedge(
                    settings, hedge_state, F_checkpoint, F_now, move, total_delta,
                    t2_fills, now,
                    tier_label=f"Tier 2 · BUY opt ×{len(t2_fills)} (T1: {t1_reason})",
                )
                trace["outcome"] = "hedged:T2"
                return
            log.warning("%s [T2] failed: %s", _LOG_PREFIX, t2_reason)
        else:
            t2_reason = "DISARMED"
            log.info("%s [T2] disarmed — skipping to T3", _LOG_PREFIX)

        # Tier 3 (FUT).
        if t3_armed:
            t3_result, t3_reason = _try_fut(
                kite, session, settings, fut_inst, total_delta, lot_units, now, tun,
            )
            if t3_result is not None:
                _finalize_hedge(
                    settings, hedge_state, F_checkpoint, F_now, move, total_delta,
                    [t3_result], now,
                    tier_label=f"Tier 3 · {t3_result['side']} FUT (T1: {t1_reason}, T2: {t2_reason})",
                )
                trace["outcome"] = "hedged:T3"
                return
            log.warning("%s [T3] failed: %s", _LOG_PREFIX, t3_reason)
        else:
            t3_reason = "DISARMED"
            log.info("%s [T3] disarmed", _LOG_PREFIX)

        # All tiers failed — checkpoint NOT advanced, retry next tick.
        log.error("%s all tiers failed (T1=%s, T2=%s, T3=%s) — no hedge, no advance",
                  _LOG_PREFIX, t1_reason, t2_reason, t3_reason)
        _telegram(
            settings,
            f"<b>[GOLDM hedge · ALL TIERS FAILED]</b>\n"
            f"F: {F_checkpoint:.0f} → {F_now:.0f} ({move:+.0f}) | δ: {total_delta:+.1f}\n"
            f"T1: {t1_reason}\nT2: {t2_reason}\nT3: {t3_reason}\n"
            f"Checkpoint held — will retry next minute. Manual attention.",
        )
        trace["outcome"] = "all_failed"


def _finalize_hedge(
    settings: Any,
    hedge_state: dict,
    F_checkpoint: float,
    F_now: float,
    move: float,
    total_delta: float,
    fills: list[dict],
    now: datetime,
    tier_label: str,
) -> None:
    """Advance checkpoint, bump hedges_today, save state, send Telegram."""
    hedge_state["F_checkpoint"] = F_now
    hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
    hedge_state["last_hedge_at"] = now.isoformat()
    _save_state(settings, hedge_state)

    added_total = sum(f["delta_added"] for f in fills)
    expected_after = total_delta + added_total
    credit_total = sum(f.get("credit", 0.0) for f in fills)
    debit_total = sum(f.get("debit", 0.0) for f in fills)
    net_cash = credit_total - debit_total

    lines = [f"<b>[GOLDM hedge · {tier_label}]</b>"]
    for f in fills:
        lines.append(
            f"• {f['side']} {f['lots']} lot {f['leg']} ({f['mode']}) oid={f['oid']}"
        )
    lines.append(
        f"F: {F_checkpoint:.0f} → {F_now:.0f} ({move:+.0f}) | "
        f"δ: {total_delta:+.1f} → est {expected_after:+.1f}"
    )
    if abs(net_cash) > 0.5:
        cash_label = "credit" if net_cash > 0 else "debit"
        lines.append(f"net {cash_label} ≈ ₹{abs(net_cash):,.0f}")
    lines.append(f"hedge #{hedge_state['hedges_today']} today | new checkpoint: {F_now:.0f}")
    _telegram(settings, "\n".join(lines))
