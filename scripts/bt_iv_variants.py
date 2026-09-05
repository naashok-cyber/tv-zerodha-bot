"""Variant sweep for the IV-drop overlay backtest."""
import datetime as dt
import math
from collections import defaultdict

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
LOT = settings.MCX_LOT_UNITS["SILVERM"]
R = 0.065

SHORTS = [
    ("SILVERM26SEP236000CE", "CE", 236000, -3),
    ("SILVERM26SEP240000CE", "CE", 240000, -2),
    ("SILVERM26SEP244000CE", "CE", 244000, -2),
    ("SILVERM26SEP244000PE", "PE", 244000, -2),
    ("SILVERM26SEP245000PE", "PE", 245000, -5),
]
FUT = "SILVERM26NOVFUT"
OPT_EXPIRY = dt.date(2026, 9, 25)
DAYS = [dt.date(2026, 8, 31), dt.date(2026, 9, 1), dt.date(2026, 9, 2),
        dt.date(2026, 9, 3), dt.date(2026, 9, 4)]
STEP = 1000

inst = kite.instruments("MCX")
by_sym = {i["tradingsymbol"]: i for i in inst}


def hist(sym, frm, to, interval="30minute"):
    i = by_sym.get(sym)
    if not i:
        return []
    try:
        return kite.historical_data(i["instrument_token"], frm, to, interval)
    except Exception:
        return []


def bs76(F, K, T, sigma, cp):
    if T <= 0 or sigma <= 0 or F <= 0:
        return max(0.0, (F - K) if cp == "CE" else (K - F))
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    df = math.exp(-R * T)
    if cp == "CE":
        return df * (F * N(d1) - K * N(d2))
    return df * (K * N(-d2) - F * N(-d1))


def vega76(F, K, T, sigma):
    if T <= 0 or sigma <= 0:
        return 0.0
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    npdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    return math.exp(-R * T) * F * npdf * math.sqrt(T)


def iv76(price, F, K, T, cp):
    lo, hi = 0.01, 3.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs76(F, K, T, mid, cp) > price:
            hi = mid
        else:
            lo = mid
    v = (lo + hi) / 2
    return None if v < 0.02 or v > 2.5 else v


frm = dt.datetime(2026, 8, 28, 9, 0, tzinfo=IST)
to = dt.datetime(2026, 9, 5, 0, 0, tzinfo=IST)
fut_bars = {b["date"].astimezone(IST): b["close"] for b in hist(FUT, frm, to)}
leg_bars = {s: {b["date"].astimezone(IST): b["close"] for b in hist(s, frm, to)} for s, _, _, _ in SHORTS}

series = defaultdict(list)
for ts in sorted(fut_bars):
    d = ts.date()
    if d not in DAYS:
        continue
    F = fut_bars[ts]
    T = max((dt.datetime.combine(OPT_EXPIRY, dt.time(23, 30), IST) - ts).total_seconds() / (365 * 86400), 1e-6)
    num = den = 0.0
    prices = {}
    for sym, cp, K, qty in SHORTS:
        p = leg_bars[sym].get(ts)
        if p is None:
            continue
        prices[sym] = p
        v = iv76(p, F, K, T, cp)
        if v is None:
            continue
        vg = vega76(F, K, T, v) * abs(qty)
        num += v * vg
        den += vg
    if den <= 0 or len(prices) < 3:
        continue
    series[d].append((ts, F, num / den * 100.0, dict(prices), T))


def prev_close(sym, d):
    prev = [t for t in leg_bars[sym] if t.date() < d]
    return leg_bars[sym][max(prev)] if prev else None


def run(drop=1.0, rise=1.0, lots=3, m2m_gate=True, slip_pct=0.0, stop_pt=None,
        eod_close=True, win=None, hi_from_open=True, label=""):
    total = 0.0
    ntr = 0
    per_day = {}
    for d in DAYS:
        s = series.get(d)
        if not s:
            continue
        pc = {sym: prev_close(sym, d) for sym, _, _, _ in SHORTS}
        day_hi = -1e9
        pos = None
        day_pnl = 0.0
        last_bar = None
        for ts, F, iv, prices, T in s:
            in_win = win is None or (win[0] <= ts.hour + ts.minute / 60.0 <= win[1])
            if win is not None and not in_win and pos is None and not hi_from_open:
                continue
            day_hi = max(day_hi, iv)
            if win is not None and in_win:
                last_bar = (ts, F, iv, prices, T)
            m2m = 0.0
            ok = True
            for sym, cp, K, qty in SHORTS:
                if pc[sym] is None or sym not in prices:
                    ok = False
                    break
                m2m += qty * (prices[sym] - pc[sym]) * LOT
            if not ok:
                continue
            if pos is None:
                if in_win and iv <= day_hi - drop and (m2m > 0 or not m2m_gate):
                    K = int(round(F / STEP) * STEP)
                    cpx = bs76(F, K, T, iv / 100.0, "CE")
                    ppx = bs76(F, K, T, iv / 100.0, "PE")
                    pos = (iv, K, cpx, ppx)
            else:
                eiv, K, cpx, ppx = pos
                hit_target = iv >= eiv + rise
                hit_stop = stop_pt is not None and iv <= eiv - stop_pt
                if hit_target or hit_stop or not in_win:
                    ncpx = bs76(F, K, T, iv / 100.0, "CE")
                    nppx = bs76(F, K, T, iv / 100.0, "PE")
                    gross = ((ncpx - cpx) + (nppx - ppx)) * lots * LOT
                    cost = (cpx + ppx + ncpx + nppx) * slip_pct / 100.0 * lots * LOT
                    day_pnl += gross - cost
                    ntr += 1
                    pos = None
                    day_hi = max(day_hi, iv)
        if pos is not None and eod_close:
            eiv, K, cpx, ppx = pos
            ts, F, iv, prices, T = last_bar if (win is not None and last_bar) else s[-1]
            ncpx = bs76(F, K, T, iv / 100.0, "CE")
            nppx = bs76(F, K, T, iv / 100.0, "PE")
            gross = ((ncpx - cpx) + (nppx - ppx)) * lots * LOT
            cost = (cpx + ppx + ncpx + nppx) * slip_pct / 100.0 * lots * LOT
            day_pnl += gross - cost
            ntr += 1
        per_day[d] = day_pnl
        total += day_pnl
    print(f"{label:<52} total={total:+11,.0f}  trades={ntr}  " +
          " ".join(f"{d:%d}:{v:+,.0f}" for d, v in per_day.items()))
    return total


W = (17.0, 21.0)
print("WINDOWED SWEEP  17:00–21:00 IST  (3-lot long ATM straddle, SILVERM, Aug31–Sep4)")
print("-" * 118)
run(win=W, label="A. As specified (drop1 / rise1 / M2M>0 / no slip)")
run(win=W, slip_pct=1.0, label="B. Same + 1% slippage per leg per side")
run(win=W, m2m_gate=False, label="C. Drop the M2M>0 gate")
run(win=W, m2m_gate=False, slip_pct=1.0, label="D. No M2M gate + 1% slippage")
run(win=W, hi_from_open=False, label="E. Day-high measured inside window only")
run(win=W, hi_from_open=False, m2m_gate=False, label="F. Window-high + no M2M gate")
run(win=W, drop=1.5, label="G. Deeper entry: drop 1.5pt")
run(win=W, drop=2.0, label="H. Deeper entry: drop 2.0pt")
run(win=W, rise=0.5, label="I. Faster exit: rise 0.5pt")
run(win=W, stop_pt=1.0, label="J. IV stop at -1pt from entry")
run(win=W, m2m_gate=False, rise=0.5, stop_pt=0.75, label="K. No gate / rise0.5 / stop0.75")
run(win=W, m2m_gate=False, rise=0.5, stop_pt=0.75, slip_pct=1.0, label="L. K + 1% slippage")
print()
print("Slippage sensitivity on the best gross-positive variant (K):")
for sp in (0.0, 0.1, 0.25, 0.5, 1.0):
    run(win=W, m2m_gate=False, rise=0.5, stop_pt=0.75, slip_pct=sp, label=f"   K @ {sp:.2f}% per leg per side")
print()
print("Reference — full session 09:00–23:00")
print("-" * 118)
run(label="   Full-day, as specified")
run(slip_pct=1.0, label="   Full-day + 1% slippage")
print("-" * 118)
print("\nPer-bar detail, 2026-09-04 (crash day):")
d = dt.date(2026, 9, 4)
pc = {sym: prev_close(sym, d) for sym, _, _, _ in SHORTS}
hi = -1e9
for ts, F, iv, prices, T in series[d]:
    hi = max(hi, iv)
    m2m = sum(q * (prices[s] - pc[s]) * LOT for s, _, _, q in SHORTS if s in prices and pc[s])
    print(f"  {ts:%H:%M}  F={F:>8.0f}  IV={iv:6.2f}  hi={hi:6.2f}  drop={hi-iv:5.2f}  m2m={m2m:+10,.0f}")
