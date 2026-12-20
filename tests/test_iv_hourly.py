"""IV-by-hour grid (app/iv_hourly.py)."""
from __future__ import annotations

from datetime import datetime, timedelta

from app.config import IST
from app.iv_hourly import bin_of, build


def _samples(day, start_h, end_h, ivs):
    t = datetime(2026, 11, day, start_h, 0, tzinfo=IST)
    out = []
    for iv in ivs:
        if t.hour >= end_h:
            break
        out.append((t, iv))
        t += timedelta(minutes=5)
    return out


def test_hours_sum_to_the_day_and_bins_follow_relative_change() -> None:
    # 09:00–11:55, IV 70% → 71.4% in hour 10, back down in hour 11
    ivs = [0.70] * 12 + [0.70 + 0.0012 * i for i in range(1, 13)] + [0.714 - 0.002 * i for i in range(1, 13)]
    g = build(_samples(9, 9, 12, ivs), "MCX", days=7)
    r = g["rows"][0]
    total = sum(c["chg"] for c in r["cells"].values())
    assert abs(total - r["chg"]) < 0.02
    assert r["cells"][10]["chg"] > 1.0 and r["cells"][10]["bin"] > 0          # expanding
    assert r["cells"][11]["bin"] < 0                                         # contracting
    assert bin_of(0.5) == 0 and bin_of(-3.0) == -2 and bin_of(5.0) == 3


def test_closed_hours_and_holiday_sessions_drop_out() -> None:
    open_day = _samples(12, 9, 11, [0.18 + 0.001 * i for i in range(24)])
    holiday = _samples(10, 9, 11, [0.18 + 0.0001 * i for i in range(24)])   # sampled, but no candles
    live = {f"2026-11-12 {h:02d}" for h in (9, 10)}
    g = build(holiday + open_day, "NFO", days=7, live_hours=live)
    assert [r["date"] for r in g["rows"]] == ["2026-11-12"]
    assert sorted(g["rows"][0]["cells"]) == [9, 10]


def test_typical_row_counts_expansions_and_contractions() -> None:
    a = _samples(11, 9, 10, [0.70 + 0.002 * i for i in range(12)])          # +2.2 pts
    b = _samples(12, 9, 10, [0.70 - 0.002 * i for i in range(12)])          # −2.2 pts
    t = build(a + b, "MCX", days=7)["typical"][9]
    assert (t["up"], t["down"], t["n"]) == (1, 1, 2) and abs(t["avg"]) < 0.01


def test_cells_are_in_vol_points_not_fractions() -> None:
    """/app's Vol tab shows `chg` as is and `rel` with a % sign: stored IV is a
    fraction (0.312), the grid hands out vol points (31.2 → 32.0 = +0.8) and
    `rel` as a percent of the IV level. Scaling either again shows +80."""
    # a flat hour reads as a closed market, so the IV drifts a little throughout
    ivs = [0.3100 + 0.0002 * i for i in range(1, 13)]                  # hour 9 ends 31.24%
    ivs += [0.3124 + 0.0008 * i for i in range(1, 13)] + [0.3220]      # hour 10 ends 32.20%
    r = build(_samples(9, 9, 11, ivs), "MCX", days=7)["rows"][0]
    c = r["cells"][10]
    assert c["from"] == 31.24 and c["to"] == 32.2
    assert c["chg"] == 0.96                                            # vol points
    assert abs(c["rel"] - 0.96 / 31.24 * 100) < 0.01                   # % of the IV level
