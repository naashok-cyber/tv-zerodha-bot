"""Backtest: buy long-vol overlay when book IV drops 1pt from day's high and day M2M > 0;
exit when IV rises 1pt from entry. Flat at day end."""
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

# current short book (approximated as static over the week)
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

inst = kite.instruments("MCX")
by_sym = {i["tradingsymbol"]: i for i in inst}


def token(sym):
    i = by_sym.get(sym)
    return i["instrument_token"] if i else None


def hist(sym, frm, to, interval="30minute"):
    t = token(sym)
    if not t:
        return []
    try:
        return kite.historical_data(t, frm, to, interval)
    except Exception as e:
        print(f"  ! hist fail {sym}: {e}")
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
print(f"fut bars: {len(fut_bars)}")

leg_bars = {}
for sym, cp, K, qty in SHORTS:
    bars = hist(sym, frm, to)
    leg_bars[sym] = {b["date"].astimezone(IST): b["close"] for b in bars}
    print(f"  {sym}: {len(bars)} bars")

# candidate overlay strikes (long straddle at ATM step 1000)
STEP = 1000


def nearest_strike(F):
    return int(round(F / STEP) * STEP)


# --- build 30-min book IV series ---
series = defaultdict(list)  # date -> [(ts, F, bookIV, leg_prices)]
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

for d in DAYS:
    s = series.get(d, [])
    if s:
        print(f"{d}  bars={len(s)}  IV {s[0][2]:.2f}% -> {s[-1][2]:.2f}%  hi={max(x[2] for x in s):.2f} lo={min(x[2] for x in s):.2f}")
    else:
        print(f"{d}  NO DATA")

# --- prev close per leg for M2M ---
all_ts = sorted(fut_bars)


def prev_close(sym, d):
    prev = [t for t in leg_bars[sym] if t.date() < d]
    if not prev:
        return None
    return leg_bars[sym][max(prev)]


print("\n" + "=" * 78)
print("BACKTEST: buy overlay on IV -1pt from day high (M2M>0), exit on IV +1pt")
print("=" * 78)

DROP = 1.0
RISE = 1.0
OVL_LOTS = 3

total = 0.0
rows = []
for d in DAYS:
    s = series.get(d)
    if not s:
        continue
    pc = {sym: prev_close(sym, d) for sym, _, _, _ in SHORTS}
    day_hi = -1e9
    pos = None  # (entry_ts, entry_iv, ce_sym, ce_px, pe_sym, pe_px)
    day_pnl = 0.0
    trades = 0
    for ts, F, iv, prices, T in s:
        day_hi = max(day_hi, iv)
        # day m2m of the short book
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
            if iv <= day_hi - DROP and m2m > 0:
                K = nearest_strike(F)
                ce = f"SILVERM26SEP{K}CE"
                pe = f"SILVERM26SEP{K}PE"
                # price the ATM straddle from the model at book IV (real bars often missing)
                cpx = bs76(F, K, T, iv / 100.0, "CE")
                ppx = bs76(F, K, T, iv / 100.0, "PE")
                pos = (ts, iv, K, cpx, ppx, F)
                print(f"  {ts:%m-%d %H:%M} BUY  {OVL_LOTS}x {K}CE+{K}PE @ {cpx:.0f}+{ppx:.0f}  "
                      f"IV={iv:.2f} (hi {day_hi:.2f})  m2m={m2m:+,.0f} F={F:.0f}")
        else:
            ets, eiv, K, cpx, ppx, eF = pos
            if iv >= eiv + RISE:
                ncpx = bs76(F, K, T, iv / 100.0, "CE")
                nppx = bs76(F, K, T, iv / 100.0, "PE")
                pnl = ((ncpx - cpx) + (nppx - ppx)) * OVL_LOTS * LOT
                day_pnl += pnl
                trades += 1
                print(f"  {ts:%m-%d %H:%M} EXIT +1pt  IV={iv:.2f}  P&L={pnl:+,.0f}  F={F:.0f}")
                pos = None
                day_hi = max(day_hi, iv)
    if pos is not None:
        ets, eiv, K, cpx, ppx, eF = pos
        ts, F, iv, prices, T = s[-1]
        ncpx = bs76(F, K, T, iv / 100.0, "CE")
        nppx = bs76(F, K, T, iv / 100.0, "PE")
        pnl = ((ncpx - cpx) + (nppx - ppx)) * OVL_LOTS * LOT
        day_pnl += pnl
        trades += 1
        print(f"  {ts:%m-%d %H:%M} EOD CLOSE  IV={iv:.2f}  P&L={pnl:+,.0f}  F={F:.0f}")
    total += day_pnl
    rows.append((d, trades, day_pnl))
    print(f"  --- {d} overlay P&L {day_pnl:+,.0f}  ({trades} trades)\n")

print("=" * 78)
for d, t, p in rows:
    print(f"{d}  trades={t}  P&L={p:+12,.0f}")
print(f"WEEK TOTAL (gross, no slippage): {total:+,.0f}")
