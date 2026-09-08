"""SILVERM profit-hedge — gain-triggered iron-condor conversion.

Marks every open SILVERM leg at the price that would CLOSE it (shorts at the
ask, longs at the bid) and tracks the gain against a baseline taken at the
first tick of the day. When that gain crosses ≥ TRIGGER_INR, BUYs LOTS of two
protective long wings (default: SEP250000CE + SEP240000PE) to cap tail risk
on winnings already booked — converts a naked short strangle into an iron
condor at the moment the trade is going your way.

Design rationale (per user's Sep 4 request):
  - Short strangle collects premium, but tail exposure grows on a directional
    move. When the book prints a profit, we buy back protection cheaply.
  - Long wings sized for symmetric ±δ contribution (250K CE + 240K PE at
    current F≈243K are both ~0.28-0.32 delta) → book stays roughly delta-
    neutral after the fire.
  - One-shot per arm cycle. After firing, engine disarms until gain drops
    back below REARM_INR (default ₹0). This prevents rapid re-fire when
    gain oscillates around the trigger.
  - MAX_FIRES_PER_DAY hard cap on total fires (default 3) prevents runaway.

Why not Kite's `m2m`/`pnl`: both mark at `last_price`. SILVERM strikes trade
thinly enough that the last print is often stale and outside the live book,
which manufactures profit that nobody will pay — the trigger then fires on an
artefact. Depth-based liquidation marks remove that. `m2m` is also measured
from the previous close, so a carried book shows a gain that has nothing to do
with today's session.

Every POLL_SECONDS:
  1. kite.positions() + one throttled quote() → liquidation P&L across legs.
  2. If armed AND (P&L - baseline) ≥ TRIGGER_INR AND fires_today < MAX_FIRES_PER_DAY:
       a. Check cooldown (COOLDOWN_MIN since last fire).
       b. Resolve CE + PE Instrument rows for configured strikes.
       c. BUY LOTS each at LIMIT@ask → escalate to MARKET after 20s.
       d. Mark armed=false, fires_today+=1, log fires + Telegram.
  3. If NOT armed AND gain ≤ REARM_INR:
       a. Re-arm: armed=true.
       b. Log re-arm event.

A tick where any leg has a one-sided book is skipped entirely rather than
falling back to `last_price` — firing on a bad quote is worse than not firing.

State: data/silverm_profit_hedge_state.json — {date, armed, fires_today,
last_fire_at, baseline_pnl, last_pnl, last_gain, closed_orders[]}. Resets on
date rollover; baseline_pnl=None re-baselines on the next tick.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from typing import Any, Optional

log = logging.getLogger(__name__)

_LOG_PREFIX = "[silverm_profit_hedge]"
_UNDERLYING = "SILVERM"
_EXCHANGE = "MCX"


def _matches_silverm(tradingsymbol: str) -> bool:
    if not tradingsymbol.startswith(_UNDERLYING):
        return False
    rest = tradingsymbol[len(_UNDERLYING):]
    return bool(rest) and rest[0].isdigit()


def _load_state(settings: Any) -> dict:
    from app.config import IST as _IST
    today = datetime.now(_IST).date().isoformat()
    path = getattr(settings, "SILVERM_PROFIT_HEDGE_STATE_PATH", "")
    blank = {
        "date": today, "armed": True, "fires_today": 0,
        "last_fire_at": None, "baseline_pnl": None, "last_pnl": 0.0,
        "last_gain": 0.0, "closed_orders": [],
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
    path = getattr(settings, "SILVERM_PROFIT_HEDGE_STATE_PATH", "")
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


def snapshot(settings: Any) -> dict:
    """Read-only status for the /control tile."""
    st = _load_state(settings)
    return {
        "armed": bool(st.get("armed", True)),
        "fires_today": int(st.get("fires_today", 0)),
        "last_fire_at": st.get("last_fire_at"),
        "baseline_pnl": st.get("baseline_pnl"),
        "last_pnl": float(st.get("last_pnl", 0.0)),
        "last_gain": float(st.get("last_gain", 0.0)),
        "trigger_inr": float(getattr(settings, "SILVERM_PROFIT_HEDGE_TRIGGER_INR", 10_000)),
        "rearm_inr": float(getattr(settings, "SILVERM_PROFIT_HEDGE_REARM_INR", 0)),
        "lots": int(getattr(settings, "SILVERM_PROFIT_HEDGE_LOTS", 3)),
        "ce_strike": int(getattr(settings, "SILVERM_PROFIT_HEDGE_CE_STRIKE", 250_000)),
        "pe_strike": int(getattr(settings, "SILVERM_PROFIT_HEDGE_PE_STRIKE", 240_000)),
    }


def reset_state(settings: Any) -> bool:
    """Manual /control reset — clears fires_today + re-arms for the day.
    Returns True if state was changed."""
    from app.config import IST as _IST
    st = _load_state(settings)
    changed = (st.get("fires_today", 0) > 0) or (not st.get("armed", True))
    st["armed"] = True
    st["fires_today"] = 0
    st["last_fire_at"] = None
    st["baseline_pnl"] = None  # re-baseline to wherever the book is on next tick
    st["closed_orders"] = []
    st["date"] = datetime.now(_IST).date().isoformat()
    _save_state(settings, st)
    if changed:
        log.warning("%s manual RESET via /control — re-armed", _LOG_PREFIX)
    return changed


def _before_session_floor(settings: Any) -> bool:
    """True before SILVERM_ENGINE_START_TIME IST — the opening quotes aren't
    tradeable prices, and a baseline taken from them poisons the whole day."""
    from app.config import IST
    raw = str(getattr(settings, "SILVERM_ENGINE_START_TIME", "09:10"))
    try:
        h, m = (int(x) for x in raw.split(":"))
    except ValueError:
        log.warning("%s bad SILVERM_ENGINE_START_TIME=%r — ignoring gate", _LOG_PREFIX, raw)
        return False
    return datetime.now(IST).time() < dtime(h, m)


def _liquidation_pnl(settings: Any, kite: Any) -> Optional[float]:
    """P&L across open SILVERM legs marked at the price that CLOSES each leg.

    Shorts mark at the ask (closing a short means buying), longs at the bid.
    Kite's own `m2m`/`pnl` fields mark at `last_price`, which on thin SILVERM
    strikes can be a stale print sitting outside the current book — that prints
    profit nobody will pay. Returns None if any leg has a one-sided book, so a
    tick with an unusable quote aborts rather than triggering on a partial sum.
    """
    from app.orders import throttled_quote_call

    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        return None
    legs = [p for p in positions
            if p.get("exchange") == _EXCHANGE
            and int(p.get("quantity", 0)) != 0
            and _matches_silverm(p.get("tradingsymbol") or "")]
    if not legs:
        return 0.0

    units = int(settings.MCX_LOT_UNITS.get(_UNDERLYING, 1))
    max_spread_pct = float(getattr(settings, "SILVERM_PROFIT_HEDGE_MAX_SPREAD_PCT", 5.0))
    keys = [f"{_EXCHANGE}:{p['tradingsymbol']}" for p in legs]
    try:
        quotes = throttled_quote_call(kite.quote, keys)
    except Exception as exc:
        log.warning("%s quote() failed: %s — skipping tick", _LOG_PREFIX, exc)
        return None

    total = 0.0
    for p in legs:
        depth = (quotes.get(f"{_EXCHANGE}:{p['tradingsymbol']}") or {}).get("depth") or {}
        buy, sell = depth.get("buy") or [], depth.get("sell") or []
        bid = float(buy[0].get("price") or 0) if buy else 0.0
        ask = float(sell[0].get("price") or 0) if sell else 0.0
        if bid <= 0 or ask <= 0:
            log.warning("%s one-sided book on %s (bid=%.2f ask=%.2f) — skipping tick",
                        _LOG_PREFIX, p["tradingsymbol"], bid, ask)
            return None
        # A two-sided book can still be junk: pre-open and thin-strike quotes go
        # absurdly wide, and marking shorts against that ask fabricates a loss
        # big enough to poison the day's baseline.
        spread_pct = (ask - bid) / ((ask + bid) / 2) * 100
        if spread_pct > max_spread_pct:
            log.warning("%s book too wide on %s (bid=%.2f ask=%.2f, %.1f%% > %.1f%%) "
                        "— skipping tick", _LOG_PREFIX, p["tradingsymbol"], bid, ask,
                        spread_pct, max_spread_pct)
            return None
        qty = int(p["quantity"])
        mark = ask if qty < 0 else bid
        total += (mark - float(p["average_price"])) * qty * units
    return total


def _resolve_wing(session_factory: Any, strike: int, opt_type: str, opt_expiry_hint: Any = None):
    """Resolve the Instrument row for the front-month SILVERM CE/PE at `strike`.

    Uses the same expiry as the current open SILVERM options if any exist,
    otherwise falls back to the nearest future SILVERM option expiry."""
    from app.storage import Instrument
    with session_factory() as session:
        # Prefer expiry matching the book (so wings ladder with the shorts).
        q = session.query(Instrument).filter(
            Instrument.name == _UNDERLYING,
            Instrument.exchange == _EXCHANGE,
            Instrument.instrument_type == opt_type,
            Instrument.strike == strike,
            Instrument.expiry != None,  # noqa: E711
        )
        if opt_expiry_hint is not None:
            row = q.filter(Instrument.expiry == opt_expiry_hint).first()
            if row is not None:
                return row
        return q.order_by(Instrument.expiry.asc()).first()


def _sample_open_expiry(kite: Any, session_factory: Any):
    """Pick the expiry that current open SILVERM options are on (so wings match).
    None if book has no SILVERM options."""
    try:
        positions = kite.positions().get("net", []) or []
    except Exception:
        return None
    from app.storage import Instrument
    for p in positions:
        ts = p.get("tradingsymbol") or ""
        if (p.get("exchange") == _EXCHANGE
                and int(p.get("quantity", 0)) != 0
                and _matches_silverm(ts)
                and (ts.endswith("CE") or ts.endswith("PE"))):
            with session_factory() as session:
                inst = session.query(Instrument).filter_by(tradingsymbol=ts).first()
                if inst is not None and inst.expiry is not None:
                    return inst.expiry
    return None


def run_silverm_profit_hedge_job(settings: Any, session_factory: Any) -> None:
    try:
        _run_impl(settings, session_factory)
    except Exception:
        log.exception("%s tick failed", _LOG_PREFIX)


def _run_impl(settings: Any, session_factory: Any) -> None:
    from app import state
    from app.config import IST
    from app.kite_session import get_session_manager

    if not state.is_silverm_profit_hedge_enabled(
        getattr(settings, "SILVERM_PROFIT_HEDGE_ENABLED", False)
    ):
        return
    if state.is_emergency_stop():
        return
    if state.get_session_invalid():
        return

    if _before_session_floor(settings):
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.debug("%s kite unavailable: %s", _LOG_PREFIX, exc)
        return

    pnl = _liquidation_pnl(settings, kite)
    if pnl is None:
        return

    now = datetime.now(IST)
    st = _load_state(settings)
    st["last_pnl"] = pnl

    # Session baseline: the trigger measures gain *from where the book opened
    # today*, not absolute P&L from entry. A carried short strangle sits deep
    # negative on entry basis, so an absolute +TRIGGER would never fire.
    if st.get("baseline_pnl") is None:
        st["baseline_pnl"] = pnl
        st["last_gain"] = 0.0
        _save_state(settings, st)
        log.info("%s baselined at liquidation P&L ₹%+.0f (first tick today)",
                 _LOG_PREFIX, pnl)
        return
    baseline = float(st["baseline_pnl"])
    gain = pnl - baseline
    st["last_gain"] = gain

    trigger = float(settings.SILVERM_PROFIT_HEDGE_TRIGGER_INR)
    rearm = float(settings.SILVERM_PROFIT_HEDGE_REARM_INR)
    max_fires = int(settings.SILVERM_PROFIT_HEDGE_MAX_FIRES_PER_DAY)
    cooldown_min = int(settings.SILVERM_PROFIT_HEDGE_COOLDOWN_MIN)
    lots = int(settings.SILVERM_PROFIT_HEDGE_LOTS)
    ce_strike = int(settings.SILVERM_PROFIT_HEDGE_CE_STRIKE)
    pe_strike = int(settings.SILVERM_PROFIT_HEDGE_PE_STRIKE)

    log.info("%s tick: gain=%+.0f (liq P&L %+.0f vs baseline %+.0f) armed=%s fires=%d",
             _LOG_PREFIX, gain, pnl, baseline, st.get("armed"), st.get("fires_today", 0))

    # Re-arm path: if not armed and gain has fallen back below rearm threshold.
    if not st.get("armed", True) and gain <= rearm:
        st["armed"] = True
        log.warning("%s RE-ARMED (gain=%+.0f ≤ rearm=%.0f)", _LOG_PREFIX, gain, rearm)
        _telegram(
            settings,
            f"<b>[SILVERM profit-hedge · RE-ARMED]</b>\n"
            f"today's gain dropped to ₹{gain:+,.0f} (≤ ₹{rearm:+,.0f}) — ready to fire again on next crossing of +₹{trigger:,.0f}",
        )
        _save_state(settings, st)
        return

    # Fire path: armed AND gain breached trigger AND under daily cap.
    if not st.get("armed", True):
        _save_state(settings, st)
        return
    if gain < trigger:
        _save_state(settings, st)
        return
    if int(st.get("fires_today", 0)) >= max_fires:
        log.info("%s daily cap %d reached — holding", _LOG_PREFIX, max_fires)
        _save_state(settings, st)
        return

    # Cooldown check
    last_fire_at = st.get("last_fire_at")
    if cooldown_min > 0 and last_fire_at:
        try:
            since = (now - datetime.fromisoformat(last_fire_at)).total_seconds() / 60.0
            if since < cooldown_min:
                log.info("%s [COOLDOWN] last fire %.1fm ago (< %d) — holding",
                         _LOG_PREFIX, since, cooldown_min)
                _save_state(settings, st)
                return
        except (ValueError, TypeError):
            pass

    log.warning("%s TRIGGER: today's gain=₹%+.0f ≥ ₹%.0f (liq P&L ₹%+.0f vs baseline ₹%+.0f) "
                "— placing profit hedge", _LOG_PREFIX, gain, trigger, pnl, baseline)

    # Resolve wings.
    opt_expiry = _sample_open_expiry(kite, session_factory)
    ce_inst = _resolve_wing(session_factory, ce_strike, "CE", opt_expiry)
    pe_inst = _resolve_wing(session_factory, pe_strike, "PE", opt_expiry)
    if ce_inst is None or pe_inst is None:
        log.error("%s missing wing instrument (CE@%d=%s PE@%d=%s) — abort",
                  _LOG_PREFIX, ce_strike, bool(ce_inst), pe_strike, bool(pe_inst))
        _telegram(
            settings,
            f"<b>[SILVERM profit-hedge · FAILED]</b>\n"
            f"missing wing instrument: CE@{ce_strike}={bool(ce_inst)}, PE@{pe_strike}={bool(pe_inst)}\n"
            f"gain=₹{gain:+,.0f} · manual attention.",
        )
        _save_state(settings, st)
        return

    if settings.DRY_RUN:
        log.info("%s DRY_RUN — would BUY %d lot %s + %d lot %s",
                 _LOG_PREFIX, lots, ce_inst.tradingsymbol, lots, pe_inst.tradingsymbol)
        _telegram(
            settings,
            f"<b>[SILVERM profit-hedge · DRY]</b>\n"
            f"gain=₹{gain:+,.0f} ≥ ₹{trigger:,.0f}\n"
            f"would BUY {lots} lot {ce_inst.tradingsymbol}\n"
            f"would BUY {lots} lot {pe_inst.tradingsymbol}",
        )
        st["armed"] = False
        st["fires_today"] = int(st.get("fires_today", 0)) + 1
        st["last_fire_at"] = now.isoformat()
        _save_state(settings, st)
        return

    from app.delta_hedge import _limit_then_market
    results: list[dict] = []
    for inst, side_label in ((ce_inst, "CE"), (pe_inst, "PE")):
        qty = lots * inst.lot_size  # MCX opt lot_size=1
        oid, mode = _limit_then_market(kite, inst, "BUY", qty, settings)
        results.append({
            "symbol": inst.tradingsymbol, "side_label": side_label,
            "lots": lots, "qty": qty, "oid": oid, "mode": mode,
        })
        if oid is None:
            log.error("%s BUY %s FAILED (mode=%s)", _LOG_PREFIX, inst.tradingsymbol, mode)
        else:
            log.warning("%s BUY %d lot %s (%s) oid=%s",
                        _LOG_PREFIX, lots, inst.tradingsymbol, mode, oid)

    ok = sum(1 for r in results if r["oid"])
    failed = sum(1 for r in results if r["oid"] is None)

    # Even a partial fire disarms + counts against the cap. A failed fire is
    # visible via Telegram so the user can manually retry the missing leg.
    st["armed"] = False
    st["fires_today"] = int(st.get("fires_today", 0)) + 1
    st["last_fire_at"] = now.isoformat()
    orders_row = st.get("closed_orders") or []
    orders_row.append({
        "at": now.isoformat(),
        "gain_at_trigger": gain,
        "liq_pnl_at_trigger": pnl,
        "orders": results,
    })
    st["closed_orders"] = orders_row
    _save_state(settings, st)

    lines = [f"<b>[SILVERM profit-hedge · TRIGGERED]</b>"]
    lines.append(f"today's gain ₹{gain:+,.0f} crossed ₹{trigger:,.0f} (liq P&L ₹{pnl:+,.0f})")
    for r in results:
        tag = f"oid={r['oid']} ({r['mode']})" if r["oid"] else f"FAILED: {r['mode']}"
        lines.append(f"• BUY {r['lots']} lot {r['symbol']}  {tag}")
    lines.append("")
    lines.append(f"fires today: {st['fires_today']}/{max_fires} · disarmed until gain drops ≤ ₹{rearm:+,.0f}")
    if failed:
        lines.append(f"⚠️  {failed} leg(s) failed — manual attention.")
    _telegram(settings, "\n".join(lines))
