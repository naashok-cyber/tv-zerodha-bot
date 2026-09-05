"""Realized vs implied vol and IV rank for the MCX books we sell premium on."""
import datetime as dt
import math
import statistics as st

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

FUTS = {"SILVERM": "SILVERM26NOVFUT", "GOLDM": "GOLDM26OCTFUT",
        "CRUDEOILM": "CRUDEOILM26SEPFUT", "NATURALGAS": "NATURALGAS26SEPFUT"}

inst = kite.instruments("MCX")
by_sym = {i["tradingsymbol"]: i for i in inst}
# resolve front-month for each root
for root in list(FUTS):
    cands = sorted((i for i in inst
                    if i["instrument_type"] == "FUT" and i["name"] == root and i["expiry"]),
                   key=lambda x: x["expiry"])
    if cands:
        FUTS[root] = cands[0]["tradingsymbol"]

to = dt.datetime.now(IST)
frm = to - dt.timedelta(days=120)

print(f"{'book':<12} {'future':<20} {'RV10':>7} {'RV20':>7} {'RV60':>7} "
      f"{'ATR%20':>8}  regime")
print("-" * 78)
rv_out = {}
for root, sym in FUTS.items():
    i = by_sym.get(sym)
    if not i:
        print(f"{root:<12} {sym:<20}  not found")
        continue
    bars = kite.historical_data(i["instrument_token"], frm, to, "day")
    if len(bars) < 25:
        print(f"{root:<12} {sym:<20}  only {len(bars)} bars")
        continue
    closes = [b["close"] for b in bars]
    rets = [math.log(closes[k] / closes[k - 1]) for k in range(1, len(closes))]

    def rv(n):
        w = rets[-n:]
        return st.pstdev(w) * math.sqrt(252) * 100 if len(w) >= 5 else float("nan")

    trs = []
    for k in range(1, len(bars)):
        h, l, pc = bars[k]["high"], bars[k]["low"], bars[k - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)) / pc * 100)
    atr = sum(trs[-20:]) / 20
    rv_out[root] = (rv(10), rv(20), rv(60))
    r10, r20, r60 = rv_out[root]
    regime = "EXPANDING" if r10 > r20 * 1.15 else ("CONTRACTING" if r10 < r20 * 0.85 else "stable")
    print(f"{root:<12} {sym:<20} {r10:>6.1f}% {r20:>6.1f}% {r60:>6.1f}% {atr:>7.2f}%  {regime}")

print()
print("SILVERM: implied vs realized  (the variance risk premium you are collecting)")
print("-" * 78)
IV_NOW = 34.0  # book IV from the vega-weighted series
r10, r20, r60 = rv_out.get("SILVERM", (float("nan"),) * 3)
for lbl, r in (("10-day", r10), ("20-day", r20), ("60-day", r60)):
    edge = IV_NOW - r
    print(f"  IV {IV_NOW:.1f}%  vs  RV {lbl} {r:5.1f}%   ->  premium {edge:+5.1f}pp  "
          f"({'SELLING IS PAID' if edge > 3 else 'THIN / NEGATIVE EDGE'})")

print()
print("Daily move needed to break even on a 3-lot ATM straddle (SILVERM):")
i = by_sym[FUTS["SILVERM"]]
F = kite.ltp([f"MCX:{FUTS['SILVERM']}"])[f"MCX:{FUTS['SILVERM']}"]["last_price"]
for iv_pct in (30, 34, 38):
    daily = F * (iv_pct / 100) / math.sqrt(252)
    print(f"  at IV {iv_pct}%  1-sigma daily move = {daily:,.0f} pts  ({daily/F*100:.2f}%)")
print(f"  actual 20-day realized daily move = {F*(r20/100)/math.sqrt(252):,.0f} pts")
