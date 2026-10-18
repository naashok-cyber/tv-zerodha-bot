#!/usr/bin/env python3
"""
scripts/fetch_swiggy_iv.py

Pull last N days of 5-minute OHLC for SWIGGY equity + front-month option
chain (ATM ± K strikes), solve BSM implied volatility per candle for the
strike closest to spot at that candle (dynamic ATM), and plot the IV
variation.

Outputs (under data/swiggy_iv/):
    swiggy_iv_5min.csv   ← timestamp, spot, ATM strike, CE/PE price+IV, mean IV
    swiggy_iv_5min.png   ← spot (top) + dynamic-ATM IV (bottom, CE / PE / mean)

Run from inside the bot container so py_vollib/scipy/matplotlib and a live
Kite session are available:

    docker compose exec bot python scripts/fetch_swiggy_iv.py
    docker compose exec bot python scripts/fetch_swiggy_iv.py --days 45 --strikes 7
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import statistics
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.config import get_settings
from app.greeks import implied_volatility_bsm
from app.kite_session import TokenStaleError, get_session_manager

SWIGGY_STRIKE_INTERVAL = 5.0
API_DELAY_S = 0.35

NFO_URL = "https://api.kite.trade/instruments/NFO"
NSE_URL = "https://api.kite.trade/instruments/NSE"
DATA_ROOT = Path("data/swiggy_iv")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("swiggy_iv")


def _download_csv(url: str) -> list[dict]:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return list(csv.DictReader(io.StringIO(resp.text)))


def _parse_instruments(rows: list[dict]) -> list[dict]:
    out: list[dict] = []
    for row in rows:
        expiry_str = row.get("expiry", "").strip()
        strike_str = row.get("strike", "").strip()
        try:
            out.append({
                "instrument_token": int(row["instrument_token"]),
                "tradingsymbol":    row["tradingsymbol"].strip(),
                "name":             row["name"].strip(),
                "expiry":           date.fromisoformat(expiry_str) if expiry_str else None,
                "strike":           float(strike_str) if strike_str else None,
                "lot_size":         int(row.get("lot_size", 1)),
                "instrument_type":  row["instrument_type"].strip(),
                "segment":          row.get("segment", "").strip(),
            })
        except (ValueError, KeyError):
            continue
    return out


def _fetch_ohlc(kite, token: int, frm: date, to: date, interval: str) -> list[dict]:
    try:
        bars = kite.historical_data(
            token,
            datetime(frm.year, frm.month, frm.day),
            datetime(to.year, to.month, to.day, 23, 59, 59),
            interval,
            continuous=False,
            oi=False,
        )
        time.sleep(API_DELAY_S)
        return bars or []
    except Exception as exc:
        log.warning("historical_data(token=%d) failed: %s", token, exc)
        time.sleep(API_DELAY_S)
        return []


def _year_frac(candle_dt: datetime, expiry: date) -> float:
    # NSE options expire ~15:30 IST on expiry day
    expiry_dt = datetime(expiry.year, expiry.month, expiry.day, 15, 30, 0)
    seconds = max((expiry_dt - candle_dt).total_seconds(), 3600.0)  # min 1h
    return seconds / (365.0 * 24.0 * 3600.0)


def _nearest_strike(price: float, strikes: list[float]) -> float:
    return min(strikes, key=lambda s: abs(s - price))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="lookback window (default 30)")
    ap.add_argument("--strikes", type=int, default=5,
                    help="fetch ATM ± this many strikes (default 5)")
    ap.add_argument("--expiry", type=str, default=None,
                    help="YYYY-MM-DD; default is front-month")
    ap.add_argument("--symbol", type=str, default="SWIGGY")
    args = ap.parse_args()

    today = date.today()
    frm = today - timedelta(days=args.days)
    settings = get_settings()
    r_free = settings.RISK_FREE_RATE

    log.info("=" * 60)
    log.info("%s IV: %s → %s (BSM, r=%.3f)", args.symbol, frm, today, r_free)
    log.info("=" * 60)

    # 1. Instrument discovery
    log.info("Downloading NFO + NSE instrument dumps…")
    nfo = _parse_instruments(_download_csv(NFO_URL))
    nse = _parse_instruments(_download_csv(NSE_URL))

    eq_matches = [r for r in nse if r["tradingsymbol"] == args.symbol and r["segment"] == "NSE"]
    if not eq_matches:
        log.error("Equity %s not found on NSE.", args.symbol)
        sys.exit(1)
    eq = eq_matches[0]
    log.info("Equity token: %d (%s)", eq["instrument_token"], eq["tradingsymbol"])

    options = [
        r for r in nfo
        if r["name"] == args.symbol
        and r["instrument_type"] in ("CE", "PE")
        and r["expiry"] is not None
    ]
    if not options:
        log.error("No F&O options for %s.", args.symbol)
        sys.exit(1)

    expiries = sorted({r["expiry"] for r in options if r["expiry"] >= today})
    if args.expiry:
        target_expiry = date.fromisoformat(args.expiry)
    else:
        target_expiry = expiries[0]
    log.info("Target expiry: %s  (available: %s)",
             target_expiry, [e.isoformat() for e in expiries[:4]])

    chain = [r for r in options if r["expiry"] == target_expiry]
    all_strikes = sorted({r["strike"] for r in chain if r["strike"]})
    log.info("Chain: %d strikes (%.1f → %.1f)",
             len(all_strikes), all_strikes[0], all_strikes[-1])

    # 2. Kite session + current spot for ATM discovery
    try:
        kite = get_session_manager().get_kite()
        log.info("Kite session OK")
    except TokenStaleError as exc:
        log.error("Kite session stale: %s", exc)
        sys.exit(1)

    try:
        ltp = kite.ltp([f"NSE:{args.symbol}"])
        spot_now = float(ltp[f"NSE:{args.symbol}"]["last_price"])
        log.info("Spot LTP: %.2f", spot_now)
    except Exception as exc:
        log.error("Could not fetch spot LTP: %s", exc)
        sys.exit(1)

    atm_now = _nearest_strike(spot_now, all_strikes)
    idx = all_strikes.index(atm_now)
    lo = max(0, idx - args.strikes)
    hi = min(len(all_strikes) - 1, idx + args.strikes)
    chosen = all_strikes[lo:hi + 1]
    log.info("Current ATM: %.1f  → selecting strikes: %s", atm_now, chosen)

    # 3. Fetch equity 5-min
    log.info("Fetching equity 5-min OHLC…")
    eq_bars = _fetch_ohlc(kite, eq["instrument_token"], frm, today, "5minute")
    log.info("  %d equity bars", len(eq_bars))

    spot_by_ts: dict[datetime, float] = {b["date"]: float(b["close"]) for b in eq_bars}

    # 4. Fetch options 5-min per selected strike / type
    #    option_prices[(strike, type)][ts] = close
    option_prices: dict[tuple[float, str], dict[datetime, float]] = {}
    for K in chosen:
        for typ in ("CE", "PE"):
            match = [r for r in chain if r["strike"] == K and r["instrument_type"] == typ]
            if not match:
                log.warning("  no token: %.1f %s", K, typ)
                continue
            rec = match[0]
            log.info("  fetch %-20s token=%-10d", rec["tradingsymbol"], rec["instrument_token"])
            bars = _fetch_ohlc(kite, rec["instrument_token"], frm, today, "5minute")
            option_prices[(K, typ)] = {b["date"]: float(b["close"]) for b in bars if b.get("close")}
            log.info("     %d bars", len(bars))

    # 5. Solve BSM IV per candle for dynamic-ATM strike
    log.info("Solving BSM IV per candle…")
    rows: list[dict] = []
    for ts, spot in sorted(spot_by_ts.items()):
        # Naive datetime from Kite = IST wall clock; strip tz if present
        candle_dt = ts.replace(tzinfo=None) if ts.tzinfo else ts
        K = _nearest_strike(spot, chosen)
        t = _year_frac(candle_dt, target_expiry)

        ce = option_prices.get((K, "CE"), {}).get(ts)
        pe = option_prices.get((K, "PE"), {}).get(ts)

        iv_c = implied_volatility_bsm(ce, spot, K, t, r_free, 0.0, "c") if ce else None
        iv_p = implied_volatility_bsm(pe, spot, K, t, r_free, 0.0, "p") if pe else None

        # sanity: drop absurd IVs (solver ran away)
        def _clean(v):
            return v if (v is not None and 0.05 < v < 3.0) else None

        iv_c = _clean(iv_c)
        iv_p = _clean(iv_p)
        iv_m = statistics.mean([v for v in (iv_c, iv_p) if v is not None]) if (iv_c or iv_p) else None

        rows.append({
            "ts": candle_dt.isoformat(),
            "spot": round(spot, 2),
            "atm_strike": K,
            "ce_price": ce,
            "pe_price": pe,
            "iv_ce": round(iv_c, 4) if iv_c is not None else None,
            "iv_pe": round(iv_p, 4) if iv_p is not None else None,
            "iv_mean": round(iv_m, 4) if iv_m is not None else None,
            "t_years": round(t, 5),
        })

    # 6. Write CSV
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    csv_path = DATA_ROOT / "swiggy_iv_5min.csv"
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    log.info("Wrote %d rows → %s", len(rows), csv_path)

    # 7. Plot
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    ts_all = [datetime.fromisoformat(r["ts"]) for r in rows]
    spot_all = [r["spot"] for r in rows]

    def _series(key: str) -> tuple[list[datetime], list[float]]:
        xs, ys = [], []
        for r in rows:
            v = r[key]
            if v is not None:
                xs.append(datetime.fromisoformat(r["ts"]))
                ys.append(v * 100.0)  # % scale
        return xs, ys

    ce_x, ce_y = _series("iv_ce")
    pe_x, pe_y = _series("iv_pe")
    mn_x, mn_y = _series("iv_mean")

    # Rolling median smoother (window of 12 candles ≈ 1 hour)
    def _rolling_median(xs: list, ys: list, win: int = 12) -> tuple[list, list]:
        rx, ry = [], []
        for i in range(len(ys)):
            lo_ = max(0, i - win + 1)
            slice_ = ys[lo_:i + 1]
            if slice_:
                rx.append(xs[i])
                ry.append(statistics.median(slice_))
        return rx, ry

    smn_x, smn_y = _rolling_median(mn_x, mn_y, 12)

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(13, 8), sharex=True,
                                    gridspec_kw={"height_ratios": [1, 1.6]})

    ax1.plot(ts_all, spot_all, color="#1f77b4", linewidth=1.1, label=f"{args.symbol} spot")
    ax1.set_ylabel("Spot ₹")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper left", fontsize=9)
    ax1.set_title(
        f"{args.symbol} — 5-min dynamic-ATM implied vol  "
        f"(expiry {target_expiry.isoformat()}, r={r_free:.3f}, window {args.days}d)"
    )

    ax2.plot(ce_x, ce_y, color="#2ca02c", linewidth=0.6, alpha=0.5, label="ATM CE IV")
    ax2.plot(pe_x, pe_y, color="#d62728", linewidth=0.6, alpha=0.5, label="ATM PE IV")
    ax2.plot(mn_x, mn_y, color="#7f7f7f", linewidth=0.5, alpha=0.4, label="mean IV (raw)")
    ax2.plot(smn_x, smn_y, color="black", linewidth=1.6, label="mean IV (1h median)")
    ax2.set_ylabel("Implied vol (%, ann.)")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="upper left", fontsize=9)

    ax2.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, args.days // 12)))
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    fig.autofmt_xdate()

    png_path = DATA_ROOT / "swiggy_iv_5min.png"
    fig.tight_layout()
    fig.savefig(png_path, dpi=140)
    log.info("Plot → %s", png_path)

    # 8. Summary stats
    ivs = [r["iv_mean"] for r in rows if r["iv_mean"] is not None]
    if ivs:
        log.info("Mean IV: min=%.1f%%  p25=%.1f%%  median=%.1f%%  p75=%.1f%%  max=%.1f%%  n=%d",
                 min(ivs) * 100,
                 statistics.quantiles(ivs, n=4)[0] * 100,
                 statistics.median(ivs) * 100,
                 statistics.quantiles(ivs, n=4)[2] * 100,
                 max(ivs) * 100,
                 len(ivs))
    log.info("Done.")


if __name__ == "__main__":
    main()
