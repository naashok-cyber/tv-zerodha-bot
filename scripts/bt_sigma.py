"""Sigma table for the live books + how far outside sigma the recent shocks were."""
import datetime as dt
import math

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))

BARS_PER_DAY = 29  # MCX 09:00-23:30 in 30-min bars

BOOKS = [("SILVERM", "SILVERM26NOVFUT", 34.0, 20.5),
         ("GOLDM", "GOLDM26OCTFUT", 21.0, 20.5)]

inst = kite.instruments("MCX")
by_sym = {i["tradingsymbol"]: i for i in inst}
for root in ("SILVERM", "GOLDM"):
    c = sorted((i for i in inst if i["instrument_type"] == "FUT" and i["name"] == root
                and i["expiry"]), key=lambda x: x["expiry"])
    if c:
        for k, b in enumerate(BOOKS):
            if b[0] == root:
                BOOKS[k] = (root, c[0]["tradingsymbol"], b[2], b[3])

for root, fut, iv, dte in BOOKS:
    F = kite.ltp([f"MCX:{fut}"])[f"MCX:{fut}"]["last_price"]
    s_ann = F * iv / 100
    s_day = s_ann / math.sqrt(252)
    s_bar = s_day / math.sqrt(BARS_PER_DAY)
    s_exp = F * (iv / 100) * math.sqrt(dte / 365)
    print("=" * 74)
    print(f"{root}   F = {F:,.0f}   IV = {iv:.0f}%   {dte:.0f} days to expiry")
    print("=" * 74)
    print(f"{'horizon':<22} {'1-sigma':>12} {'2-sigma':>12} {'as % of F':>12}")
    print("-" * 74)
    for lbl, s in (("30-min bar", s_bar), ("1 day", s_day),
                   ("to expiry", s_exp), ("1 year", s_ann)):
        print(f"{lbl:<22} {s:>11,.0f} {2*s:>12,.0f} {s/F*100:>11.2f}%")
    print()
    print(f"{'strike at':<22} {'level':>12} {'delta':>8}  {'P(expire ITM)':>14}")
    print("-" * 74)
    for k in (1, 2, 3):
        up, dn = F + k * s_exp, F - k * s_exp
        T = dte / 365
        d1u = (math.log(F / up) + 0.5 * (iv / 100) ** 2 * T) / ((iv / 100) * math.sqrt(T))
        d1d = (math.log(F / dn) + 0.5 * (iv / 100) ** 2 * T) / ((iv / 100) * math.sqrt(T))
        print(f"{'+' + str(k) + ' sigma CE':<22} {up:>12,.0f} {N(d1u):>8.2f} {N(d1u-(iv/100)*math.sqrt(T))*100:>13.1f}%")
        print(f"{'-' + str(k) + ' sigma PE':<22} {dn:>12,.0f} {-N(-d1d):>8.2f} {N(-(d1d-(iv/100)*math.sqrt(T)))*100:>13.1f}%")
    print()

# the two shocks, in sigma
print("=" * 74)
print("Recent shocks measured in sigma")
print("=" * 74)
shocks = [("SILVERM 2026-09-04 18:00 bar", "SILVERM26NOVFUT", 4936, 34.0, "30min"),
          ("GOLDM 2026-08-27 intraday range", "GOLDM26OCTFUT", 4274, 21.0, "day")]
for lbl, fut, move, iv, horizon in shocks:
    try:
        F = kite.ltp([f"MCX:{fut}"])[f"MCX:{fut}"]["last_price"]
    except Exception:
        continue
    s_day = F * iv / 100 / math.sqrt(252)
    s = s_day / math.sqrt(BARS_PER_DAY) if horizon == "30min" else s_day
    k = move / s
    # normal-model frequency of a >= k sigma move
    p = 2 * (1 - N(k))
    per = (1 / p) if p > 0 else float("inf")
    unit = "bars" if horizon == "30min" else "days"
    yrs = per / (BARS_PER_DAY * 250) if horizon == "30min" else per / 250
    print(f"{lbl}")
    print(f"   move {move:,} pts   1-sigma {horizon} = {s:,.0f} pts   ->  {k:.1f} SIGMA")
    print(f"   normal model says: once every {per:,.0f} {unit}  (~{yrs:,.0f} years)")
