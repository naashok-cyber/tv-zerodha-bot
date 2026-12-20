"""Item 12: people, instances and the paper-only lock.

The lock is the part worth the most: a paper-only instance must refuse real
broker writes even when every other setting says LIVE.
"""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import instance, state, users
from app.config import get_settings
from app.main import app, get_current_settings
from app.main import get_db_session as main_db_session
from app.storage import AppUser, WebSession, get_db_session, init_db


@pytest.fixture
def cfg():
    return get_settings()


@pytest.fixture
def factory(tmp_path):
    return sessionmaker(bind=init_db(f"sqlite:///{tmp_path}/u.db"))


@pytest.fixture
def client(cfg, factory, monkeypatch):
    monkeypatch.setattr(cfg, "DASHBOARD_PASSWORD", "")
    users._FAILS.clear()

    def _db():
        with factory() as s:
            yield s
    app.dependency_overrides[get_current_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _db          # login routes
    app.dependency_overrides[main_db_session] = _db         # _auth_guard
    from app import storage as _storage
    saved = _storage._factory          # the lifespan sets it; later files read it
    with TestClient(app, base_url="https://testserver") as c:
        yield c
    app.dependency_overrides.clear()
    _storage._factory = saved
    users._FAILS.clear()


def _add(factory, name="spouse", pw="correct horse battery", disabled=False):
    from datetime import datetime, timezone
    with factory() as s:
        s.add(AppUser(username=name, display_name=name.title(), pw_hash=users.hash_password(pw),
                      created_at=datetime.now(timezone.utc), disabled=disabled))
        s.commit()


# ── passwords ────────────────────────────────────────────────────────────────

def test_hash_round_trip_and_salted():
    h = users.hash_password("pw-1234567890")
    assert h.startswith("scrypt$") and "pw-1234567890" not in h
    assert users.verify_password("pw-1234567890", h)
    assert not users.verify_password("pw-123456789", h)
    assert users.hash_password("pw-1234567890") != h
    assert not users.verify_password("x", "garbage")


def test_authenticate(cfg, factory, monkeypatch):
    monkeypatch.setattr(cfg, "DASHBOARD_PASSWORD", "")
    with factory() as db:
        assert users.authenticate(db, cfg, "anyone", "anything") == ""   # dev mode
    _add(factory)
    _add(factory, "gone", disabled=True)
    with factory() as db:
        assert users.authenticate(db, cfg, "Spouse", "correct horse battery") == "spouse"
        assert users.authenticate(db, cfg, "spouse", "wrong") is None
        assert users.authenticate(db, cfg, "gone", "correct horse battery") is None
        assert users.authenticate(db, cfg, "anyone", "anything") is None  # dev mode is over
    monkeypatch.setattr(cfg, "DASHBOARD_USERNAME", "owner")
    monkeypatch.setattr(cfg, "DASHBOARD_PASSWORD", "envpass")
    with factory() as db:
        assert users.authenticate(db, cfg, "owner", "envpass") == ""
        assert users.authenticate(db, cfg, "owner", "nope") is None


# ── sign-in route + guard ────────────────────────────────────────────────────

def test_adding_a_person_closes_an_open_instance(client, factory):
    assert client.get("/app", follow_redirects=False).status_code == 200   # dev mode
    client.cookies.clear()
    _add(factory)
    r = client.get("/app", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_stamps_the_person_on_the_session(client, factory):
    _add(factory)
    r = client.post("/auth/login", data={"username": "spouse", "password": "correct horse battery",
                                         "next": "/app"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app"
    assert "zb_session" in r.cookies or "zb_session" in client.cookies
    with factory() as s:
        assert s.query(WebSession).one().username == "spouse"
    me = client.get("/api/me").json()
    assert me["user"] == "spouse"
    assert me["instance"]["id"] == get_settings().INSTANCE_ID


def test_wrong_password_then_throttle(client, factory):
    _add(factory)
    for _ in range(users.FAIL_LIMIT):
        r = client.post("/auth/login", data={"username": "spouse", "password": "nope"},
                        follow_redirects=False)
        assert "error=1" in r.headers["location"]
    r = client.post("/auth/login", data={"username": "spouse", "password": "correct horse battery"},
                    follow_redirects=False)
    assert "error=2" in r.headers["location"]          # even the right password waits


@pytest.mark.parametrize("bad", ["//evil.example/x", "https://evil.example", "javascript:alert(1)", "\\\\evil"])
def test_next_only_same_site(client, factory, bad):
    _add(factory)
    r = client.post("/auth/login", data={"username": "spouse", "password": "correct horse battery",
                                         "next": bad}, follow_redirects=False)
    assert r.headers["location"] == "/control"


def test_login_page_names_the_instance_and_the_lock(client, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "INSTANCE_LABEL", "Second")
    monkeypatch.setattr(cfg, "INSTANCE_LIVE_ALLOWED", False)
    monkeypatch.setattr(cfg, "AEGIS_INSTANCES", f"A|Main|https://a.example;{cfg.INSTANCE_ID}|Second|https://b.example")
    client.cookies.clear()
    html = client.get("/login?next=%22%3E%3Cscript%3E").text
    assert "Second" in html and "Paper only" in html
    assert "<script>" not in html.split("<style>")[0] + html.split("</style>")[1]


# ── instances ────────────────────────────────────────────────────────────────

def test_instance_list_parsing(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "INSTANCE_ID", "B")
    monkeypatch.setattr(cfg, "AEGIS_INSTANCES",
                        "A|Main|https://a.example/;B|Second|https://b.example;C|Bad|javascript:alert(1);junk")
    ids = [(i.id, i.url) for i in instance.instances(cfg)]
    assert ids == [("A", "https://a.example"), ("B", "https://b.example")]
    assert instance.current(cfg).label == (cfg.INSTANCE_LABEL or "Second")
    monkeypatch.setattr(cfg, "AEGIS_INSTANCES", "")
    assert [i.id for i in instance.instances(cfg)] == ["B"]


def test_picker_and_setup_pages(client, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "AEGIS_INSTANCES", f"{cfg.INSTANCE_ID}|Main|https://a.example;Z|Other|https://z.example")
    monkeypatch.setattr(cfg, "KITE_API_SECRET", "s3cr3t-value-xyz")
    html = client.get("/instances").text
    assert "https://z.example/app" in html and "Other" in html
    html = client.get("/setup").text
    assert "/kite/callback" in html
    assert "s3cr3t-value-xyz" not in html


# ── paper-only lock ──────────────────────────────────────────────────────────

def test_lock_forces_paper_whatever_the_override(cfg, monkeypatch):
    state.set_paper_mode(False)
    assert state.is_paper_mode(False) is False
    monkeypatch.setattr(cfg, "INSTANCE_LIVE_ALLOWED", False)
    assert state.is_paper_mode(False) is True


def test_lock_refuses_live_flip(client, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "INSTANCE_LIVE_ALLOWED", False)
    r = client.post("/control/paper-mode/toggle", data={"confirm": "LIVE"})
    assert r.status_code == 409 and r.json()["reason"] == "paper_only_instance"


def test_lock_blocks_gateway_orders(cfg, monkeypatch):
    from app import gateway, ledger
    monkeypatch.setattr(cfg, "INSTANCE_LIVE_ALLOWED", False)
    events = []
    monkeypatch.setattr(ledger, "append", lambda kind, **kw: events.append(kind))
    kite = MagicMock()
    with pytest.raises(instance.PaperOnlyInstance):
        gateway.submit(kite, {"tradingsymbol": "NATURALGAS26DECFUT", "transaction_type": "SELL",
                              "quantity": 1, "exchange": "MCX"}, source="test")
    kite.place_order.assert_not_called()
    assert events == ["PAPER_LOCK_BLOCK"]


def test_lock_blocks_gtt(cfg, monkeypatch):
    from app import orders
    monkeypatch.setattr(cfg, "INSTANCE_LIVE_ALLOWED", False)
    kite = MagicMock()
    inst = MagicMock(tradingsymbol="CRUDEOILM26DEC6200CE", exchange="MCX", tick_size=Decimal("0.1"))
    with pytest.raises(instance.PaperOnlyInstance):
        orders.place_gtt_oco(kite, inst, 10, Decimal("150"), Decimal("151"), Decimal("90"),
                             Decimal("89"), Decimal("120"), "NRML", "SELL")
    kite.place_gtt.assert_not_called()


def test_unlocked_instance_unchanged(cfg):
    assert instance.live_allowed(cfg) is True
    instance.assert_live_allowed("x", cfg)


# ── shell commands ───────────────────────────────────────────────────────────

def test_cli_add_passwd_disable(factory, capsys):
    pw = iter(["first-password-1", "second-password-2"])
    ask = lambda: next(pw)                                      # noqa: E731
    assert users.main(["add", "Spouse", "--display", "S"], session_factory=factory, ask=ask) == 0
    assert users.main(["add", "spouse"], session_factory=factory, ask=ask) == 1
    from datetime import datetime, timedelta, timezone
    with factory() as s:
        now = datetime.now(timezone.utc)
        s.add(WebSession(token="t" * 64, created_at=now, expires_at=now + timedelta(hours=1),
                         username="spouse"))
        s.commit()
    assert users.main(["passwd", "spouse"], session_factory=factory, ask=ask) == 0
    with factory() as s:
        u = s.query(AppUser).one()
        assert users.verify_password("second-password-2", u.pw_hash)
        assert s.query(WebSession).count() == 0               # signed out
    assert users.main(["disable", "spouse"], session_factory=factory, ask=ask) == 0
    assert users.main(["passwd", "nobody"], session_factory=factory, ask=ask) == 1
    assert users.main(["add", "bad name!"], session_factory=factory, ask=ask) == 2
    users.main(["list"], session_factory=factory, ask=ask)
    assert "DISABLED" in capsys.readouterr().out
