"""On-demand IV probe for the /control Markets tab.

Fetch F&O option chain for any user-supplied underlying, pull 5-min OHLC for
the equity + ATM ± K strikes over the last N days, back-solve BSM implied
volatility per candle at the strike closest to spot ("dynamic ATM"), and
render a PNG for the UI.

Not to be confused with:
  - `app/iv_scanner.py` — cron-driven cross-scrip snapshot for a fixed set,
    ranks ATM IV against realised vol.
  - `scripts/fetch_swiggy_iv.py` — the one-off research CLI that inspired this.

Concurrency:
  A single background worker serialises fetches so parallel /control users
  don't stampede Kite's 3-req/sec quote quota. Successful results are cached
  per (symbol, days) for `CACHE_TTL_S` seconds; identical requests within the
  window skip the fetch and return the cached PNG.
"""

from __future__ import annotations

import csv
import io
import logging
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import os
# matplotlib's default cache dir (~/.config/matplotlib) is not writable for the
# non-root container user; point it at /tmp so first import doesn't warn and
# stays quick on subsequent runs.
os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import requests

from app.config import get_settings
from app.greeks import implied_volatility_bsm
from app.kite_session import TokenStaleError, get_session_manager

log = logging.getLogger("iv_adhoc")

# ── Config ────────────────────────────────────────────────────────────────────

NFO_URL = "https://api.kite.trade/instruments/NFO"
NSE_URL = "https://api.kite.trade/instruments/NSE"
PLOT_DIR = Path("data/iv_adhoc")

CACHE_TTL_S = 30 * 60          # a fresh fetch is at most 30 min old
INSTRUMENTS_TTL_S = 60 * 60    # NFO/NSE dumps only need daily refresh in practice
API_DELAY_S = 0.35             # ≈ 3 req/s Kite quote quota
DEFAULT_DAYS = 30
MAX_DAYS = 45                  # Kite 5-min historical cap is 60 days; leave slack
DEFAULT_STRIKES_HALF = 5
MAX_STRIKES_HALF = 10
IV_LO, IV_HI = 0.05, 3.0       # sanity-band on solver output


# ── State ─────────────────────────────────────────────────────────────────────

Status = Literal["pending", "running", "ok", "error"]


@dataclass
class IvAdhocJob:
    key:          str
    symbol:       str
    days:         int
    strikes_half: int
    status:       Status = "pending"
    started_at:   datetime = field(default_factory=datetime.utcnow)
    finished_at:  datetime | None = None
    error:        str | None = None
    stats:        dict | None = None
    png_path:     Path | None = None
    csv_path:     Path | None = None
    progress:     str = "queued"

    def public(self) -> dict:
        return {
            "key":          self.key,
            "symbol":       self.symbol,
            "days":         self.days,
            "strikes_half": self.strikes_half,
            "status":       self.status,
            "started_at":   self.started_at.isoformat() + "Z",
            "finished_at":  self.finished_at.isoformat() + "Z" if self.finished_at else None,
            "error":        self.error,
            "stats":        self.stats,
            "progress":     self.progress,
            "has_plot":     bool(self.png_path and self.png_path.exists()),
        }


_jobs:   dict[str, IvAdhocJob] = {}
_lock    = threading.Lock()
_worker  = ThreadPoolExecutor(max_workers=1, thread_name_prefix="iv-adhoc")

_instr_cache: dict[str, Any] = {"nfo": None, "nse": None, "at": 0.0}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _job_key(symbol: str, days: int, strikes_half: int) -> str:
    return f"{symbol.upper()}|{days}|{strikes_half}"


def _download_csv(url: str) -> list[dict]:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return list(csv.DictReader(io.StringIO(resp.text)))


def _parse(rows: list[dict]) -> list[dict]:
    out: list[dict] = []
    for row in rows:
        exp = row.get("expiry", "").strip()
        stk = row.get("strike", "").strip()
        try:
            out.append({
                "instrument_token": int(row["instrument_token"]),
                "tradingsymbol":    row["tradingsymbol"].strip(),
                "name":             row["name"].strip(),
                "expiry":           date.fromisoformat(exp) if exp else None,
                "strike":           float(stk) if stk else None,
                "lot_size":         int(row.get("lot_size", 1)),
                "instrument_type":  row["instrument_type"].strip(),
                "segment":          row.get("segment", "").strip(),
            })
        except (ValueError, KeyError):
            continue
    return out


def _instruments() -> tuple[list[dict], list[dict]]:
    """Return (nfo_rows, nse_rows). Cached for INSTRUMENTS_TTL_S."""
    now = time.time()
    if (_instr_cache["nfo"] is not None
            and now - _instr_cache["at"] < INSTRUMENTS_TTL_S):
        return _instr_cache["nfo"], _instr_cache["nse"]
    log.info("Refreshing NFO + NSE instrument dumps…")
    nfo = _parse(_download_csv(NFO_URL))
    nse = _parse(_download_csv(NSE_URL))
    _instr_cache.update({"nfo": nfo, "nse": nse, "at": now})
    return nfo, nse


def list_fno_underlyings() -> list[str]:
    """Sorted unique F&O underlying names (for the /control datalist)."""
    try:
        nfo, _ = _instruments()
    except Exception as exc:
        log.warning("list_fno_underlyings: %s", exc)
        return []
    return sorted({r["name"] for r in nfo if r["instrument_type"] in ("CE", "PE")})


def _fetch_ohlc(kite: Any, token: int, frm: date, to: date, interval: str) -> list[dict]:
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
    exp_dt = datetime(expiry.year, expiry.month, expiry.day, 15, 30, 0)
    secs = max((exp_dt - candle_dt).total_seconds(), 3600.0)
    return secs / (365.0 * 24.0 * 3600.0)


def _nearest(price: float, strikes: list[float]) -> float:
    return min(strikes, key=lambda s: abs(s - price))


# ── Public API ────────────────────────────────────────────────────────────────

def get_job(key: str) -> IvAdhocJob | None:
    with _lock:
        return _jobs.get(key)


def start_job(symbol: str, days: int | None = None, strikes_half: int | None = None) -> IvAdhocJob:
    """Enqueue an ad-hoc IV fetch. Returns immediately; poll status via get_job."""
    sym = (symbol or "").strip().upper()
    if not sym or not sym.isalnum():
        raise ValueError("symbol must be alphanumeric (e.g. RELIANCE, SWIGGY)")

    days = max(3, min(days or DEFAULT_DAYS, MAX_DAYS))
    strikes_half = max(1, min(strikes_half or DEFAULT_STRIKES_HALF, MAX_STRIKES_HALF))
    key = _job_key(sym, days, strikes_half)

    with _lock:
        existing = _jobs.get(key)
        if existing:
            if existing.status in ("pending", "running"):
                return existing
            if existing.status == "ok" and existing.finished_at:
                age = (datetime.utcnow() - existing.finished_at).total_seconds()
                if age < CACHE_TTL_S and existing.png_path and existing.png_path.exists():
                    return existing
        job = IvAdhocJob(key=key, symbol=sym, days=days, strikes_half=strikes_half)
        _jobs[key] = job

    _worker.submit(_run, job)
    return job


# ── Fetch / plot pipeline ─────────────────────────────────────────────────────

def _run(job: IvAdhocJob) -> None:
    try:
        job.status = "running"
        job.progress = "resolving symbol"
        log.info("[%s] adhoc IV run start (days=%d, strikes=±%d)",
                 job.symbol, job.days, job.strikes_half)

        today = date.today()
        frm = today - timedelta(days=job.days)
        settings = get_settings()
        r_free = settings.RISK_FREE_RATE

        nfo, nse = _instruments()

        # Resolve equity token — some F&O names have quirky spellings; fall
        # back to tradingsymbol match if strict segment match fails.
        eq_matches = [
            r for r in nse
            if r["tradingsymbol"] == job.symbol and r["segment"] == "NSE"
        ]
        if not eq_matches:
            raise ValueError(f"equity {job.symbol} not found on NSE (may not be F&O eligible)")
        eq = eq_matches[0]

        options = [
            r for r in nfo
            if r["name"] == job.symbol
            and r["instrument_type"] in ("CE", "PE")
            and r["expiry"] is not None
        ]
        if not options:
            raise ValueError(f"no F&O option contracts for {job.symbol}")

        expiries = sorted({r["expiry"] for r in options if r["expiry"] >= today})
        if not expiries:
            raise ValueError(f"no live expiries for {job.symbol}")
        target_expiry = expiries[0]

        chain = [r for r in options if r["expiry"] == target_expiry]
        all_strikes = sorted({r["strike"] for r in chain if r["strike"]})
        if not all_strikes:
            raise ValueError(f"chain for {job.symbol} {target_expiry} has no strikes")

        # ── Kite session + spot LTP for ATM discovery ────────────────────────
        job.progress = "fetching spot LTP"
        try:
            kite = get_session_manager().get_kite()
        except TokenStaleError as exc:
            raise RuntimeError(f"Kite session stale: {exc}") from exc

        ltp = kite.ltp([f"NSE:{job.symbol}"])
        spot_now = float(ltp[f"NSE:{job.symbol}"]["last_price"])

        atm = _nearest(spot_now, all_strikes)
        idx = all_strikes.index(atm)
        lo = max(0, idx - job.strikes_half)
        hi = min(len(all_strikes) - 1, idx + job.strikes_half)
        chosen = all_strikes[lo:hi + 1]
        log.info("[%s] spot=%.2f expiry=%s ATM=%.1f strikes=%s",
                 job.symbol, spot_now, target_expiry, atm, chosen)

        # ── Fetch equity 5-min ────────────────────────────────────────────────
        job.progress = "fetching equity OHLC"
        eq_bars = _fetch_ohlc(kite, eq["instrument_token"], frm, today, "5minute")
        spot_by_ts = {b["date"]: float(b["close"]) for b in eq_bars}

        # ── Fetch options 5-min ───────────────────────────────────────────────
        option_prices: dict[tuple[float, str], dict[datetime, float]] = {}
        for i, K in enumerate(chosen, 1):
            for typ in ("CE", "PE"):
                match = [r for r in chain if r["strike"] == K and r["instrument_type"] == typ]
                if not match:
                    continue
                rec = match[0]
                job.progress = f"fetching option OHLC {i}/{len(chosen)} ({rec['tradingsymbol']})"
                bars = _fetch_ohlc(kite, rec["instrument_token"], frm, today, "5minute")
                option_prices[(K, typ)] = {
                    b["date"]: float(b["close"]) for b in bars if b.get("close")
                }

        # ── Solve BSM IV per candle ───────────────────────────────────────────
        job.progress = "solving IV"
        rows: list[dict] = []
        for ts, spot in sorted(spot_by_ts.items()):
            dt = ts.replace(tzinfo=None) if ts.tzinfo else ts
            K = _nearest(spot, chosen)
            t = _year_frac(dt, target_expiry)
            ce = option_prices.get((K, "CE"), {}).get(ts)
            pe = option_prices.get((K, "PE"), {}).get(ts)

            iv_c = implied_volatility_bsm(ce, spot, K, t, r_free, 0.0, "c") if ce else None
            iv_p = implied_volatility_bsm(pe, spot, K, t, r_free, 0.0, "p") if pe else None

            iv_c = iv_c if (iv_c is not None and IV_LO < iv_c < IV_HI) else None
            iv_p = iv_p if (iv_p is not None and IV_LO < iv_p < IV_HI) else None
            live = [v for v in (iv_c, iv_p) if v is not None]
            iv_m = statistics.mean(live) if live else None

            rows.append({
                "ts": dt, "spot": spot, "K": K,
                "ce": ce, "pe": pe,
                "iv_ce": iv_c, "iv_pe": iv_p, "iv_mean": iv_m,
                "t_years": t,
            })

        # ── Persist CSV + PNG ─────────────────────────────────────────────────
        PLOT_DIR.mkdir(parents=True, exist_ok=True)
        stem = f"{job.symbol}_{job.days}d"
        csv_path = PLOT_DIR / f"{stem}.csv"
        png_path = PLOT_DIR / f"{stem}.png"

        with csv_path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ts", "spot", "atm_strike",
                        "ce_price", "pe_price", "iv_ce", "iv_pe", "iv_mean", "t_years"])
            for r in rows:
                w.writerow([
                    r["ts"].isoformat(),
                    round(r["spot"], 2),
                    r["K"],
                    r["ce"], r["pe"],
                    round(r["iv_ce"], 4) if r["iv_ce"] is not None else "",
                    round(r["iv_pe"], 4) if r["iv_pe"] is not None else "",
                    round(r["iv_mean"], 4) if r["iv_mean"] is not None else "",
                    round(r["t_years"], 5),
                ])

        job.progress = "rendering plot"
        _plot(rows, job.symbol, target_expiry, r_free, job.days, png_path)

        ivs = [r["iv_mean"] for r in rows if r["iv_mean"] is not None]
        stats = {
            "expiry":     target_expiry.isoformat(),
            "spot_now":   round(spot_now, 2),
            "atm_strike": atm,
            "strikes":    chosen,
            "n_candles":  len(rows),
            "n_iv":       len(ivs),
        }
        if ivs:
            q = statistics.quantiles(ivs, n=4) if len(ivs) >= 4 else [0.0, 0.0, 0.0]
            # py_vollib returns numpy scalars that json.dumps can't serialise;
            # cast to plain Python float here so /status.json stays a clean 200.
            stats.update({
                "iv_min_pct":    round(float(min(ivs)) * 100, 2),
                "iv_p25_pct":    round(float(q[0]) * 100, 2),
                "iv_median_pct": round(float(statistics.median(ivs)) * 100, 2),
                "iv_p75_pct":    round(float(q[2]) * 100, 2),
                "iv_max_pct":    round(float(max(ivs)) * 100, 2),
            })

        job.stats = stats
        job.png_path = png_path
        job.csv_path = csv_path
        job.status = "ok"
        job.progress = "done"
        log.info("[%s] adhoc IV done — %d candles, IV median %.1f%%",
                 job.symbol, stats["n_candles"], stats.get("iv_median_pct", -1))

    except Exception as exc:
        log.exception("[%s] adhoc IV failed", job.symbol)
        job.status = "error"
        job.error = str(exc)
        job.progress = "failed"
    finally:
        job.finished_at = datetime.utcnow()


def _plot(rows: list[dict], symbol: str, expiry: date,
          r_free: float, days: int, out: Path) -> None:
    ts_all   = [r["ts"] for r in rows]
    spot_all = [r["spot"] for r in rows]

    def _series(key: str) -> tuple[list, list]:
        xs, ys = [], []
        for r in rows:
            v = r[key]
            if v is not None:
                xs.append(r["ts"])
                ys.append(v * 100.0)
        return xs, ys

    ce_x, ce_y = _series("iv_ce")
    pe_x, pe_y = _series("iv_pe")
    mn_x, mn_y = _series("iv_mean")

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

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(11, 7), sharex=True,
        gridspec_kw={"height_ratios": [1, 1.6]},
    )
    ax1.plot(ts_all, spot_all, color="#1f77b4", linewidth=1.1, label=f"{symbol} spot")
    ax1.set_ylabel("Spot ₹")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper left", fontsize=9)
    ax1.set_title(
        f"{symbol} — 5-min dynamic-ATM implied vol  "
        f"(expiry {expiry.isoformat()}, r={r_free:.3f}, window {days}d)"
    )

    ax2.plot(ce_x, ce_y, color="#2ca02c", linewidth=0.6, alpha=0.5, label="ATM CE IV")
    ax2.plot(pe_x, pe_y, color="#d62728", linewidth=0.6, alpha=0.5, label="ATM PE IV")
    ax2.plot(mn_x, mn_y, color="#7f7f7f", linewidth=0.5, alpha=0.4, label="mean IV (raw)")
    ax2.plot(smn_x, smn_y, color="black", linewidth=1.6, label="mean IV (1h median)")
    ax2.set_ylabel("Implied vol (%, ann.)")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="upper left", fontsize=9)

    ax2.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, days // 12)))
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(out, dpi=140)
    plt.close(fig)
