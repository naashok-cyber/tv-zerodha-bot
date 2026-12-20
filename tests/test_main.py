"""Tests for app/main.py — all offline; Kite, DB, and lifespan fully controlled."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from cachetools import TTLCache
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.config import IST, Settings
from app.main import app, get_current_settings, get_db_session
from app.storage import Alert, AppError, Base, Gtt, Instrument, Order, Position
from app.watcher import EntryFilledEvent


# ── Shared test config ────────────────────────────────────────────────────────

_TV_IP = "52.89.214.238"   # first real TradingView IP
_SECRET = "test-hmac-secret"


def _test_settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        WEBHOOK_SECRET=_SECRET,
        DRY_RUN=True,
        TV_ALLOWED_IPS=[_TV_IP],
        DATABASE_URL="sqlite:///:memory:",
        DASHBOARD_PASSWORD="",       # open dashboard for smoke tests
        KITE_API_KEY="fake_key",
        SECRET_KEY="",               # no encryption needed in these tests
        PBKDF2_ITERATIONS=1,
        ENTRY_WINDOW_START="00:00",  # open all day so tests aren't time-of-day sensitive
        ENTRY_WINDOW_END="23:59",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_session_factory():
    """In-memory SQLite with StaticPool so route handler and background task share one DB."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _payload(**overrides) -> dict:
    base = {
        "symbol": "NIFTY",
        "action": "BUY",
        "price": 19500.0,
        "timeframe": "5",
        "alert_id": "tv_test_001",
        "timestamp": "2026-04-26T10:00:00+00:00",
    }
    base.update(overrides)
    return base


@pytest.fixture()
def client(monkeypatch):
    """TestClient with in-memory DB, overridden settings, fresh idempotency cache."""
    factory = _make_session_factory()
    settings = _test_settings()

    monkeypatch.setattr(main_module, "_SessionFactory", factory)
    monkeypatch.setattr(main_module, "_idempotency_cache", TTLCache(maxsize=10_000, ttl=86_400))

    def _override_db():
        with factory() as s:
            yield s

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_settings] = lambda: settings

    with TestClient(app) as c:
        yield c, factory

    app.dependency_overrides.clear()


# ── Webhook: auth & validation ────────────────────────────────────────────────

def test_webhook_valid_payload_returns_202_and_persists_alert(client) -> None:
    c, factory = client
    resp = c.post(
        "/webhook",
        json=_payload(),
        headers={"X-Forwarded-For": _TV_IP},
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"

    with factory() as session:
        rows = session.query(Alert).all()
    assert len(rows) == 1
    assert rows[0].tv_ticker == "NIFTY"
    assert rows[0].action == "BUY"


def test_webhook_invalid_price_returns_422(client) -> None:
    c, _ = client
    resp = c.post(
        "/webhook",
        json=_payload(price=0),
        headers={"X-Forwarded-For": _TV_IP},
    )
    assert resp.status_code == 422


def test_webhook_blocked_ip_returns_401(client) -> None:
    c, _ = client
    resp = c.post(
        "/webhook",
        json=_payload(),
        headers={"X-Forwarded-For": "9.9.9.9"},
    )
    assert resp.status_code == 401
    assert "allowlist" in resp.json()["detail"].lower()


def test_webhook_duplicate_returns_202_duplicate_one_db_row(client) -> None:
    c, factory = client
    payload = _payload()
    headers = {"X-Forwarded-For": _TV_IP}

    r1 = c.post("/webhook", json=payload, headers=headers)
    r2 = c.post("/webhook", json=payload, headers=headers)

    assert r1.status_code == 202
    assert r1.json()["status"] == "queued"
    assert r2.status_code == 202
    assert r2.json()["status"] == "duplicate"

    with factory() as session:
        rows = session.query(Alert).all()
    assert len(rows) == 1


def test_webhook_unknown_field_returns_422(client) -> None:
    c, _ = client
    resp = c.post(
        "/webhook",
        json=_payload(extra_unknown_field="oops"),
        headers={"X-Forwarded-For": _TV_IP},
    )
    assert resp.status_code == 422


# ── Webhook: background task routing ─────────────────────────────────────────

def test_webhook_naturalgas_routes_to_ng_branch(client, caplog) -> None:
    c, _ = client
    import logging
    with caplog.at_level(logging.INFO, logger="app.main"):
        resp = c.post(
            "/webhook",
            json=_payload(symbol="NATURALGAS", alert_id="ng_test_001"),
            headers={"X-Forwarded-For": _TV_IP},
        )
    assert resp.status_code == 202
    # NG branch is now wired; with no instruments in DB the expiry resolution fails gracefully
    assert any("NG" in r.message or "NATURALGAS" in r.message for r in caplog.records)


def test_webhook_dry_run_logs_dry_run_message(client, caplog) -> None:
    c, _ = client
    import logging
    with caplog.at_level(logging.INFO, logger="app.main"):
        resp = c.post(
            "/webhook",
            json=_payload(alert_id="dry_test_001"),
            headers={"X-Forwarded-For": _TV_IP},
        )
    assert resp.status_code == 202
    assert any("DRY_RUN" in r.message for r in caplog.records)


# ── Strategy scorecard grouping ───────────────────────────────────────────────

def test_scorecard_group_collapses_per_trade_ids() -> None:
    from app.main import _scorecard_group

    # Per-trade-unique ids collapse into stable buckets
    assert _scorecard_group("1780293014253") == "tv_webhook"
    assert _scorecard_group("2026-05-12T16:02:13Z") == "tv_webhook"
    assert _scorecard_group("BANKNIFTY-1781511000000") == "tv_webhook"
    assert _scorecard_group("voice_b5caa55a") == "voice"
    assert _scorecard_group("straddle_8419962c") == "voice_straddle"
    assert _scorecard_group(None) == "manual"
    # Stable ids pass through unchanged
    assert _scorecard_group("sched_straddle_CRUDEOILM") == "sched_straddle_CRUDEOILM"
    assert _scorecard_group("ws_NATURALGAS_0905") == "ws_NATURALGAS_0905"
    assert _scorecard_group("my_supertrend_v2") == "my_supertrend_v2"


# ── Kite callback ─────────────────────────────────────────────────────────────

def test_kite_callback_success_returns_200_html(client) -> None:
    c, _ = client
    mock_mgr = MagicMock()
    mock_mgr.handle_callback.return_value = "fake_access_token"
    with patch("app.main.get_session_manager", return_value=mock_mgr):
        resp = c.get("/kite/callback?status=success&request_token=tok123")
    assert resp.status_code == 200
    assert "Login complete" in resp.text
    mock_mgr.handle_callback.assert_called_once_with("tok123")


def test_kite_callback_failure_returns_400(client) -> None:
    c, _ = client
    resp = c.get("/kite/callback?status=failed&request_token=")
    assert resp.status_code == 400


# ── healthz ───────────────────────────────────────────────────────────────────

def test_healthz_returns_expected_shape(client) -> None:
    c, _ = client
    with patch("app.main.get_session_manager") as mock_factory:
        mock_factory.return_value._load_token.return_value = None
        resp = c.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "token_age_hours" in body
    assert "dry_run" in body
    assert body["dry_run"] is True


# ── The Book — five segments of the trade record ─────────────────────────────

def test_book_segments_all_render(client) -> None:
    """Every segment answers 200 and carries the switcher back to the others."""
    c, _ = client
    for seg, marker in (
        ("positions", "id='pos-wrap'"),
        ("orders", "<div class='ct'>Orders</div>"),
        ("gtts", "GTT / Stop-Loss Orders"),
        ("closed", "Closed Trades"),
        ("signals", "<div class='ct'>Signals</div>"),
    ):
        resp = c.get(f"/book?seg={seg}")
        assert resp.status_code == 200, seg
        html = resp.text
        assert marker in html, seg
        assert "class='bookbar'" in html, seg
        # the switcher reaches every other segment from wherever you are
        for other in ("positions", "orders", "gtts", "closed", "signals"):
            assert f"/book?seg={other}&days=" in html, (seg, other)


def test_book_rejects_an_unknown_segment_instead_of_erroring(client) -> None:
    """A stale bookmark lands on Positions, not a 500."""
    c, _ = client
    resp = c.get("/book?seg=../etc/passwd")
    assert resp.status_code == 200
    assert "id='pos-wrap'" in resp.text


def test_book_closed_segment_carries_the_whole_review(client) -> None:
    """Closed absorbed what /history held: 90-day performance tiles, the
    equity curve, the heatmap, the strategy scorecard and the 48h feed."""
    c, _ = client
    resp = c.get("/book?seg=closed")
    assert resp.status_code == 200
    html = resp.text
    assert "Performance &mdash; 90 days" in html
    assert "id='eq-chart'" in html
    assert "class='hm'" in html
    assert "Strategies &mdash; 90 days" in html
    assert "id='feed'" in html
    assert "window.__perf=" in html
    assert "Closed Trades" in html


def test_book_underlying_filter_cannot_break_out_of_an_href(client) -> None:
    """?u= is echoed into the day chips of the view it filtered."""
    c, _ = client
    resp = c.get("/book?seg=orders&u=' onmouseover%3Dalert(1) x%3D'")
    assert resp.status_code == 200
    # every byte of it is percent-encoded, so the apostrophe never reaches the
    # attribute it would otherwise have closed
    assert "u=%27%20onmouseover%3D" in resp.text
    assert "' onmouseover=" not in resp.text


def test_the_five_old_pages_redirect_into_the_book(client) -> None:
    """Bookmarks, the offline shell and installed home screens still work."""
    c, _ = client
    for path, seg in (("/orders", "orders"), ("/gtts", "gtts"),
                      ("/history", "closed"), ("/dashboard", "signals")):
        resp = c.get(path, follow_redirects=False)
        assert resp.status_code == 302, path
        assert resp.headers["location"].startswith(f"/book?seg={seg}"), path


# ── Inbox ────────────────────────────────────────────────────────────────────

def _proposed_hedge(factory, **kw):
    from app.storage import HedgeAction
    defaults = dict(
        straddle_key="k1", underlying="CRUDEOILM", exchange="MCX",
        mode="SEMI_AUTO", trigger="reactive", status="PROPOSED",
        ce_symbol="CRUDEOILM26SEP6000CE", pe_symbol="CRUDEOILM26SEP5600PE",
        quantity=10, est_cost=4200.0, confirm_token="tok-h",
        proposed_at=datetime.now(IST), dry_run=False,
    )
    defaults.update(kw)
    with factory() as s:
        h = HedgeAction(**defaults)
        s.add(h)
        s.commit()
        return h.id


def test_an_empty_inbox_says_so_rather_than_disappearing(client) -> None:
    c, _ = client
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        html = c.get("/control").text
    assert "Nothing waiting on you." in html
    assert "window.__inbox=0;" in html


def test_a_proposed_hedge_is_approvable_from_the_inbox(client) -> None:
    """One Approve button in the app, at the top of the panel it belongs to."""
    c, factory = client
    hid = _proposed_hedge(factory)
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        html = c.get("/control").text
    assert "window.__inbox=1;" in html
    assert "Buy wings on CRUDEOILM" in html
    assert f"value='{hid}'" in html
    assert "value='tok-h'" in html
    # Exactly one Approve/Reject pair in the whole page: the Straddle Defense
    # card states its proposal and links here rather than posting a second copy.
    assert html.count("action='/control/straddle-defense/hedge/decision'") == 2


def test_a_risk_vetoed_recommendation_cannot_be_approved_from_the_inbox(client) -> None:
    from app.commodity_agents.storage import AgentRun, CommodityRecommendation
    c, factory = client
    with factory() as s:
        run = AgentRun(run_id="r1", commodity="CRUDEOILM",
                       started_at=datetime.now(IST), status="COMPLETED")
        s.add(run)
        s.flush()
        s.add(CommodityRecommendation(
            run_pk=run.id, commodity="CRUDEOILM", created_at=datetime.now(IST),
            direction="SELL", strategy_type="short_straddle", confidence=0.7,
            status="PROPOSED", headline="Premium rich", suggested_lots=1,
            risk_vetoed=True))
        s.commit()
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        html = c.get("/control").text
    assert "risk-guard vetoed" in html
    assert "<button class='btn bm' type='button' disabled>" in html


def test_inbox_detail_is_escaped_not_rendered(client) -> None:
    """A headline is model output; it is text in the card, never markup."""
    from app.commodity_agents.storage import AgentRun, CommodityRecommendation
    c, factory = client
    with factory() as s:
        run = AgentRun(run_id="r2", commodity="GOLDM",
                       started_at=datetime.now(IST), status="COMPLETED")
        s.add(run)
        s.flush()
        s.add(CommodityRecommendation(
            run_pk=run.id, commodity="GOLDM", created_at=datetime.now(IST),
            direction="SELL", strategy_type="short_straddle", confidence=0.6,
            status="PROPOSED", headline="<img src=x onerror=alert(1)>",
            suggested_lots=1, risk_vetoed=False))
        s.commit()
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        html = c.get("/control").text
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "<img src=x" not in html


def test_api_inbox_counts_without_rendering_buttons(client) -> None:
    """The badge polls this from every page; it carries no confirm tokens."""
    c, factory = client
    _proposed_hedge(factory, expires_at=datetime.now(IST) + timedelta(seconds=45))
    resp = c.get("/api/inbox")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1 and body["expiring"] == 1
    assert body["items"][0]["source"] == "hedge"
    assert "tok-h" not in resp.text


def test_the_badge_script_loads_on_every_page_not_just_control(client) -> None:
    c, _ = client
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        assert "inbox.js" in c.get("/book").text
        assert "inbox.js" in c.get("/control").text


# ── Trade sheet ──────────────────────────────────────────────────────────────

def test_quick_trade_is_a_sheet_behind_a_floating_button(client) -> None:
    """It was a card at the foot of Home — a long scroll to place an order."""
    c, _ = client
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        html = c.get("/control").text
    assert 'id="qt-open"' in html                    # the floating button
    assert 'id="qt-sheet"' in html and 'id="qt-scrim"' in html
    assert 'class="sheet sheet-tall"' in html
    assert 'id="qt-panel"' not in html               # the old card is gone
    # every element quick-trade.js addresses survived the re-parenting
    for el in ("qt-text", "qt-parse-btn", "qt-confirm", "qt-exec-btn",
               "qt-cancel-btn", "qt-timer", "qt-result", "qt-channel-status"):
        assert f'id="{el}"' in html, el
    assert "trade-sheet.js" in html and "quick-trade.js" in html


def test_the_sheet_is_page_chrome_and_the_log_stays_on_the_panel(client) -> None:
    """The sheet is one tap from Markets too; a log inside a sheet is unread."""
    c, _ = client
    with patch("app.main.get_session_manager") as mf:
        mf.return_value.get_token_info.return_value = {"is_valid": True, "age_hours": 1}
        html = c.get("/control").text
    assert html.index('id="qt-log-card"') < html.index("</div><button class=\"fab\"")
    assert html.index('id="qt-sheet"') > html.index("id='settings'")


def test_the_markets_tiles_open_the_sheet_and_no_longer_approve() -> None:
    """One Approve button in the app: the Inbox. The tile states the verdict."""
    js = (Path(__file__).resolve().parents[1] / "app" / "static" / "vol-grid.js").read_text(encoding="utf-8")
    assert "data-trade=" in js and "window.zbTrade" in js
    assert "vgDecide" not in js
    assert "Answer in Inbox" in js


def test_no_page_but_the_inbox_carries_its_own_approve() -> None:
    """The success metric of the merge, asserted rather than remembered.

    Three surfaces used to POST /commodity-agents/decision with their own
    two-tap confirm token; the same recommendation could be approved from any
    of them. The Inbox owns that decision now and these pages link to it.
    """
    static = Path(__file__).resolve().parents[1] / "app" / "static"
    for name in ("vol-grid.js", "agents-dashboard.js", "agents-analyze.js",
                 "agents-desk.js"):
        js = (static / name).read_text(encoding="utf-8")
        assert "/decision" not in js, name
        assert "confirm_token" not in js, name
    # and the one place that does own it posts through app/inbox.py's transport
    assert "data-ibx" in (static / "inbox.js").read_text(encoding="utf-8")


def test_control_page_renders_swipe_carousel(client) -> None:
    """/control is one page with 3 swipeable panels: home/markets/settings.

    The trade record (Orders/GTTs/History/Alerts) is the Book tab now, which
    is a page of its own — so none of it, and none of the review content,
    may appear on /control.
    """
    c, _ = client
    with patch("app.main.get_session_manager") as mock_factory:
        mock_factory.return_value.get_token_info.return_value = {
            "is_valid": False, "age_hours": None, "reason": "no token",
        }
        resp = c.get("/control")
    assert resp.status_code == 200
    html = resp.text
    assert "class='strip'" in html             # annunciator strip (from _shell)
    # The tab bar comes from app/templates/shell.html, where attributes are
    # double-quoted; the panels below are still built in Python.
    assert 'class="tabbar"' in html            # bottom tab bar
    assert "id='swipe'" in html                # swipe carousel container
    for panel_id in ("home", "markets", "settings"):
        assert f"id='{panel_id}'" in html
    assert "id='more'" not in html             # the More panel is gone

    # Book is a tab but not a panel — it links out rather than scrolling.
    assert 'href="/book"' in html
    assert "class='morelinks'" not in html

    # Home panel: hero, live positions, straddle defense, quick trade
    assert "hero-pnl" in html
    assert "Open Positions" in html
    assert "id='pos-wrap'" in html
    assert "Straddle Defense" in html
    # The on/off control comes from the switch registry now; only the mode
    # button is still its own route.
    assert "data-switch='straddle_defense'" in html
    assert "/api/switch/straddle_defense" in html
    assert "/control/straddle-defense/mode" in html
    assert "mode ALERT" in html

    # Markets panel: one volatility tile per configured scrip, agent verdict
    # folded in. The standalone Commodity Intelligence card is gone.
    assert "id='vg-grid'" in html
    assert "id='ca-grid'" not in html

    # Settings panel: schedule, mode, risk controls, kite session,
    # background jobs, collapsible risk-params drawer
    assert "Today's Schedule" in html
    assert "class='rail'" in html
    assert "<details class='cfgd card'>" in html

    # Live polling moved into app/static/control-live.js; the page links it and
    # seeds it. What the page must still prove is that it seeds the sparklines
    # and does not fall back to a meta refresh.
    assert "control-live.js" in html
    assert "http-equiv='refresh'" not in html
    assert "window.__snaps=" in html

    live = (Path(__file__).resolve().parents[1] / "app" / "static"
            / "control-live.js").read_text(encoding="utf-8")
    assert "/api/control/summary" in live                       # summary poll

    # book.js is the one renderer for open positions, and it is what fetches
    # the greeks — control-live.js subscribes to it rather than fetching again.
    book = (Path(__file__).resolve().parents[1] / "app" / "static"
            / "book.js").read_text(encoding="utf-8")
    assert "/commodity-agents/portfolio-greeks" in book
    assert "/commodity-agents/portfolio-greeks" not in live

    # moved off /control onto the Book — must not duplicate here
    assert "Performance &mdash; 90 days" not in html
    assert "id='eq-chart'" not in html
    assert "id='feed'" not in html


def test_straddle_defense_mode_cycle_route(client, monkeypatch, tmp_path) -> None:
    """POST /control/straddle-defense/mode cycles ALERT → SEMI_AUTO and persists."""
    import app.state as state

    c, _ = client
    monkeypatch.setattr(state, "_OVERRIDES_PATH", str(tmp_path / "ovr.json"))
    state.set_straddle_defense_mode(None)
    try:
        resp = c.post("/control/straddle-defense/mode", follow_redirects=False)
        assert resp.status_code == 302
        assert state.get_straddle_defense_mode("ALERT") == "SEMI_AUTO"
        resp = c.post("/control/straddle-defense/mode", follow_redirects=False)
        assert resp.status_code == 302
        assert state.get_straddle_defense_mode("ALERT") == "AUTO"
    finally:
        state.set_straddle_defense_mode(None)


def test_straddle_defense_hedge_decision_route_bad_id(client) -> None:
    """Decision route degrades gracefully for an unknown proposal."""
    c, _ = client
    resp = c.post(
        "/control/straddle-defense/hedge/decision",
        data={"action_id": "99999", "token": "x", "decision": "approve"},
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_orderflow_page_and_api_render_without_bars(client) -> None:
    """/orderflow is read-only and must survive an empty recorder — the page falls
    back to an empty state, the JSON keeps its shape."""
    c, _ = client
    resp = c.get("/orderflow")
    assert resp.status_code == 200
    assert "Footprint" in resp.text

    resp = c.get("/api/orderflow/NATURALGAS")
    assert resp.status_code == 200
    body = resp.json()
    assert body["underlying"] == "NATURALGAS"
    assert body["bars"] == []
    for key in ("enabled", "bar_seconds", "session"):
        assert key in body


def test_orderflow_toggle_and_symbol_routes(client, monkeypatch, tmp_path) -> None:
    """Recorder on/off and the scrip chips persist through state overrides."""
    import app.state as state

    c, _ = client
    monkeypatch.setattr(state, "_OVERRIDES_PATH", str(tmp_path / "ovr.json"))
    state.set_orderflow_enabled(None)
    try:
        resp = c.post("/control/orderflow/toggle", follow_redirects=False)
        assert resp.status_code == 302
        assert state.is_orderflow_enabled(False) is True

        resp = c.post(
            "/control/orderflow/symbols", data={"symbol": "GOLDM"}, follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "GOLDM" in state.get_orderflow_symbols(["NATURALGAS"])

        # not in ORDERFLOW_ALLOWED_SYMBOLS — silently ignored, never subscribed
        before = list(state.get_orderflow_symbols(["NATURALGAS"]))
        c.post("/control/orderflow/symbols", data={"symbol": "RELIANCE"}, follow_redirects=False)
        assert state.get_orderflow_symbols(["NATURALGAS"]) == before
    finally:
        state.set_orderflow_enabled(None)
        state._ORDERFLOW_SYMBOLS_OVERRIDE = None


def test_control_summary_endpoint_shape(client) -> None:
    c, _ = client
    with patch("app.main.get_session_manager") as mock_factory:
        mock_factory.return_value.get_token_info.return_value = {
            "is_valid": True, "age_hours": 2.0, "reason": "",
        }
        resp = c.get("/api/control/summary")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("realized", "today_loss", "max_loss", "trades_today", "max_trades",
                "open_positions", "max_positions", "consec_losses", "consec_limit",
                "paper", "emergency_stop", "trade_mode", "session_valid", "next_label"):
        assert key in body
    assert body["session_valid"] is True
    assert body["paper"] is True


def test_health_returns_ok(client) -> None:
    c, _ = client
    resp = c.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# ── _on_entry_filled: GTT placement pipeline ──────────────────────────────────

def _seed_alert_order_instrument(factory, kite_order_id="ORD001",
                                  tradingsymbol="NIFTY2651923400CE", exchange="NFO"):
    """Insert Alert + Instrument + Order and return (alert_id, order_id)."""
    now = datetime.now(IST)
    with factory() as s:
        alert = Alert(
            received_at=now, strategy_id="t", tv_ticker="NIFTY1!", tv_exchange="",
            action="BUY", product="NRML", idempotency_key=f"k_{kite_order_id}",
            raw_payload="{}", processed=True,
        )
        s.add(alert)
        s.flush()
        instr = Instrument(
            instrument_token=99999, exchange_token=999,
            tradingsymbol=tradingsymbol, name="NIFTY",
            expiry=date(2026, 5, 19), strike=23400.0,
            tick_size=0.05, lot_size=75,
            instrument_type="CE", segment="NFO", exchange=exchange,
        )
        s.add(instr)
        order = Order(
            alert_id=alert.id, kite_order_id=kite_order_id,
            variety="regular", exchange=exchange, tradingsymbol=tradingsymbol,
            transaction_type="BUY", order_type="MARKET", product="NRML",
            quantity=75, status="PENDING", placed_at=now, updated_at=now, dry_run=False,
        )
        s.add(order)
        s.commit()
        return alert.id, order.id


def test_on_entry_filled_creates_position_and_gtt(monkeypatch) -> None:
    """Happy path: fill event → Position created, GTT placed on Kite, Gtt row ACTIVE."""
    factory = _make_session_factory()
    monkeypatch.setattr(main_module, "_SessionFactory", factory)
    _seed_alert_order_instrument(factory)

    mock_kite = MagicMock()
    mock_kite.place_gtt.return_value = {"trigger_id": 42}
    # LTP must be inside the GTT band (sl=210, target=480) to avoid immediate square-off.
    mock_kite.ltp.return_value = {"NFO:NIFTY2651923400CE": {"last_price": 300.0}}
    mock_mgr = MagicMock()
    mock_mgr.get_kite.return_value = mock_kite
    monkeypatch.setattr(main_module, "get_session_manager", lambda: mock_mgr)
    monkeypatch.setattr(main_module, "_pending_order_meta",
                        {"ORD001": {"instrument_type": "CE", "underlying": "NIFTY"}})

    settings = _test_settings(DRY_RUN=False, SL_PREMIUM_PCT=0.30, RR_RATIO=2.0)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    from app.main import _on_entry_filled
    _on_entry_filled(EntryFilledEvent(kite_order_id="ORD001", fill_price=300.0, fill_qty=75))

    with factory() as s:
        positions = s.query(Position).all()
        gtts = s.query(Gtt).all()
        order = s.query(Order).filter_by(kite_order_id="ORD001").first()

    assert len(positions) == 1, "Position must be created on fill"
    assert positions[0].entry_premium == pytest.approx(300.0)
    assert positions[0].current_sl == pytest.approx(210.0)   # 300 * (1 - 0.30)

    assert len(gtts) == 1, "Gtt row must be created"
    assert gtts[0].status == "ACTIVE"
    assert gtts[0].kite_gtt_id == 42
    assert gtts[0].sl_trigger == pytest.approx(210.0)
    assert gtts[0].target_trigger == pytest.approx(480.0)    # 300 + 2 * (300*0.30)

    assert order.status == "COMPLETE"
    assert mock_kite.place_gtt.call_count == 1


def test_on_entry_filled_fixed_inr_bands(monkeypatch) -> None:
    """Fixed ₹ SL/target bands (EMA analyzer) → GTT triggers give exactly that loss/gain.

    At qty=75, fill=300: SL band ₹3000 ⇒ 40-pt distance ⇒ sl=260 (loss 40*75=3000);
    target band ₹6000 ⇒ 80-pt distance ⇒ target=380 (gain 80*75=6000). The %-based
    SL_PREMIUM_PCT/RR settings must be ignored when the ₹ bands are present.
    """
    factory = _make_session_factory()
    monkeypatch.setattr(main_module, "_SessionFactory", factory)
    _seed_alert_order_instrument(factory)

    mock_kite = MagicMock()
    mock_kite.place_gtt.return_value = {"trigger_id": 77}
    mock_kite.ltp.return_value = {"NFO:NIFTY2651923400CE": {"last_price": 300.0}}
    mock_mgr = MagicMock()
    mock_mgr.get_kite.return_value = mock_kite
    monkeypatch.setattr(main_module, "get_session_manager", lambda: mock_mgr)
    monkeypatch.setattr(main_module, "_pending_order_meta",
                        {"ORD001": {"instrument_type": "CE", "underlying": "NIFTY",
                                    "entry_side": "BUY", "sl_inr": 3000.0, "target_inr": 6000.0}})

    # Deliberately unrelated %-based knobs — the fixed bands must win.
    settings = _test_settings(DRY_RUN=False, SL_PREMIUM_PCT=0.15, RR_RATIO=2.0)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    from app.main import _on_entry_filled
    _on_entry_filled(EntryFilledEvent(kite_order_id="ORD001", fill_price=300.0, fill_qty=75))

    with factory() as s:
        position = s.query(Position).one()
        gtt = s.query(Gtt).one()

    assert gtt.sl_trigger == pytest.approx(260.0)
    assert gtt.target_trigger == pytest.approx(380.0)
    assert (300.0 - gtt.sl_trigger) * 75 == pytest.approx(3000.0)      # loss at SL
    assert (gtt.target_trigger - 300.0) * 75 == pytest.approx(6000.0)  # gain at target
    assert position.current_sl == pytest.approx(260.0)


def test_on_entry_filled_gtt_failure_saves_position_and_logs_error(monkeypatch) -> None:
    """GTT placement fails → Position is still committed, AppError written, Gtt marked GTT_FAILED."""
    factory = _make_session_factory()
    monkeypatch.setattr(main_module, "_SessionFactory", factory)
    _seed_alert_order_instrument(factory, kite_order_id="ORD002")

    mock_kite = MagicMock()
    mock_kite.place_gtt.side_effect = Exception("Kite rejected GTT")
    # LTP must be inside the GTT band (sl=210, target=480) so the failure comes from
    # place_gtt, not the LTP pre-check triggering an immediate square-off.
    mock_kite.ltp.return_value = {"NFO:NIFTY2651923400CE": {"last_price": 300.0}}
    mock_mgr = MagicMock()
    mock_mgr.get_kite.return_value = mock_kite
    monkeypatch.setattr(main_module, "get_session_manager", lambda: mock_mgr)
    monkeypatch.setattr(main_module, "_pending_order_meta",
                        {"ORD002": {"instrument_type": "CE", "underlying": "NIFTY"}})

    settings = _test_settings(DRY_RUN=False, SL_PREMIUM_PCT=0.30, RR_RATIO=2.0)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    from app.main import _on_entry_filled
    _on_entry_filled(EntryFilledEvent(kite_order_id="ORD002", fill_price=300.0, fill_qty=75))

    with factory() as s:
        positions = s.query(Position).all()
        gtts = s.query(Gtt).all()
        errors = s.query(AppError).all()

    assert len(positions) == 1, "Position must be saved even when GTT placement fails"
    assert len(gtts) == 1, "Gtt row must be created (as audit trail)"
    assert gtts[0].status == "GTT_FAILED"
    assert gtts[0].kite_gtt_id is None

    assert len(errors) == 1, "AppError must be written so /status shows the failure"
    assert errors[0].error_type == "GttPlacementError"
    assert "Kite rejected GTT" in errors[0].message


def test_watch_order_registered_after_session_commit(monkeypatch) -> None:
    """watch_order must be called only after the Order row is committed.

    Before the fix, watch_order was called before session.commit(), so
    _on_entry_filled could not find the Order (race condition). This test
    verifies the fix: when watch_order fires, the Order is already visible
    in a fresh DB session.
    """
    factory = _make_session_factory()
    settings = _test_settings(DRY_RUN=False, ENTRY_WINDOW_START="00:00", ENTRY_WINDOW_END="23:59")
    monkeypatch.setattr(main_module, "_SessionFactory", factory)

    # Seed Alert + Instrument so resolve_expiry / select_strike can be mocked
    now = datetime.now(IST)
    with factory() as s:
        alert = Alert(
            received_at=now, strategy_id="t", tv_ticker="NIFTY1!", tv_exchange="",
            action="BUY", product="NRML", idempotency_key="race_test_key",
            raw_payload="{}", processed=False,
        )
        s.add(alert)
        s.commit()
        alert_id = alert.id

    committed_when_watched: list[bool] = []

    mock_watcher = MagicMock()
    def _check_committed(order_id: str, kite_fetcher=None) -> None:
        # Open a fresh session — exactly what _on_entry_filled does
        with factory() as s:
            row = s.query(Order).filter_by(kite_order_id=order_id).first()
            committed_when_watched.append(row is not None)
    mock_watcher.watch_order.side_effect = _check_committed
    monkeypatch.setattr(main_module, "_watcher", mock_watcher)

    # Mock Kite + expiry/strike chain
    from app.expiry_resolver import ResolvedExpiry
    from app.strike_selector import StrikeSelection

    mock_instr = MagicMock()
    mock_instr.lot_size = 75
    mock_instr.exchange = "NFO"
    mock_instr.tradingsymbol = "NIFTY2651923400CE"

    mock_selection = MagicMock()
    mock_selection.instrument = mock_instr
    mock_selection.option_ltp = 300.0

    mock_kite = MagicMock()
    mock_kite.quote.return_value = {"NSE:NIFTY 50": {"last_price": 23400.0}}
    mock_mgr = MagicMock()
    mock_mgr.get_token_info.return_value = {"is_valid": True, "age_hours": 1, "reason": None}
    mock_mgr.get_kite.return_value = mock_kite
    monkeypatch.setattr(main_module, "get_session_manager", lambda: mock_mgr)

    monkeypatch.setattr(main_module, "resolve_expiry",
                        lambda *a, **kw: ResolvedExpiry(date(2026, 5, 21), 7, "NEAREST_WEEKLY"))
    monkeypatch.setattr(main_module, "select_strike", lambda *a, **kw: mock_selection)
    monkeypatch.setattr(main_module, "place_entry", lambda *a, **kw: "RACE_ORD_001")
    monkeypatch.setattr(main_module, "risk", MagicMock(
        check_risk_gates=lambda *a, **kw: None,
        compute_futures_qty=lambda *a, **kw: 75,
        daily_loss_remaining=MagicMock(return_value=__import__("decimal").Decimal("10000")),
    ))

    from app.main import _process_alert
    from app.schemas import AlertPayload
    payload = AlertPayload(
        symbol="NIFTY1!", action="BUY", price=23400.0,
        timeframe="5", alert_id="race_test_key",
        timestamp=now,
    )
    _process_alert(alert_id, payload, settings)

    assert committed_when_watched, "watch_order was never called"
    assert all(committed_when_watched), (
        "watch_order fired before Order was committed — race condition still present"
    )
