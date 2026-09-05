"""Two tests.

A) Fade a 10-sigma shock (enter opposite the move) at 10/15/30-min windows.
B) Hedge a short strangle to flat on an N-sigma breach, unwind when a window
   prints <= 1 sigma. Compare tail risk vs cost against no hedge.

Both report per-date breakdowns so regime clustering is visible.
"""
import datetime as dt
import math
import statistics as st
from collections import Counter, defaultdict

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
LOT = settings.MCX_LOT_UNITS["SILVERM"]
R = 0.065
N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))

ROOT = "SILVERM"
IV = 0.34
SLIP = 100.0          # pts per futures hedge, round turn priced on entry+exit
DAYS_BACK = 360

c = sorted((i for i in kite.instruments("MCX")
            if i["instrument_type"] == "FUT" and i["name"] == ROOT and i["expiry"]),
           key=lambda x: x["expiry"])[0]

allb = {}
end = dt.datetime.now(IST)
d = DAYS_BACK
while d > 0:
    ch = min(d, 45)
    s0 = end - dt.timedelta(days=ch)
    try:
        for b in kite.historical_data(c["instrument_token"], s0, end, "5minute"):
            allb[b["date"].astimezone(IST)] = b["close"]
    except Exception:
        break
    d -= ch
    end = s0 - dt.timedelta(minutes=5)

ts = sorted(allb)
px = [allb[t] for t in ts]
n = len(px)
by_day = defaultdict(list)
for i, t in enumerate(ts):
    by_day[t.date()].append(i)
sessions = sorted(by_day)
print(f"{ROOT}: {n:,} 5-min bars, {len(sessions)} sessions, "
      f"{sessions[0]} -> {sessions[-1]}\n")


def sigma_for(k):
    mv = [px[i] - px[i - k] for i in range(k, n)
          if (ts[i] - ts[i - k]).total_seconds() <= k * 300 + 60]
    return st.pstdev(mv)


# ---------------------------------------------------------------- TEST A
print("=" * 96)
print("TEST A — fade a 10-sigma shock (go long after a crash / short after a spike)")
print("=" * 96)
for wl, k in (("10m", 2), ("15m", 3), ("30m", 6)):
    sig = sigma_for(k)
    thr = 10 * sig
    events, last = [], None
    for i in range(k, n):
        if (ts[i] - ts[i - k]).total_seconds() > k * 300 + 60:
            continue
        mv = px[i] - px[i - k]
        if abs(mv) < thr:
            continue
        if last and (ts[i] - last).total_seconds() < 3600:
            continue
        last = ts[i]
        events.append((i, mv))
    dates = Counter(ts[i].date() for i, _ in events)
    print(f"\n{wl}  1sigma={sig:,.0f}  10sigma={thr:,.0f}  "
          f"{len(events)} events on {len(dates)} dates")
    if not events:
        continue
    top = ", ".join(f"{dd}x{cc}" for dd, cc in sorted(dates.items(), key=lambda x: -x[1])[:5])
    print(f"   most active dates: {top}")
    print(f"   {'exit rule':<22} {'total pts':>11} {'mean':>9} {'median':>9} "
          f"{'win%':>6} {'worst':>10}  {'ex-JanFeb26 mean':>17}")
    print("   " + "-" * 90)

    def pnl_at(i, mv, j):
        if j is None or j >= n:
            return None
        d_ = px[j] - px[i]
        return (-d_ if mv > 0 else d_) - SLIP

    rules = {}
    for h, lbl in ((6, "+30m"), (24, "+2h"), (48, "+4h")):
        rules[lbl] = [pnl_at(i, mv, i + h) for i, mv in events]
    # session close
    rules["session close"] = [pnl_at(i, mv, by_day[ts[i].date()][-1]) for i, mv in events]
    # user's rule: hold until a window prints <= 1 sigma
    calm = []
    for i, mv in events:
        j = None
        for q in range(i + 1, min(i + 200, n)):
            if ts[q].date() != ts[i].date():
                break
            if q - k >= 0 and abs(px[q] - px[q - k]) <= sig:
                j = q
                break
        calm.append(pnl_at(i, mv, j if j is not None else by_day[ts[i].date()][-1]))
    rules["until <=1 sigma"] = calm

    for lbl, arr in rules.items():
        vals = [(x, ts[i].date()) for x, (i, _) in zip(arr, events) if x is not None]
        if len(vals) < 3:
            continue
        v = [x for x, _ in vals]
        exj = [x for x, dd in vals
               if not (dt.date(2026, 1, 20) <= dd <= dt.date(2026, 2, 10))]
        exs = f"{st.mean(exj):+,.0f} (n={len(exj)})" if len(exj) >= 3 else "n/a"
        print(f"   {lbl:<22} {sum(v):>+11,.0f} {st.mean(v):>+9,.0f} "
              f"{st.median(v):>+9,.0f} {sum(1 for x in v if x>0)/len(v)*100:>5.0f}% "
              f"{min(v):>+10,.0f}  {exs:>17}")

# ---------------------------------------------------------------- TEST B
print("\n" + "=" * 96)
print("TEST B — hedge a short strangle to flat on an N-sigma breach, unwind at <=1 sigma")
print("=" * 96)
K_SIG = 2  # 10-min windows drive the trigger
sig10 = sigma_for(K_SIG)
T0 = 20 / 365


def delta(F, K, cp, T):
    if T <= 0:
        return 0.0
    d1 = (math.log(F / K) + 0.5 * IV ** 2 * T) / (IV * math.sqrt(T))
    return math.exp(-R * T) * (N(d1) if cp == "CE" else -N(-d1))


def run(trigger_sigma, unwind_sigma=1.0, slip=SLIP):
    """Each session: sell a ~16-delta strangle at the open, hold to close.
    Hedge futures to flat on breach; unwind when the market calms."""
    day_pnl, hedge_count = [], 0
    for dd in sessions:
        idxs = by_day[dd]
        if len(idxs) < 60:
            continue
        F0 = px[idxs[0]]
        width = F0 * IV * math.sqrt(T0)          # ~1 sigma to expiry => ~16 delta
        Kc, Kp = F0 + width, F0 - width
        hedge = 0.0                               # futures position in lots
        cash = 0.0
        for pos, i in enumerate(idxs):
            F = px[i]
            if pos >= K_SIG:
                mv = F - px[idxs[pos - K_SIG]]
                bd = -(delta(F, Kc, "CE", T0) + delta(F, Kp, "PE", T0))
                if trigger_sigma and abs(mv) >= trigger_sigma * sig10 and hedge == 0:
                    hedge = -bd
                    cash -= abs(hedge) * slip
                    hedge_count += 1
                    hedge_entry = F
                elif hedge != 0 and abs(mv) <= unwind_sigma * sig10:
                    cash += hedge * (F - hedge_entry) * 1.0
                    cash -= abs(hedge) * slip
                    hedge = 0.0
        Fe = px[idxs[-1]]
        if hedge != 0:
            cash += hedge * (Fe - hedge_entry)
            cash -= abs(hedge) * slip
        # short strangle intrinsic change over the session (the risk being hedged)
        opt = -((max(0.0, Fe - Kc) - max(0.0, F0 - Kc))
                + (max(0.0, Kp - Fe) - max(0.0, Kp - F0)))
        day_pnl.append((opt + cash) * LOT)
    return day_pnl, hedge_count


print(f"10-min 1sigma = {sig10:,.0f} pts   slippage {SLIP:.0f} pts per hedge leg")
print(f"\n{'strategy':<26} {'total':>12} {'mean/day':>10} {'worst day':>12} "
      f"{'5th pct':>11} {'stdev':>10} {'hedges':>8}")
print("-" * 96)
base, _ = run(None)
for lbl, trig in (("no hedge", None), ("hedge at 2 sigma", 2.0),
                  ("hedge at 3 sigma", 3.0), ("hedge at 5 sigma", 5.0),
                  ("hedge at 10 sigma", 10.0)):
    arr, hc = run(trig)
    arr_s = sorted(arr)
    p5 = arr_s[max(0, int(len(arr_s) * 0.05))]
    print(f"{lbl:<26} {sum(arr):>+12,.0f} {st.mean(arr):>+10,.0f} {min(arr):>+12,.0f} "
          f"{p5:>+11,.0f} {st.pstdev(arr):>10,.0f} {hc:>8,}")
