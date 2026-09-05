"""Historical realized volatility by calendar month for the MCX books we trade.

RV(n) = stdev of the last n daily log returns, annualised (x sqrt(252)).
Uses Kite's continuous=True futures series to stitch across contract rollovers.
"""
import datetime as dt
import math
import statistics as st
from collections import defaultdict

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

ROOTS = ["NATURALGAS", "SILVERM", "GOLDM", "CRUDEOILM"]
YEARS_BACK = 6

inst = kite.instruments("MCX")


def front_token(root):
    c = sorted((i for i in inst
                if i["instrument_type"] == "FUT" and i["name"] == root and i["expiry"]),
               key=lambda x: x["expiry"])
    return (c[0]["instrument_token"], c[0]["tradingsymbol"]) if c else (None, None)


def fetch_continuous(token, years):
    """Kite caps daily requests at ~2000 days; walk back in chunks."""
    out = {}
    end = dt.datetime.now(IST)
    for _ in range(years):
        start = end - dt.timedelta(days=365)
        try:
            bars = kite.historical_data(token, start, end, "day", continuous=True)
        except Exception as e:
            print(f"    ! chunk {start:%Y-%m-%d}..{end:%Y-%m-%d}: {e}")
            bars = []
        for b in bars:
            out[b["date"].date()] = b["close"]
        if not bars:
            break
        end = start - dt.timedelta(days=1)
    return dict(sorted(out.items()))


print("Data availability (continuous front-month futures):")
print("-" * 84)
seriesmap = {}
for root in ROOTS:
    tok, sym = front_token(root)
    if not tok:
        print(f"  {root:<12} no live contract")
        continue
    s = fetch_continuous(tok, YEARS_BACK)
    seriesmap[root] = s
    if s:
        ks = list(s)
        print(f"  {root:<12} {sym:<22} {len(s):>5} daily bars   {ks[0]} -> {ks[-1]}")
    else:
        print(f"  {root:<12} {sym:<22} no data")

for root, s in seriesmap.items():
    if len(s) < 60:
        continue
    days = list(s)
    closes = [s[d] for d in days]
    rets = {}
    for k in range(1, len(days)):
        if closes[k - 1] > 0 and closes[k] > 0:
            rets[days[k]] = math.log(closes[k] / closes[k - 1])

    # --- RV by calendar month, pooled across years ---
    by_month = defaultdict(list)
    by_ym = defaultdict(list)
    for d, r in rets.items():
        by_month[d.month].append(r)
        by_ym[(d.year, d.month)].append(r)

    print()
    print("=" * 84)
    print(f"{root} — realised vol by calendar month (pooled over "
          f"{days[0].year}-{days[-1].year})")
    print("=" * 84)
    overall = st.pdev if False else st.pstdev(list(rets.values())) * math.sqrt(252) * 100
    names = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    print(f"{'month':<6} {'RV%':>7} {'vs avg':>8} {'obs':>5}  {'per-year RV':<40}")
    print("-" * 84)
    for m in range(1, 13):
        rr = by_month.get(m, [])
        if len(rr) < 10:
            print(f"{names[m]:<6} {'-':>7} {'-':>8} {len(rr):>5}")
            continue
        v = st.pstdev(rr) * math.sqrt(252) * 100
        ratio = v / overall
        yrs = sorted(y for (y, mm) in by_ym if mm == m)
        detail = " ".join(
            f"{y % 100:02d}:{st.pstdev(by_ym[(y, m)]) * math.sqrt(252) * 100:.0f}"
            for y in yrs if len(by_ym[(y, m)]) >= 8)
        bar = "#" * int(round(ratio * 20))
        print(f"{names[m]:<6} {v:>6.1f}% {ratio:>7.2f}x {len(rr):>5}  {detail:<40} {bar}")
    print("-" * 84)
    print(f"{'ALL':<6} {overall:>6.1f}%")

    # winter vs rest
    win = [r for d, r in rets.items() if d.month in (11, 12, 1, 2)]
    rest = [r for d, r in rets.items() if d.month not in (11, 12, 1, 2)]
    if len(win) > 20 and len(rest) > 20:
        wv = st.pstdev(win) * math.sqrt(252) * 100
        rv2 = st.pstdev(rest) * math.sqrt(252) * 100
        print(f"  Nov-Feb RV = {wv:.1f}%   Mar-Oct RV = {rv2:.1f}%   "
              f"ratio {wv/rv2:.2f}x")
