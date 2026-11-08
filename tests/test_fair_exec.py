"""Fair-price order placement (app/fair_exec.py) and the smile-fair value (app/payoff.py)."""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest

from app import fair_exec, payoff, state
from app.config import Settings
from app.fair_exec import FairExecutor, limit_price
from tests.test_live_tape_payoff import _factory, _inst


# ── pricing rules ────────────────────────────────────────────────────────────

def test_sell_walks_from_fair_down_to_floor_rounded_inside_the_band() -> None:
    steps = [limit_price("SELL", 10.0, 0.05, k, 8, 0.05)[0] for k in range(9)]
    assert steps[0] == 10.0 and steps[-1] == 9.5
    assert steps == sorted(steps, reverse=True)
    lim, floor = limit_price("SELL", 9.97, 0.05, 8, 8, 0.05)     # 9.4715 → rounds UP to 9.5
    assert (lim, floor) == (9.5, 9.5)
    assert limit_price("SELL", 9.97, 0.05, 0, 8, 0.05)[0] == 10.0  # never below fair at the start


def test_buy_walks_up_to_cap_rounded_down() -> None:
    lim, cap = limit_price("BUY", 9.97, 0.05, 8, 8, 0.05)         # 10.4685 → rounds DOWN to 10.45
    assert (lim, cap) == (10.45, 10.45)
    assert limit_price("BUY", 9.97, 0.05, 0, 8, 0.05)[0] == 9.95


def test_smile_is_leave_one_out() -> None:
    F = 100.0
    pts = [(K, __import__("math").log(K / F), 0.60) for K in (90, 95, 105, 110)]
    pts.append((100, 0.0, 0.80))                                  # the strike's own IV is off-smile
    iv, n = payoff.smile_iv(pts, 100, F)
    assert iv == pytest.approx(0.60, abs=1e-6) and n == 4


def test_chain_fair_matches_a_flat_smile() -> None:
    from datetime import datetime
    from py_vollib.black import black
    from app.config import IST
    now = datetime(2026, 11, 7, 12, 0, tzinfo=IST)
    f = _factory()
    with f() as s:
        _inst(s, "NATURALGAS26NOVFUT", "NATURALGAS", "FUT", date(2026, 11, 24))
        for K in range(270, 301, 5):
            for typ in ("CE", "PE"):
                _inst(s, f"NATURALGAS26NOV{K}{typ}", "NATURALGAS", typ, date(2026, 11, 20), K)
        s.commit()
    st = Settings(SECRET_KEY="x" * 32)
    t = payoff._t_years("MCX", "NATURALGAS", date(2026, 11, 20), now)
    quotes = {"MCX:NATURALGAS26NOVFUT": {"last_price": 284.8, "depth": {"buy": [{"price": 284.7}], "sell": [{"price": 284.9}]}}}
    for K in range(270, 301, 5):
        for typ, flag in (("CE", "c"), ("PE", "p")):
            px = black(flag, 284.8, K, t, st.RISK_FREE_RATE, 0.65)
            quotes[f"MCX:NATURALGAS26NOV{K}{typ}"] = {"last_price": px, "depth": {
                "buy": [{"price": px - 0.02}], "sell": [{"price": px + 0.02}]}}
    kite = MagicMock()
    kite.quote.side_effect = lambda keys: {k: quotes[k] for k in keys if k in quotes}
    with f() as s:
        ch = payoff.chain(kite, s, st, "NATURALGAS", n=3, now=now)
    atm = next(r for r in ch["strikes"] if r["K"] == 285)
    assert atm["ce"]["fair"] == pytest.approx(atm["ce"]["mark"], rel=0.01)
    assert atm["ce"]["fair_iv"] == pytest.approx(0.65, abs=0.01) and atm["ce"]["fair_pts"] >= 4
    assert atm["ce"]["bid"] < atm["ce"]["ask"]


# ── executor ─────────────────────────────────────────────────────────────────

class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeKite:
    """Orders fill when the limit reaches `fill_at[sym]` (sell: limit ≤ it; buy: limit ≥ it)."""
    def __init__(self, fill_at: dict[str, float | None]):
        self.fill_at = fill_at
        self.orders: dict[str, dict] = {}
        self.placed: list[dict] = []
        self.modified: list[dict] = []
        self.cancelled: list[str] = []

    def place_order(self, **kw):
        oid = f"O{len(self.placed) + 1}"
        self.placed.append(kw)
        self.orders[oid] = {**kw, "status": "OPEN", "filled": 0}
        self._check(oid)
        return oid

    def modify_order(self, variety, order_id, **kw):
        self.modified.append({"order_id": order_id, **kw})
        self.orders[order_id]["price"] = kw["price"]
        self._check(order_id)

    def cancel_order(self, variety, order_id):
        self.cancelled.append(order_id)
        if self.orders[order_id]["status"] == "OPEN":
            self.orders[order_id]["status"] = "CANCELLED"

    def _check(self, oid):
        o = self.orders[oid]
        if o["order_type"] == "MARKET":
            o.update(status="COMPLETE", filled=o["quantity"], avg=1.0)
            return
        at = self.fill_at.get(o["tradingsymbol"])
        if at is None:
            return
        hit = o["price"] <= at if o["transaction_type"] == "SELL" else o["price"] >= at
        if hit:
            o.update(status="COMPLETE", filled=o["quantity"], avg=o["price"])

    def order_history(self, oid):
        o = self.orders[oid]
        return [{"status": o["status"], "filled_quantity": o["filled"], "average_price": o.get("avg")}]


def _exec(tmp_path, fairs, kite, live=True, monkeypatch=None):
    f = _factory()
    with f() as s:
        for K in (280, 290):
            for typ in ("CE", "PE"):
                _inst(s, f"NATURALGAS26NOV{K}{typ}", "NATURALGAS", typ, date(2026, 11, 20), K)
        _inst(s, "BANKNIFTY26NOV57000PE", "BANKNIFTY", "PE", date(2026, 11, 25), 57000, exch="NFO")
        s.commit()
    from sqlalchemy import update
    from app.storage import Instrument
    with f() as s:
        s.execute(update(Instrument).where(Instrument.exchange == "NFO").values(lot_size=30))
        s.commit()
    st = Settings(SECRET_KEY="x" * 32, DRY_RUN=not live, FAIR_EXEC_LIVE_ENABLED=live,
                  FAIR_EXEC_REPRICE_SEC=12, FAIR_EXEC_MAX_REPRICES=4)
    clock = FakeClock()
    sent: list[str] = []
    ex = FairExecutor(session_factory=f, settings_fn=lambda: st, kite_fn=lambda: kite,
                      notify_fn=sent.append, sleep=clock.sleep, clock=clock)
    ex._chain_rows = lambda k, scrip, exp: {s: dict(v) for s, v in fairs.items()}
    monkeypatch.setattr("app.live_tape.market_open", lambda e, now: True)
    return ex, st, sent


def _fair(fair, bid, ask, pts=5):
    return {"fair": fair, "fair_iv": 0.6, "fair_pts": pts, "bid": bid, "ask": ask, "mark": (bid + ask) / 2}


def _run_sync(ex, token):
    """start() spawns a thread; run the job body inline instead."""
    import threading
    started = []
    orig = threading.Thread

    class Inline:
        def __init__(self, target, args, **kw):
            self.target, self.args = target, args

        def start(self):
            started.append(1)
            self.target(*self.args)

    fair_exec.threading.Thread = Inline
    try:
        return ex.start(token)
    finally:
        fair_exec.threading.Thread = orig


def test_sell_reprices_down_and_fills_inside_the_band(tmp_path, monkeypatch) -> None:
    kite = FakeKite({"NATURALGAS26NOV290CE": 9.75})
    ex, st, sent = _exec(tmp_path, {"NATURALGAS26NOV290CE": _fair(10.0, 9.6, 10.4)}, kite, monkeypatch=monkeypatch)
    p = ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 2}])
    assert p["can_execute"] and p["token"] and not p["paired"]
    row = p["legs"][0]
    assert (row["start"], row["bound"], row["qty"]) == (10.0, 9.5, 2)
    _run_sync(ex, p["token"])
    job = ex.jobs()[0]
    assert job["status"] == "FILLED"
    assert kite.placed[0]["tag"] == "fairexec" and kite.placed[0]["price"] == 10.0
    prices = [10.0] + [m["price"] for m in kite.modified]
    assert prices == sorted(prices, reverse=True) and min(prices) >= 9.5
    assert job["legs"][0]["avg"] <= 9.75
    assert "FILLED" in sent[0]


def test_unfilled_sell_is_cancelled_not_chased(tmp_path, monkeypatch) -> None:
    kite = FakeKite({"NATURALGAS26NOV290CE": None})     # buyers never come up
    ex, st, _ = _exec(tmp_path, {"NATURALGAS26NOV290CE": _fair(10.0, 8.0, 10.4)}, kite, monkeypatch=monkeypatch)
    p = ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 1}])
    assert any("below the floor" in w for w in p["warnings"])
    _run_sync(ex, p["token"])
    assert ex.jobs()[0]["status"] == "NOT_FILLED"
    assert kite.cancelled == ["O1"]
    assert all(o["order_type"] == "LIMIT" for o in kite.placed)           # no MARKET chase
    assert len(kite.modified) <= st.FAIR_EXEC_MAX_REPRICES
    assert min(m["price"] for m in kite.modified) == 9.5


def test_one_sided_straddle_is_flattened_at_market(tmp_path, monkeypatch) -> None:
    kite = FakeKite({"NATURALGAS26NOV290CE": 9.9, "NATURALGAS26NOV280PE": None})
    ex, _, sent = _exec(tmp_path, {"NATURALGAS26NOV290CE": _fair(10.0, 9.9, 10.1),
                                   "NATURALGAS26NOV280PE": _fair(8.0, 6.0, 8.2)}, kite, monkeypatch=monkeypatch)
    p = ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 1},
                    {"sym": "NATURALGAS26NOV280PE", "side": "SELL", "lots": 1}])
    assert p["paired"]
    _run_sync(ex, p["token"])
    job = ex.jobs()[0]
    assert job["status"] == "PARTIAL"
    mkt = [o for o in kite.placed if o["order_type"] == "MARKET"]
    assert len(mkt) == 1 and mkt[0]["tradingsymbol"] == "NATURALGAS26NOV290CE"
    assert mkt[0]["transaction_type"] == "BUY" and mkt[0]["quantity"] == 1 and mkt[0]["tag"] == "fairexec"
    assert "one-sided" in sent[0]


def test_live_disabled_blocks_and_paper_simulates(tmp_path, monkeypatch) -> None:
    kite = FakeKite({})
    ex, st, _ = _exec(tmp_path, {"NATURALGAS26NOV290CE": _fair(10.0, 10.2, 10.6)}, kite, live=False,
                      monkeypatch=monkeypatch)
    # DRY_RUN=True → paper: allowed even though live is off, and fills against the bid
    p = ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 1}])
    assert p["paper"] and p["token"]
    _run_sync(ex, p["token"])
    job = ex.jobs()[0]
    assert job["status"] == "FILLED" and job["legs"][0]["avg"] == 10.2 and not kite.placed
    # live mode with the env gate off → no token
    st2 = Settings(SECRET_KEY="x" * 32, DRY_RUN=False, FAIR_EXEC_LIVE_ENABLED=False)
    ex._settings_fn = lambda: st2
    p2 = ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 1}])
    assert p2["token"] is None and any("FAIR_EXEC_LIVE_ENABLED" in b for b in p2["blocked"])
    with pytest.raises(ValueError):
        ex.start("bogus")


def test_emergency_stop_blocks(tmp_path, monkeypatch) -> None:
    ex, _, _ = _exec(tmp_path, {"NATURALGAS26NOV290CE": _fair(10.0, 9.9, 10.1)}, FakeKite({}),
                     monkeypatch=monkeypatch)
    state.set_emergency_stop(True)
    p = ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 1}])
    assert p["token"] is None and "emergency stop is on" in p["blocked"]


def test_preview_validates_and_converts_nfo_qty(tmp_path, monkeypatch) -> None:
    ex, _, _ = _exec(tmp_path, {"BANKNIFTY26NOV57000PE": _fair(250.0, 248, 252)}, FakeKite({}),
                     monkeypatch=monkeypatch)
    p = ex.preview([{"sym": "BANKNIFTY26NOV57000PE", "side": "BUY", "qty": 60}])
    assert p["legs"][0]["lots"] == 2 and p["legs"][0]["qty"] == 60
    with pytest.raises(ValueError):
        ex.preview([{"sym": "BANKNIFTY26NOV57000PE", "side": "BUY", "qty": 45}])
    with pytest.raises(ValueError):
        ex.preview([{"sym": "NATURALGAS26NOV290CE", "side": "SELL", "lots": 99}])
    with pytest.raises(ValueError):
        ex.preview([{"sym": "NOPE", "side": "SELL", "lots": 1}])


def test_watcher_ignores_tagged_fills() -> None:
    from app.watcher import OrderWatcher
    gtt = MagicMock()
    w = OrderWatcher(on_gtt_filled=gtt, ticker_factory=MagicMock())
    w.on_order_update(None, {"order_id": "1", "status": "COMPLETE", "tag": "fairexec",
                             "tradingsymbol": "X", "average_price": 1, "filled_quantity": 1})
    gtt.assert_not_called()
    w.on_order_update(None, {"order_id": "2", "status": "COMPLETE", "tradingsymbol": "X",
                             "average_price": 1, "filled_quantity": 1})
    gtt.assert_called_once()


def test_implied_forward_from_put_call_parity() -> None:
    import math
    from py_vollib.black import black
    F, r, t = 58910.0, 0.065, 15 / 365
    pairs = [(K, black("c", F, K, t, r, 0.17), black("p", F, K, t, r, 0.17)) for K in (58700, 58800, 58900, 59000, 59100)]
    assert payoff.implied_forward(pairs, 58850.0, t, r) == pytest.approx(F, abs=0.5)
    assert payoff.implied_forward([], 58850.0, t, r) is None
