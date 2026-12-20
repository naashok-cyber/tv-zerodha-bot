"""Guardian shadow over the GOLDM and SILVERM fast-move guards, end to end.

Neither guard had a test. These run the real `_run_impl` every 10 seconds of
a fake clock with Kite mocked, through warm-up, quiet tape, a breach and what
follows, and assert the shared rule (app/guardian/fastmove.py) agrees with
the guard on every tick.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import goldm_fastmove_guard as gf
from app import guardian, ledger, state
from app import silverm_fastmove_guard as sf
from app.config import IST, Settings
from app.guardian import compare
from app.guardian.fastmove import breaches


class _Clock:
    t = datetime(2026, 12, 21, 14, 0, tzinfo=IST)


class _DT(datetime):
    @classmethod
    def now(cls, tz=None):
        return _Clock.t


def _rig(monkeypatch, mod, fut):
    px = {"F": 0.0, "live": True}
    monkeypatch.setattr(mod, "datetime", _DT)
    monkeypatch.setattr("app.kite_session.get_session_manager",
                        lambda: SimpleNamespace(get_kite=lambda: MagicMock()))
    monkeypatch.setattr(mod, "_resolve_fut_inst",
                        lambda sf_: SimpleNamespace(tradingsymbol=fut, instrument_token=9))
    monkeypatch.setattr("app.orders.throttled_quote_call", lambda fn, keys: {})
    monkeypatch.setattr("app.feed_health.assess", lambda *a, **k: SimpleNamespace(
        live=px["live"], F=px["F"], should_reanchor=False, reason="", gap_sec=0.0,
        resumed_after_gap=False))
    monkeypatch.setattr(mod, "_telegram", lambda *a, **k: None)
    ledger.configure(None)
    guardian._tally.clear()
    guardian._written_bucket.clear()
    seen = []
    real = guardian.shadow
    monkeypatch.setattr(guardian, "shadow",
                        lambda book, trace, s=None: seen.append((dict(trace), real(book, trace, s))))
    return px, seen


def _run(mod, cfg, px, ticks, F=None, step=10):
    for _ in range(ticks):
        if F is not None:
            px["F"] = F
        mod._run_impl(cfg, MagicMock())
        _Clock.t += timedelta(seconds=step)


def _outcomes(seen):
    bad = [(t["outcome"], i, compare(i, t["outcome"])) for t, i in seen
           if compare(i, t["outcome"])[0] != "agree"]
    assert not bad, bad[:5]
    return [t["outcome"] for t, _ in seen]


@pytest.fixture(autouse=True)
def _clock():
    _Clock.t = datetime(2026, 12, 21, 14, 0, tzinfo=IST)


# ── GOLDM ────────────────────────────────────────────────────────────────────

@pytest.fixture()
def goldm(tmp_path, monkeypatch):
    cfg = Settings(SECRET_KEY="x" * 32, GOLDM_FASTMOVE_ENABLED=True, GOLDM_FASTMOVE_MODE="ALERT",
                   GOLDM_FASTMOVE_STATE_PATH=str(tmp_path / "g.json"))
    px, seen = _rig(monkeypatch, gf, "GOLDM26FEBFUT")
    return SimpleNamespace(cfg=cfg, px=px, seen=seen)


def test_goldm_quiet_tape_then_breach_then_latch(goldm):
    _run(gf, goldm.cfg, goldm.px, 96, F=75_000.0)            # 16 quiet minutes
    _run(gf, goldm.cfg, goldm.px, 1, F=78_000.0)             # ₹3000 in 10 s
    _run(gf, goldm.cfg, goldm.px, 3, F=78_000.0)             # latched for the day
    got = _outcomes(goldm.seen)
    assert set(got[:96]) == {"below_trigger"}
    assert got[96:] == ["triggered:alert", "latched", "latched", "latched"]


def test_goldm_warm_up_cannot_fire(goldm):
    _run(gf, goldm.cfg, goldm.px, 6, F=75_000.0)             # one minute of history
    _run(gf, goldm.cfg, goldm.px, 1, F=78_000.0)             # big jump, nothing old enough
    assert _outcomes(goldm.seen)[-1] == "below_trigger"


def test_goldm_auto_squares_off(goldm, monkeypatch):
    state.set_goldm_fastmove_mode("AUTO")
    monkeypatch.setattr(gf, "_squareoff_shorts", lambda *a, **k: [])
    _run(gf, goldm.cfg, goldm.px, 40, F=75_000.0)
    _run(gf, goldm.cfg, goldm.px, 1, F=72_000.0)
    assert _outcomes(goldm.seen)[-1] == "triggered:auto"


def test_goldm_dead_feed_and_estop(goldm):
    goldm.px["live"] = False
    _run(gf, goldm.cfg, goldm.px, 2, F=75_000.0)
    goldm.px["live"] = True
    state.set_emergency_stop(True)
    try:
        _run(gf, goldm.cfg, goldm.px, 1)
    finally:
        state.set_emergency_stop(False)
    assert _outcomes(goldm.seen) == ["feed_dead", "feed_dead", "estop"]


# ── SILVERM ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def silver(tmp_path, monkeypatch):
    cfg = Settings(SECRET_KEY="x" * 32, SILVERM_FASTMOVE_ENABLED=True,
                   SILVERM_FASTMOVE_MODE="ALERT", DRY_RUN=False,
                   SILVERM_FASTMOVE_STATE_PATH=str(tmp_path / "s.json"))
    px, seen = _rig(monkeypatch, sf, "SILVERM26FEBFUT")
    bd = {"delta": -12.0}
    monkeypatch.setattr(sf, "_compute_book_delta", lambda *a, **k: (
        bd["delta"], [object()], date(2027, 2, 20), px["F"], None))
    monkeypatch.setattr("app.silverm_delta_hedge.try_roll", lambda *a, **k: None)
    monkeypatch.setattr(sf, "_sync_main_anchor", lambda *a, **k: None)
    ladder = MagicMock(return_value=SimpleNamespace(
        ok=True, order_id="L1", mode="LIMIT", instrument=SimpleNamespace(tradingsymbol="X"),
        side="SELL", qty=1, added_delta=10.0, action_desc="SELL 1", rung="SELL"))
    monkeypatch.setattr("app.hedge_ladder.execute", ladder)
    return SimpleNamespace(cfg=cfg, px=px, seen=seen, bd=bd, ladder=ladder)


def test_silver_alert_then_cooldown(silver):
    _run(sf, silver.cfg, silver.px, 36, F=90_000.0)          # 6 quiet minutes
    _run(sf, silver.cfg, silver.px, 3, F=93_000.0)           # breach, then cooling
    got = _outcomes(silver.seen)
    assert got[36:] == ["triggered:alert", "cooldown", "cooldown"]


def test_silver_auto_hedges_or_skips_when_neutral(silver):
    state.set_silverm_fastmove_mode("AUTO")
    _run(sf, silver.cfg, silver.px, 36, F=90_000.0)
    _run(sf, silver.cfg, silver.px, 1, F=93_000.0)           # |δ| 12 kg → ladder
    _Clock.t += timedelta(minutes=6)                         # past the cooldown
    silver.bd["delta"] = -1.0                                # inside the residual
    _run(sf, silver.cfg, silver.px, 1, F=97_000.0)
    got = _outcomes(silver.seen)
    assert got[36] == "hedged:ladder" and got[-1] == "near_neutral"
    silver.ladder.assert_called_once()


def test_silver_pre_open_floor(silver):
    _Clock.t = datetime(2026, 12, 21, 9, 5, tzinfo=IST)
    _run(sf, silver.cfg, silver.px, 2, F=90_000.0)
    assert _outcomes(silver.seen) == ["pre_open", "pre_open"]


def test_silver_daily_cap(silver):
    _run(sf, silver.cfg, silver.px, 36, F=90_000.0)
    F = 90_000.0
    for _ in range(6):                                       # cap is 5
        F += 3_000.0
        _run(sf, silver.cfg, silver.px, 1, F=F)
        _Clock.t += timedelta(minutes=6)
    assert _outcomes(silver.seen)[-1] == "daily_cap"


# ── the window itself ────────────────────────────────────────────────────────

def test_window_matches_the_engines_check_on_a_random_walk():
    import random
    rnd = random.Random(7)
    t0 = datetime(2026, 12, 21, 14, 0, tzinfo=IST)
    prices, F = [], 75_000.0
    tun = {"t5min_inr": 300, "t10min_inr": 450, "t15min_inr": 600, "hard_inr": 700,
           "hard_lookback_min": 30}
    for i in range(400):
        now = t0 + timedelta(seconds=10 * i)
        F += rnd.gauss(0, 25)
        prices.append({"ts": now.isoformat(), "F": F})
        prices = [p for p in prices if datetime.fromisoformat(p["ts"]) >= now - timedelta(minutes=35)]
        old = gf._check_rules(prices, F, now, tun)
        new = breaches(prices, F, now, {5: 300, 10: 450, 15: 600}, (700, 30))
        assert [b["rule"][:2] for b in old] == new, (i, old, new)
