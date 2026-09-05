"""F&O implied-volatility screener — read-only, never touches the order path.

Ranks every NFO underlying by how expensive its ATM implied vol is. Three
decisions drive the whole module:

1. Options are priced off the FUTURE (Black-76), not spot. NSE stock options are
   physically settled and the future carries basis + dividend; using spot plus a
   guessed dividend yield bakes that error straight into the IV.
2. Prices come from the bid/ask MID, never the LTP. Outside the top ~30 names a
   last trade can be an hour stale, and a stale print manufactures a fake IV
   spike — which then sorts straight to the top of a "high IV" screen. A missing
   two-sided market is a skip, not a fallback to LTP.
3. The headline rank is IV/HV20, not raw IV. "IV > 40" is not comparable across
   names: a stock that normally runs 60 is cheap at 40. IV percentile is the
   better measure but needs history this table does not have on day one, so it
   is reported alongside and only once enough sessions have accumulated.

Quote cost is ~3 batched calls per scan (1 ltp for futures + 2 quote chunks for
the ATM legs), which is why a 5-min cron is affordable next to the hedge crons.
"""

from __future__ import annotations

import logging
import math
import statistics
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import state
from app.greeks import implied_volatility_b76
from app.storage import Instrument, StockHv, StockIvSnapshot

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
_PREFIX = "[iv_scan]"

_YEAR_SECONDS = 31_557_600.0
_EXPIRY_CLOSE = (15, 30)          # NFO options stop trading 15:30 IST
_QUOTE_CHUNK = 250                # Kite accepts ~500/call; half that for headroom
_LTP_CHUNK = 500
_HIST_RATE_SLEEP = 0.34           # Kite historical API is 3 req/sec

# NFO underlying -> NSE spot tradingsymbol. Stocks map by name automatically
# (NFO name "RELIANCE" == NSE tradingsymbol "RELIANCE"); only indices need this.
# Anything unmapped falls back to the front-month future's own daily candles.
_INDEX_SPOT = {
    "NIFTY": "NIFTY 50",
    "BANKNIFTY": "NIFTY BANK",
    "FINNIFTY": "NIFTY FIN SERVICE",
    "NIFTYNXT50": "NIFTY NEXT 50",
    "MIDCPNIFTY": "NIFTY MIDCAP SELECT",
}


@dataclass
class IvRow:
    """One underlying's scan result. skipped_reason set == do not trust the IV."""

    underlying: str
    expiry: date | None = None
    fut_price: float | None = None
    atm_strike: float | None = None
    ce_iv_pct: float | None = None
    pe_iv_pct: float | None = None
    atm_iv_pct: float | None = None
    hv20_pct: float | None = None
    iv_hv_ratio: float | None = None
    iv_percentile: float | None = None
    ce_spread_pct: float | None = None
    pe_spread_pct: float | None = None
    min_oi: int | None = None
    skipped_reason: str | None = None


# ── universe resolution (all local — no API cost) ─────────────────────────────

def _front_futures(session: Any, today: date) -> dict[str, Instrument]:
    """Nearest non-expired FUT per NFO underlying."""
    rows = (
        session.query(Instrument)
        .filter(Instrument.exchange == "NFO",
                Instrument.instrument_type == "FUT",
                Instrument.expiry != None)  # noqa: E711
        .all()
    )
    out: dict[str, Instrument] = {}
    for r in rows:
        if r.expiry < today:
            continue
        cur = out.get(r.name)
        if cur is None or r.expiry < cur.expiry:
            out[r.name] = r
    return out


def _option_chains(session: Any, today: date, min_dte: int) -> dict[str, dict]:
    """{underlying: {"expiry": date, "strikes": {strike: {"CE": inst, "PE": inst}}}}

    Picks the nearest expiry at least `min_dte` days out. Expiry-day and
    day-before IV is dominated by pin risk and a collapsing time base, so
    scanning it produces noise rather than signal — roll to the next cycle.
    """
    rows = (
        session.query(Instrument)
        .filter(Instrument.exchange == "NFO",
                Instrument.instrument_type.in_(("CE", "PE")),
                Instrument.expiry != None,  # noqa: E711
                Instrument.strike != None)  # noqa: E711
        .all()
    )
    by_name: dict[str, dict[date, dict[float, dict[str, Instrument]]]] = {}
    for r in rows:
        if (r.expiry - today).days < min_dte:
            continue
        by_name.setdefault(r.name, {}).setdefault(r.expiry, {}) \
               .setdefault(float(r.strike), {})[r.instrument_type] = r

    out: dict[str, dict] = {}
    for name, expiries in by_name.items():
        chosen = min(expiries)
        out[name] = {"expiry": chosen, "strikes": expiries[chosen]}
    return out


def _atm_strike(strikes: dict[float, dict[str, Instrument]], fut: float) -> float | None:
    """Strike closest to the future, considering only complete CE+PE pairs."""
    pairs = [k for k, v in strikes.items() if "CE" in v and "PE" in v]
    if not pairs:
        return None
    return min(pairs, key=lambda k: abs(k - fut))


# ── quote helpers ─────────────────────────────────────────────────────────────

def _chunked(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _mid_and_spread(q: dict) -> tuple[float | None, float | None]:
    """(mid, spread_pct) from top-of-book. Returns (None, None) when the book is
    not two-sided — a one-sided book has no meaningful price and must not fall
    back to last_price, which is exactly the stale-print trap this avoids."""
    depth = (q or {}).get("depth") or {}
    buys = depth.get("buy") or []
    sells = depth.get("sell") or []
    if not buys or not sells:
        return None, None
    bid = float(buys[0].get("price") or 0.0)
    ask = float(sells[0].get("price") or 0.0)
    if bid <= 0 or ask <= 0 or ask < bid:
        return None, None
    mid = (bid + ask) / 2.0
    if mid <= 0:
        return None, None
    return mid, (ask - bid) / mid * 100.0


def _years_to_expiry(expiry: date, now: datetime) -> float:
    close = datetime(expiry.year, expiry.month, expiry.day,
                     _EXPIRY_CLOSE[0], _EXPIRY_CLOSE[1], tzinfo=IST)
    return max((close - now).total_seconds(), 0.0) / _YEAR_SECONDS


# ── percentile distribution (cached; refreshed once per day) ──────────────────

_hist_cache: dict[str, list[float]] = {}
_hist_cache_day: date | None = None


def _load_hist(session: Any, today: date, lookback_days: int) -> dict[str, list[float]]:
    """Sorted daily ATM-IV closes per underlying, from StockHv.

    Cached for the trading day: the distribution only gains one point per
    session, so re-reading it on every 5-min scan would be pure waste.
    """
    global _hist_cache, _hist_cache_day
    if _hist_cache_day == today and _hist_cache:
        return _hist_cache
    cutoff = today - timedelta(days=lookback_days)
    rows = (
        session.query(StockHv.underlying, StockHv.atm_iv_close_pct)
        .filter(StockHv.as_of >= cutoff,
                StockHv.atm_iv_close_pct != None)  # noqa: E711
        .all()
    )
    acc: dict[str, list[float]] = {}
    for name, iv in rows:
        acc.setdefault(name, []).append(float(iv))
    for v in acc.values():
        v.sort()
    _hist_cache, _hist_cache_day = acc, today
    return acc


def _percentile(sorted_vals: list[float], current: float) -> float:
    """Share of history at or below `current`, as 0-100."""
    if not sorted_vals:
        return 0.0
    below = sum(1 for v in sorted_vals if v <= current)
    return below / len(sorted_vals) * 100.0


# ── the scan ──────────────────────────────────────────────────────────────────

def scan(session: Any, kite: Any, settings: Any, now: datetime | None = None) -> list[IvRow]:
    """Compute ATM IV for every NFO underlying. Pure read — no DB writes here."""
    from app.orders import throttled_quote_call

    now = now or datetime.now(IST)
    today = now.date()
    min_dte = int(getattr(settings, "IV_SCANNER_MIN_DTE_DAYS", 2))

    futures = _front_futures(session, today)
    chains = _option_chains(session, today, min_dte)
    names = sorted(set(futures) & set(chains))
    if not names:
        log.warning("%s no NFO underlyings resolved — is the instrument master loaded?", _PREFIX)
        return []

    # 1) One batched ltp() for every front-month future.
    fut_keys = {n: f"NFO:{futures[n].tradingsymbol}" for n in names}
    fut_px: dict[str, float] = {}
    for chunk in _chunked([fut_keys[n] for n in names], _LTP_CHUNK):
        try:
            resp = throttled_quote_call(kite.ltp, chunk) or {}
        except Exception as exc:
            log.warning("%s futures ltp failed: %s", _PREFIX, exc)
            continue
        for key, val in resp.items():
            fut_px[key] = float((val or {}).get("last_price") or 0.0)

    # 2) Resolve ATM strikes locally, then one batched quote() for the legs.
    rows: dict[str, IvRow] = {}
    leg_keys: list[str] = []
    legs: dict[str, tuple[str, str, Instrument]] = {}  # quote key -> (name, CE/PE, inst)

    for name in names:
        row = IvRow(underlying=name, expiry=chains[name]["expiry"])
        rows[name] = row
        px = fut_px.get(fut_keys[name], 0.0)
        if px <= 0:
            row.skipped_reason = "no_fut_price"
            continue
        row.fut_price = px
        strike = _atm_strike(chains[name]["strikes"], px)
        if strike is None:
            row.skipped_reason = "no_atm_pair"
            continue
        row.atm_strike = strike
        for side in ("CE", "PE"):
            inst = chains[name]["strikes"][strike][side]
            key = f"NFO:{inst.tradingsymbol}"
            leg_keys.append(key)
            legs[key] = (name, side, inst)

    quotes: dict[str, dict] = {}
    for chunk in _chunked(leg_keys, _QUOTE_CHUNK):
        try:
            quotes.update(throttled_quote_call(kite.quote, chunk) or {})
        except Exception as exc:
            log.warning("%s option quote chunk failed (%d legs): %s", _PREFIX, len(chunk), exc)

    # 3) Solve IV per leg off the futures price (Black-76).
    r = float(getattr(settings, "RISK_FREE_RATE", 0.065))
    max_spread = float(getattr(settings, "IV_SCANNER_MAX_SPREAD_PCT", 8.0))
    min_oi = int(getattr(settings, "IV_SCANNER_MIN_OI", 100))

    for key, (name, side, inst) in legs.items():
        row = rows[name]
        q = quotes.get(key)
        if not q:
            row.skipped_reason = row.skipped_reason or "no_quote"
            continue
        mid, spread = _mid_and_spread(q)
        oi = int(q.get("oi") or 0)
        row.min_oi = oi if row.min_oi is None else min(row.min_oi, oi)
        if side == "CE":
            row.ce_spread_pct = spread
        else:
            row.pe_spread_pct = spread
        if mid is None:
            row.skipped_reason = row.skipped_reason or "one_sided_book"
            continue
        t = _years_to_expiry(row.expiry, now)
        iv = implied_volatility_b76(mid, row.fut_price, float(inst.strike), r, t,
                                    'c' if side == "CE" else 'p')
        if iv is None or not math.isfinite(iv) or iv <= 0:
            row.skipped_reason = row.skipped_reason or "iv_solver_failed"
            continue
        if side == "CE":
            row.ce_iv_pct = iv * 100.0
        else:
            row.pe_iv_pct = iv * 100.0

    # 4) Combine legs, attach HV + percentile, apply liquidity verdicts.
    hv_map = _latest_hv(session, today)
    hist = _load_hist(session, today,
                      int(getattr(settings, "IV_SCANNER_PERCENTILE_LOOKBACK_DAYS", 365)))
    min_sessions = int(getattr(settings, "IV_SCANNER_PERCENTILE_MIN_SESSIONS", 60))

    for row in rows.values():
        ivs = [v for v in (row.ce_iv_pct, row.pe_iv_pct) if v is not None]
        if ivs:
            row.atm_iv_pct = sum(ivs) / len(ivs)
        elif row.skipped_reason is None:
            row.skipped_reason = "no_iv"

        row.hv20_pct = hv_map.get(row.underlying)
        if row.atm_iv_pct is not None and row.hv20_pct:
            row.iv_hv_ratio = row.atm_iv_pct / row.hv20_pct

        series = hist.get(row.underlying) or []
        if row.atm_iv_pct is not None and len(series) >= min_sessions:
            row.iv_percentile = _percentile(series, row.atm_iv_pct)

        # Liquidity verdict last: a wide/thin book means the IV above is a
        # number but not a tradeable one. Kept as a row (not dropped) so the
        # page can show why a name is excluded.
        if row.skipped_reason is None:
            worst = max([s for s in (row.ce_spread_pct, row.pe_spread_pct) if s is not None],
                        default=None)
            if worst is not None and worst > max_spread:
                row.skipped_reason = "wide_spread"
            elif min_oi and row.min_oi is not None and row.min_oi < min_oi:
                row.skipped_reason = "thin_oi"

    return sorted(rows.values(), key=lambda x: x.underlying)


def _latest_hv(session: Any, today: date) -> dict[str, float]:
    """Most recent HV20 per underlying, looking back a few days so a missed
    pre-open run (holiday, auth failure) does not blank the whole screen."""
    cutoff = today - timedelta(days=10)
    rows = (
        session.query(StockHv.underlying, StockHv.as_of, StockHv.hv20_pct)
        .filter(StockHv.as_of >= cutoff,
                StockHv.hv20_pct != None)  # noqa: E711
        .order_by(StockHv.as_of.asc())
        .all()
    )
    out: dict[str, float] = {}
    for name, _as_of, hv in rows:      # ascending: last write wins = most recent
        out[name] = float(hv)
    return out


# ── alerting ──────────────────────────────────────────────────────────────────

_alert_state: dict[str, Any] = {"day": None, "fired": set()}


def _alert_candidates(rows: list[IvRow], settings: Any) -> list[IvRow]:
    min_ratio = float(getattr(settings, "IV_SCANNER_ALERT_IV_HV", 1.5))
    min_iv = float(getattr(settings, "IV_SCANNER_ALERT_MIN_IV_PCT", 40.0))
    out = []
    for r in rows:
        if r.skipped_reason or r.atm_iv_pct is None or r.iv_hv_ratio is None:
            continue
        if r.atm_iv_pct >= min_iv and r.iv_hv_ratio >= min_ratio:
            out.append(r)
    return sorted(out, key=lambda x: x.iv_hv_ratio, reverse=True)


def _maybe_alert(rows: list[IvRow], settings: Any, now: datetime) -> None:
    from app.commodity_agents.notify import send_telegram

    today = now.date()
    if _alert_state["day"] != today:
        _alert_state["day"] = today
        _alert_state["fired"] = set()

    fired: set = _alert_state["fired"]
    fresh = [r for r in _alert_candidates(rows, settings) if r.underlying not in fired]
    if not fresh:
        return
    for r in fresh:
        fired.add(r.underlying)

    top = fresh[:8]
    lines = "\n".join(
        f"• <b>{r.underlying}</b> IV {r.atm_iv_pct:.1f}% vs HV {r.hv20_pct:.1f}% "
        f"= <b>{r.iv_hv_ratio:.2f}x</b>"
        + (f" · pct {r.iv_percentile:.0f}" if r.iv_percentile is not None else "")
        for r in top
    )
    more = f"\n…and {len(fresh) - len(top)} more" if len(fresh) > len(top) else ""
    send_telegram(settings, (
        f"\U0001f4c8 <b>IV screen</b> — {len(fresh)} new name(s) rich\n{lines}{more}\n"
        f"<i>Screener only — no orders placed. Check /iv.</i>"
    ))


# ── jobs ──────────────────────────────────────────────────────────────────────

def iv_scan_job(settings: Any, session_factory: Any) -> None:
    """5-min screener tick. No-ops instantly when disabled."""
    if not state.is_iv_scanner_enabled(getattr(settings, "IV_SCANNER_ENABLED", False)):
        return

    from app.kite_session import get_session_manager

    now = datetime.now(IST)
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        return  # no session — nothing to scan

    started = _time.monotonic()
    try:
        with session_factory() as session:
            rows = scan(session, kite, settings, now=now)
            if not rows:
                return
            for r in rows:
                session.add(StockIvSnapshot(
                    at=now, underlying=r.underlying, expiry=r.expiry,
                    fut_price=r.fut_price, atm_strike=r.atm_strike,
                    ce_iv_pct=r.ce_iv_pct, pe_iv_pct=r.pe_iv_pct,
                    atm_iv_pct=r.atm_iv_pct, hv20_pct=r.hv20_pct,
                    iv_hv_ratio=r.iv_hv_ratio, iv_percentile=r.iv_percentile,
                    ce_spread_pct=r.ce_spread_pct, pe_spread_pct=r.pe_spread_pct,
                    min_oi=r.min_oi, skipped_reason=r.skipped_reason,
                ))
            session.commit()
            _maybe_alert(rows, settings, now)
    except Exception:
        log.exception("%s scan failed", _PREFIX)
        return

    good = sum(1 for r in rows if r.skipped_reason is None)
    log.info("%s scanned %d underlyings (%d usable) in %.1fs",
             _PREFIX, len(rows), good, _time.monotonic() - started)


def _hv_from_candles(candles: list[dict], window: int) -> float | None:
    """Annualised close-to-close realised vol, in percent."""
    closes = [float(c["close"]) for c in candles if c.get("close")]
    if len(closes) < window + 1:
        return None
    rets = []
    for prev, cur in zip(closes[-(window + 1):-1], closes[-window:]):
        if prev > 0 and cur > 0:
            rets.append(math.log(cur / prev))
    if len(rets) < 2:
        return None
    try:
        return statistics.stdev(rets) * math.sqrt(252) * 100.0
    except statistics.StatisticsError:
        return None


def _spot_token(session: Any, name: str, fut: Instrument | None) -> int | None:
    """NSE spot token for an underlying, falling back to the front-month future.

    Spot history is preferred: a future's own candles only go back as far as the
    contract has been listed, and roll gaps distort the vol estimate.
    """
    ts = _INDEX_SPOT.get(name)
    if ts:
        inst = (session.query(Instrument)
                .filter(Instrument.segment == "INDICES",
                        Instrument.tradingsymbol == ts).first())
        if inst:
            return inst.instrument_token
    inst = (session.query(Instrument)
            .filter(Instrument.exchange == "NSE",
                    Instrument.segment == "NSE",
                    Instrument.tradingsymbol == name).first())
    if inst:
        return inst.instrument_token
    return fut.instrument_token if fut else None


def iv_hv_baseline_job(settings: Any, session_factory: Any) -> None:
    """Daily pre-open job: refresh HV20/HV60 and roll yesterday's IV close.

    Runs ~216 historical_data calls at Kite's 3 req/sec, so it takes ~75s. It is
    deliberately pre-open: nothing else is competing for the bucket then, and
    the scan needs the HV denominator ready before the first tick.
    """
    if not state.is_iv_scanner_enabled(getattr(settings, "IV_SCANNER_ENABLED", False)):
        return

    from app.kite_session import get_session_manager

    now = datetime.now(IST)
    today = now.date()
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        log.warning("%s baseline job: no Kite session", _PREFIX)
        return

    lookback = int(getattr(settings, "IV_SCANNER_HV_LOOKBACK_DAYS", 120))
    from_dt = now - timedelta(days=lookback)
    updated = 0

    with session_factory() as session:
        futures = _front_futures(session, today)
        names = sorted(futures)

        # Roll the previous session's last usable IV into the daily record — this
        # is the series the percentile is computed from.
        iv_close = _previous_iv_closes(session, today)

        for name in names:
            token = _spot_token(session, name, futures.get(name))
            hv20 = hv60 = None
            if token:
                try:
                    candles = kite.historical_data(token, from_dt, now, "day") or []
                    hv20 = _hv_from_candles(candles, 20)
                    hv60 = _hv_from_candles(candles, 60)
                except Exception as exc:
                    log.debug("%s HV fetch failed for %s: %s", _PREFIX, name, exc)
                _time.sleep(_HIST_RATE_SLEEP)

            rec = (session.query(StockHv)
                   .filter(StockHv.underlying == name, StockHv.as_of == today)
                   .first())
            if rec is None:
                rec = StockHv(underlying=name, as_of=today)
                session.add(rec)
            if hv20 is not None:
                rec.hv20_pct = hv20
            if hv60 is not None:
                rec.hv60_pct = hv60
            if iv_close.get(name) is not None:
                rec.atm_iv_close_pct = iv_close[name]
            updated += 1

        session.commit()

    # Force the percentile distribution to be re-read now that today's row landed.
    global _hist_cache_day
    _hist_cache_day = None
    log.info("%s HV baseline refreshed for %d underlyings", _PREFIX, updated)


def _previous_iv_closes(session: Any, today: date) -> dict[str, float]:
    """Last usable ATM IV per underlying from the most recent prior session."""
    rows = (
        session.query(StockIvSnapshot.underlying, StockIvSnapshot.atm_iv_pct)
        .filter(StockIvSnapshot.at < datetime(today.year, today.month, today.day, tzinfo=IST),
                StockIvSnapshot.atm_iv_pct != None,  # noqa: E711
                StockIvSnapshot.skipped_reason == None)  # noqa: E711
        .order_by(StockIvSnapshot.at.asc())
        .all()
    )
    out: dict[str, float] = {}
    for name, iv in rows:        # ascending: last write wins = session close
        out[name] = float(iv)
    return out


def iv_prune_job(settings: Any, session_factory: Any) -> None:
    """Drop stale intraday rows. The daily IV close already lives in StockHv, so
    nothing the percentile needs is lost here."""
    days = int(getattr(settings, "IV_SCANNER_RETENTION_DAYS", 5))
    cutoff = datetime.now(IST) - timedelta(days=days)
    with session_factory() as session:
        n = (session.query(StockIvSnapshot)
             .filter(StockIvSnapshot.at < cutoff)
             .delete(synchronize_session=False))
        session.commit()
    if n:
        log.info("%s pruned %d intraday rows older than %dd", _PREFIX, n, days)


# ── read helpers for the /iv page ─────────────────────────────────────────────

def latest_scan(session: Any, limit_age_min: int = 30) -> tuple[datetime | None, list[dict]]:
    """Rows from the most recent scan, newest batch only."""
    newest = (session.query(StockIvSnapshot.at)
              .order_by(StockIvSnapshot.at.desc())
              .first())
    if not newest:
        return None, []
    at = newest[0]
    if at.tzinfo is None:
        at = at.replace(tzinfo=IST)
    rows = (session.query(StockIvSnapshot)
            .filter(StockIvSnapshot.at == newest[0])
            .all())
    out = [{
        "underlying": r.underlying,
        "expiry": r.expiry,
        "fut_price": r.fut_price,
        "atm_strike": r.atm_strike,
        "atm_iv_pct": r.atm_iv_pct,
        "ce_iv_pct": r.ce_iv_pct,
        "pe_iv_pct": r.pe_iv_pct,
        "hv20_pct": r.hv20_pct,
        "iv_hv_ratio": r.iv_hv_ratio,
        "iv_percentile": r.iv_percentile,
        "spread_pct": max([s for s in (r.ce_spread_pct, r.pe_spread_pct)
                           if s is not None], default=None),
        "min_oi": r.min_oi,
        "skipped_reason": r.skipped_reason,
    } for r in rows]
    return at, out
