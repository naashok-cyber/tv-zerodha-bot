"""Live futures tape (app/live_tape.py), payoff books (app/payoff.py), the
watcher's pinned tokens, and the /payoff + tape routes."""
from __future__ import annotations

import json
import math
import threading
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import live_tape, payoff
from app.config import IST, Settings
from app.live_tape import LiveTape, Quote, _Contract, _Scrip, apply_tick
from app.storage import Base, Instrument
from app.watcher import OrderWatcher


# ── watcher: pinned tokens ────────────────────────────────────────────────────

def _watcher():
    ticker = MagicMock()
    w = OrderWatcher(ticker_factory=MagicMock(return_value=ticker))
    w.start(api_key="k", access_token="t")
    return w, ticker


def test_pinned_token_survives_unsubscribe() -> None:
    w, ticker = _watcher()
    w.pin([111])
    w.subscribe([222])
    w.unsubscribe([111, 222])
    ticker.unsubscribe.assert_called_once_with([222])
    assert 111 in w._subscribed_tokens and 222 not in w._subscribed_tokens


def test_unsubscribe_of_only_pinned_tokens_is_a_noop() -> None:
    w, ticker = _watcher()
    w.pin([111])
    w.unsubscribe([111])
    ticker.unsubscribe.assert_not_called()


def test_plain_resubscribe_keeps_full_mode() -> None:
    """A second consumer's subscribe() must not knock a depth token back to quote mode."""
    w, ticker = _watcher()
    w.subscribe_full([111])
    ticker.set_mode.reset_mock()
    w.subscribe([111])
    ticker.set_mode.assert_called_once()
    assert 111 in ticker.set_mode.call_args[0][1]


# ── tick folding ─────────────────────────────────────────────────────────────

def test_apply_tick_reads_full_mode_fields_and_drops_zero_padded_depth() -> None:
    q = Quote()
    apply_tick(q, {
        "last_price": 284.8, "ohlc": {"open": 282, "high": 286, "low": 281, "close": 282.1},
        "average_traded_price": 283.9, "volume_traded": 1200, "oi": 5000,
        "depth": {"buy": [{"price": 284.7, "quantity": 2}], "sell": [{"price": 0, "quantity": 0}]},
    }, at=100.0)
    assert (q.ltp, q.close, q.vwap, q.volume, q.oi) == (284.8, 282.1, 283.9, 1200, 5000)
    assert q.bid == 284.7 and q.ask is None
    assert q.at == 100.0 and not q.seeded


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _tape(tmp_path, clock=None, notify=None) -> LiveTape:
    t = LiveTape(session_factory=MagicMock(), settings_fn=MagicMock(),
                 notify_fn=notify, alerts_path=str(tmp_path / "alerts.json"),
                 clock=clock or Clock())
    t._scrips["NATURALGAS"] = _Scrip("NATURALGAS", fut=_Contract("NATURALGAS26NOVFUT", 7, "MCX"),
                                     nxt=_Contract("NATURALGAS26DECFUT", 8, "MCX"))
    t._quotes[7] = Quote()
    t._quotes[8] = Quote()
    return t


def test_ticks_update_snapshot_and_one_second_history(tmp_path) -> None:
    clock = Clock()
    t = _tape(tmp_path, clock)
    t.on_ticks([{"instrument_token": 7, "last_price": 280.0}, {"instrument_token": 99, "last_price": 1}])
    clock.t += 0.4
    t.on_ticks([{"instrument_token": 7, "last_price": 280.5}])     # same second → replaces
    clock.t += 1.0
    t.on_ticks([{"instrument_token": 7, "last_price": 281.0}])
    snap = t.snapshot()["scrips"]["NATURALGAS"]
    assert snap["fut"]["symbol"] == "NATURALGAS26NOVFUT" and snap["fut"]["ltp"] == 281.0
    assert snap["fut"]["age"] == 0.0
    assert [p for _, p in t.history()["NATURALGAS"]] == [280.5, 281.0]
    assert 99 not in t._quotes          # unrelated tokens are ignored, not cached


def test_alert_fires_once_on_cross_and_persists(tmp_path) -> None:
    sent: list[str] = []
    done = threading.Event()

    def notify(text):
        sent.append(text)
        done.set()

    t = _tape(tmp_path, notify=notify)
    t.on_ticks([{"instrument_token": 7, "last_price": 280.0}])
    a = t.add_alert("naturalgas", 282.0)
    assert a["direction"] == "above"
    t.on_ticks([{"instrument_token": 7, "last_price": 281.9}])
    assert not sent
    t.on_ticks([{"instrument_token": 7, "last_price": 282.3}])
    assert done.wait(2)
    t.on_ticks([{"instrument_token": 7, "last_price": 279.0}])
    t.on_ticks([{"instrument_token": 7, "last_price": 283.0}])
    assert len(sent) == 1 and "282" in sent[0]
    for _ in range(50):     # persistence runs on the dispatch thread
        rows = json.loads((tmp_path / "alerts.json").read_text())
        if rows[0].get("fired_at"):
            break
        threading.Event().wait(0.02)
    assert rows[0]["fired_price"] == 282.3
    # reload from disk: a fired alert stays fired
    t2 = _tape(tmp_path)
    assert t2.alerts()[0]["fired_at"] is not None


def test_alert_direction_from_current_price_and_validation(tmp_path) -> None:
    t = _tape(tmp_path)
    with pytest.raises(ValueError):
        t.add_alert("NATURALGAS", 270.0)            # no price yet
    t.on_ticks([{"instrument_token": 7, "last_price": 280.0}])
    assert t.add_alert("NATURALGAS", 270.0)["direction"] == "below"
    with pytest.raises(ValueError):
        t.add_alert("CRUDEOIL", 5000.0)             # not a tape scrip
    aid = t.alerts()[0]["id"]
    assert t.remove_alert(aid) and t.alerts() == []


def test_market_open_windows() -> None:
    fri_noon = datetime(2026, 11, 6, 12, 0, tzinfo=IST)
    fri_night = datetime(2026, 11, 6, 22, 0, tzinfo=IST)
    sat = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    assert live_tape.market_open("MCX", fri_night) and not live_tape.market_open("NFO", fri_night)
    assert live_tape.market_open("NFO", fri_noon)
    assert not live_tape.market_open("MCX", sat)


def test_hedge_context_drops_anchor_from_another_month(tmp_path) -> None:
    ng = tmp_path / "ng.json"
    ng.write_text(json.dumps({"F_anchor": 275.0, "fut_symbol": "NATURALGAS26OCTFUT", "date": "2026-11-06"}))
    cr = tmp_path / "cr.json"
    cr.write_text(json.dumps({"F_anchor": 8456.0, "fut_symbol": "CRUDEOILM26NOVFUT", "date": "2026-11-06"}))
    s = Settings(SECRET_KEY="x" * 32, NG_FMOVE_HEDGE_STATE_PATH=str(ng),
                 CRUDEOILM_FMOVE_HEDGE_STATE_PATH=str(cr),
                 NG_DELTA_HEDGE_ENABLED=True, NG_FMOVE_HEDGE_ENABLED=True)
    out = live_tape.hedge_context(s, {"NATURALGAS": {"fut": "NATURALGAS26NOVFUT"},
                                      "CRUDEOILM": {"fut": "CRUDEOILM26NOVFUT"}})
    assert "anchor" not in out["NATURALGAS"]
    assert out["NATURALGAS"]["double"] is True
    trig = s.CRUDEOILM_FMOVE_HEDGE_TRIGGER_INR
    assert out["CRUDEOILM"]["up"] == pytest.approx(8456.0 + trig)
    assert out["CRUDEOILM"]["down"] == pytest.approx(8456.0 - trig)


# ── payoff maths ─────────────────────────────────────────────────────────────

def test_b76_matches_py_vollib_and_intrinsic_at_expiry() -> None:
    from py_vollib.black import black
    for flag in ("c", "p"):
        assert payoff.b76(flag, 284.8, 280, 0.04, 0.065, 0.7) == pytest.approx(
            black(flag, 284.8, 280, 0.04, 0.065, 0.7), rel=1e-9)
    assert payoff.b76("c", 290, 280, 0.0, 0.065, 0.7) == 10
    assert payoff.b76("p", 290, 280, 0.0, 0.065, 0.7) == 0


def _factory():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                        poolclass=StaticPool)
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, expire_on_commit=False)


_tok = iter(range(1000, 9999))


def _inst(s, sym, name, typ, expiry, strike=None, exch="MCX", tick=0.1):
    s.add(Instrument(instrument_token=next(_tok), exchange_token=1, tradingsymbol=sym, name=name,
                     expiry=expiry, strike=strike, tick_size=tick, lot_size=1,
                     instrument_type=typ, segment="MCX-OPT" if exch == "MCX" else "NFO-OPT",
                     exchange=exch))


def _q(ltp, bid=None, ask=None):
    d = {"last_price": ltp}
    if bid is not None:
        d["depth"] = {"buy": [{"price": bid}], "sell": [{"price": ask}]}
    return d


def _pos(sym, qty, mult, avg, exch="MCX", sell=0.0, buy=0.0):
    if qty < 0 and not sell:
        sell = -qty * mult * avg
    if qty > 0 and not buy:
        buy = qty * mult * avg
    return {"tradingsymbol": sym, "exchange": exch, "quantity": qty, "multiplier": mult,
            "average_price": avg, "sell_value": sell, "buy_value": buy, "pnl": 0.0}


@pytest.fixture
def ng_book():
    now = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    opt_exp = date(2026, 11, 20)
    f = _factory()
    with f() as s:
        _inst(s, "NATURALGAS26NOVFUT", "NATURALGAS", "FUT", date(2026, 11, 24))
        _inst(s, "NATURALGAS26DECFUT", "NATURALGAS", "FUT", date(2026, 12, 23))
        _inst(s, "NATURALGAS26NOV285CE", "NATURALGAS", "CE", opt_exp, 285)
        _inst(s, "NATURALGAS26NOV285PE", "NATURALGAS", "PE", opt_exp, 285)
        _inst(s, "NATURALGAS26DEC300CE", "NATURALGAS", "CE", date(2026, 12, 18), 300)
        _inst(s, "CRUDEOIL26NOV8400CE", "CRUDEOIL", "CE", date(2026, 11, 17), 8400)
        s.commit()
    kite = MagicMock()
    kite.positions.return_value = {"net": [
        _pos("NATURALGAS26NOV285CE", -2, 1250, 14.0),
        _pos("NATURALGAS26NOV285PE", -2, 1250, 15.0),
        _pos("NATURALGAS26DEC300CE", 1, 1250, 20.0),
        _pos("NATURALGAS26NOVFUT", 1, 1250, 283.0),
        # closed today: sold 1 @ 12, bought back @ 10 → +2500 realised
        _pos("NATURALGAS26NOV280CE", 0, 1250, 0.0, sell=15000.0, buy=12500.0),
        # different underlying that a prefix match would swallow — must stay out
        _pos("CRUDEOIL26NOV8400CE", -1, 100, 300.0),
    ]}
    quotes = {
        "MCX:NATURALGAS26NOVFUT": _q(284.8, 284.7, 284.9),
        "MCX:NATURALGAS26DECFUT": _q(300.0, 299.9, 300.1),
        "MCX:NATURALGAS26NOV285CE": _q(14.9, 14.8, 15.0),
        "MCX:NATURALGAS26NOV285PE": _q(15.1),                 # one-sided → last print
        "MCX:NATURALGAS26DEC300CE": _q(21.0, 20.8, 21.2),
    }
    kite.quote.side_effect = lambda keys: {k: quotes[k] for k in keys if k in quotes}
    settings = Settings(SECRET_KEY="x" * 32)
    with f() as s:
        data = payoff.build_books(kite, s, settings, paper=False, now=now)
    return data["books"]["NATURALGAS"], data


def test_book_reprices_to_mid_marked_pnl_at_current_price(ng_book) -> None:
    b, _ = ng_book
    assert b["axis"] == "NATURALGAS26NOVFUT" and b["S0"] == pytest.approx(284.8)
    assert sorted(L["sym"] for L in b["legs"]) == [
        "NATURALGAS26DEC300CE", "NATURALGAS26NOV285CE", "NATURALGAS26NOV285PE", "NATURALGAS26NOVFUT"]
    mark_pnl = b["const"] + sum(L["units"] * L["mark"] for L in b["legs"])
    assert payoff.book_pnl(b, b["S0"]) == pytest.approx(mark_pnl, abs=1e-3)
    pe = next(L for L in b["legs"] if L["sym"].endswith("285PE"))
    assert pe["mark_src"] == "ltp" and pe["mark"] == 15.1
    ce = next(L for L in b["legs"] if L["sym"].endswith("285CE"))
    assert ce["mark_src"] == "mid" and ce["mark"] == pytest.approx(14.9)


def test_realised_on_closed_legs_is_in_the_constant(ng_book) -> None:
    b, _ = ng_book
    open_cash = (2 * 1250 * 14.0) + (2 * 1250 * 15.0) - (1250 * 20.0) - (1250 * 283.0)
    assert b["const"] == pytest.approx(open_cash + 2500.0)


def test_far_month_leg_prices_off_its_own_future(ng_book) -> None:
    """Rule 15: the DEC option's forward is the DEC future, scaled with the axis."""
    b, _ = ng_book
    dec = next(L for L in b["legs"] if L["sym"] == "NATURALGAS26DEC300CE")
    assert dec["F0"] == pytest.approx(300.0)
    near = next(L for L in b["legs"] if L["sym"] == "NATURALGAS26NOV285CE")
    assert near["F0"] == pytest.approx(284.8)


def test_prefix_underlying_is_not_swallowed(ng_book) -> None:
    _, data = ng_book
    assert data["books"]["CRUDEOILM"]["legs"] == []
    assert all("CRUDEOIL" not in L["sym"] for L in data["books"]["NATURALGAS"]["legs"])


def test_scenario_table_shape_and_short_straddle_signs(ng_book) -> None:
    b, _ = ng_book
    rows = payoff.scenario_table(b)
    assert len(rows) == 25
    assert [r["pct"] for r in rows][:2] == [-3.0, -2.75] and rows[12]["pct"] == 0
    assert rows[12]["S"] == pytest.approx(b["S0"]) and rows[12]["chg"] == pytest.approx(0, abs=1e-6)
    g = payoff.book_greeks(b)
    assert g["theta"] > 0 and g["vega"] < 0 and g["gamma"] < 0     # net short options


def test_expiry_curve_is_intrinsic_for_near_legs(ng_book) -> None:
    b, _ = ng_book
    S = 290.0
    exp_pnl = payoff.book_pnl(b, S, tau=b["nearest_t"])
    dec = next(L for L in b["legs"] if L["sym"] == "NATURALGAS26DEC300CE")
    fut = next(L for L in b["legs"] if L["kind"] == "FUT")
    t_left = dec["t"] - b["nearest_t"]
    expected = (b["const"]
                + (-2500) * (S - 285) + (-2500) * 0.0
                + 1250 * payoff.b76("c", dec["F0"] * S / b["S0"], 300, t_left, b["r"], dec["iv"])
                + 1250 * fut["mark"] * S / b["S0"])
    assert exp_pnl == pytest.approx(expected, rel=1e-9)


def test_index_book_uses_spot_axis_and_carry_forward() -> None:
    now = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    f = _factory()
    with f() as s:
        _inst(s, "BANKNIFTY26NOV57000PE", "BANKNIFTY", "PE", date(2026, 11, 25), 57000, exch="NFO")
        s.commit()
    kite = MagicMock()
    kite.positions.return_value = {"net": [_pos("BANKNIFTY26NOV57000PE", 60, 1, 554.5, exch="NFO")]}
    kite.quote.side_effect = lambda keys: {k: v for k, v in {
        "NSE:NIFTY BANK": _q(59086.0), "NFO:BANKNIFTY26NOV57000PE": _q(251.0)}.items() if k in keys}
    st = Settings(SECRET_KEY="x" * 32)
    with f() as s:
        b = payoff.build_books(kite, s, st, paper=False, now=now)["books"]["BANKNIFTY"]
    assert b["axis_kind"] == "spot" and b["S0"] == 59086.0
    L = b["legs"][0]
    q = st.DIVIDEND_YIELD_OVERRIDES.get("BANKNIFTY", st.DIVIDEND_YIELD_DEFAULT)
    assert L["F0"] == pytest.approx(59086.0 * math.exp((st.RISK_FREE_RATE - q) * L["t"]))
    assert payoff.book_pnl(b, b["S0"]) == pytest.approx(60 * (251.0 - 554.5), abs=1e-3)


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import app.main as main_module
    from app.main import app, get_current_settings, get_db_session
    f = _factory()
    settings = Settings(_env_file=None, SECRET_KEY="", DASHBOARD_PASSWORD="", DRY_RUN=True,
                        DATABASE_URL="sqlite:///:memory:")
    monkeypatch.setattr(main_module, "_SessionFactory", f)

    def _db():
        with f() as s:
            yield s

    app.dependency_overrides[get_db_session] = _db
    app.dependency_overrides[get_current_settings] = lambda: settings
    with TestClient(app) as c:
        tape = _tape(tmp_path)
        tape._resolved_at = float("inf")        # skip DB resolution
        tape.on_ticks([{"instrument_token": 7, "last_price": 280.0}])
        monkeypatch.setattr(live_tape, "_TAPE", tape)
        yield c
    app.dependency_overrides.clear()


def test_payoff_page_and_home_card_render(client) -> None:
    r = client.get("/payoff")
    assert r.status_code == 200
    for s in live_tape.SCRIPS:
        assert f"id='pf-{s}'" in r.text
    assert "window.PF=" in r.text and "window.Tape=" in r.text


def test_tape_snapshot_meta_and_alert_routes(client) -> None:
    snap = client.get("/api/tape/snapshot.json").json()
    assert snap["scrips"]["NATURALGAS"]["fut"]["ltp"] == 280.0
    r = client.post("/api/tape/alerts", json={"scrip": "NATURALGAS", "level": 290})
    assert r.status_code == 200 and r.json()["direction"] == "above"
    bad = client.post("/api/tape/alerts", json={"scrip": "NATURALGAS", "level": "x"})
    assert bad.status_code == 422
    meta = client.get("/api/tape/meta.json").json()
    assert [a["level"] for a in meta["alerts"]] == [290.0]
    assert set(meta) >= {"contracts", "alerts", "hedge", "orderflow", "iv"}
    aid = meta["alerts"][0]["id"]
    assert client.post(f"/api/tape/alerts/{aid}/delete").json() == {"removed": True}


def test_tape_stream_rejects_missing_session_cookie(client, monkeypatch) -> None:
    import app.main as main_module
    monkeypatch.setattr(main_module, "get_settings",
                        lambda: Settings(_env_file=None, SECRET_KEY="", DASHBOARD_PASSWORD="pw"))
    assert client.get("/api/tape/stream").status_code == 401


# ── decision aids: events, band context, chain, margin, stops ───────────────

def test_weekly_events_follow_us_daylight_saving(tmp_path) -> None:
    from app import market_events
    path = str(tmp_path / "ev.json")
    # Thu 2026-11-05 is after US DST ended (Nov 1) → EIA storage 10:30 ET = 21:00 IST
    now = datetime(2026, 11, 5, 12, 0, tzinfo=IST)
    ev = market_events.upcoming(["NATURALGAS", "CRUDEOILM"], now=now, horizon_h=24, path=path)
    eia = [e for e in ev["NATURALGAS"] if e["title"] == "EIA gas storage"]
    assert eia and eia[0]["at"].endswith("21:00+05:30") and eia[0]["in_min"] == 540
    assert any(e["title"] == "18:00 shock window" for e in ev["NATURALGAS"])
    assert not any("gas" in e["title"] for e in ev["CRUDEOILM"])
    # summer: 20:00 IST
    summer = market_events.upcoming(["NATURALGAS"], now=datetime(2026, 7, 2, 12, 0, tzinfo=IST),
                                    horizon_h=24, path=path)
    assert any(e["at"].endswith("20:00+05:30") for e in summer["NATURALGAS"] if e["kind"] == "release")


def test_custom_events_add_scope_and_remove(tmp_path) -> None:
    from app import market_events
    path = str(tmp_path / "ev.json")
    now = datetime.now(IST)
    at = (now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
    row = market_events.add_custom("US CPI", at, [], path=path)
    only_nifty = market_events.add_custom("RBI policy", at, ["nifty"], path=path)
    ev = market_events.upcoming(["NATURALGAS", "NIFTY"], path=path)
    assert [e["title"] for e in ev["NATURALGAS"] if e["kind"] == "custom"] == ["US CPI"]
    assert {e["title"] for e in ev["NIFTY"]} >= {"US CPI", "RBI policy"}
    assert market_events.remove_custom(row["id"], path=path)
    assert not market_events.remove_custom(row["id"], path=path)
    with pytest.raises(ValueError):
        market_events.add_custom("", at, [], path=path)
    assert only_nifty["scrips"] == ["NIFTY"]


def test_hedge_context_reports_fresh_band_only_for_the_same_month(tmp_path) -> None:
    band_file = tmp_path / "band.json"
    now = datetime.now(IST)
    band_file.write_text(json.dumps({"naturalgas": {"last_band": {
        "units": 900.0, "delta": -120.0, "F": 284.8, "fut": "NATURALGAS26NOVFUT",
        "at": now.isoformat()}}, "crudeoilm": {"last_band": {
        "units": 40.0, "delta": 5.0, "F": 8480, "fut": "CRUDEOILM26OCTFUT", "at": now.isoformat()}}}))
    s = Settings(SECRET_KEY="x" * 32, NG_HEDGE_STATE_PATH=str(band_file),
                 NG_FMOVE_HEDGE_STATE_PATH=str(tmp_path / "none.json"),
                 CRUDEOILM_FMOVE_HEDGE_STATE_PATH=str(tmp_path / "none.json"))
    out = live_tape.hedge_context(s, {"NATURALGAS": {"fut": "NATURALGAS26NOVFUT"},
                                      "CRUDEOILM": {"fut": "CRUDEOILM26NOVFUT"}})
    assert out["NATURALGAS"]["band"]["units"] == 900.0
    assert "band" not in out["CRUDEOILM"]              # computed on the expired month
    assert out["NATURALGAS"]["fmove_min_delta"] == s.NG_FMOVE_HEDGE_MIN_DELTA_UNITS


def test_chain_prices_strikes_off_the_settlement_future() -> None:
    from py_vollib.black import black
    now = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    f = _factory()
    with f() as s:
        _inst(s, "NATURALGAS26NOVFUT", "NATURALGAS", "FUT", date(2026, 11, 24))
        for K in (275, 280, 285, 290, 295):
            for typ in ("CE", "PE"):
                _inst(s, f"NATURALGAS26NOV{K}{typ}", "NATURALGAS", typ, date(2026, 11, 20), K)
        s.commit()
    st = Settings(SECRET_KEY="x" * 32)
    t = payoff._t_years("MCX", "NATURALGAS", date(2026, 11, 20), now)
    quotes = {"MCX:NATURALGAS26NOVFUT": _q(284.8, 284.7, 284.9)}
    for K in (275, 280, 285, 290, 295):
        for typ, flag in (("CE", "c"), ("PE", "p")):
            px = round(black(flag, 284.8, K, t, st.RISK_FREE_RATE, 0.65), 2)
            quotes[f"MCX:NATURALGAS26NOV{K}{typ}"] = _q(px, px - 0.05, px + 0.05)
    kite = MagicMock()
    kite.quote.side_effect = lambda keys: {k: quotes[k] for k in keys if k in quotes}
    with f() as s:
        ch = payoff.chain(kite, s, st, "NATURALGAS", n=1, now=now)
    assert ch["lot"] == 1250 and ch["F0"] == pytest.approx(284.8) and ch["axis"] == "NATURALGAS26NOVFUT"
    assert [r["K"] for r in ch["strikes"]] == [280, 285, 290]           # ATM ±1
    atm = ch["strikes"][1]
    assert atm["ce"]["iv"] == pytest.approx(0.65, abs=0.01)
    assert 0.5 < atm["ce"]["delta"] < 0.6 and -0.5 < atm["pe"]["delta"] < -0.4
    with f() as s, pytest.raises(ValueError):
        payoff.chain(kite, s, st, "NATURALGAS", expiry="2026-12-31", now=now)


def test_basket_margin_passes_kite_quantities_and_reads_final() -> None:
    kite = MagicMock()
    kite.basket_order_margins.return_value = {"initial": {"total": 90000}, "final": {"total": 41000}}
    out = payoff.basket_margin(kite, [
        {"sym": "NATURALGAS26NOV300CE", "exchange": "MCX", "side": "SELL", "quantity": 2},
        {"sym": "BANKNIFTY26NOV57000PE", "exchange": "NFO", "side": "BUY", "quantity": 60},
    ])
    assert out == {"initial": 90000.0, "final": 41000.0}
    basket = kite.basket_order_margins.call_args[0][0]
    assert [o["quantity"] for o in basket] == [2, 60]
    assert kite.basket_order_margins.call_args.kwargs["consider_positions"] is True
    with pytest.raises(ValueError):
        payoff.basket_margin(kite, [{"sym": "X", "exchange": "MCX", "side": "HOLD", "quantity": 1}])


def test_books_carry_bot_stop_levels_for_open_legs() -> None:
    from app.storage import Order, Position
    now = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    f = _factory()
    with f() as s:
        _inst(s, "NATURALGAS26NOVFUT", "NATURALGAS", "FUT", date(2026, 11, 24))
        _inst(s, "NATURALGAS26NOV285CE", "NATURALGAS", "CE", date(2026, 11, 20), 285)
        ts = datetime(2026, 11, 6, 10, 0, tzinfo=IST)
        for i, dry in enumerate((False, True)):      # the paper twin must not leak into live
            o = Order(alert_id=1, kite_order_id=f"K{i}", tradingsymbol="NATURALGAS26NOV285CE",
                      variety="regular", exchange="MCX", transaction_type="SELL", order_type="LIMIT",
                      product="NRML", quantity=1, status="COMPLETE", fill_price=14.0,
                      placed_at=ts, updated_at=ts, dry_run=dry)
            s.add(o)
            s.flush()
            s.add(Position(order_id=o.id, tradingsymbol="NATURALGAS26NOV285CE", exchange="MCX",
                           underlying="NATURALGAS", instrument_type="CE", quantity=1, lot_size=1,
                           entry_premium=14.0, current_sl=21.0 if not dry else 99.0,
                           opened_at=ts, last_updated_at=ts))
        s.commit()
    kite = MagicMock()
    kite.positions.return_value = {"net": [_pos("NATURALGAS26NOV285CE", -1, 1250, 14.0)]}
    kite.quote.side_effect = lambda keys: {k: v for k, v in {
        "MCX:NATURALGAS26NOVFUT": _q(284.8, 284.7, 284.9),
        "MCX:NATURALGAS26NOV285CE": _q(14.9, 14.8, 15.0)}.items() if k in keys}
    with f() as s:
        b = payoff.build_books(kite, s, Settings(SECRET_KEY="x" * 32), paper=False, now=now)["books"]["NATURALGAS"]
    assert b["stops"] == {"NATURALGAS26NOV285CE": 21.0}


def test_books_route_adds_loss_budget_and_event_routes(client, monkeypatch, tmp_path) -> None:
    from app import market_events
    monkeypatch.setattr(market_events, "EVENTS_PATH_DEFAULT", str(tmp_path / "ev.json"))
    monkeypatch.setattr(payoff, "cached_books",
                        lambda *a, **k: {"mode": "paper", "at": "x", "step": 0.0025, "steps": 12, "books": {}})
    r = client.get("/api/payoff/books.json")
    assert r.status_code == 200
    rk = r.json()["risk"]
    assert set(rk) == {"max_loss", "today_loss", "headroom"} and rk["headroom"] >= 0
    at = (datetime.now(IST) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
    ev = client.post("/api/events", json={"title": "US CPI", "at": at, "scrips": []})
    assert ev.status_code == 200
    meta = client.get("/api/tape/meta.json").json()
    assert any(e["title"] == "US CPI" for e in meta["events"]["NATURALGAS"])
    assert client.post(f"/api/events/{ev.json()['id']}/delete").json() == {"removed": True}
    assert client.post("/api/events", json={"title": "", "at": at}).status_code == 422
