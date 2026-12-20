"""Hedge orders go to Kite tagged, are never booked as a straddle leg's GTT exit,
and still reach the daily-loss cap through the ledger. Also: square_off never
closes more than the broker holds, and SILVERM's freeze has its own setting.

All offline: Kite is a MagicMock and the database is in-memory SQLite.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import gateway, ledger, orders
from app.config import IST
from app.storage import Base, ClosedTrade, Instrument, Order, Position


@pytest.fixture()
def factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, expire_on_commit=False)
    ledger.configure(f)
    ledger._origins.clear()
    gateway._recent.clear()
    orders._recent_squareoffs.clear()
    yield f
    ledger.configure(None)


def _inst(sym="NATURALGAS26JAN300CE", exchange="MCX", name="NATURALGAS", lot=1, itype="CE"):
    i = Instrument()
    i.instrument_token, i.exchange_token = 1, 1
    i.tradingsymbol, i.name, i.exchange = sym, name, exchange
    i.tick_size, i.lot_size, i.instrument_type = 0.05, lot, itype
    i.segment, i.expiry, i.strike = "MCX-OPT", None, 300.0
    return i


def _kite(net_qty=None, sym="NATURALGAS26JAN300CE"):
    k = MagicMock()
    k.place_order.return_value = "OID"
    if net_qty is None:
        k.positions.side_effect = RuntimeError("down")
    else:
        k.positions.return_value = {"net": [{"tradingsymbol": sym, "exchange": "MCX",
                                             "quantity": net_qty}]}
    return k


def _sent(kite):
    return kite.place_order.call_args.kwargs


# ── Tagging ──────────────────────────────────────────────────────────────────

def test_place_entry_tags_only_when_asked():
    k = _kite(0)
    orders.place_entry(k, _inst(), "BUY", 1, "MARKET", "NRML")
    assert "tag" not in _sent(k)
    orders.place_entry(k, _inst(), "BUY", 1, "MARKET", "NRML", tag=orders.HEDGE_TAG)
    assert _sent(k)["tag"] == "hedge"


def test_every_hedge_engine_order_is_tagged():
    """hedge_core._limit_then_market is the one placer under band, F-move,
    fast-move, ladder, BNF, vega guard and ITM roll."""
    from app.hedge_core import _limit_then_market
    k = _kite(0)
    k.quote.side_effect = RuntimeError("no quote")          # → MARKET path
    s = SimpleNamespace(HEDGE_ORDER_TAGGING=True, NG_DELTA_HEDGE_LIMIT_WAIT_SEC=0)
    assert _limit_then_market(k, _inst(), "BUY", 1, s) == ("OID", "MARKET")
    assert _sent(k)["tag"] == "hedge"

    k.quote.side_effect = None                               # → LIMIT path
    k.quote.return_value = {"MCX:NATURALGAS26JAN300CE": {
        "depth": {"sell": [{"price": 12.5}]}, "last_price": 12.4}}
    k.order_history.return_value = [{"status": "COMPLETE", "average_price": 12.5}]
    _limit_then_market(k, _inst(), "BUY", 1, SimpleNamespace(
        HEDGE_ORDER_TAGGING=True, NG_DELTA_HEDGE_LIMIT_WAIT_SEC=5))
    assert _sent(k)["tag"] == "hedge" and _sent(k)["order_type"] == "LIMIT"


def test_tagging_can_be_switched_off_in_env():
    from app.hedge_core import _limit_then_market
    k = _kite(0)
    k.quote.side_effect = RuntimeError("no quote")
    _limit_then_market(k, _inst(), "BUY", 1,
                       SimpleNamespace(HEDGE_ORDER_TAGGING=False, NG_DELTA_HEDGE_LIMIT_WAIT_SEC=0))
    assert "tag" not in _sent(k)


def _watcher():
    from app.watcher import OrderWatcher
    w = OrderWatcher.__new__(OrderWatcher)
    w._lock = threading.Lock()
    w._watched_order_ids = set()
    w._pending_timers = {}
    w._on_entry_filled = None
    w._on_gtt_filled = MagicMock()
    return w


def _fill(oid, side="BUY", qty=1, price=12.5, sym="NATURALGAS26JAN300CE", tag="hedge",
          ts=None, exchange="MCX"):
    d = {"order_id": oid, "status": "COMPLETE", "tradingsymbol": sym, "exchange": exchange,
         "transaction_type": side, "filled_quantity": qty, "average_price": price,
         "product": "NRML", "tag": tag}
    if ts is not None:
        d["exchange_timestamp"] = ts.strftime("%Y-%m-%d %H:%M:%S")
    return d


def test_watcher_never_books_a_hedge_fill_as_a_gtt_exit(factory):
    from app.watcher import IGNORED_TAGS
    assert orders.HEDGE_TAG in IGNORED_TAGS
    w = _watcher()
    w.on_order_update(None, _fill("H1"))
    w._on_gtt_filled.assert_not_called()            # no ClosedTrade, no paired-leg squareoff
    with factory() as s:
        from app.storage import LedgerEvent
        row = s.query(LedgerEvent).filter(LedgerEvent.kind == "FILL").one()
    assert row.kite_order_id == "H1" and row.source == "tag:hedge"   # but the ledger has it
    w.on_order_update(None, _fill("G1", tag=None))  # an untagged fill still is an exit
    w._on_gtt_filled.assert_called_once()


# ── square_off never over-closes ─────────────────────────────────────────────

def test_square_off_caps_at_the_broker_quantity(factory):
    k = _kite(-1)                                  # short 1 left after a hedge bought 1 back
    orders.square_off(k, _inst(), 2, "NRML", entry_side="SELL")
    assert _sent(k)["transaction_type"] == "BUY" and _sent(k)["quantity"] == 1


def test_square_off_skips_when_the_broker_is_already_the_other_way(factory):
    k = _kite(+1)                                  # closing a short, but Kite holds a long
    assert orders.square_off(k, _inst(), 2, "NRML", entry_side="SELL") is None
    k.place_order.assert_not_called()


def test_square_off_keeps_its_quantity_when_kite_holds_more_or_is_unreadable(factory):
    k = _kite(-3)
    orders.square_off(k, _inst(), 2, "NRML", entry_side="SELL")
    assert _sent(k)["quantity"] == 2
    orders._recent_squareoffs.clear()
    k = _kite(None)                                # positions() failed → as before
    orders.square_off(k, _inst(), 2, "NRML", entry_side="SELL")
    assert _sent(k)["quantity"] == 2


# ── Hedge P&L reaches the daily-loss cap ─────────────────────────────────────

def _today(h, m=0):
    return datetime.now(IST).replace(hour=h, minute=m, second=0, microsecond=0)


def _short_leg(session, sym="NATURALGAS26JAN300CE", qty=2, premium=20.0, dry_run=False,
               opened=None):
    now = opened or _today(9, 30)
    o = Order(alert_id=1, kite_order_id="E1", variety="regular", exchange="MCX",
              tradingsymbol=sym, transaction_type="SELL", order_type="MARKET",
              product="NRML", quantity=qty, status="COMPLETE", placed_at=now,
              updated_at=now, dry_run=dry_run)
    session.add(o)
    session.flush()
    p = Position(order_id=o.id, exchange="MCX", tradingsymbol=sym, underlying="NATURALGAS",
                 instrument_type="CE", entry_premium=premium, current_sl=40.0, quantity=qty,
                 lot_size=1, opened_at=now, last_updated_at=now)
    session.add(p)
    session.commit()
    return p


def test_hedge_buyback_realizes_against_the_legs_entry_premium(factory):
    with factory() as s:
        _short_leg(s)
        s.add(_inst("NATURALGAS26JANFUT", itype="FUT"))
        s.commit()
    w = _watcher()
    w.on_order_update(None, _fill("H1", "BUY", 1, 15.0, ts=_today(10)))       # buys back 1 of 2
    w.on_order_update(None, _fill("F1", "SELL", 1, 300.0, sym="NATURALGAS26JANFUT", ts=_today(11)))
    w.on_order_update(None, _fill("F2", "BUY", 1, 310.0, sym="NATURALGAS26JANFUT", ts=_today(12)))
    w.on_order_update(None, _fill("F3", "SELL", 1, 305.0, sym="NATURALGAS26JANFUT", ts=_today(13)))
    with factory() as s:
        pnl = ledger.hedge_realized_pnl(s, _today(0))
    # (20 − 15) × 1 lot × 1250 mmBtu on the leg; (300 − 310) × 1250 on the future;
    # the last SELL is still open, so it realizes nothing yet.
    assert pnl == {"NATURALGAS26JAN300CE": 6250.0, "NATURALGAS26JANFUT": -12500.0}


def test_paper_legs_and_untagged_fills_do_not_count(factory):
    with factory() as s:
        _short_leg(s, dry_run=True)
    w = _watcher()
    w.on_order_update(None, _fill("H1", "BUY", 1, 15.0, ts=_today(10)))        # no live leg: opens
    w.on_order_update(None, _fill("M1", "SELL", 1, 10.0, tag=None, ts=_today(11)))  # manual
    with factory() as s:
        assert ledger.hedge_realized_pnl(s, _today(0)) == {}


def test_daily_loss_counts_live_hedge_losses_only(factory, monkeypatch):
    from app import risk, state
    monkeypatch.setattr(state, "get_max_daily_loss", lambda default: 20000.0)
    w = _watcher()
    w.on_order_update(None, _fill("F1", "SELL", 1, 300.0, sym="NATURALGAS26JANFUT", ts=_today(11)))
    w.on_order_update(None, _fill("F2", "BUY", 1, 310.0, sym="NATURALGAS26JANFUT", ts=_today(12)))
    with factory() as s:
        s.add(_inst("NATURALGAS26JANFUT", itype="FUT"))
        s.commit()
        now = datetime.now(IST)
        assert risk.daily_loss_remaining(s, now, dry_run=False) == Decimal("7500")
        assert risk.daily_loss_remaining(s, now, dry_run=True) == Decimal("20000")
        assert risk.daily_realized_pnl(s, now, dry_run=False) == Decimal("-12500")
        assert risk.daily_realized_pnl(s, now, dry_run=True) == Decimal("0")


def test_an_unreadable_ledger_does_not_take_the_risk_gate_down(factory, monkeypatch):
    from app import risk, state
    monkeypatch.setattr(state, "get_max_daily_loss", lambda default: 20000.0)
    monkeypatch.setattr(ledger, "hedge_realized_pnl",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("locked")))
    with factory() as s:
        assert risk.daily_loss_remaining(s, datetime.now(IST), dry_run=False) == Decimal("20000")


def test_hedge_days_summary(factory):
    with factory() as s:
        s.add(_inst())
        s.commit()
    gateway_kite = MagicMock()
    gateway_kite.place_order.return_value = "H1"
    orders.place_entry(gateway_kite, _inst(), "SELL", 1, "MARKET", "NRML", tag="hedge")
    orders.place_entry(gateway_kite, _inst(), "SELL", 1, "MARKET", "NRML")      # not a hedge
    w = _watcher()
    w.on_order_update(None, _fill("H1", "SELL", 1, 20.0, ts=datetime.now(IST) - timedelta(minutes=2)))
    w.on_order_update(None, _fill("H2", "BUY", 1, 18.0, ts=datetime.now(IST) - timedelta(minutes=1)))
    with factory() as s:
        days = ledger.hedge_days(s, 3)
    assert len(days) == 3
    assert days[0]["orders"] == 1 and days[0]["fills"] == 2
    assert days[0]["realized"] == 2500.0                     # (20 − 18) × 1 lot × 1250


# ── SILVERM freeze ───────────────────────────────────────────────────────────

def test_silverm_freeze_has_its_own_setting():
    from app import silverm_delta_hedge as sv
    assert sv._freeze_min(SimpleNamespace(SILVERM_HEDGE_FREEZE_BEFORE_MIN=35,
                                          NG_HEDGE_FREEZE_BEFORE_MIN=20)) == 35
    assert sv._freeze_min(SimpleNamespace(NG_HEDGE_FREEZE_BEFORE_MIN=25)) == 25   # old stand-ins
    from app.config import Settings
    assert Settings.model_fields["SILVERM_HEDGE_FREEZE_BEFORE_MIN"].default == 20


def test_no_telegram_pill_on_the_status_strip():
    import inspect
    from app import main
    assert "Telegram BROKEN" not in inspect.getsource(main._status_strip)
