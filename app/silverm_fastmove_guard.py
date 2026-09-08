"""SILVERM fast-move guard — 10-sec rolling-window δ-neutralize.

Runs alongside the 1-min silverm delta hedge. Polls SILVERM front FUT every
POLL_SECONDS, keeps a rolling ~20-min price history, and checks 3 rules
each tick (symmetric — up or down move counts):

    R1 · 5-min   |ΔF| ≥ SILVERM_FASTMOVE_5MIN_INR   (default ₹1,000/kg)
    R2 · 10-min  |ΔF| ≥ SILVERM_FASTMOVE_10MIN_INR  (default ₹1,500/kg)
    R3 · 15-min  |ΔF| ≥ SILVERM_FASTMOVE_15MIN_INR  (default ₹2,000/kg)

On any breach:
    ALERT mode  →  Telegram only.
    AUTO mode   →  Compute book δ. If |δ| > RESIDUAL_KG, BUY the OTM wing
                   (CE for short-δ book, PE for long-δ book) sized to land
                   residual ≤ RESIDUAL_KG. Higher lot cap than main hedge
                   (MAX_LOTS = 6) so a fast move can be fully neutralized in
                   one shot. Advances main hedge's F_anchor to F_now so it
                   doesn't re-fire on the same move.

Unlike GOLDM's fastmove (which closes all shorts on breach), SILVERM's action
is δ-neutralize — same as the main silverm hedge, just faster detection.
Rationale: SILVERM strangle exposure is manageable via wing purchases; there's
no equivalent of the GOLDM ₹20L-in-15-min loss scenario at these thresholds.

State: data/silverm_fastmove_state.json — {date, prices (rolling), fires_today,
last_fire_at, last_wings}. Resets on date rollover. `prices` grows until
pruning cap ≈ 20 minutes.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from typing import Any, Optional

log = logging.getLogger(__name__)

_LOG_PREFIX = "[silverm_fastmove]"
_UNDERLYING = "SILVERM"
_EXCHANGE = "MCX"


def _before_session_floor(settings: Any) -> bool:
    """True before SILVERM_ENGINE_START_TIME IST — MCX opens 09:00 but the first
    minutes quote stale or one-sided, and those prints are not tradeable."""
    from app.config import IST

    raw = str(getattr(settings, "SILVERM_ENGINE_START_TIME", "09:10"))
    try:
        h, m = (int(x) for x in raw.split(":"))
    except ValueError:
        log.warning("%s bad SILVERM_ENGINE_START_TIME=%r — ignoring gate", _LOG_PREFIX, raw)
        return False
    return datetime.now(IST).time() < dtime(h, m)


def _matches_silverm(tradingsymbol: str) -> bool:
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _load_state(settings: Any) -> dict:
    from app.config import IST as _IST
    today = datetime.now(_IST).date().isoformat()
    path = getattr(settings, "SILVERM_FASTMOVE_STATE_PATH", "")
    blank = {
        "date": today, "prices": [], "fires_today": 0,
        "last_fire_at": None, "last_wings": [],
    }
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
    path = getattr(settings, "SILVERM_FASTMOVE_STATE_PATH", "")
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


def _nearest_sample_before(prices: list[dict], target_ts: datetime) -> Optional[dict]:
    """Largest ts ≤ target_ts (or None)."""
    best = None
    for p in prices:
        ts = datetime.fromisoformat(p["ts"])
        if ts <= target_ts:
            best = p
        else:
            break
    return best


def _check_rules(prices: list[dict], F_now: float, now: datetime, settings: Any) -> list[dict]:
    """Return list of breach dicts. Empty = no breach."""
    breaches: list[dict] = []
    for minutes, attr, label in (
        (5, "SILVERM_FASTMOVE_5MIN_INR", "R1 · 5-min"),
        (10, "SILVERM_FASTMOVE_10MIN_INR", "R2 · 10-min"),
        (15, "SILVERM_FASTMOVE_15MIN_INR", "R3 · 15-min"),
    ):
        threshold = float(getattr(settings, attr))
        target_ts = now - timedelta(minutes=minutes)
        past = _nearest_sample_before(prices, target_ts)
        if past is None:
            continue
        past_ts = datetime.fromisoformat(past["ts"])
        # Sample must actually be old enough (guard against warm-up).
        if (now - past_ts).total_seconds() < (minutes - 0.5) * 60:
            continue
        delta = F_now - float(past["F"])
        if abs(delta) >= threshold:
            breaches.append({
                "rule": label,
                "value_inr": delta,
                "threshold_inr": threshold,
                "detail": f"ΔF={delta:+.0f}/kg over ~{minutes}min (past F={float(past['F']):.0f})",
            })
    return breaches


def snapshot(settings: Any) -> dict:
    """Compact snapshot for /control tile — 3 gauges + fires."""
    from app.config import IST as _IST
    st = _load_state(settings)
    prices = st.get("prices") or []
    def _lookback(minutes: int) -> Optional[float]:
        if not prices:
            return None
        past = _nearest_sample_before(prices, datetime.now(_IST) - timedelta(minutes=minutes))
        if past is None:
            return None
        return float(prices[-1]["F"]) - float(past["F"])
    return {
        "F_now": float(prices[-1]["F"]) if prices else None,
        "d5": _lookback(5),
        "d10": _lookback(10),
        "d15": _lookback(15),
        "t5": float(settings.SILVERM_FASTMOVE_5MIN_INR),
        "t10": float(settings.SILVERM_FASTMOVE_10MIN_INR),
        "t15": float(settings.SILVERM_FASTMOVE_15MIN_INR),
        "fires_today": int(st.get("fires_today", 0)),
        "last_fire_at": st.get("last_fire_at"),
    }


def reset_state(settings: Any) -> bool:
    """Manual /control reset — zeros fires_today."""
    st = _load_state(settings)
    changed = int(st.get("fires_today", 0)) > 0
    st["fires_today"] = 0
    st["last_fire_at"] = None
    _save_state(settings, st)
    if changed:
        log.warning("%s manual RESET via /control", _LOG_PREFIX)
    return changed


# ── Book δ + wing (reuses silverm_delta_hedge internals) ────────────────────


def _compute_book_delta(kite: Any, session_factory: Any, settings: Any, F_now: float, now: datetime):
    """Compute (book_delta_kg, opts_list, opt_expiry) or (None,...) on failure.

    Mirrors silverm_delta_hedge's δ loop so the two engines agree on book state.
    """
    from app.greeks import compute_delta
    from app.orders import throttled_quote_call
    from app.storage import Instrument
    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        return None, None, None
    opts = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and int(p.get("quantity", 0)) != 0
        and _matches_silverm(p.get("tradingsymbol") or "")
        and (p["tradingsymbol"].endswith("CE") or p["tradingsymbol"].endswith("PE"))
    ]
    if not opts:
        return 0.0, [], None
    leg_fulls = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in opts]
    try:
        ltp_resp = throttled_quote_call(kite.ltp, leg_fulls)
    except Exception as exc:
        log.warning("%s ltp batch failed: %s", _LOG_PREFIX, exc)
        return None, None, None

    lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
    close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))
    from app.config import IST as _IST

    with session_factory() as session:
        first_inst = session.query(Instrument).filter_by(tradingsymbol=opts[0]["tradingsymbol"]).first()
        if first_inst is None or first_inst.expiry is None:
            log.warning("%s can't sample expiry", _LOG_PREFIX)
            return None, None, None
        opt_expiry = first_inst.expiry
        expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=_IST)
        T = (expiry_dt - now).total_seconds() / 31_557_600.0
        if T <= 0:
            return None, None, None
        total_delta_kg = 0.0
        for p in opts:
            sym = p["tradingsymbol"]
            inst = session.query(Instrument).filter_by(tradingsymbol=sym).first()
            if inst is None:
                continue
            ltp = float(ltp_resp.get(f"{_EXCHANGE}:{sym}", {}).get("last_price") or 0)
            if ltp <= 0:
                continue
            res = compute_delta(inst, ltp, F_now, T)
            if res.delta is None:
                strike = float(inst.strike or 0)
                if inst.instrument_type == "CE" and F_now > strike:
                    d_unit = 0.95
                elif inst.instrument_type == "PE" and F_now < strike:
                    d_unit = -0.95
                else:
                    continue
            else:
                d_unit = res.delta
            total_delta_kg += int(p["quantity"]) * d_unit * lot_units
    return total_delta_kg, opts, opt_expiry


# ── Main tick ────────────────────────────────────────────────────────────────


def run_silverm_fastmove_guard_job(settings: Any, session_factory: Any) -> None:
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


_FUT_INST_CACHE: dict = {"date": None, "inst": None}


def _resolve_fut_inst(session_factory: Any):
    from app.config import IST as _IST
    from app.storage import Instrument
    today = datetime.now(_IST).date()
    if _FUT_INST_CACHE.get("date") == today and _FUT_INST_CACHE.get("inst") is not None:
        return _FUT_INST_CACHE["inst"]
    with session_factory() as session:
        inst = (
            session.query(Instrument)
            .filter(
                Instrument.name == _UNDERLYING,
                Instrument.instrument_type == "FUT",
                Instrument.exchange == _EXCHANGE,
                Instrument.expiry != None,  # noqa: E711
            )
            .order_by(Instrument.expiry.asc())
            .first()
        )
    _FUT_INST_CACHE["date"] = today
    _FUT_INST_CACHE["inst"] = inst
    return inst


def _run_impl(settings: Any, session_factory: Any) -> None:
    from app import state
    from app.config import IST
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call

    if not state.is_silverm_fastmove_enabled(
        getattr(settings, "SILVERM_FASTMOVE_ENABLED", False)
    ):
        return
    mode = state.get_silverm_fastmove_mode(
        getattr(settings, "SILVERM_FASTMOVE_MODE", "AUTO")
    )
    if mode == "DISABLED":
        return
    if state.is_emergency_stop():
        return
    if state.get_session_invalid():
        return

    # Before the session floor the FUT LTP is just yesterday's close. Recording
    # it fills the rolling window with a flat stale price, and the first real
    # print then reads as a fast move — that is an overnight gap, not a 5-min
    # move, and on 2026-09-08 it bought a wing 4 seconds after the open. Drop
    # anything already banked so the window starts clean at the floor.
    if _before_session_floor(settings):
        st = _load_state(settings)
        stale = len(st.get("prices") or [])
        if stale:
            st["prices"] = []
            _save_state(settings, st)
            log.info("%s pre-open — cleared %d stale sample(s)", _LOG_PREFIX, stale)
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.debug("%s kite unavailable: %s", _LOG_PREFIX, exc)
        return

    fut_inst = _resolve_fut_inst(session_factory)
    if fut_inst is None:
        return
    fut_full = f"{_EXCHANGE}:{fut_inst.tradingsymbol}"

    try:
        F_now = float(throttled_quote_call(kite.ltp, [fut_full])[fut_full]["last_price"])
    except Exception as exc:
        log.debug("%s F fetch failed: %s", _LOG_PREFIX, exc)
        return
    if F_now <= 0:
        return

    now = datetime.now(IST)
    st = _load_state(settings)
    prices = st.get("prices") or []
    prices.append({"ts": now.isoformat(), "F": F_now})
    prune_before = now - timedelta(minutes=20)
    prices = [p for p in prices if datetime.fromisoformat(p["ts"]) >= prune_before]
    st["prices"] = prices

    breaches = _check_rules(prices, F_now, now, settings)
    if not breaches:
        _save_state(settings, st)
        return

    # Cap + cooldown
    max_fires = int(settings.SILVERM_FASTMOVE_MAX_FIRES_PER_DAY)
    if int(st.get("fires_today", 0)) >= max_fires:
        log.debug("%s daily cap %d reached — holding", _LOG_PREFIX, max_fires)
        _save_state(settings, st)
        return

    cooldown_min = int(settings.SILVERM_FASTMOVE_COOLDOWN_MIN)
    last_fire_at = st.get("last_fire_at")
    if cooldown_min > 0 and last_fire_at:
        try:
            since = (now - datetime.fromisoformat(last_fire_at)).total_seconds() / 60.0
            if since < cooldown_min:
                log.debug("%s [COOLDOWN] last fire %.1fm ago (< %d)", _LOG_PREFIX, since, cooldown_min)
                _save_state(settings, st)
                return
        except (ValueError, TypeError):
            pass

    first = breaches[0]
    reason = f"{first['rule']} — {first['detail']}"
    log.warning("%s BREACH mode=%s F=%.0f | %s", _LOG_PREFIX, mode, F_now, reason)
    for b in breaches[1:]:
        log.warning("%s   also: %s — %s", _LOG_PREFIX, b["rule"], b["detail"])

    if mode == "ALERT":
        # Save + alert; no order. Advance last_fire_at to respect cooldown between alerts.
        st["fires_today"] = int(st.get("fires_today", 0)) + 1
        st["last_fire_at"] = now.isoformat()
        _save_state(settings, st)
        lines = [f"<b>[SILVERM fast-move · ALERT]</b>", f"F=₹{F_now:,.0f}/kg  ({now.strftime('%H:%M:%S IST')})"]
        for b in breaches:
            lines.append(f"• {b['rule']}: {b['value_inr']:+,.0f}/kg vs ±{b['threshold_inr']:.0f}")
        lines.append("")
        lines.append("<b>ALERT mode</b> — no orders. Flip to AUTO on /control if you want auto-δ-neutralize.")
        _telegram(settings, "\n".join(lines))
        return

    # AUTO mode: compute δ, pick wing, place BUY.
    book_delta_kg, opts, opt_expiry = _compute_book_delta(kite, session_factory, settings, F_now, now)
    if book_delta_kg is None:
        log.error("%s could not compute book δ — abort", _LOG_PREFIX)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · FAILED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Could not compute book δ. Manual attention.",
        )
        return

    residual_kg = float(settings.SILVERM_FASTMOVE_RESIDUAL_KG)
    if abs(book_delta_kg) <= residual_kg:
        log.info("%s [SKIP] |δ|=%.3fkg ≤ %.3fkg — no hedge needed", _LOG_PREFIX, abs(book_delta_kg), residual_kg)
        st["fires_today"] = int(st.get("fires_today", 0)) + 1
        st["last_fire_at"] = now.isoformat()
        _save_state(settings, st)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · SKIPPED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Book δ={book_delta_kg:+.2f} kg — already within ±{residual_kg} kg. No order.",
        )
        return

    if not opts:
        log.warning("%s no SILVERM options in book — can't hedge with wings", _LOG_PREFIX)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · SKIPPED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Book has no open SILVERM options — can't BUY wing. Manual attention.",
        )
        return

    # Import the main hedge's wing picker so both engines pick from the same
    # chain with the same OI/delta filters. Override max_lots for this fire
    # via a synthetic `tun` dict — _pick_wing reads knobs from `tun`.
    from app.silverm_delta_hedge import _pick_wing as _silverm_pick_wing
    from app.storage import Instrument
    lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
    close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))
    expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=IST)
    T_opt = (expiry_dt - now).total_seconds() / 31_557_600.0
    opt_type = "PE" if book_delta_kg > 0 else "CE"
    fastmove_tun = {
        "max_residual_kg": residual_kg,
        "max_lots_per_step": int(settings.SILVERM_FASTMOVE_MAX_LOTS),
    }
    with session_factory() as session:
        picked = _silverm_pick_wing(
            session, kite, opt_expiry, opt_type, F_now,
            book_delta_kg, lot_units, T_opt, settings, fastmove_tun,
        )
        if picked is None:
            log.warning("%s no usable %s wing found — abort", _LOG_PREFIX, opt_type)
            _telegram(
                settings,
                f"<b>[SILVERM fast-move · FAILED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
                f"Book δ={book_delta_kg:+.2f} kg | no usable {opt_type} wing. Manual attention.",
            )
            return
        wing_inst, lots, d_per_lot_kg, projected_residual_kg = picked

        # Fix-1 semantics: lots=0 means "any 1-lot overshoots more than doing nothing".
        if lots == 0:
            log.info("%s [SKIP-OVERSHOOT] |δ|=%.3fkg but any 1-lot BUY overshoots",
                     _LOG_PREFIX, abs(book_delta_kg))
            st["fires_today"] = int(st.get("fires_today", 0)) + 1
            st["last_fire_at"] = now.isoformat()
            _save_state(settings, st)
            _telegram(
                settings,
                f"<b>[SILVERM fast-move · SKIPPED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
                f"Book δ={book_delta_kg:+.2f} kg | any BUY overshoots (min Δ/lot={d_per_lot_kg:+.2f} kg). "
                f"No order.",
            )
            return

        if settings.DRY_RUN:
            log.info("%s DRY_RUN — would BUY %d lot %s (Δ/lot=%+.3fkg → residual %+.3fkg)",
                     _LOG_PREFIX, lots, wing_inst.tradingsymbol, d_per_lot_kg, projected_residual_kg)
            _telegram(
                settings,
                f"<b>[SILVERM fast-move · DRY]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
                f"Would BUY {lots} lot {wing_inst.tradingsymbol}\n"
                f"δ: {book_delta_kg:+.2f} → est {projected_residual_kg:+.2f} kg",
            )
            st["fires_today"] = int(st.get("fires_today", 0)) + 1
            st["last_fire_at"] = now.isoformat()
            _save_state(settings, st)
            return

        from app.delta_hedge import _limit_then_market
        qty = lots * wing_inst.lot_size
        oid, mode_r = _limit_then_market(kite, wing_inst, "BUY", qty, settings)
        if oid is None:
            log.error("%s BUY %s FAILED (mode=%s)", _LOG_PREFIX, wing_inst.tradingsymbol, mode_r)
            _telegram(
                settings,
                f"<b>[SILVERM fast-move · FAILED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
                f"BUY {lots} lot {wing_inst.tradingsymbol} rejected (mode={mode_r}).",
            )
            return
        log.warning("%s BUY %d lot %s (%s) oid=%s → residual δ ≈ %+.2fkg",
                    _LOG_PREFIX, lots, wing_inst.tradingsymbol, mode_r, oid, projected_residual_kg)

    # Success path: update state + advance main hedge's anchor + notify.
    st["fires_today"] = int(st.get("fires_today", 0)) + 1
    st["last_fire_at"] = now.isoformat()
    wings_row = st.get("last_wings") or []
    wings_row.append({
        "at": now.isoformat(),
        "F": F_now,
        "book_delta_kg_before": book_delta_kg,
        "wing": wing_inst.tradingsymbol,
        "lots": lots,
        "d_per_lot_kg": d_per_lot_kg,
        "projected_residual_kg": projected_residual_kg,
        "oid": oid,
        "mode": mode_r,
        "reason": reason,
    })
    st["last_wings"] = wings_row[-10:]
    _save_state(settings, st)

    # Advance main hedge's anchor so it doesn't fire on the same move.
    try:
        from app.silverm_delta_hedge import _load_state as _main_load, _save_state as _main_save
        main_st = _main_load(settings)
        main_st["F_anchor"] = F_now
        _main_save(settings, main_st)
        log.info("%s main-hedge anchor advanced to F=%.0f", _LOG_PREFIX, F_now)
    except Exception as exc:
        log.warning("%s could not sync main-hedge anchor: %s", _LOG_PREFIX, exc)

    lines = [f"<b>[SILVERM fast-move · AUTO]</b>"]
    lines.append(f"F=₹{F_now:,.0f}/kg  ({now.strftime('%H:%M:%S IST')})")
    for b in breaches:
        lines.append(f"• {b['rule']}: {b['value_inr']:+,.0f}/kg vs ±{b['threshold_inr']:.0f}")
    lines.append("")
    lines.append(f"<b>HEDGE:</b> BUY {lots} lot {wing_inst.tradingsymbol} ({mode_r}) oid={oid}")
    lines.append(f"δ before: {book_delta_kg:+.2f} kg → est after: {projected_residual_kg:+.2f} kg")
    lines.append(f"fires today: {st['fires_today']}/{max_fires} · main anchor advanced")
    _telegram(settings, "\n".join(lines))
