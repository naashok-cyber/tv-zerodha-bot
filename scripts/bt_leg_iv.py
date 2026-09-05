"""Per-leg entry IV vs current IV for the SILVERM short book.

Entry timestamps aren't in the bot DB (legs were entered manually), so we locate
the bar where each leg last traded at its average fill price and price IV there.
"""
import datetime as dt
import math

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
R = 0.065
OPT_EXPIRY = dt.date(2026, 9, 25)
FUT = "SILVERM26NOVFUT"
LOT = settings.MCX_LOT_UNITS["SILVERM"]

BOOK = [
    ("SILVERM26SEP236000CE", "CE", 236000, -3, 9229.33),
    ("SILVERM26SEP240000CE", "CE", 240000, -2, 8219.25),
    ("SILVERM26SEP244000CE", "CE", 244000, -2, 7957.00),
    ("SILVERM26SEP244000PE", "PE", 244000, -2, 8600.00),
    ("SILVERM26SEP245000PE", "PE", 245000, -5, 8811.60),
    ("SILVERM26SEP235000PE", "PE", 235000, +5, 5277.00),
    ("SILVERM26SEP240000PE", "PE", 240000, +1, 7634.50),
    ("SILVERM26SEP250000CE", "CE", 250000, +6, 4000.00),
]

inst = kite.instruments("MCX")
by_sym = {i["tradingsymbol"]: i for i in inst}


def bs76(F, K, T, s, cp):
    if T <= 0 or s <= 0:
        return max(0.0, (F - K) if cp == "CE" else (K - F))
    d1 = (math.log(F / K) + 0.5 * s * s * T) / (s * math.sqrt(T))
    d2 = d1 - s * math.sqrt(T)
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    df = math.exp(-R * T)
    return df * (F * N(d1) - K * N(d2)) if cp == "CE" else df * (K * N(-d2) - F * N(-d1))


def iv(price, F, K, T, cp):
    lo, hi = 0.01, 3.0
    for _ in range(90):
        m = (lo + hi) / 2
        if bs76(F, K, T, m, cp) > price:
            hi = m
        else:
            lo = m
    v = (lo + hi) / 2
    return None if v < 0.02 or v > 2.5 else v


def delta76(F, K, T, s, cp):
    if T <= 0 or s <= 0:
        return 1.0 if (cp == "CE" and F > K) else (-1.0 if cp == "PE" and F < K else 0.0)
    d1 = (math.log(F / K) + 0.5 * s * s * T) / (s * math.sqrt(T))
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    df = math.exp(-R * T)
    return df * N(d1) if cp == "CE" else -df * N(-d1)


def tte(ts):
    return max((dt.datetime.combine(OPT_EXPIRY, dt.time(23, 30), IST) - ts).total_seconds()
               / (365 * 86400), 1e-6)


frm = dt.datetime(2026, 8, 10, 9, 0, tzinfo=IST)
to = dt.datetime(2026, 9, 5, 0, 0, tzinfo=IST)


def hist(sym, interval="60minute"):
    i = by_sym.get(sym)
    if not i:
        return []
    try:
        return kite.historical_data(i["instrument_token"], frm, to, interval)
    except Exception as e:
        print(f"  ! {sym}: {e}")
        return []


fut = {b["date"].astimezone(IST): b["close"] for b in hist(FUT)}
ltp = kite.ltp([f"MCX:{s}" for s, *_ in BOOK] + [f"MCX:{FUT}"])
F_now = ltp[f"MCX:{FUT}"]["last_price"]
now = dt.datetime.now(IST)
T_now = tte(now)

print(f"F now = {F_now:,.0f}   {now:%Y-%m-%d %H:%M} IST   T = {T_now*365:.1f} days\n")
print(f"{'leg':<24} {'qty':>4} {'fill px':>9} {'entry@':<12} {'F@entry':>9} "
      f"{'entryIV':>8} {'nowIV':>7} {'Δvol':>7} {'vega P&L':>11}")
print("-" * 106)

rows = []
for sym, cp, K, qty, fill in BOOK:
    bars = hist(sym)
    # locate the bar whose range brackets the average fill price (latest such bar)
    match = None
    for b in bars:
        t = b["date"].astimezone(IST)
        if b["low"] <= fill <= b["high"] and t in fut:
            match = (t, fut[t])
    if match is None:
        # fall back to closest close
        best = None
        for b in bars:
            t = b["date"].astimezone(IST)
            if t not in fut:
                continue
            d = abs(b["close"] - fill)
            if best is None or d < best[0]:
                best = (d, t, fut[t])
        match = (best[1], best[2]) if best else None
    if match is None:
        print(f"{sym:<24} {qty:>4}  no history")
        continue
    t_e, F_e = match
    iv_e = iv(fill, F_e, K, tte(t_e), cp)
    px_now = ltp[f"MCX:{sym}"]["last_price"]
    iv_n = iv(px_now, F_now, K, T_now, cp)
    if iv_e is None or iv_n is None:
        print(f"{sym:<24} {qty:>4}  IV solve failed")
        continue
    d1 = (math.log(F_now / K) + 0.5 * iv_n ** 2 * T_now) / (iv_n * math.sqrt(T_now))
    npdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    vega = math.exp(-R * T_now) * F_now * npdf * math.sqrt(T_now) / 100.0
    dvol = (iv_n - iv_e) * 100
    vega_pnl = -qty * vega * dvol * LOT if qty < 0 else qty * vega * dvol * LOT
    vega_pnl = qty * vega * dvol * LOT
    print(f"{sym:<24} {qty:>4} {fill:>9.0f} {t_e:%m-%d %H:%M}  {F_e:>9.0f} "
          f"{iv_e*100:>7.2f}% {iv_n*100:>6.2f}% {dvol:>+6.2f}pp {vega_pnl:>+11,.0f}")
    rows.append((sym, cp, K, qty, iv_e * 100, iv_n * 100, dvol, vega_pnl, vega))

print("-" * 106)
shorts = [r for r in rows if r[3] < 0]
print(f"\nShorts only — vega P&L total: {sum(r[7] for r in shorts):+,.0f}")
ce = [r for r in shorts if r[1] == "CE"]
pe = [r for r in shorts if r[1] == "PE"]
if ce:
    w = sum(abs(r[3]) for r in ce)
    print(f"  CE legs ({sum(abs(r[3]) for r in ce)} lots): avg entry IV "
          f"{sum(r[4]*abs(r[3]) for r in ce)/w:.2f}%  -> now {sum(r[5]*abs(r[3]) for r in ce)/w:.2f}%")
if pe:
    w = sum(abs(r[3]) for r in pe)
    print(f"  PE legs ({sum(abs(r[3]) for r in pe)} lots): avg entry IV "
          f"{sum(r[4]*abs(r[3]) for r in pe)/w:.2f}%  -> now {sum(r[5]*abs(r[3]) for r in pe)/w:.2f}%")

# current skew snapshot
print("\nCurrent IV skew across strikes (live quotes):")
strikes = [232000, 234000, 236000, 238000, 240000, 242000, 244000, 246000, 248000, 250000]
syms = []
for K in strikes:
    for cp in ("CE", "PE"):
        s = f"SILVERM26SEP{K}{cp}"
        if s in by_sym:
            syms.append((s, cp, K))
q = kite.ltp([f"MCX:{s}" for s, _, _ in syms])
for s, cp, K in syms:
    p = q.get(f"MCX:{s}", {}).get("last_price")
    if not p:
        continue
    v = iv(p, F_now, K, T_now, cp)
    dl = delta76(F_now, K, T_now, v, cp) if v else 0
    if v:
        print(f"  {K} {cp}  px={p:>8.1f}  IV={v*100:>6.2f}%  Δ={dl:+.2f}")
