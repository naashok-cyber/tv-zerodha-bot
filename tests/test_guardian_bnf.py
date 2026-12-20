"""Guardian shadow over the BANKNIFTY δ hedge, end to end.

The BNF engine had no test that ran a tick. These drive its real `_run_impl`
with Kite mocked through inside-band, a hedge, the cooldown and its bypass,
the cap, the freeze before the NSE close and near expiry, and assert the rule
agrees on every tick.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import bnf_delta_hedge as bh
from app import guardian, ledger, state
from app.config import IST, Settings
from app.guardian import compare
from app.storage import Base, Instrument

SYM = "BANKNIFTY26DEC52000CE"


class _Clock:
    t = datetime(2026, 12, 21, 11, 0, tzinfo=IST)


class _DT(datetime):
    @classmethod
    def now(cls, tz=None):
        return _Clock.t


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    _Clock.t = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    cfg = Settings(SECRET_KEY="x" * 32, BNF_HEDGE_ENABLED=True, DRY_RUN=False,
                   BNF_HEDGE_STATE_PATH=str(tmp_path / "b.json"))
    state.set_bnf_hedge_enabled(True)
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, expire_on_commit=False)
    exp = {"d": date(2026, 12, 29)}
    with f() as s:
        s.add(Instrument(instrument_token=1, exchange_token=1, tradingsymbol=SYM,
                         name="BANKNIFTY", exchange="NFO", tick_size=0.05, lot_size=30,
                         instrument_type="CE", segment="NFO-OPT", strike=52000.0,
                         expiry=exp["d"]))
        s.commit()
    book = {"qty": -60, "delta": 0.3}
    kite = MagicMock()
    kite.positions.side_effect = lambda: {"net": [
        {"exchange": "NFO", "tradingsymbol": SYM, "quantity": book["qty"]}]}
    kite.ltp.side_effect = lambda keys: {k: {"last_price": 52_000.0 if "NIFTY BANK" in k else 300.0}
                                         for k in keys}
    monkeypatch.setattr(bh, "datetime", _DT)
    monkeypatch.setattr("app.kite_session.get_session_manager",
                        lambda: SimpleNamespace(get_kite=lambda: kite))
    monkeypatch.setattr("app.orders.throttled_quote_call", lambda fn, keys: fn(keys))
    monkeypatch.setattr("app.greeks.compute_delta", lambda *a, **k: SimpleNamespace(
        delta=book["delta"], iv=0.15, rejection_reason=None))
    monkeypatch.setattr(bh, "_pick_atm_strike", lambda *a, **k: SimpleNamespace(
        tradingsymbol="BANKNIFTY26DEC52000PE", lot_size=30, strike=52000.0))
    hedge = MagicMock(return_value=("OID", "LIMIT", "SELL 1", SimpleNamespace(
        tradingsymbol="BANKNIFTY26DEC52000PE"), "SELL", 30, 15.0))
    monkeypatch.setattr(bh, "_try_hedge", hedge)
    monkeypatch.setattr(bh, "_telegram", lambda *a, **k: None)
    ledger.configure(None)
    guardian._tally.clear()
    guardian._written_bucket.clear()
    seen = []
    real = guardian.shadow
    monkeypatch.setattr(guardian, "shadow",
                        lambda book_, trace, s=None: seen.append((dict(trace), real(book_, trace, s))))
    yield SimpleNamespace(cfg=cfg, f=f, book=book, hedge=hedge, seen=seen)


def _tick(r, mins=1):
    bh._run_impl(r.cfg, r.f)
    _Clock.t += timedelta(minutes=mins)


def _outcomes(r):
    bad = [(t["outcome"], i) for t, i in r.seen if compare(i, t["outcome"])[0] != "agree"]
    assert not bad, bad
    return [t["outcome"] for t, _ in r.seen]


def test_inside_band_then_hedge_then_cooldown_and_bypass(rig):
    rig.book["delta"] = 0.3                      # δ = -60 x 0.3 = -18 < 25
    _tick(rig)
    rig.book["delta"] = 0.5                      # -30 → hedge
    _tick(rig)
    _tick(rig)                                   # cooling, |δ| 30 ≤ 2 x band
    rig.book["delta"] = 0.9                      # -54 > 50: bypasses the cooldown
    _tick(rig)
    assert _outcomes(rig) == ["inside_band", "hedged:sell", "cooldown", "hedged:sell"]


def test_freeze_before_the_close_and_its_bypass(rig):
    _Clock.t = datetime(2026, 12, 21, 15, 20, tzinfo=IST)
    rig.book["delta"] = 0.5                      # 30 ≤ 3 x 25
    _tick(rig)
    rig.book["qty"] = -300                       # 150 > 75: hedges anyway
    _tick(rig)
    assert _outcomes(rig) == ["freeze", "hedged:sell"]


def test_daily_cap(rig, monkeypatch):
    from app import hedge_tunables
    real = hedge_tunables.all_effective
    monkeypatch.setattr(hedge_tunables, "all_effective",
                        lambda s, slug: {**real(s, slug), "max_hedges_per_day": 2}
                        if slug == "banknifty" else real(s, slug))
    rig.book["delta"] = 0.9
    for _ in range(3):
        _tick(rig, mins=11)
    assert _outcomes(rig) == ["hedged:sell", "hedged:sell", "daily_cap"]


def test_no_options_and_near_expiry(rig):
    rig.book["qty"] = 0
    _tick(rig)
    rig.book["qty"] = -60
    _Clock.t = datetime(2026, 12, 29, 10, 0, tzinfo=IST)   # expiry day
    _tick(rig)
    assert _outcomes(rig) == ["no_legs", "near_expiry"]
