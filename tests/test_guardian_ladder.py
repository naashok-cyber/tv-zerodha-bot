"""Guardian shadow over the SILVERM expiry-day ladder, end to end.

The ladder had no test. These run its real `_run_impl` against a fake clock
and mocked Kite through anchor, holds, a fire, the cooldown, the skew stop,
the dust skip and the freeze, and assert the rule agrees on every tick.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import guardian, ledger
from app import silverm_expiry_ladder as lad
from app.config import IST, Settings
from app.guardian import compare
from app.storage import Base, Instrument

EXP = date(2026, 12, 21)


class _Clock:
    t = datetime(2026, 12, 21, 13, 0, tzinfo=IST)


class _DT(datetime):
    @classmethod
    def now(cls, tz=None):
        return _Clock.t


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    _Clock.t = datetime(2026, 12, 21, 13, 0, tzinfo=IST)
    cfg = Settings(SECRET_KEY="x" * 32, SILVERM_LADDER_ENABLED=True, DRY_RUN=False,
                   SILVERM_LADDER_ACTIVE_DATE="2026-12-21",
                   SILVERM_LADDER_STATE_PATH=str(tmp_path / "l.json"))
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, expire_on_commit=False)
    with f() as s:
        i = 1
        for k in range(85_000, 100_001, 1000):
            for t in ("CE", "PE"):
                s.add(Instrument(instrument_token=i, exchange_token=i, name="SILVERM",
                                 tradingsymbol=f"SILVERM26DEC{k}{t}", exchange="MCX",
                                 tick_size=0.5, lot_size=1, instrument_type=t,
                                 segment="MCX-OPT", strike=float(k), expiry=EXP))
                i += 1
        s.commit()
    px = {"F": 90_000.0, "prem": 900.0, "delta": -3.0}
    kite = MagicMock()
    kite.positions.return_value = {"net": [
        {"exchange": "MCX", "tradingsymbol": "SILVERM26DEC90000CE", "quantity": -2}]}
    kite.ltp.side_effect = lambda keys: {
        k: {"last_price": px["F"] if k.endswith("FUT") else px["prem"]} for k in keys}
    monkeypatch.setattr(lad, "datetime", _DT)
    monkeypatch.setattr("app.kite_session.get_session_manager",
                        lambda: SimpleNamespace(get_kite=lambda: kite))
    monkeypatch.setattr("app.expiry_resolver.resolve_future_for_legs",
                        lambda *a, **k: SimpleNamespace(tradingsymbol="SILVERM26DECFUT"))
    monkeypatch.setattr("app.orders.throttled_quote_call", lambda fn, keys: fn(keys))
    monkeypatch.setattr("app.silverm_delta_hedge.book_delta", lambda *a, **k: SimpleNamespace(
        total_kg=px["delta"], hedge_expiry=EXP, hedge_F=px["F"], hedge_T=0.001,
        per_leg=[], priced=True))
    sell = MagicMock(return_value=("OID1", "LIMIT"))
    monkeypatch.setattr("app.delta_hedge._limit_then_market", sell)
    monkeypatch.setattr(lad, "_telegram", lambda *a, **k: None)
    ledger.configure(None)
    guardian._tally.clear()
    guardian._written_bucket.clear()
    seen = []
    real = guardian.shadow
    monkeypatch.setattr(guardian, "shadow",
                        lambda book, trace, s=None: seen.append((dict(trace), real(book, trace, s))))
    return SimpleNamespace(cfg=cfg, f=f, px=px, sell=sell, seen=seen)


def _tick(r, F=None, mins=1):
    if F is not None:
        r.px["F"] = F
    lad._run_impl(r.cfg, r.f)
    _Clock.t += timedelta(minutes=mins)


def _outcomes(r):
    bad = [(t["outcome"], i) for t, i in r.seen if compare(i, t["outcome"])[0] != "agree"]
    assert not bad, bad
    return [t["outcome"] for t, _ in r.seen]


def test_anchor_hold_fire_cooldown(rig):
    _tick(rig)                                   # anchor
    _tick(rig, 90_800.0)                         # below trigger
    _tick(rig, 91_600.0)                         # +1600 ≥ 1500 → SELL PE
    _tick(rig, 93_200.0)                         # cooling (15 min)
    assert _outcomes(rig) == ["anchor", "below_trigger", "hedged:sell", "cooldown"]
    assert "PE" in rig.sell.call_args.args[1].tradingsymbol


def test_skew_stop_dust_and_freeze(rig):
    _tick(rig)
    rig.px["delta"] = -9.0                       # past the 8 kg skew cap
    _tick(rig, 88_400.0)
    rig.px.update(delta=-3.0, prem=200.0)        # premium under the dust floor
    _tick(rig, 88_400.0)
    _Clock.t = datetime(2026, 12, 21, 23, 0, tzinfo=IST)
    _tick(rig, 80_000.0)                         # inside the 30-min freeze
    assert _outcomes(rig) == ["anchor", "skew_cap", "dust", "freeze"]
    rig.sell.assert_not_called()


def test_any_other_day_is_off_and_not_compared(rig):
    rig.cfg.SILVERM_LADDER_ACTIVE_DATE = "2026-12-22"
    _tick(rig)
    assert [t["outcome"] for t, _ in rig.seen] == ["disabled"]
    assert rig.seen[0][1] is None                # shadow skipped it


def test_daily_cap(rig):
    _tick(rig)
    F = 90_000.0
    for _ in range(4):                           # cap is 3
        F += 1600.0
        _tick(rig, F, mins=16)
    assert _outcomes(rig)[-1] == "daily_cap"
    assert rig.sell.call_count == 3
