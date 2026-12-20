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


def _sync_main_anchor(kite: Any, settings: Any, series_symbol: str, F_series: float) -> None:
    """Advance the main hedge's anchor so it doesn't fire on the same move.

    The anchor is a price on the contract recorded in the main state's
    `fut_symbol` — the future its nearest option month settles into, which is
    not necessarily this guard's front-month window. Writing the wrong month's
    price (Feb vs Nov: ₹5,000/kg apart) reads as a move that never happened.
    """
    from app.orders import throttled_quote_call
    from app.silverm_delta_hedge import _load_state as _main_load, _save_state as _main_save
    try:
        main_st = _main_load(settings)
        sym = main_st.get("fut_symbol")
        if not sym or main_st.get("F_anchor") is None:
            return      # main hedge anchors itself on its next tick
        if sym == series_symbol:
            F = F_series
        else:
            full = f"{_EXCHANGE}:{sym}"
            F = float((throttled_quote_call(kite.ltp, [full]).get(full) or {})
                      .get("last_price") or 0)
        if F <= 0:
            log.warning("%s no price for %s — main-hedge anchor left alone", _LOG_PREFIX, sym)
            return
        main_st["F_anchor"] = F
        _main_save(settings, main_st)
        log.info("%s main-hedge anchor advanced to %s F=%.0f", _LOG_PREFIX, sym, F)
    except Exception as exc:
        log.warning("%s could not sync main-hedge anchor: %s", _LOG_PREFIX, exc)


# ── Book δ + wing (reuses silverm_delta_hedge internals) ────────────────────


def _compute_book_delta(kite: Any, session_factory: Any, settings: Any, F_now: float,
                        now: datetime, series_symbol: str | None = None):
    """Compute (book_delta_kg, opts_list, opt_expiry, F_priced, BookDelta), or (None,...).

    Mirrors silverm_delta_hedge's δ loop so the two engines agree on book state.

    `F_now` in comes from the guard's move-window contract, which is the front
    month. Delta needs the contract the options actually settle into, so when
    those differ this re-quotes — `series_symbol` says which one F_now is, and
    the returned F is the one the caller must price the hedge ladder off.
    """
    from app.orders import throttled_quote_call
    from app.silverm_delta_hedge import book_delta
    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        return None, None, None, None, None
    opts = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and int(p.get("quantity", 0)) != 0
        and _matches_silverm(p.get("tradingsymbol") or "")
        and (p["tradingsymbol"].endswith("CE") or p["tradingsymbol"].endswith("PE"))
    ]
    # Futures are δ=+1/unit and must count toward the book, even though this
    # guard only ever hedges with options.
    futs = [
        p for p in positions
        if p.get("exchange") == _EXCHANGE
        and int(p.get("quantity", 0)) != 0
        and _matches_silverm(p.get("tradingsymbol") or "")
        and p["tradingsymbol"].endswith("FUT")
    ]
    if not opts:
        return 0.0, [], None, F_now, None
    leg_fulls = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in opts]
    try:
        ltp_resp = throttled_quote_call(kite.ltp, leg_fulls)
    except Exception as exc:
        log.warning("%s ltp batch failed: %s", _LOG_PREFIX, exc)
        return None, None, None, None, None
    if series_symbol:
        ltp_resp = {**ltp_resp, f"{_EXCHANGE}:{series_symbol}": {"last_price": F_now}}

    with session_factory() as session:
        # Every leg on its own month — a Nov+Dec book priced off one month read
        # −15 kg against a true −2 kg on 2026-11-21 (see book_delta).
        bd = book_delta(kite, session, settings, opts, futs, now, ltp_resp, _LOG_PREFIX)
    if bd.hedge_expiry is None:
        log.warning("%s no live option month to hedge into", _LOG_PREFIX)
        return None, None, None, None, None
    if bd.hedge_F != F_now:
        log.info("%s hedges priced off %s's future (F=%.0f), move window off %s (F=%.0f)",
                 _LOG_PREFIX, bd.hedge_expiry, bd.hedge_F, series_symbol, F_now)
    return bd.total_kg, opts, bd.hedge_expiry, bd.hedge_F, bd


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
    from app import guardian
    trace: dict = {"outcome": "exception"}
    _tok = guardian.begin("silverm_fastmove", trace)
    try:
        _run_traced(settings, session_factory, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
    finally:
        guardian.end(_tok)
        guardian.shadow("silverm_fastmove", trace, settings)


def _run_traced(settings: Any, session_factory: Any, trace: dict) -> None:
    from app import feed_health, state
    from app.config import IST
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call

    if not state.is_silverm_fastmove_enabled(
        getattr(settings, "SILVERM_FASTMOVE_ENABLED", False)
    ):
        trace["outcome"] = 'disabled'
        return
    mode = state.get_silverm_fastmove_mode(
        getattr(settings, "SILVERM_FASTMOVE_MODE", "AUTO")
    )
    trace.update(mode=mode, estop=state.is_emergency_stop(),
                 session_invalid=state.get_session_invalid(), clock=datetime.now(IST),
                 start_time=str(getattr(settings, "SILVERM_ENGINE_START_TIME", "09:10")))
    if mode == "DISABLED":
        trace["outcome"] = 'disabled'
        return
    if state.is_emergency_stop():
        trace["outcome"] = 'estop'
        return
    if state.get_session_invalid():
        trace["outcome"] = 'session_invalid'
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
        trace["outcome"] = 'pre_open'
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.debug("%s kite unavailable: %s", _LOG_PREFIX, exc)
        trace["outcome"] = 'kite_unavailable'
        return

    fut_inst = _resolve_fut_inst(session_factory)
    if fut_inst is None:
        trace["outcome"] = 'no_future'
        return
    fut_full = f"{_EXCHANGE}:{fut_inst.tradingsymbol}"

    try:
        fut_quote = throttled_quote_call(kite.quote, [fut_full]).get(fut_full) or {}
    except Exception as exc:
        log.debug("%s F fetch failed: %s", _LOG_PREFIX, exc)
        trace["outcome"] = 'f_fetch_failed'
        return

    now = datetime.now(IST)
    st = _load_state(settings)

    # A dead feed repeats the previous session's close. Banking those samples
    # fills the window with one flat price, and the first real print then reads
    # as a fast move — that is the session gap, not a 5-min move.
    trace.update(now=now, hard=None, thr={
        5: float(settings.SILVERM_FASTMOVE_5MIN_INR),
        10: float(settings.SILVERM_FASTMOVE_10MIN_INR),
        15: float(settings.SILVERM_FASTMOVE_15MIN_INR)})
    feed = feed_health.assess(settings, fut_quote, st, now, _LOG_PREFIX)
    trace["feed_live"] = feed.live
    if not feed.live:
        if st.get("prices"):
            st["prices"] = []
        _save_state(settings, st)
        trace["outcome"] = 'feed_dead'
        return
    F_now = feed.F
    if feed.should_reanchor and st.get("prices"):
        st["prices"] = []
    # The window is a price series on one contract. At a monthly roll the front
    # month changes and the basis between the two would read as a fast move.
    if st.get("fut_symbol") != fut_inst.tradingsymbol:
        if st.get("prices"):
            log.info("%s futures contract rolled %s → %s — clearing move window",
                     _LOG_PREFIX, st.get("fut_symbol"), fut_inst.tradingsymbol)
            st["prices"] = []
        st["fut_symbol"] = fut_inst.tradingsymbol

    prices = st.get("prices") or []
    prices.append({"ts": now.isoformat(), "F": F_now})
    prune_before = now - timedelta(minutes=20)
    prices = [p for p in prices if datetime.fromisoformat(p["ts"]) >= prune_before]
    st["prices"] = prices

    trace.update(prices=list(prices), F_now=F_now, fires_today=int(st.get("fires_today", 0)),
                 last_fire_at=st.get("last_fire_at"),
                 max_fires=int(settings.SILVERM_FASTMOVE_MAX_FIRES_PER_DAY),
                 cooldown_min=int(settings.SILVERM_FASTMOVE_COOLDOWN_MIN))
    breaches = _check_rules(prices, F_now, now, settings)
    if not breaches:
        _save_state(settings, st)
        trace["outcome"] = 'below_trigger'
        return

    # Cap + cooldown
    max_fires = int(settings.SILVERM_FASTMOVE_MAX_FIRES_PER_DAY)
    if int(st.get("fires_today", 0)) >= max_fires:
        log.debug("%s daily cap %d reached — holding", _LOG_PREFIX, max_fires)
        _save_state(settings, st)
        trace["outcome"] = 'daily_cap'
        return

    cooldown_min = int(settings.SILVERM_FASTMOVE_COOLDOWN_MIN)
    last_fire_at = st.get("last_fire_at")
    if cooldown_min > 0 and last_fire_at:
        try:
            since = (now - datetime.fromisoformat(last_fire_at)).total_seconds() / 60.0
            if since < cooldown_min:
                log.debug("%s [COOLDOWN] last fire %.1fm ago (< %d)", _LOG_PREFIX, since, cooldown_min)
                _save_state(settings, st)
                trace["outcome"] = 'cooldown'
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
        trace["outcome"] = 'triggered:alert'
        return

    # AUTO mode: compute δ, pick wing, place BUY.
    # F_priced may be a different contract month than the move window's F_now —
    # the ladder prices and picks strikes off it, the alerts still quote F_now.
    book_delta_kg, opts, opt_expiry, F_priced, bd = _compute_book_delta(
        kite, session_factory, settings, F_now, now, fut_inst.tradingsymbol
    )
    trace.update(book_delta=book_delta_kg, opts=len(opts or []),
                 residual=float(settings.SILVERM_FASTMOVE_RESIDUAL_KG))
    if book_delta_kg is None:
        log.error("%s could not compute book δ — abort", _LOG_PREFIX)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · FAILED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Could not compute book δ. Manual attention.",
        )
        trace["outcome"] = 'delta_failed'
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
        trace["outcome"] = 'near_neutral'
        return

    if not opts:
        log.warning("%s no SILVERM options in book — can't hedge with wings", _LOG_PREFIX)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · SKIPPED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Book has no open SILVERM options — can't BUY wing. Manual attention.",
        )
        trace["outcome"] = 'no_options'
        return

    # Same ladder as the main hedge: SELL the deficit-side option for credit,
    # BUY the opposite type if margin blocks it, futures last.
    from app import hedge_ladder
    lot_units = settings.MCX_LOT_UNITS.get(_UNDERLYING, 5)
    close_h, close_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))
    expiry_dt = datetime.combine(opt_expiry, dtime(close_h, close_m), tzinfo=IST)
    T_opt = (expiry_dt - now).total_seconds() / 31_557_600.0
    excess = abs(book_delta_kg) - residual_kg
    if excess <= 0:
        excess = abs(book_delta_kg)

    # Rung 0 (off unless silverm_roll is enabled): buy back deep-ITM losing
    # shorts instead of adding new ones.
    from app.silverm_delta_hedge import try_roll
    with session_factory() as session:
        rr = try_roll(kite, session, settings, bd, residual_kg, now, _LOG_PREFIX)
    if rr is not None and (rr.ok or rr.dry_run):
        st["fires_today"] = int(st.get("fires_today", 0)) + 1
        st["last_fire_at"] = now.isoformat()
        _save_state(settings, st)
        if rr.ok:
            _sync_main_anchor(kite, settings, fut_inst.tradingsymbol, F_now)
        trace["outcome"] = ("hedged:roll" if rr.ok else "roll_dry_run")
        return
    # None (nothing deep ITM / rung off) or every buy-back failed → ladder.

    if settings.DRY_RUN:
        side_hint = "CE" if book_delta_kg > 0 else "PE"
        log.info("%s DRY_RUN — would SELL %s", _LOG_PREFIX, side_hint)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · DRY]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Would SELL {side_hint} | δ: {book_delta_kg:+.2f} kg",
        )
        st["fires_today"] = int(st.get("fires_today", 0)) + 1
        st["last_fire_at"] = now.isoformat()
        _save_state(settings, st)
        trace["outcome"] = 'dry_run'
        return

    with session_factory() as session:
        result = hedge_ladder.execute(
            kite=kite,
            session=session,
            settings=settings,
            name=_UNDERLYING,
            exchange=_EXCHANGE,
            opt_expiry=opt_expiry,
            F=F_priced,
            T=T_opt,
            lot_units=lot_units,
            total_delta=book_delta_kg,
            excess=excess,
            max_lots=int(settings.SILVERM_FASTMOVE_MAX_LOTS),
            prefix=_LOG_PREFIX,
            allow_futures=bool(
                getattr(settings, "SILVERM_HEDGE_ALLOW_FUTURES", True)
            ),
        )
    if not result.ok:
        log.error("%s hedge failed on all rungs (mode=%s)", _LOG_PREFIX, result.mode)
        _telegram(
            settings,
            f"<b>[SILVERM fast-move · FAILED]</b>\nF=₹{F_now:,.0f}/kg\n{reason}\n"
            f"Book δ={book_delta_kg:+.2f} kg | tried SELL → BUY opposite → futures "
            f"(mode={result.mode}). Manual attention.",
        )
        trace["outcome"] = 'all_failed'
        return

    projected_residual_kg = book_delta_kg + result.added_delta
    log.warning("%s %s (%s) oid=%s → residual δ ≈ %+.2fkg",
                _LOG_PREFIX, result.action_desc, result.mode, result.order_id,
                projected_residual_kg)

    # Success path: update state + advance main hedge's anchor + notify.
    st["fires_today"] = int(st.get("fires_today", 0)) + 1
    st["last_fire_at"] = now.isoformat()
    wings_row = st.get("last_wings") or []
    wings_row.append({
        "at": now.isoformat(),
        "F": F_now,
        "book_delta_kg_before": book_delta_kg,
        "wing": result.instrument.tradingsymbol,
        "side": result.side,
        "rung": result.rung,
        "qty": result.qty,
        "projected_residual_kg": projected_residual_kg,
        "oid": result.order_id,
        "mode": result.mode,
        "reason": reason,
    })
    st["last_wings"] = wings_row[-10:]
    _save_state(settings, st)

    _sync_main_anchor(kite, settings, fut_inst.tradingsymbol, F_now)

    lines = [f"<b>[SILVERM fast-move · AUTO]</b>"]
    lines.append(f"F=₹{F_now:,.0f}/kg  ({now.strftime('%H:%M:%S IST')})")
    for b in breaches:
        lines.append(f"• {b['rule']}: {b['value_inr']:+,.0f}/kg vs ±{b['threshold_inr']:.0f}")
    lines.append("")
    lines.append(f"<b>HEDGE:</b> {result.action_desc} ({result.mode}) "
                 f"rung={result.rung} oid={result.order_id}")
    lines.append(f"δ before: {book_delta_kg:+.2f} kg → est after: {projected_residual_kg:+.2f} kg")
    lines.append(f"fires today: {st['fires_today']}/{max_fires} · main anchor advanced")
    _telegram(settings, "\n".join(lines))
    trace["outcome"] = "hedged:ladder"
