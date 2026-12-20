"""Aegis Phase 1: ledger, order gateway (shadow) and the Telegram health check.

All offline: Kite is a MagicMock and the ledger writes to in-memory SQLite.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import gateway, ledger, state
from app.config import IST
from app.storage import Base, Instrument, LedgerEvent


@pytest.fixture()
def factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, expire_on_commit=False)
    ledger.configure(f)
    ledger._origins.clear()
    ledger._last_mismatch = set()
    gateway._recent.clear()
    yield f
    ledger.configure(None)


def _events(factory, kind=None):
    with factory() as s:
        q = s.query(LedgerEvent)
        if kind:
            q = q.filter(LedgerEvent.kind == kind)
        return q.order_by(LedgerEvent.id).all()


def _params(sym="NATURALGAS26JAN300CE", side="SELL", qty=1250):
    return dict(variety="regular", exchange="MCX", tradingsymbol=sym, transaction_type=side,
                quantity=qty, order_type="MARKET", product="NRML", market_protection=-1)


# ── Gateway ──────────────────────────────────────────────────────────────────

# Stands in for an engine call site. Defined with an `app.` module name so the
# gateway's stack walk treats it as an engine, as it would app/hedge_core.py.
_ns = {"__name__": "app.fake_engine", "gateway": gateway, "_params": _params}
exec("def hedge_tick(kite):\n    return gateway.submit(kite, _params())\n", _ns)
_hedge_engine_places = _ns["hedge_tick"]


def test_gateway_records_every_order_with_the_engine_that_sent_it(factory):
    kite = MagicMock()
    kite.place_order.return_value = "OID1"
    assert _hedge_engine_places(kite) == "OID1"
    kite.place_order.assert_called_once()
    (ev,) = _events(factory, "ORDER_PLACED")
    assert ev.kite_order_id == "OID1" and ev.side == "SELL" and ev.qty == 1250
    assert ev.source == "fake_engine.hedge_tick"
    assert ledger.origin_of("OID1") == ev.source


def test_place_entry_goes_through_the_gateway(factory):
    from app.orders import place_entry
    inst = Instrument(tradingsymbol="NIFTY26JAN24000CE", exchange="NFO", tick_size=0.05,
                      lot_size=75, instrument_token=1)
    kite = MagicMock()
    kite.place_order.return_value = "OID2"
    place_entry(kite, inst, side="BUY", qty=75, order_type="MARKET", product="NRML")
    (ev,) = _events(factory, "ORDER_PLACED")
    assert ev.kite_order_id == "OID2" and ev.tradingsymbol == "NIFTY26JAN24000CE"
    assert ev.source.startswith("tests.") is False  # tests are not app frames
    assert ev.source == "unknown"                   # called straight from a test


def test_a_failed_order_is_recorded_and_still_raises(factory):
    kite = MagicMock()
    kite.place_order.side_effect = ValueError("margin")
    with pytest.raises(ValueError):
        gateway.submit(kite, _params(), source="hedge_core.test")
    (ev,) = _events(factory, "ORDER_ERROR")
    assert "margin" in json.loads(ev.payload)["error"]


def test_shadow_checks_note_but_never_block(factory, monkeypatch):
    monkeypatch.setattr(state, "is_emergency_stop", lambda: True)
    kite = MagicMock()
    kite.place_order.side_effect = ["A", "B"]
    gateway.submit(kite, _params(), source="ng.band")
    gateway.submit(kite, _params(), source="ng.band")
    assert kite.place_order.call_count == 2            # Phase 1: nothing refused
    first, second = _events(factory, "ORDER_PLACED")
    assert json.loads(first.payload)["would_block"] == ["emergency_stop"]
    notes = json.loads(second.payload)["would_block"]
    assert "emergency_stop" in notes and any(n.startswith("duplicate_within") for n in notes)


def test_ledger_failure_never_costs_an_order(monkeypatch):
    broken = MagicMock(side_effect=RuntimeError("db locked"))
    ledger.configure(broken)
    try:
        kite = MagicMock()
        kite.place_order.return_value = "OID3"
        assert gateway.submit(kite, _params(), source="x") == "OID3"
    finally:
        ledger.configure(None)


# ── Fills ────────────────────────────────────────────────────────────────────

def _fill(oid, sym="NATURALGAS26JAN300CE", side="BUY", qty=1250, product="NRML", **kw):
    return {"order_id": oid, "status": "COMPLETE", "tradingsymbol": sym, "exchange": "MCX",
            "transaction_type": side, "filled_quantity": qty, "average_price": 12.5,
            "product": product, **kw}


def test_watcher_records_tagged_and_manual_fills(factory):
    from app.watcher import OrderWatcher
    w = OrderWatcher.__new__(OrderWatcher)
    import threading
    w._lock = threading.Lock()
    w._watched_order_ids = set()
    w._pending_timers = {}
    w._on_entry_filled = None
    w._on_gtt_filled = MagicMock()
    w.on_order_update(None, _fill("T1", tag="fairexec"))   # ignored by the watcher...
    w.on_order_update(None, _fill("M1"))                   # ...booked as a GTT exit
    w.on_order_update(None, {"order_id": "R1", "status": "REJECTED", "quantity": 1})
    fills = _events(factory, "FILL")
    assert [f.kite_order_id for f in fills] == ["T1", "M1"]   # ledger saw both
    assert fills[0].source == "tag:fairexec" and fills[1].source == "external"
    assert len(_events(factory, "ORDER_REJECTED")) == 1
    w._on_gtt_filled.assert_called_once()


def test_socket_and_backfill_record_a_fill_once(factory):
    assert ledger.record_order_update(_fill("F1")) is True
    kite = MagicMock()
    kite.orders.return_value = [_fill("F1"), _fill("F2"), {"order_id": "O", "status": "OPEN"}]
    assert ledger.backfill_from_kite(kite) == 1
    assert [f.kite_order_id for f in _events(factory, "FILL")] == ["F1", "F2"]


# ── Replay / reconcile ───────────────────────────────────────────────────────

def _positions(*rows):
    return {"net": [{"exchange": e, "tradingsymbol": s, "product": p, "quantity": q}
                    for e, s, p, q in rows]}


def test_replay_adds_up_to_kite(factory):
    kite = MagicMock()
    kite.orders.return_value = []
    kite.positions.return_value = _positions(("MCX", "NG_CE", "NRML", -2500))
    first = ledger.reconcile(kite)
    assert first["matches"] and first["snapshot_at"]
    later = (datetime.now(IST) + timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
    kite.orders.return_value = [_fill("B1", sym="NG_CE", side="BUY", qty=1250,
                                      exchange_timestamp=later)]
    kite.positions.return_value = _positions(("MCX", "NG_CE", "NRML", -1250))
    res = ledger.reconcile(kite)
    assert res["matches"] and res["fills_replayed"] == 1 and res["backfilled"] == 1


def test_a_difference_is_persistent_only_on_the_second_run(factory):
    kite = MagicMock()
    kite.orders.return_value = []
    kite.positions.return_value = _positions()
    ledger.reconcile(kite)                         # snapshot: flat
    kite.positions.return_value = _positions(("MCX", "GOLDM_FUT", "NRML", 1))  # no fill seen
    one = ledger.reconcile(kite)
    assert not one["matches"] and one["persistent"] == []
    two = ledger.reconcile(kite)
    assert two["persistent"] == ["MCX:GOLDM_FUT:NRML"]


def test_an_expired_leg_is_not_a_mismatch(factory):
    with factory() as s:
        s.add(Instrument(instrument_token=9, exchange_token=9, tradingsymbol="OLD_PE", exchange="MCX",
                         name="CRUDEOILM", instrument_type="PE", segment="MCX-OPT",
                         tick_size=0.1, lot_size=1, expiry=date.today() - timedelta(days=1)))
        s.commit()
    kite = MagicMock()
    kite.orders.return_value = []
    kite.positions.return_value = _positions(("MCX", "OLD_PE", "NRML", -10))
    ledger.reconcile(kite)
    kite.positions.return_value = _positions()     # settled at expiry: no fill
    assert ledger.reconcile(kite)["matches"]


# ── Telegram health ──────────────────────────────────────────────────────────

class _S:
    def __init__(self, token, chat="123"):
        self.TELEGRAM_BOT_TOKEN = token
        self.TELEGRAM_CHAT_ID = chat


def test_token_problem_catches_the_vm_token_shape(monkeypatch):
    from app.commodity_agents import notify
    monkeypatch.setattr(notify, "_health", {"ok": None, "detail": "", "at": None})
    assert notify.token_problem(_S("")) is None                       # unset = a choice
    assert "malformed" in notify.token_problem(_S("x" * 59))          # no colon
    assert notify.token_problem(_S("123456789:" + "A" * 35)) is None


def test_a_refused_send_is_recorded_and_surfaced(monkeypatch):
    from app.commodity_agents import notify
    monkeypatch.setattr(notify, "_health", {"ok": None, "detail": "", "at": None})
    monkeypatch.setattr(notify, "_warned", set())
    good = _S("123456789:" + "A" * 35)
    monkeypatch.setattr(notify.requests, "post", MagicMock(return_value=MagicMock(status_code=404)))
    assert notify.send_telegram(good, "hi") is False
    assert "404" in notify.token_problem(good)
    monkeypatch.setattr(notify.requests, "post", MagicMock(return_value=MagicMock(status_code=200)))
    assert notify.send_telegram(good, "hi") is True
    assert notify.token_problem(good) is None


def test_hedge_alerts_send_as_plain_text(monkeypatch):
    from app import hedge_core
    from app.commodity_agents import notify
    post = MagicMock(return_value=MagicMock(status_code=200))
    monkeypatch.setattr(notify.requests, "post", post)
    hedge_core._telegram_notify(_S("123456789:" + "A" * 35), "|δ|<625")
    assert "parse_mode" not in post.call_args.kwargs["json"]
