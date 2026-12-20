"""SILVERM book spanning two option months (2026-11-21 Friday-close book).

Nov options (expire 2026-11-23) settle into SILVERM26NOVFUT; Dec options
(2026-12-28) into SILVERM27FEBFUT, ₹5,078/kg higher. Pricing the whole book off
the first-listed leg's month (Dec) read −15.2 kg; per-leg pricing reads −2.2 kg.
New hedges must go into the front month (Nov), never Dec.
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.config import IST, Settings
from app.storage import Instrument, init_db

NOV, DEC = date(2026, 11, 23), date(2026, 12, 28)
F_NOV, F_FEB = 149407.0, 154485.0

# Kite lists Dec first — the old code took opts[0]'s month for everything.
BOOK = [
    ("SILVERM26DEC150000CE", -2, 11800), ("SILVERM26DEC150000PE", 1, 7500),
    ("SILVERM26DEC155000CE", -1, 9150), ("SILVERM26DEC160000CE", -2, 6900),
    ("SILVERM26DEC160000PE", -1, 12194), ("SILVERM26NOV145000CE", -1, 5850),
    ("SILVERM26NOV145000PE", -5, 1629.5), ("SILVERM26NOV148000CE", -2, 3527),
    ("SILVERM26NOV149000PE", -2, 2843.5), ("SILVERM26NOV150000CE", 1, 2342),
    ("SILVERM26NOV151000CE", -1, 1772), ("SILVERM26NOV152000CE", -1, 1360),
    ("SILVERM26NOV155000PE", -1, 6520.5),
]


@pytest.fixture
def session(tmp_path):
    eng = init_db(f"sqlite:///{tmp_path}/t.db")
    s = sessionmaker(bind=eng)()
    tok = 1
    for sym, exp in (("SILVERM26NOVFUT", date(2026, 11, 30)),
                     ("SILVERM27FEBFUT", date(2027, 2, 26))):
        s.add(Instrument(instrument_token=tok, exchange_token=str(tok), tradingsymbol=sym,
                         name="SILVERM", expiry=exp, strike=0, tick_size=1, lot_size=1,
                         instrument_type="FUT", segment="MCX-FUT", exchange="MCX"))
        tok += 1
    for sym, _, _ in BOOK:
        exp = NOV if "26NOV" in sym else DEC
        s.add(Instrument(instrument_token=tok, exchange_token=str(tok), tradingsymbol=sym,
                         name="SILVERM", expiry=exp, strike=float(sym[12:-2]), tick_size=0.5,
                         lot_size=1, instrument_type=sym[-2:], segment="MCX-OPT",
                         exchange="MCX"))
        tok += 1
    s.commit()
    yield s
    s.close()


def _settings():
    return Settings(_env_file=None, DRY_RUN=False)


def _quotes():
    q = {f"MCX:{sym}": {"last_price": ltp} for sym, _, ltp in BOOK}
    q["MCX:SILVERM26NOVFUT"] = {"last_price": F_NOV}
    q["MCX:SILVERM27FEBFUT"] = {"last_price": F_FEB}
    return q


def _opts():
    return [{"tradingsymbol": s, "quantity": q, "exchange": "MCX"} for s, q, _ in BOOK]


FUTS = [{"tradingsymbol": "SILVERM26NOVFUT", "quantity": 1, "exchange": "MCX"}]


def test_each_leg_priced_on_its_own_month(session):
    from app.silverm_delta_hedge import book_delta

    now = datetime(2026, 11, 23, 9, 0, tzinfo=IST)
    bd = book_delta(SimpleNamespace(), session, _settings(), _opts(), FUTS, now,
                    _quotes(), "[t]")
    assert bd.total_kg == pytest.approx(-2.15, abs=0.6)   # was −15.2 off one month
    nov_ce = {r[0]: r[3] for r in bd.per_leg}["SILVERM26NOV152000CE"]
    assert 0.2 < nov_ce < 0.5          # OTM on Nov fut 149,407 — not "deep ITM" on Feb


def test_hedges_go_into_front_month_even_when_dec_listed_first(session):
    from app.silverm_delta_hedge import book_delta

    now = datetime(2026, 11, 23, 9, 0, tzinfo=IST)
    bd = book_delta(SimpleNamespace(), session, _settings(), _opts(), FUTS, now,
                    _quotes(), "[t]")
    assert bd.hedge_expiry == NOV
    assert bd.hedge_F == F_NOV
    assert bd.hedge_T * 365.25 < 1     # expiry day: main hedge stands down on this


def test_after_front_month_closes_dec_becomes_front(session):
    from app.silverm_delta_hedge import book_delta

    now = datetime(2026, 11, 24, 9, 0, tzinfo=IST)
    bd = book_delta(SimpleNamespace(), session, _settings(), _opts(), FUTS, now,
                    _quotes(), "[t]")
    assert bd.hedge_expiry == DEC
    assert bd.hedge_F == F_FEB
    # Expired Nov legs count at intrinsic: 145000CE/148000CE ITM on 149,407 → δ 1.
    d = {r[0]: r[3] for r in bd.per_leg}
    assert d["SILVERM26NOV148000CE"] == 1.0
    assert d["SILVERM26NOV152000CE"] == 0.0
    assert d["SILVERM26NOV155000PE"] == -1.0


def test_missing_settlement_future_is_fetched(session):
    from app import orders
    from app.silverm_delta_hedge import book_delta

    q = _quotes()
    feb = q.pop("MCX:SILVERM27FEBFUT")
    calls = []
    kite = SimpleNamespace(ltp=lambda syms: (calls.append(syms), {s: feb for s in syms})[1])
    orig = orders.throttled_quote_call
    orders.throttled_quote_call = lambda fn, syms: fn(syms)
    try:
        now = datetime(2026, 11, 23, 9, 0, tzinfo=IST)
        bd = book_delta(kite, session, _settings(), _opts(), FUTS, now, q, "[t]")
    finally:
        orders.throttled_quote_call = orig
    assert calls == [["MCX:SILVERM27FEBFUT"]]
    assert bd.total_kg == pytest.approx(-2.15, abs=0.6)


def test_roll_config_off_by_default_and_per_scrip():
    from app import itm_roll

    s = _settings()
    assert itm_roll.config(s, slug="silverm_roll") is None
    on = Settings(_env_file=None, SILVERM_ITM_ROLL_ENABLED=1)
    cfg = itm_roll.config(on, slug="silverm_roll")
    assert cfg is not None and cfg.itm_delta == pytest.approx(0.80)
    assert cfg.max_buyback_lots == 4
    assert itm_roll.config(on) is None          # NG's roll is a separate switch


def test_roll_picks_deep_itm_losing_front_month_shorts(session):
    """At 152,500 on the morning of expiry the Nov 145/148/150/151/152 CEs are ITM.
    Book δ is short; the roll buys back the deepest short CEs first."""
    from app import itm_roll
    ce148 = session.query(Instrument).filter_by(tradingsymbol="SILVERM26NOV148000CE").one()
    ce145 = session.query(Instrument).filter_by(tradingsymbol="SILVERM26NOV145000CE").one()
    pe149 = session.query(Instrument).filter_by(tradingsymbol="SILVERM26NOV149000PE").one()
    legs = [
        itm_roll.RollLeg("SILVERM26NOV145000CE", ce145, -1, 0.97, 7400, 7500),
        itm_roll.RollLeg("SILVERM26NOV148000CE", ce148, -2, 0.90, 4500, 4560),
        itm_roll.RollLeg("SILVERM26NOV149000PE", pe149, -2, -0.05, 20, 30),
    ]
    p = itm_roll.plan(-14.0, legs, 5, 2.6, 0.80, 4, 5.0)
    assert p is not None
    assert [(l.sym, n) for l, n in p.buybacks] == [
        ("SILVERM26NOV145000CE", 1), ("SILVERM26NOV148000CE", 2)]
    assert abs(p.delta_after) <= 2.6
