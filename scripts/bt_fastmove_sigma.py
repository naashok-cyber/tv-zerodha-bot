"""Calibrate fastmove-guard thresholds in sigma terms.

Converts the current fixed-rupee thresholds into sigma multiples, then measures
the empirical distribution of 5/10/15-min moves to see what firing rate each
sigma level implies.
"""
import datetime as dt
import math
import statistics as st

from app.config import get_settings
from app.kite_session import get_session_manager

settings = get_settings()
kite = get_session_manager().get_kite()
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

SESSION_MIN = 870  # MCX 09:00 -> 23:30

BOOKS = [
    ("SILVERM", "SILVERM", 34.0, {"5": 1000, "10": 1500, "15": 2000}),
    ("GOLDM", "GOLDM", 21.0, {"5": 600, "10": 850, "15": 1000}),
]

inst = kite.instruments("MCX")


def front(root):
    c = sorted((i for i in inst if i["instrument_type"] == "FUT" and i["name"] == root
                and i["expiry"]), key=lambda x: x["expiry"])
    return c[0] if c else None


def fetch_5min(token, days=90):
    out = {}
    end = dt.datetime.now(IST)
    while days > 0:
        chunk = min(days, 45)
        start = end - dt.timedelta(days=chunk)
        try:
            for b in kite.historical_data(token, start, end, "5minute"):
                out[b["date"].astimezone(IST)] = b["close"]
        except Exception as e:
            print(f"    ! {e}")
            break
        days -= chunk
        end = start - dt.timedelta(minutes=5)
    return dict(sorted(out.items()))


for label, root, iv, fixed in BOOKS:
    f = front(root)
    if not f:
        continue
    bars = fetch_5min(f["instrument_token"])
    if len(bars) < 500:
        print(f"{label}: only {len(bars)} bars, skipping")
        continue
    ts = list(bars)
    px = [bars[t] for t in ts]
    F = px[-1]
    sig_day = F * iv / 100 / math.sqrt(252)

    print("=" * 96)
    print(f"{label}  —  {len(bars):,} 5-min bars, {ts[0]:%Y-%m-%d} to {ts[-1]:%Y-%m-%d}"
          f"   F={F:,.0f}  IV={iv:.0f}%")
    print("=" * 96)
    print(f"{'win':<6} {'model 1s':>9} {'empir 1s':>9} {'current':>9} {'= sigma':>9}   "
          f"{'fires at 2s':>11} {'2.5s':>7} {'3s':>7} {'4s':>7} {'5s':>7} {'10s':>6}")
    print("-" * 96)

    n_sessions = len({t.date() for t in ts})
    for wl, k in (("5m", 1), ("10m", 2), ("15m", 3)):
        moves = []
        for i in range(k, len(px)):
            # keep the window inside one session
            if (ts[i] - ts[i - k]).total_seconds() > k * 5 * 60 + 60:
                continue
            moves.append(px[i] - px[i - k])
        if not moves:
            continue
        minutes = k * 5
        sig_model = sig_day * math.sqrt(minutes / SESSION_MIN)
        sig_emp = st.pstdev(moves)
        cur = fixed[str(minutes)]
        counts = {}
        for mult in (2, 2.5, 3, 4, 5, 10):
            thr = mult * sig_emp
            counts[mult] = sum(1 for m in moves if abs(m) >= thr)
        print(f"{wl:<6} {sig_model:>9,.0f} {sig_emp:>9,.0f} {cur:>9,} "
              f"{cur/sig_emp:>8.2f}s   "
              + " ".join(f"{counts[m]:>7,}" for m in (2, 2.5, 3, 4, 5, 10)))
    print(f"   ({n_sessions} sessions in sample — counts above are total breaches, "
          f"both directions)")
    print()

    # what the recent shock scores
    print("   Largest windows in the sample:")
    for wl, k in (("5m", 1), ("10m", 2), ("15m", 3)):
        moves = []
        for i in range(k, len(px)):
            if (ts[i] - ts[i - k]).total_seconds() > k * 5 * 60 + 60:
                continue
            moves.append((abs(px[i] - px[i - k]), ts[i], px[i] - px[i - k]))
        moves.sort(reverse=True)
        sig_emp = st.pstdev([m[2] for m in moves])
        top = moves[:3]
        s = "  ".join(f"{t:%m-%d %H:%M} {d:+,.0f} ({abs(d)/sig_emp:.1f}s)" for _, t, d in top)
        print(f"     {wl:<4} {s}")
    print()
