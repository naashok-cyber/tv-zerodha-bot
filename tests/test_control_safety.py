"""The two controls on /control that can move real money: the paper/live flip
and the flatten-everything drawer.

Both are guarded rather than immediate, and the guards are the whole point of
the tests — a green path here is worth less than a refusal that holds.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app import state
from app.config import Settings, get_settings
from app.main import _auth_guard, app, get_current_settings


@pytest.fixture
def cfg() -> Settings:
    return get_settings()


@pytest.fixture
def kite() -> MagicMock:
    k = MagicMock()
    k.positions.return_value = {"net": []}
    return k


@pytest.fixture
def client(cfg, kite, monkeypatch):
    session_mgr = MagicMock()
    session_mgr.get_token_info.return_value = {
        "is_valid": True, "age_hours": 2.0, "reason": "",
    }
    session_mgr.get_kite.return_value = kite
    monkeypatch.setattr("app.main.get_session_manager", lambda: session_mgr)

    app.dependency_overrides[get_current_settings] = lambda: cfg
    app.dependency_overrides[_auth_guard] = lambda: None
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _paper(cfg) -> bool:
    from app.main import _dry_run
    return _dry_run(cfg)


# ── paper / live ─────────────────────────────────────────────────────────────

def test_flip_needs_the_destination_named_back(client, cfg):
    before = _paper(cfg)
    r = client.post("/control/paper-mode/toggle")
    assert r.status_code == 400
    assert r.json()["reason"] == "unconfirmed"
    assert _paper(cfg) is before


def test_flip_succeeds_against_a_flat_book(client, cfg):
    want = "LIVE" if _paper(cfg) else "PAPER"
    before = _paper(cfg)
    r = client.post("/control/paper-mode/toggle", data={"confirm": want})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert _paper(cfg) is not before


def test_flip_is_refused_while_any_leg_is_open(client, cfg, kite):
    """A flip to PAPER under a live short straddle would simulate its next
    defensive wing and leave the real short legs naked."""
    kite.positions.return_value = {"net": [
        {"tradingsymbol": "CRUDEOILM25SEP5900CE", "quantity": -10},
        {"tradingsymbol": "CRUDEOILM25SEP5900PE", "quantity": 0},
    ]}
    want = "LIVE" if _paper(cfg) else "PAPER"
    before = _paper(cfg)
    r = client.post("/control/paper-mode/toggle", data={"confirm": want})
    assert r.status_code == 409
    body = r.json()
    assert body["reason"] == "not_flat"
    assert body["open"] == 1                       # the zero-qty leg is not open
    assert "CRUDEOILM25SEP5900CE" in body["symbols"]
    assert _paper(cfg) is before


def test_flip_is_refused_when_the_book_cannot_be_read(client, cfg, kite):
    """Unreadable is not flat. Guessing the friendly answer here is how a live
    book ends up managed by the paper engine."""
    kite.positions.side_effect = RuntimeError("token expired")
    want = "LIVE" if _paper(cfg) else "PAPER"
    before = _paper(cfg)
    r = client.post("/control/paper-mode/toggle", data={"confirm": want})
    assert r.status_code == 409
    assert r.json()["reason"] == "broker_unreadable"
    assert _paper(cfg) is before


def test_the_button_asks_for_the_destination_it_will_send(client, cfg):
    html = client.get("/control").text
    want = "LIVE" if _paper(cfg) else "PAPER"
    assert f"data-want='{want}'" in html
    assert "action='/control/paper-mode/toggle'" not in html   # no plain submit


# ── flatten ──────────────────────────────────────────────────────────────────

def test_flatten_needs_the_word(client):
    r = client.post("/api/flatten", data={"confirm": "yes"})
    assert r.status_code == 400
    assert state.is_emergency_stop() is False


def test_flatten_stops_entries_before_it_closes_anything(client, monkeypatch):
    """If the squareoff dies half way, the half-flat book must not keep taking
    new entries, so the stop is engaged first and never lifted."""
    seen: list[bool] = []

    def _fake_squareoff(factory, exchanges, reason="", shorts_first=False):
        seen.append(state.is_emergency_stop())
        return 2

    monkeypatch.setattr("app.scheduler.eod_squareoff_job", _fake_squareoff)
    r = client.post("/api/flatten", data={"confirm": "FLATTEN"})
    assert r.status_code == 200, r.text
    assert seen and all(seen), "entries were still open while flattening"
    assert r.json()["emergency_stop"] is True
    assert state.is_emergency_stop() is True


def test_flatten_closes_mcx_before_nse(client, monkeypatch):
    """MCX runs to 23:30 and carries the short commodity books; it goes first."""
    order: list[tuple] = []

    def _fake_squareoff(factory, exchanges, reason="", shorts_first=False):
        order.append((tuple(exchanges), shorts_first))
        return 0

    monkeypatch.setattr("app.scheduler.eod_squareoff_job", _fake_squareoff)
    client.post("/api/flatten", data={"confirm": "FLATTEN"})
    assert order[0][0] == ("MCX",)
    assert all(shorts_first for _, shorts_first in order)
