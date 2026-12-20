"""/app — the Aegis phone shell, its manifest and the Autopilot feed.

The shell is static: every number comes from routes /control already uses, so
these tests pin what the shell itself owns — that it renders, points at its
own hashed assets, never caches, and that the Autopilot feed groups each
switch under exactly one book.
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
def client(cfg, monkeypatch):
    mgr = MagicMock()
    mgr.get_token_info.return_value = {"is_valid": True, "age_hours": 1.0, "reason": ""}
    monkeypatch.setattr("app.main.get_session_manager", lambda: mgr)
    app.dependency_overrides[get_current_settings] = lambda: cfg
    app.dependency_overrides[_auth_guard] = lambda: None
    from app import storage as _storage
    saved = _storage._factory          # the lifespan sets it; later files read it
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    _storage._factory = saved


def test_shell_renders_with_hashed_assets_and_no_cache(client):
    r = client.get("/app")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == "no-cache"
    html = r.text
    assert '/static/aegis.css?v=' in html and '/static/aegis.js?v=' in html
    assert 'href="/app/manifest.json"' in html
    for tab in ("now", "books", "vol", "autopilot"):
        assert f'data-go="{tab}"' in html
    assert 'id="ask-sheet"' in html and 'id="safety-sheet"' in html


def test_shell_shows_the_mode(client, cfg):
    from app.main import _dry_run
    html = client.get("/app").text
    assert ('PAPER' if _dry_run(cfg) else 'LIVE') in html


def test_every_aegis_route_is_behind_the_login_guard():
    # The manifest stays public: browsers fetch it without cookies.
    paths = {"/app", "/api/app/autopilot"}
    seen = set()
    for r in app.routes:
        if getattr(r, "path", None) in paths:
            deps = {d.call for d in r.dependant.dependencies}
            assert _auth_guard in deps, r.path
            seen.add(r.path)
    assert seen == paths


def test_assets_served(client):
    for name in ("aegis.css", "aegis.js"):
        assert client.get(f"/static/{name}").status_code == 200


def test_manifest_scoped_to_app(client):
    m = client.get("/app/manifest.json").json()
    assert m["start_url"] == "/app" and m["scope"] == "/app"
    assert m["display"] == "standalone"
    assert m["icons"]


def test_autopilot_groups_every_switch_once(client, cfg):
    d = client.get("/api/app/autopilot").json()
    names = [b["name"] for b in d["books"]]
    assert names == ["NATURALGAS", "CRUDEOILM", "GOLDM", "SILVERM", "BANKNIFTY"]
    keys = [s["key"] for b in d["books"] for s in b["switches"]] + [s["key"] for s in d["other"]]
    assert len(keys) == len(set(keys))
    from app import switches
    assert set(keys) == {s["key"] for s in switches.all_states(cfg)}
    for b in d["books"]:
        assert b["armed"] == sum(1 for s in b["switches"] if s["on"])


def test_autopilot_carries_guardian_status(client):
    d = client.get("/api/app/autopilot").json()
    ng = next(b for b in d["books"] if b["name"] == "NATURALGAS")
    assert set(ng["guardian"]) == {"ng_band", "ng_fmove"}
    for s in ng["guardian"].values():
        assert s["authority"] is False


def test_autopilot_flags_double_hedging(client, monkeypatch):
    from app import switches
    real = switches.all_states

    def fake(settings):
        out = []
        for s in real(settings):
            s = dict(s)
            if s["key"] in ("ng_hedge", "ng_fmove_hedge"):
                s["on"] = True
            out.append(s)
        return out
    monkeypatch.setattr(switches, "all_states", fake)
    d = client.get("/api/app/autopilot").json()
    ng = next(b for b in d["books"] if b["name"] == "NATURALGAS")
    assert ng["double_hedging"] is True
    cr = next(b for b in d["books"] if b["name"] == "CRUDEOILM")
    assert cr["double_hedging"] is False


# ── Per-scrip settings sheet ─────────────────────────────────────────────────

@pytest.fixture
def overrides_file(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "_OVERRIDES_PATH", str(tmp_path / "overrides.json"))
    state.clear_hedge_tunables("ng")
    yield
    state.clear_hedge_tunables("ng")


def test_autopilot_carries_each_engines_thresholds(client, cfg):
    from app import hedge_tunables
    books = {b["name"]: b for b in client.get("/api/app/autopilot").json()["books"]}
    band = next(s for s in books["NATURALGAS"]["switches"] if s["key"] == "ng_hedge")
    t = band["tunables"]
    assert t["slug"] == "ng"
    keys = [i["key"] for i in t["items"]]
    assert keys == [x.key for x in hedge_tunables.get_engine("ng").tunables]
    first = t["items"][0]
    assert {"value", "default", "lo", "hi", "step", "unit", "overridden"} <= set(first)
    assert first["value"] == hedge_tunables.effective(cfg, "ng", first["key"])


def test_app_saves_clamps_and_resets_thresholds(client, cfg, overrides_file):
    from app import hedge_tunables
    eng = hedge_tunables.get_engine("ng")
    tun = eng.tunables[0]
    r = client.post("/api/tunables/ng", json={"values": {tun.key: tun.hi * 10}})
    assert r.status_code == 200
    item = next(i for i in r.json()["tunables"]["items"] if i["key"] == tun.key)
    assert item["value"] == tun.coerce(tun.hi) and item["overridden"]      # clamped to the rail
    assert hedge_tunables.effective(cfg, "ng", tun.key) == tun.coerce(tun.hi)

    r = client.post("/api/tunables/ng", json={"reset": True})
    item = next(i for i in r.json()["tunables"]["items"] if i["key"] == tun.key)
    assert not item["overridden"] and item["value"] == item["default"]


def test_app_threshold_route_refuses_bad_input(client, overrides_file):
    assert client.post("/api/tunables/nope", json={"values": {}}).status_code == 404
    assert client.post("/api/tunables/ng", content="x",
                       headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/tunables/ng", json={"values": [1]}).status_code == 400


def test_threshold_route_is_behind_the_login_guard():
    r = next(r for r in app.routes if getattr(r, "path", None) == "/api/tunables/{slug}")
    assert _auth_guard in {d.call for d in r.dependant.dependencies}


def test_shell_has_the_scrip_sheet(client):
    assert 'id="scrip-sheet"' in client.get("/app").text


# ── the rest of the classic desk, as JSON for /app ──────────────────────────

def test_settings_feed_has_schedule_session_risk_and_pickers(client, cfg):
    d = client.get("/api/app/settings").json()
    assert d["schedule"] and {"hhmm", "label", "status", "enabled"} <= set(d["schedule"][0])
    assert all("&" not in e["label"] for e in d["schedule"])        # plain text, no entities
    assert d["session"]["valid"] is True and d["session"]["age_hours"] == 1.0
    keys = {r["key"] for r in d["risk"]}
    assert {"max_daily_loss", "max_trades_per_day", "sl_pct"} <= keys
    sl = next(r for r in d["risk"] if r["key"] == "sl_pct")
    assert sl["value"] == pytest.approx(cfg.SL_PREMIUM_PCT * 100)  # shown in % like the form takes
    assert set(d["ema"]) == {"active", "allowed"} and set(d["orderflow"]) == {"active", "allowed"}
    assert {"start", "end", "no_entry_on_expiry_day"} <= set(d["entry_window"])


def test_schedule_html_unchanged_by_the_split(cfg):
    from app.main import _schedule_entries, _todays_schedule
    html, nxt = _todays_schedule(cfg)
    entries, nxt2, _ = _schedule_entries(cfg)
    assert nxt == nxt2
    assert html.count("<li class=") >= len(entries)
    for e in entries:
        assert e["hhmm"] in html


def test_activity_segments(client):
    for seg in ("orders", "gtts", "closed"):
        r = client.get(f"/api/app/activity?seg={seg}&days=7")
        assert r.status_code == 200, seg
        assert isinstance(r.json()["rows"], list)
    assert "perf_days" in client.get("/api/app/activity?seg=closed&days=0").json()
    assert client.get("/api/app/activity?seg=signals").status_code == 404


def test_activity_lists_a_closed_trade(client):
    import random
    from datetime import datetime
    import app.main as _main
    from app.config import IST
    from app.storage import ClosedTrade
    sym = f"NATURALGAS26JAN{random.randint(100000, 999999)}CE"
    with _main._SessionFactory() as s:
        row = ClosedTrade(position_id=random.randint(10**8, 10**9), exchange="MCX", tradingsymbol=sym,
                          entry_premium=10.0, exit_premium=12.0, pnl=2500.0, exit_reason="TARGET",
                          dry_run=True, opened_at=datetime.now(IST), closed_at=datetime.now(IST))
        s.add(row)
        s.commit()
        rid = row.id
    try:
        rows = client.get("/api/app/activity?seg=closed&days=1").json()["rows"]
        assert any(r["sym"] == sym and r["pnl"] == 2500.0 and r["paper"] for r in rows)
    finally:
        with _main._SessionFactory() as s:
            s.query(ClosedTrade).filter(ClosedTrade.id == rid).delete()
            s.commit()


def test_inbox_items_carry_their_answers(client, monkeypatch):
    from app import inbox
    item = inbox.PendingDecision(
        source=inbox.HEDGE, key="h1", title="Buy NG wing", detail="drawdown",
        approve=inbox.Decide("form", "/control/straddle-defense/hedge/decision", (("id", 7), ("ok", 1))),
        reject=inbox.Decide("json", "/x/reject", (), True))
    monkeypatch.setattr("app.main.inbox.collect", lambda session: [item])
    assert "approve" not in client.get("/api/inbox").json()["items"][0]   # badge feed stays bare
    r = client.get("/api/app/inbox")
    assert r.headers["cache-control"] == "no-store"
    it = r.json()["items"][0]
    assert it["approve"] == {"kind": "form", "url": "/control/straddle-defense/hedge/decision",
                             "fields": {"id": 7, "ok": 1}, "confirm_first": False}
    assert it["reject"]["confirm_first"] is True and it["detail"] == "drawdown"


def test_iv_screen_json(client):
    d = client.get("/api/iv-screen.json").json()
    assert {"enabled", "rows", "scanned", "usable"} <= set(d)


def test_iv_adhoc_json_refuses_bad_symbol(client, monkeypatch):
    import sys
    import types
    def boom(symbol, days, strikes_half):
        raise ValueError("unknown symbol")
    # app.iv_adhoc imports matplotlib at module load; the route only needs start_job
    monkeypatch.setitem(sys.modules, "app.iv_adhoc", types.SimpleNamespace(start_job=boom))
    r = client.post("/api/iv-adhoc", json={"symbol": "ZZZ"})
    assert r.status_code == 422 and "unknown" in r.json()["detail"]


def test_autopilot_carries_mode_buttons(client):
    d = client.get("/api/app/autopilot").json()
    rows = [s for b in d["books"] for s in b["switches"]] + d["other"]
    by = {r["key"]: r for r in rows}
    sil = by["silverm_fastmove"]["extras"]
    assert sil[0]["kind"] == "cycle" and sil[0]["url"] == "/control/silverm-fastmove/mode"
    modes = ("DISABLED", "ALERT", "AUTO")                 # state._SILVERM_FASTMOVE_MODES
    assert sil[0]["next"] == modes[(modes.index(sil[0]["value"]) + 1) % 3]
    gold = {e["label"]: e for e in by["goldm_hedge"]["extras"]}
    # Tier 2 is the BUY-option fallback in goldm_delta_hedge, Tier 3 the futures one
    assert gold["Tier 2 · BUY option"]["url"].endswith("fallback-buyopt/toggle")
    assert gold["Tier 3 · futures"]["url"].endswith("fallback-fut/toggle")


def test_new_app_routes_are_behind_the_login_guard():
    paths = {"/api/app/settings", "/api/app/activity", "/api/iv-screen.json", "/api/iv-adhoc", "/api/app/inbox"}
    seen = set()
    for r in app.routes:
        if getattr(r, "path", None) in paths:
            assert _auth_guard in {d.call for d in r.dependant.dependencies}, r.path
            seen.add(r.path)
    assert seen == paths
