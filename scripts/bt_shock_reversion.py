"""After an N-sigma 10-min shock, does price revert or continue?

For each de-duplicated breach we measure forward moves at several horizons,
sign-adjusted so a POSITIVE number means price moved back against the shock
(i.e. reversion) and a negative number means it kept going (continuation).
"""
import datetime as dt
import math
import statistics as st

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

ROOTS = ["SILVERM", "GOLDM"]
WIN_BARS = 2          # 10-minute window (2 x 5-min bars)
COOLDOWN_MIN = 60     # one event per hour, keeps overlapping windows out
HORIZONS = [2, 6, 12, 24, 48]   # bars -> 10m, 30m, 60m, 2h, 4h

inst = kite.instruments("MCX")


def front(root):
    c = sorted((i for i in inst if i["instrument_type"] == "FUT" and i["name"] == root
                and i["expiry"]), key=lambda x: x["expiry"])
    return c[0] if c else None


def fetch_5min(token, days):
    out = {}
    end = dt.datetime.now(IST)
    while days > 0:
        chunk = min(days, 45)
        start = end - dt.timedelta(days=chunk)
        try:
            bars = kite.historical_data(token, start, end, "5minute")
        except Exception:
            break
        if not bars:
            break
        for b in bars:
            out[b["date"].astimezone(IST)] = b["close"]
        days -= chunk
        end = start - dt.timedelta(minutes=5)
    return dict(sorted(out.items()))


for root in ROOTS:
    f = front(root)
    if not f:
        continue
    bars = fetch_5min(f["instrument_token"], 360)
    if len(bars) < 2000:
        print(f"{root}: only {len(bars)} bars")
        continue
    ts = list(bars)
    px = [bars[t] for t in ts]
    n = len(px)
    idx = {t: i for i, t in enumerate(ts)}

    moves = []
    for i in range(WIN_BARS, n):
        if (ts[i] - ts[i - WIN_BARS]).total_seconds() > WIN_BARS * 300 + 60:
            continue
        moves.append(px[i] - px[i - WIN_BARS])
    sig = st.pstdev(moves)
    sessions = len({t.date() for t in ts})

    print("=" * 100)
    print(f"{root}  {ts[0]:%Y-%m-%d} -> {ts[-1]:%Y-%m-%d}   {len(bars):,} bars, "
          f"{sessions} sessions   10-min 1sigma = {sig:,.0f} pts")
    print("=" * 100)

    for mult in (3, 4, 5, 10):
        thr = mult * sig
        events = []
        last = None
        for i in range(WIN_BARS, n):
            if (ts[i] - ts[i - WIN_BARS]).total_seconds() > WIN_BARS * 300 + 60:
                continue
            mv = px[i] - px[i - WIN_BARS]
            if abs(mv) < thr:
                continue
            if last and (ts[i] - last).total_seconds() < COOLDOWN_MIN * 60:
                continue
            last = ts[i]
            events.append((i, mv))

        if len(events) < 5:
            print(f"  {mult}sigma (>= {thr:>6,.0f} pts): only {len(events)} events — "
                  f"too few to draw a conclusion")
            continue

        print(f"\n  {mult}-sigma  (>= {thr:,.0f} pts)   {len(events)} events "
              f"(~1 per {sessions/max(len(events),1):.1f} sessions)")
        print(f"  {'horizon':<10} {'mean revert':>13} {'median':>10} {'hit rate':>10} "
              f"{'in sigma':>10}  {'verdict'}")
        print("  " + "-" * 88)
        for h in HORIZONS:
            fwd = []
            for i, mv in events:
                j = i + h
                if j >= n:
                    continue
                if (ts[j] - ts[i]).total_seconds() > h * 300 + 3600:
                    continue  # crossed a session gap
                d = px[j] - px[i]
                fwd.append(-d if mv > 0 else d)   # +ve => reverted
            if len(fwd) < 5:
                continue
            mean = st.mean(fwd)
            med = st.median(fwd)
            hit = sum(1 for x in fwd if x > 0) / len(fwd) * 100
            se = st.pstdev(fwd) / math.sqrt(len(fwd)) if len(fwd) > 1 else 0
            tstat = mean / se if se else 0
            verdict = ("REVERTS" if tstat > 2 else
                       "CONTINUES" if tstat < -2 else "no edge (noise)")
            lbl = f"+{h*5}m"
            print(f"  {lbl:<10} {mean:>+12,.0f} {med:>+10,.0f} {hit:>9.0f}% "
                  f"{mean/sig:>9.2f}s  {verdict}  (t={tstat:+.1f}, n={len(fwd)})")
    print()
