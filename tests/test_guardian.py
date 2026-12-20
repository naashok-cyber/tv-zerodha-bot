"""Aegis Phase 2 — Guardian rules in shadow, GOLDM first.

Two layers:
* the GOLDM rule alone, one test per decision branch;
* the real GOLDM engine run end to end with Kite mocked, checking that the
  rule, deciding from the engine's own trace, agrees with what it did.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import goldm_delta_hedge as gh
from app import guardian, ledger, state
from app.config import IST, Settings
from app.guardian import Intent, compare, goldm
from app.storage import Base, Instrument, LedgerEvent

NOW = datetime(2026, 12, 21, 14, 0, tzinfo=IST)
TUN = {"trigger_inr": 500, "min_delta_units": 20, "max_lots_per_tick": 3,
       "max_hedges_per_day": 10, "cooldown_min": 2, "freeze_before_min": 15}


def _obs(**kw):
    base = dict(enabled=True, estop=False, session_invalid=False, legs=2, now=NOW,
                tun=dict(TUN), close="23:30", F_now=100_000.0, fut_symbol="GOLDM26FEBFUT",
                state={"F_checkpoint": 100_000.0, "fut_symbol": "GOLDM26FEBFUT",
                       "hedges_today": 0, "last_hedge_at": None})
    base.update(kw)
    return base


# ── The rule, branch by branch ───────────────────────────────────────────────

@pytest.mark.parametrize("kw,expect", [
    ({"enabled": False}, ("HOLD", "disabled")),
    ({"estop": True}, ("HOLD", "estop")),
    ({"session_invalid": True}, ("HOLD", "session_invalid")),
    ({"legs": 0}, ("HOLD", "no_legs")),
    ({"now": NOW.replace(hour=23, minute=20)}, ("HOLD", "freeze")),
    ({"F_now": 100_300.0}, ("HOLD", "below_trigger")),
])
def test_rule_holds(kw, expect):
    i = goldm.decide(_obs(**kw))
    assert (i.action, i.reason) == expect


def test_rule_anchors_first_and_after_a_roll():
    st = {"F_checkpoint": None, "fut_symbol": None, "hedges_today": 0}
    assert goldm.decide(_obs(state=st)).action == "ANCHOR"
    rolled = {"F_checkpoint": 99_000.0, "fut_symbol": "GOLDM26JANFUT", "hedges_today": 0}
    assert goldm.decide(_obs(state=rolled)).action == "ANCHOR"


def test_rule_anchor_beats_freeze():
    """Same order as the engine: anchoring happens even inside the freeze."""
    st = {"F_checkpoint": None, "fut_symbol": "GOLDM26FEBFUT"}
    assert goldm.decide(_obs(state=st, now=NOW.replace(hour=23, minute=25))).action == "ANCHOR"


def test_rule_cap_then_cooldown():
    capped = {"F_checkpoint": 99_000.0, "fut_symbol": "GOLDM26FEBFUT", "hedges_today": 10}
    assert goldm.decide(_obs(state=capped)).reason == "daily_cap"
    recent = {"F_checkpoint": 99_000.0, "fut_symbol": "GOLDM26FEBFUT", "hedges_today": 1,
              "last_hedge_at": (NOW - timedelta(minutes=1)).isoformat()}
    assert goldm.decide(_obs(state=recent)).reason == "cooldown"
    garbled = dict(recent, last_hedge_at="not a time")       # engine logs, carries on
    assert goldm.decide(_obs(state=garbled, F_now=99_100.0)).reason == "below_trigger"


def test_rule_needs_delta_past_the_trigger():
    assert goldm.decide(_obs(F_now=100_600.0)).action == "UNKNOWN"
    near = goldm.decide(_obs(F_now=100_600.0, total_delta=-5.0))
    assert (near.action, near.reason) == ("ADVANCE", "near_neutral")


def test_rule_hedges_with_the_armed_tiers_only():
    i = goldm.decide(_obs(F_now=99_400.0, total_delta=80.0, armed={"T2": False, "T3": True}))
    assert i.action == "HEDGE" and i.details["tiers"] == ["T1", "T3"]
    assert i.details["delta"] == 80.0


# ── Comparison ───────────────────────────────────────────────────────────────

def test_compare_maps_engine_outcomes():
    assert compare(Intent("HOLD", "cooldown"), "cooldown")[0] == "agree"
    assert compare(Intent("HOLD", "cooldown"), "below_trigger")[0] == "differ"
    assert compare(Intent("ANCHOR"), "anchor")[0] == "agree"
    assert compare(Intent("ADVANCE", "near_neutral"), "near_neutral")[0] == "agree"
    assert compare(Intent("HEDGE", details={"tiers": ["T1"]}), "hedged:T1")[0] == "agree"
    assert compare(Intent("HEDGE", details={"tiers": ["T1"]}), "all_failed")[0] == "agree"
    assert compare(Intent("HEDGE", details={"tiers": ["T1"]}), "hedged:T3")[0] == "differ"
    assert compare(Intent("HOLD", "below_trigger"), "ltp_failed")[0] == "inconclusive"
    assert compare(Intent("HEDGE", details={"tiers": ["T1"]}), "below_trigger")[0] == "differ"


# ── The engine, end to end, in shadow ────────────────────────────────────────

@pytest.fixture()
def rig(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        s.add(Instrument(instrument_token=11, exchange_token=11, tradingsymbol="GOLDM26FEB100000CE",
                         name="GOLDM", exchange="MCX", tick_size=1.0, lot_size=1,
                         instrument_type="CE", segment="MCX-OPT", strike=100000.0,
                         expiry=date.today() + timedelta(days=20)))
        s.commit()
    ledger.configure(factory)
    guardian._tally.clear()
    guardian._written_bucket.clear()

    cfg = Settings(SECRET_KEY="x" * 32, GOLDM_HEDGE_STATE_PATH=str(tmp_path / "goldm.json"),
                   GOLDM_HEDGE_ENABLED=True)
    state.set_hedge_tunable("goldm", "freeze_before_min", 0)   # tests run at any hour

    price = {"F": 100_000.0}
    kite = MagicMock()
    kite.positions.return_value = {"net": [
        {"exchange": "MCX", "tradingsymbol": "GOLDM26FEB100000CE", "quantity": -20}]}
    kite.ltp.side_effect = lambda keys: {
        k: {"last_price": price["F"] if k.endswith("FUT") else 800.0} for k in keys}
    monkeypatch.setattr("app.kite_session.get_session_manager",
                        lambda: SimpleNamespace(get_kite=lambda: kite))
    monkeypatch.setattr("app.expiry_resolver.resolve_future_for_legs",
                        lambda *a, **k: SimpleNamespace(tradingsymbol="GOLDM26FEBFUT",
                                                        instrument_token=99))
    monkeypatch.setattr("app.tick_trigger.watch", lambda *a, **k: None)
    monkeypatch.setattr("app.orders.throttled_quote_call", lambda fn, arg: fn(arg))
    monkeypatch.setattr("app.greeks.compute_delta", lambda *a, **k: SimpleNamespace(delta=0.5))
    monkeypatch.setattr(gh, "_telegram", lambda *a, **k: None)
    t1 = MagicMock(return_value=({"delta_added": 100.0, "side": "SELL", "lots": 1,
                                  "leg": "GOLDM26FEB100000PE", "mode": "LIMIT", "oid": "9"}, ""))
    monkeypatch.setattr(gh, "_try_tier1_sell_option", t1)

    seen = []
    real = guardian.shadow
    monkeypatch.setattr(guardian, "shadow",
                        lambda book, trace, s=None: seen.append((dict(trace), real(book, trace, s))))
    yield SimpleNamespace(cfg=cfg, factory=factory, price=price, seen=seen, t1=t1)
    ledger.configure(None)


def _verdict(entry):
    trace, intent = entry
    return compare(intent, trace["outcome"])[0], trace["outcome"]


def test_engine_and_rule_agree_through_a_hedge_cycle(rig):
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)          # anchor
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)          # no move
    rig.price["F"] = 100_600.0
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)          # δ = -20·0.5·10 = -100 → T1
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)          # cooldown
    got = [_verdict(e) for e in rig.seen]
    assert got == [("agree", "anchor"), ("agree", "below_trigger"),
                   ("agree", "hedged:T1"), ("agree", "cooldown")]
    rig.t1.assert_called_once()
    with rig.factory() as s:
        kinds = [e.kind for e in s.query(LedgerEvent).all()]
    assert kinds.count("GUARDIAN_AGREE") == 2              # anchor + hedge; holds are counted
    assert "GUARDIAN_DIFF" not in kinds
    rep = guardian.report()["books"]["goldm"]["sessions"][-1]
    assert rep["ticks"] == 4 and rep["agree"] == 4 and rep["decisions"] == 2 and rep["clean"]


def test_a_difference_is_written_with_its_trace(rig, monkeypatch):
    monkeypatch.setattr(guardian.goldm, "decide", lambda obs: Intent("HOLD", "cooldown"))
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)          # engine anchors, rule says hold
    with rig.factory() as s:
        (diff,) = s.query(LedgerEvent).filter(LedgerEvent.kind == "GUARDIAN_DIFF").all()
    assert "anchor" in diff.payload and "F_now" in diff.payload
    rep = guardian.report()["books"]["goldm"]
    assert rep["sessions"][-1]["differ"] == 1 and not rep["sessions"][-1]["clean"]
    assert rep["ready"] is False


def test_a_disabled_engine_records_nothing(rig):
    state._GOLDM_HEDGE_ENABLED_OVERRIDE = False
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)
    assert rig.seen[0][1] is None
    with rig.factory() as s:
        assert s.query(LedgerEvent).count() == 0


def test_a_broken_rule_never_breaks_the_engine(rig, monkeypatch):
    def boom(obs):
        raise RuntimeError("bad rule")
    monkeypatch.setattr(guardian.goldm, "decide", boom)
    gh.run_goldm_hedge_job(rig.cfg, rig.factory)
    assert rig.seen[0][0]["outcome"] == "anchor"           # engine still anchored
    assert _verdict(rig.seen[0])[0] == "inconclusive"


def test_ready_needs_five_clean_sessions_with_a_decision(monkeypatch):
    days = [(date(2026, 12, 14) + timedelta(days=i)).isoformat() for i in range(5)]
    tallies = [{"kind": "GUARDIAN_TALLY", "ts": d + "T20:00:00+05:30",
                "payload": {"book": "goldm", "date": d,
                            "counts": {"ticks": 800, "agree": 800, "differ": 0,
                                       "inconclusive": 0, "decisions": 1 if i == 2 else 0}}}
               for i, d in enumerate(days)]
    monkeypatch.setattr(ledger, "recent",
                        lambda limit, kinds=None: list(reversed(tallies))
                        if kinds == ("GUARDIAN_TALLY",) else [])
    monkeypatch.setattr(guardian, "datetime",
                        SimpleNamespace(now=lambda tz=None: datetime(2026, 12, 19, tzinfo=IST)))
    guardian._tally.clear()
    b = guardian.report()["books"]["goldm"]
    assert b["clean_streak"] == 5 and b["ready"] is True
