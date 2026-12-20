"""GOLDM fast-move guard — 10-sec circuit-breaker for catastrophic FUT moves.

Runs independently of the goldm delta-hedge engine. Polls front-month GOLDM
FUT every GOLDM_FASTMOVE_POLL_SECONDS, keeps a rolling 35-min price history,
and checks four rules each tick (symmetric — up-move triggers too):

    R1 · 5-min       |ΔF| ≥ GOLDM_FASTMOVE_5MIN_INR   (default ₹600)
    R2 · 10-min      |ΔF| ≥ GOLDM_FASTMOVE_10MIN_INR  (default ₹850)
    R3 · 15-min      |ΔF| ≥ GOLDM_FASTMOVE_15MIN_INR  (default ₹1000)
    R4 · Hard range  max(F) − min(F) in last HARD_LOOKBACK_MIN ≥ HARD_INR
                     (default ₹1500 over 30 min)

On the first breach (one-shot per day; only a manual /control reset re-arms):
    ALERT mode  →  Telegram only.
    AUTO mode   →  Telegram + close ALL SHORT GOLDM legs (options with qty<0,
                   FUT with qty<0) at MARKET + flip is_goldm_hedge_enabled
                   off for the day so the T1/T2/T3 hedge engine no-ops.

Long legs are never touched — a defined-risk book's long wings are protecting
you during exactly this kind of move. Squaring them off would lock in the
loss on the exact leg that's saving you.

State: data/goldm_fastmove_state.json — {date, prices (rolling),
triggered, triggered_at, triggered_reason, closed_orders}. Reset on date
rollover. `prices` grows until pruning cap ≈ (hard_lookback + 5) minutes.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Optional

log = logging.getLogger(__name__)

_LOG_PREFIX = "[goldm_fastmove]"
_UNDERLYING = "GOLDM"
_EXCHANGE = "MCX"


def _matches_goldm(tradingsymbol: str) -> bool:
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _load_state(settings: Any) -> dict:
    from app.config import IST as _IST
    today = datetime.now(_IST).date().isoformat()
    path = getattr(settings, "GOLDM_FASTMOVE_STATE_PATH", "")
    blank = {
        "date": today, "prices": [], "triggered": False,
        "triggered_at": None, "triggered_reason": None, "closed_orders": [],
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
    path = getattr(settings, "GOLDM_FASTMOVE_STATE_PATH", "")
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


def reset_trigger(settings: Any) -> bool:
    """Clear triggered flag so the guard can fire again today. Called by
    /control manual reset. Also re-enables the goldm hedge engine (which we
    turned off on trigger) if the user wants full re-arm."""
    from app import state as app_state
    hedge_state = _load_state(settings)
    if not hedge_state.get("triggered"):
        return False
    hedge_state["triggered"] = False
    hedge_state["triggered_at"] = None
    hedge_state["triggered_reason"] = None
    _save_state(settings, hedge_state)
    app_state.set_goldm_hedge_enabled(getattr(settings, "GOLDM_HEDGE_ENABLED", False))
    log.warning("%s trigger RESET via /control — guard re-armed", _LOG_PREFIX)
    return True


# ── Rules ───────────────────────────────────────────────────────────────────


def _nearest_sample_before(prices: list[dict], target_ts: datetime) -> Optional[dict]:
    """Return the price sample with the largest ts ≤ target_ts (or None).
    prices is expected to be in chronological order."""
    best = None
    for p in prices:
        ts = datetime.fromisoformat(p["ts"])
        if ts <= target_ts:
            best = p
        else:
            break
    return best


def _check_rules(
    prices: list[dict], F_now: float, now: datetime, tun: dict
) -> list[dict]:
    """Return list of breach dicts {"rule", "value_inr", "threshold_inr",
    "detail"}. Empty list = no breach this tick."""
    breaches: list[dict] = []

    for minutes, key, label in ((5, "t5min_inr", "R1 · 5-min"),
                                (10, "t10min_inr", "R2 · 10-min"),
                                (15, "t15min_inr", "R3 · 15-min")):
        threshold = float(tun[key])
        target_ts = now - timedelta(minutes=minutes)
        past = _nearest_sample_before(prices, target_ts)
        if past is None:
            continue  # not enough history yet
        past_ts = datetime.fromisoformat(past["ts"])
        # Sample must actually be old enough; if history only has 2 min of
        # data, we can't judge a 5-min move.
        if (now - past_ts).total_seconds() < (minutes - 0.5) * 60:
            continue
        delta = F_now - float(past["F"])
        if abs(delta) >= threshold:
            breaches.append({
                "rule": label,
                "value_inr": delta,
                "threshold_inr": threshold,
                "detail": f"ΔF={delta:+.0f} over ~{minutes}min (past F={float(past['F']):.0f})",
            })

    # R4 — max-min range in hard-lookback window
    hard_thresh = float(tun["hard_inr"])
    hard_lookback = int(tun["hard_lookback_min"])
    window_start = now - timedelta(minutes=hard_lookback)
    window_vals = [float(p["F"]) for p in prices
                   if datetime.fromisoformat(p["ts"]) >= window_start]
    window_vals.append(F_now)  # include current
    if len(window_vals) >= 2:
        rng = max(window_vals) - min(window_vals)
        # Only compare after ≥ half the lookback has elapsed — otherwise a
        # noisy 2-sample window fires spuriously right after container start.
        oldest_in_window = min(
            (datetime.fromisoformat(p["ts"]) for p in prices
             if datetime.fromisoformat(p["ts"]) >= window_start),
            default=now,
        )
        window_span_sec = (now - oldest_in_window).total_seconds()
        if window_span_sec >= (hard_lookback * 60) / 2 and rng >= hard_thresh:
            breaches.append({
                "rule": f"R4 · {hard_lookback}-min range",
                "value_inr": rng,
                "threshold_inr": hard_thresh,
                "detail": f"max−min={rng:.0f} in last {window_span_sec/60:.0f}min",
            })

    return breaches


def _current_lookback_snapshot(
    prices: list[dict], F_now: float, now: datetime, tun: dict
) -> dict:
    """Compact snapshot of the four gauges for /control tile."""
    def _lookback_delta(minutes: int) -> Optional[float]:
        past = _nearest_sample_before(prices, now - timedelta(minutes=minutes))
        if past is None:
            return None
        return F_now - float(past["F"])

    hard_lookback = int(tun["hard_lookback_min"])
    window_start = now - timedelta(minutes=hard_lookback)
    window_vals = [float(p["F"]) for p in prices
                   if datetime.fromisoformat(p["ts"]) >= window_start]
    window_vals.append(F_now)
    rng = (max(window_vals) - min(window_vals)) if len(window_vals) >= 2 else 0.0

    return {
        "F_now": F_now,
        "d5": _lookback_delta(5),
        "d10": _lookback_delta(10),
        "d15": _lookback_delta(15),
        "range_hard": rng,
        "t5": float(tun["t5min_inr"]),
        "t10": float(tun["t10min_inr"]),
        "t15": float(tun["t15min_inr"]),
        "t_hard": float(tun["hard_inr"]),
        "hard_lookback_min": hard_lookback,
    }


def snapshot(settings: Any) -> dict:
    """Read state + hedge_tunables and return the 4-gauge snapshot for /control.

    Returns {}-with-defaults when no history yet so the tile always renders."""
    from app import hedge_tunables
    from app.config import IST as _IST
    hedge_state = _load_state(settings)
    tun = hedge_tunables.all_effective(settings, "goldm_fastmove")
    prices = hedge_state.get("prices") or []
    if not prices:
        return {
            "F_now": None, "d5": None, "d10": None, "d15": None, "range_hard": 0.0,
            "t5": float(tun["t5min_inr"]), "t10": float(tun["t10min_inr"]),
            "t15": float(tun["t15min_inr"]), "t_hard": float(tun["hard_inr"]),
            "hard_lookback_min": int(tun["hard_lookback_min"]),
            "triggered": hedge_state.get("triggered", False),
            "triggered_at": hedge_state.get("triggered_at"),
            "triggered_reason": hedge_state.get("triggered_reason"),
        }
    last = prices[-1]
    snap = _current_lookback_snapshot(
        prices, float(last["F"]), datetime.now(_IST), tun,
    )
    snap["triggered"] = hedge_state.get("triggered", False)
    snap["triggered_at"] = hedge_state.get("triggered_at")
    snap["triggered_reason"] = hedge_state.get("triggered_reason")
    return snap


# ── Squareoff (AUTO mode only) ──────────────────────────────────────────────


def _squareoff_shorts(
    kite: Any, session_factory: Any, settings: Any, now: datetime,
) -> list[dict]:
    """Close every SHORT GOLDM leg at MARKET. Long legs untouched.

    Returns a list of {"symbol","qty","side","order_id","error"} — order_id
    is None + error set if a leg failed. Continues past failures (partial
    close is strictly better than aborting on the first error).
    """
    from app.orders import place_entry
    from app.storage import Instrument

    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.error("%s squareoff: kite.positions() failed: %s", _LOG_PREFIX, exc)
        return []

    shorts = [p for p in positions
              if p.get("exchange") == _EXCHANGE
              and int(p.get("quantity", 0)) < 0
              and _matches_goldm(p.get("tradingsymbol") or "")]
    if not shorts:
        log.info("%s squareoff: no SHORT GOLDM legs to close", _LOG_PREFIX)
        return []

    results: list[dict] = []
    with session_factory() as session:
        for p in shorts:
            sym = p["tradingsymbol"]
            short_qty = int(p["quantity"])  # negative
            close_qty = -short_qty            # positive: BUY to close
            inst = session.query(Instrument).filter_by(
                tradingsymbol=sym, exchange=_EXCHANGE,
            ).first()
            if inst is None:
                log.error("%s squareoff: no Instrument row for %s — skip",
                          _LOG_PREFIX, sym)
                results.append({
                    "symbol": sym, "qty": close_qty, "side": "BUY",
                    "order_id": None, "error": "NO_INSTRUMENT",
                })
                continue
            try:
                oid = place_entry(kite, inst, "BUY", close_qty, "MARKET", "NRML")
                log.warning("%s squareoff BUY-back %s qty=%d oid=%s",
                            _LOG_PREFIX, sym, close_qty, oid)
                results.append({
                    "symbol": sym, "qty": close_qty, "side": "BUY",
                    "order_id": oid, "error": None,
                })
            except Exception as exc:
                log.error("%s squareoff BUY-back %s FAILED: %s", _LOG_PREFIX, sym, exc)
                results.append({
                    "symbol": sym, "qty": close_qty, "side": "BUY",
                    "order_id": None, "error": str(exc)[:200],
                })
    return results


# ── Main tick ───────────────────────────────────────────────────────────────


def run_goldm_fastmove_guard_job(settings: Any, session_factory: Any) -> None:
    """One 10-sec wake-up. All exceptions swallowed — must never crash scheduler."""
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


_FUT_INST_CACHE: dict = {"date": None, "inst": None}


def _resolve_fut_inst(session_factory: Any):
    """Front-month GOLDM FUT Instrument. Cached per day; requeried on date roll."""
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
    _tok = guardian.begin("goldm_fastmove", trace)
    try:
        _run_traced(settings, session_factory, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
    finally:
        guardian.end(_tok)
        guardian.shadow("goldm_fastmove", trace, settings)


def _run_traced(settings: Any, session_factory: Any, trace: dict) -> None:
    from app import feed_health, hedge_tunables, state
    from app.config import IST
    from app.kite_session import get_session_manager
    from app.orders import throttled_quote_call

    if not state.is_goldm_fastmove_enabled(
        getattr(settings, "GOLDM_FASTMOVE_ENABLED", False)
    ):
        trace["outcome"] = 'disabled'
        return
    mode = state.get_goldm_fastmove_mode(
        getattr(settings, "GOLDM_FASTMOVE_MODE", "ALERT")
    )
    trace.update(mode=mode, estop=state.is_emergency_stop(),
                 session_invalid=state.get_session_invalid())
    if mode == "DISABLED":
        trace["outcome"] = 'disabled'
        return
    if state.is_emergency_stop():
        trace["outcome"] = 'estop'
        return
    if state.get_session_invalid():
        trace["outcome"] = 'session_invalid'
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.warning("%s kite unavailable: %s", _LOG_PREFIX, exc)
        trace["outcome"] = 'kite_unavailable'
        return

    fut_inst = _resolve_fut_inst(session_factory)
    if fut_inst is None:
        log.warning("%s no front-month FUT instrument", _LOG_PREFIX)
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
    tun = hedge_tunables.all_effective(settings, "goldm_fastmove")

    trace.update(now=now, thr={5: tun["t5min_inr"], 10: tun["t10min_inr"],
                               15: tun["t15min_inr"]},
                 hard=(tun["hard_inr"], tun["hard_lookback_min"]))
    hedge_state = _load_state(settings)

    # Stale prints repeat the previous close; a window full of them turns the
    # session gap into a phantom fast move. This guard closes every short leg
    # on breach, so a false positive is expensive.
    feed = feed_health.assess(settings, fut_quote, hedge_state, now, _LOG_PREFIX)
    trace["feed_live"] = feed.live
    if not feed.live:
        if hedge_state.get("prices"):
            hedge_state["prices"] = []
        _save_state(settings, hedge_state)
        trace["outcome"] = 'feed_dead'
        return
    F_now = feed.F
    if feed.should_reanchor and hedge_state.get("prices"):
        hedge_state["prices"] = []
    # The window is a price series on one contract. At a monthly roll the front
    # month changes and the basis between the two would read as a fast move.
    if hedge_state.get("fut_symbol") != fut_inst.tradingsymbol:
        if hedge_state.get("prices"):
            log.info("%s futures contract rolled %s → %s — clearing move window",
                     _LOG_PREFIX, hedge_state.get("fut_symbol"), fut_inst.tradingsymbol)
            hedge_state["prices"] = []
        hedge_state["fut_symbol"] = fut_inst.tradingsymbol

    prices = hedge_state.get("prices") or []
    prices.append({"ts": now.isoformat(), "F": F_now})

    # Prune: keep hard_lookback + 5 min of history (5 extra so the rule window
    # boundary always has samples on either side).
    prune_before = now - timedelta(minutes=int(tun["hard_lookback_min"]) + 5)
    prices = [p for p in prices
              if datetime.fromisoformat(p["ts"]) >= prune_before]
    hedge_state["prices"] = prices

    # Already triggered today: keep polling (observability), save state, do not
    # act. Manual /control reset is the only way to re-arm.
    trace.update(prices=list(prices), F_now=F_now,
                 latched=bool(hedge_state.get("triggered")))
    if hedge_state.get("triggered"):
        _save_state(settings, hedge_state)
        # Debug-level so we don't spam INFO log every 10 sec after trigger.
        log.debug("%s post-trigger poll — F=%.0f (already triggered %s: %s)",
                  _LOG_PREFIX, F_now, hedge_state.get("triggered_at"),
                  hedge_state.get("triggered_reason"))
        trace["outcome"] = 'latched'
        return

    breaches = _check_rules(prices, F_now, now, tun)
    if not breaches:
        _save_state(settings, hedge_state)
        trace["outcome"] = 'below_trigger'
        return

    # First-to-fire wins for reason label; the message lists all breaches.
    first = breaches[0]
    reason = f"{first['rule']} — {first['detail']}"
    log.warning("%s BREACH mode=%s F=%.0f | %s", _LOG_PREFIX, mode, F_now, reason)
    for b in breaches[1:]:
        log.warning("%s   also: %s — %s", _LOG_PREFIX, b["rule"], b["detail"])

    hedge_state["triggered"] = True
    trace["outcome"] = f"triggered:{mode.lower()}"
    hedge_state["triggered_at"] = now.isoformat()
    hedge_state["triggered_reason"] = reason

    lines = [f"<b>[GOLDM fast-move · {mode}]</b>"]
    lines.append(f"F={F_now:,.0f}  (triggered {now.strftime('%H:%M:%S IST')})")
    for b in breaches:
        v = b["value_inr"]
        vs = f"{v:+.0f}" if abs(v) < b["threshold_inr"] * 100 else f"{v:+,.0f}"
        lines.append(f"• {b['rule']}: {vs} vs threshold ±{b['threshold_inr']:.0f}")

    if mode == "AUTO":
        results = _squareoff_shorts(kite, session_factory, settings, now)
        hedge_state["closed_orders"] = [
            {"symbol": r["symbol"], "qty": r["qty"], "oid": r["order_id"],
             "err": r["error"]}
            for r in results
        ]
        state.set_goldm_hedge_enabled(False)
        ok = sum(1 for r in results if r["order_id"])
        failed = sum(1 for r in results if r["order_id"] is None)
        lines.append("")
        lines.append(f"<b>SQUAREOFF:</b> {ok} short leg(s) closed"
                     + (f", {failed} failed" if failed else ""))
        for r in results:
            tag = f"oid={r['order_id']}" if r["order_id"] else f"ERR:{r['error'][:60]}"
            lines.append(f"  · BUY {r['qty']} {r['symbol']}  {tag}")
        lines.append("")
        lines.append("Hedge engine FROZEN for today. Manual /control reset to re-arm.")
    else:
        lines.append("")
        lines.append("<b>ALERT mode</b> — no orders placed. Flip to AUTO on /control "
                     "if you want the guard to also square off shorts.")

    _save_state(settings, hedge_state)
    _telegram(settings, "\n".join(lines))
