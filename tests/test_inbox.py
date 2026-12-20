"""The one queue: three sources, one sort order, no single point of failure."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import inbox
from app.commodity_agents.storage import AgentRun, CommodityRecommendation
from app.config import IST
from app.storage import Base, HedgeAction

NOW = datetime(2026, 9, 7, 21, 30, tzinfo=IST)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _hedge(s, **kw) -> HedgeAction:
    defaults = dict(
        straddle_key="k1", underlying="CRUDEOILM", exchange="MCX",
        mode="SEMI_AUTO", trigger="reactive", status="PROPOSED",
        ce_symbol="CRUDEOILM26SEP6000CE", pe_symbol="CRUDEOILM26SEP5600PE",
        quantity=10, est_cost=4200.0, confirm_token="tok-h",
        proposed_at=NOW - timedelta(minutes=1),
        expires_at=NOW + timedelta(minutes=4), dry_run=False,
    )
    defaults.update(kw)
    h = HedgeAction(**defaults)
    s.add(h)
    s.commit()
    return h


def _rec(s, **kw) -> CommodityRecommendation:
    run = AgentRun(run_id=f"r{len(s.query(AgentRun).all())}", commodity="CRUDEOILM",
                   started_at=NOW, status="COMPLETED")
    s.add(run)
    s.flush()
    defaults = dict(
        run_pk=run.id, commodity="CRUDEOILM", created_at=NOW, direction="SELL",
        strategy_type="short_straddle", confidence=0.72, status="PROPOSED",
        headline="Premium rich, tape choppy", suggested_lots=2, risk_vetoed=False,
    )
    defaults.update(kw)
    r = CommodityRecommendation(**defaults)
    s.add(r)
    s.commit()
    return r


# ── the hedge source ─────────────────────────────────────────────────────────

def test_a_proposed_hedge_becomes_a_form_decision_carrying_its_own_token():
    """The transport is the endpoint that already owns the decision."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        h = _hedge(s)
        out = inbox._hedge_pending(s, NOW)
    assert len(out) == 1
    d = out[0]
    assert d.source == inbox.HEDGE and d.key == f"hedge:{h.id}"
    assert d.approve.kind == "form"
    assert d.approve.url == "/control/straddle-defense/hedge/decision"
    assert dict(d.approve.fields) == {"action_id": h.id, "token": "tok-h",
                                      "decision": "approve"}
    assert dict(d.reject.fields)["decision"] == "reject"
    assert d.expires_in_sec == 240


def test_only_proposed_hedges_are_listed(session):
    _hedge(session, status="ACTIVE")
    _hedge(session, status="REJECTED", confirm_token="t2")
    assert inbox._hedge_pending(session, NOW) == []


def test_a_paper_hedge_is_flagged_as_paper(session):
    _hedge(session, dry_run=True)
    assert inbox._hedge_pending(session, NOW)[0].paper is True


def test_a_naive_expiry_is_compared_in_the_session_timezone(session):
    """SQLite hands back naive datetimes; a crash here would empty the queue."""
    _hedge(session, expires_at=(NOW + timedelta(minutes=2)).replace(tzinfo=None))
    assert inbox._hedge_pending(session, NOW)[0].expires_in_sec == 120


def test_a_lapsed_proposal_is_not_pending(session):
    """straddle_defense refuses it and expires it on its next sweep."""
    _hedge(session, expires_at=NOW - timedelta(minutes=5))
    assert inbox._hedge_pending(session, NOW) == []


def test_a_proposal_with_no_ttl_at_all_stays_listed(session):
    _hedge(session, expires_at=None)
    d = inbox._hedge_pending(session, NOW)[0]
    assert d.expires_in_sec is None and d.expiring is False


# ── the agent source ─────────────────────────────────────────────────────────

def test_a_proposed_recommendation_becomes_a_two_step_json_decision(session):
    r = _rec(session)
    out = inbox._agent_pending(session)
    assert len(out) == 1
    d = out[0]
    assert d.source == inbox.AGENT and d.key == f"agent:{r.id}"
    assert d.approve.kind == "json" and d.approve.confirm_first is True
    assert d.approve.url == "/commodity-agents/decision"
    assert dict(d.approve.fields) == {"recommendation_id": r.id,
                                      "action": "approve", "lots": 2}
    assert ("lots", "2") in d.meta


def test_no_trade_verdicts_are_not_decisions(session):
    """There is nothing to approve — the whole verdict is 'do not trade'."""
    _rec(session, direction="NO_TRADE", strategy_type="none")
    assert inbox._agent_pending(session) == []


def test_a_risk_vetoed_recommendation_is_listed_but_blocked(session):
    """The endpoint 409s it; an Approve button that always fails is worse."""
    _rec(session, risk_vetoed=True)
    d = inbox._agent_pending(session)[0]
    assert d.blocked == "risk-guard vetoed"


# ── the voice source ─────────────────────────────────────────────────────────

def test_voice_orders_expire_before_they_are_listed(monkeypatch):
    calls: list[str] = []

    class _Store:
        def expire_all(self):
            calls.append("expire")

        def list_active(self):
            return [{"token": "vt", "action": "BUY", "underlying": "NIFTY",
                     "quantity": 75, "confidence": 0.91, "low_confidence": False,
                     "transcript": "buy one lot of nifty", "expires_in_sec": 40}]

    monkeypatch.setattr("app.voice.pending.get_store", lambda: _Store())
    out = inbox._voice_pending()
    assert calls == ["expire"]
    d = out[0]
    assert d.key == "voice:vt" and d.approve.kind == "json"
    assert dict(d.approve.fields) == {"confirmation_token": "vt", "approved": True}
    assert dict(d.reject.fields) == {"confirmation_token": "vt", "approved": False}
    assert d.expires_in_sec == 40 and d.expiring is True
    assert ("heard", "91%") in d.meta


# ── collect ──────────────────────────────────────────────────────────────────

def test_collect_sorts_soonest_deadline_first(session, monkeypatch):
    monkeypatch.setattr("app.voice.pending.get_store",
                        lambda: _FakeStore(expires_in_sec=30))
    _hedge(session, expires_at=NOW + timedelta(minutes=3))
    _rec(session)                                   # no deadline at all
    out = inbox.collect(session, NOW)
    assert [d.source for d in out] == [inbox.VOICE, inbox.HEDGE, inbox.AGENT]


def test_one_broken_source_does_not_take_the_queue_down(session, monkeypatch):
    """A /control that 500s on a voice hiccup is the worse failure."""
    def _boom():
        raise RuntimeError("voice store unavailable")

    monkeypatch.setattr(inbox, "_voice_pending", _boom)
    _hedge(session)
    out = inbox.collect(session, NOW)
    assert [d.source for d in out] == [inbox.HEDGE]


def test_an_empty_book_is_an_empty_queue(session, monkeypatch):
    monkeypatch.setattr("app.voice.pending.get_store", lambda: _FakeStore(None))
    assert inbox.collect(session, NOW) == []


class _FakeStore:
    def __init__(self, expires_in_sec: int | None):
        self._e = expires_in_sec

    def expire_all(self):
        pass

    def list_active(self):
        if self._e is None:
            return []
        return [{"token": "vt", "action": "BUY", "underlying": "NIFTY",
                 "quantity": 75, "confidence": 0.9, "low_confidence": False,
                 "transcript": "buy nifty", "expires_in_sec": self._e}]
