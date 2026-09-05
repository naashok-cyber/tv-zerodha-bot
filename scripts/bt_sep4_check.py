"""Audit the Sep 4 SILVERM crash against the reversion study's event detector."""
import datetime as dt
import math
import statistics as st

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

c = sorted((i for i in kite.instruments("MCX")
            if i["instrument_type"] == "FUT" and i["name"] == "SILVERM" and i["expiry"]),
           key=lambda x: x["expiry"])[0]

bars = kite.historical_data(c["instrument_token"],
                            dt.datetime(2026, 9, 4, 9, 0, tzinfo=IST),
                            dt.datetime(2026, 9, 4, 23, 59, tzinfo=IST), "5minute")
print("SILVERM 2026-09-04, 5-min bars 17:00 onward")
print(f"{'time':<8} {'open':>9} {'high':>9} {'low':>9} {'close':>9} {'vol':>8}")
print("-" * 60)
sel = [b for b in bars if b["date"].astimezone(IST).hour >= 17]
for b in sel:
    t = b["date"].astimezone(IST)
    print(f"{t:%H:%M}    {b['open']:>9,.0f} {b['high']:>9,.0f} {b['low']:>9,.0f} "
          f"{b['close']:>9,.0f} {b.get('volume', 0):>8,}")

day_high = max(b["high"] for b in bars)
day_low = min(b["low"] for b in bars)
close = bars[-1]["close"]
pre = [b for b in bars if b["date"].astimezone(IST).hour < 18][-1]["close"]
print("-" * 60)
print(f"session high      {day_high:>10,.0f}")
print(f"session low       {day_low:>10,.0f}")
print(f"pre-crash (17:55) {pre:>10,.0f}")
print(f"session close     {close:>10,.0f}")
print()
print(f"  low -> close recovery      {close - day_low:>+10,.0f}")
print(f"  pre-crash -> close net     {close - pre:>+10,.0f}")
print(f"  pre-crash -> low           {day_low - pre:>+10,.0f}")

# --- what the detector saw ---
print("\n" + "=" * 78)
print("What the reversion study recorded for this day")
print("=" * 78)

# rebuild the same sigma the study used, from 360 days of 5-min data
allb = {}
end = dt.datetime.now(IST)
days = 360
while days > 0:
    chunk = min(days, 45)
    start = end - dt.timedelta(days=chunk)
    try:
        for b in kite.historical_data(c["instrument_token"], start, end, "5minute"):
            allb[b["date"].astimezone(IST)] = b["close"]
    except Exception:
        break
    days -= chunk
    end = start - dt.timedelta(minutes=5)

ts = sorted(allb)
px = [allb[t] for t in ts]
moves = [px[i] - px[i - 2] for i in range(2, len(px))
         if (ts[i] - ts[i - 2]).total_seconds() <= 660]
sig = st.pstdev(moves)
print(f"10-min 1-sigma = {sig:,.0f} pts   (3s={3*sig:,.0f}  5s={5*sig:,.0f}  10s={10*sig:,.0f})")
print()

n = len(px)
print(f"{'anchor time':<16} {'10-min move':>12} {'sigma':>7} {'anchor px':>10} "
      f"{'+2h':>9} {'+4h':>9} {'to close':>10}")
print("-" * 82)
for i in range(2, n):
    t = ts[i]
    if t.date() != dt.date(2026, 9, 4):
        continue
    if (t - ts[i - 2]).total_seconds() > 660:
        continue
    mv = px[i] - px[i - 2]
    if abs(mv) < 3 * sig:
        continue
    def fwd(h):
        j = i + h
        if j >= n or (ts[j] - t).total_seconds() > h * 300 + 3600:
            return None
        d = px[j] - px[i]
        return -d if mv > 0 else d      # +ve = reverted
    f2, f4 = fwd(24), fwd(48)
    toclose = close - px[i]
    toclose = -toclose if mv > 0 else toclose
    print(f"{t:%H:%M}            {mv:>+12,.0f} {mv/sig:>6.1f}s {px[i]:>10,.0f} "
          f"{(f'{f2:+,.0f}' if f2 is not None else 'n/a'):>9} "
          f"{(f'{f4:+,.0f}' if f4 is not None else 'n/a'):>9} {toclose:>+10,.0f}")

# --- how clustered are the 10-sigma events? ---
print("\n" + "=" * 78)
print("Independence check: are the 10-sigma events spread out or clustered?")
print("=" * 78)
last = None
ev = []
for i in range(2, n):
    if (ts[i] - ts[i - 2]).total_seconds() > 660:
        continue
    mv = px[i] - px[i - 2]
    if abs(mv) < 10 * sig:
        continue
    if last and (ts[i] - last).total_seconds() < 3600:
        continue
    last = ts[i]
    ev.append((ts[i], mv))
from collections import Counter
cnt = Counter(t.date() for t, _ in ev)
print(f"{len(ev)} events on {len(cnt)} distinct dates")
for d, k in sorted(cnt.items()):
    marks = " ".join(f"{t:%H:%M}({mv:+,.0f})" for t, mv in ev if t.date() == d)
    print(f"  {d}  x{k}  {marks}")
