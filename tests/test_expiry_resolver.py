"""Tests for app/expiry_resolver.py — all offline, no network."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import IST, Settings
from app.expiry_resolver import NoEligibleExpiryError, ResolvedExpiry, resolve_expiry


def _s(**kwargs) -> Settings:
    return Settings(_env_file=None, **kwargs)


def _now(d: date, h: int, m: int) -> datetime:
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST)


def _mock_list_expiries(expiries: list[date]):
    """Return a patcher that replaces list_expiries with a fixed list."""
    return expiries


# ── NEAREST_WEEKLY (NIFTY) ────────────────────────────────────────────────────

def test_weekly_picks_nearest_nifty(monkeypatch):
    # Expiries: last week (expired), this Thursday, next Thursday.
    today = date(2025, 1, 9)           # Thursday
    available = [date(2025, 1, 2), date(2025, 1, 16), date(2025, 1, 23)]
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 10, 0)

    result = resolve_expiry("NIFTY", session=None, now=now, settings=_s())  # type: ignore[arg-type]

    assert result.expiry_date == date(2025, 1, 16)
    assert result.rule_used == "NEAREST_WEEKLY"
    assert result.days_to_expiry == 7


# ── NEAREST_MONTHLY (RELIANCE) ────────────────────────────────────────────────

def test_monthly_picks_nearest_reliance(monkeypatch):
    today = date(2025, 1, 9)
    available = [date(2025, 1, 30), date(2025, 2, 27)]
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 10, 0)

    result = resolve_expiry("RELIANCE", session=None, now=now, settings=_s())  # type: ignore[arg-type]

    assert result.expiry_date == date(2025, 1, 30)
    assert result.rule_used == "NEAREST_MONTHLY"


# ── Skip-expiry-day NSE ───────────────────────────────────────────────────────

def test_skip_expiry_nse_after_cutoff(monkeypatch):
    # Expiry day = today; current time 14:35 IST > 14:30 cutoff → advance to next week.
    today = date(2025, 1, 16)
    available = [today, date(2025, 1, 23)]
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 14, 35)   # 5 min past NSE cutoff

    result = resolve_expiry("NIFTY", session=None, segment="NFO", now=now, settings=_s())  # type: ignore[arg-type]

    assert result.expiry_date == date(2025, 1, 23)
    assert result.days_to_expiry == 7


def test_no_skip_expiry_nse_before_cutoff(monkeypatch):
    # Same day, before cutoff → keep today's expiry (no roll).
    today = date(2025, 1, 16)
    available = [today, date(2025, 1, 23)]
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 14, 0)   # 30 min before NSE cutoff

    # Allow 0 days so the min-days guard doesn't interfere with this specific test.
    result = resolve_expiry(
        "NIFTY", session=None, segment="NFO", now=now,  # type: ignore[arg-type]
        settings=_s(MIN_DAYS_TO_EXPIRY_INDEX=0),
    )

    assert result.expiry_date == today
    assert result.days_to_expiry == 0


# ── Skip-expiry-day MCX ───────────────────────────────────────────────────────

def test_skip_expiry_mcx_after_cutoff(monkeypatch):
    today = date(2025, 1, 17)
    available = [today, date(2025, 2, 19)]
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 22, 30)   # past 22:00 MCX cutoff

    result = resolve_expiry(
        "CRUDEOIL", session=None, segment="MCX", now=now, settings=_s()  # type: ignore[arg-type]
    )

    assert result.expiry_date == date(2025, 2, 19)


# ── MIN_DAYS_TO_EXPIRY ────────────────────────────────────────────────────────

def test_min_days_index_raises_when_no_later_expiry(monkeypatch):
    # Only one expiry (today), can't roll → raise.
    today = date(2025, 1, 16)
    available = [today]
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 10, 0)

    with pytest.raises(NoEligibleExpiryError, match="meets the 1-day minimum"):
        resolve_expiry(
            "NIFTY", session=None, segment="NFO", now=now,
            settings=_s(MIN_DAYS_TO_EXPIRY_INDEX=1),  # type: ignore[arg-type]
        )


def test_min_days_stock_raises_when_no_later_expiry(monkeypatch):
    # Only one expiry (2 days away) and MIN_DAYS=3, no later expiry to roll to → raise.
    today = date(2025, 1, 9)
    available = [date(2025, 1, 11)]  # 2 days away, nothing later
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: available)
    now = _now(today, 10, 0)

    with pytest.raises(NoEligibleExpiryError, match="meets the 3-day minimum"):
        resolve_expiry(
            "RELIANCE", session=None, segment="NFO", now=now,
            settings=_s(MIN_DAYS_TO_EXPIRY_STOCK=3),  # type: ignore[arg-type]
        )


def test_min_days_stock_rolls_to_next_expiry(monkeypatch):
    # CRUDEOILM scenario: nearest expiry is 2 days away (< MIN_DAYS=3), but a later
    # expiry exists 21 days out → resolver should roll forward instead of raising.
    today = date(2026, 5, 12)
    near = date(2026, 5, 14)   # 2 days away — too close
    far  = date(2026, 6, 17)   # 36 days away — eligible
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: [near, far])
    now = _now(today, 10, 0)

    result = resolve_expiry(
        "CRUDEOILM", session=None, segment="MCX", now=now,
        settings=_s(MIN_DAYS_TO_EXPIRY_STOCK=3),  # type: ignore[arg-type]
    )

    assert result.expiry_date == far
    assert result.days_to_expiry == (far - today).days


# ── Empty expiry list ─────────────────────────────────────────────────────────

def test_empty_expiry_list_raises(monkeypatch):
    monkeypatch.setattr("app.expiry_resolver.list_expiries", lambda *_: [])
    now = _now(date(2025, 1, 9), 10, 0)

    with pytest.raises(NoEligibleExpiryError, match="No future expiries"):
        resolve_expiry("NIFTY", session=None, now=now, settings=_s())  # type: ignore[arg-type]


# ── resolve_underlying_future / resolve_future_for_legs ───────────────────────
#
# MCX options are options *on futures*, and the option expires days before the
# future it settles into. CRUDEOILM 26OCT options expired 2026-10-15 while
# CRUDEOILM26OCTFUT ran to 2026-10-19, so "nearest future" picked the SEP
# contract — 439 points (4.8%) away in backwardation. That inflated call deltas,
# deflated put deltas, and made a flat 9400 straddle read as -32 bbl short.

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.expiry_resolver import resolve_future_for_legs, resolve_underlying_future
from app.storage import Base, Instrument


@pytest.fixture
def fut_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    rows = [
        # (token, tradingsymbol, expiry, type, strike)
        (1, "CRUDEOILM26SEPFUT", date(2026, 9, 17), "FUT", None),
        (2, "CRUDEOILM26OCTFUT", date(2026, 10, 19), "FUT", None),
        (3, "CRUDEOILM26NOVFUT", date(2026, 11, 18), "FUT", None),
        (4, "CRUDEOILM26OCT9400CE", date(2026, 10, 15), "CE", 9400.0),
        (5, "CRUDEOILM26OCT9400PE", date(2026, 10, 15), "PE", 9400.0),
        (6, "CRUDEOILM26NOV9600CE", date(2026, 11, 14), "CE", 9600.0),
    ]
    for token, sym, exp, itype, strike in rows:
        session.add(Instrument(
            instrument_token=token, exchange_token=token, tradingsymbol=sym,
            name="CRUDEOILM", expiry=exp, strike=strike, tick_size=1.0,
            lot_size=1, instrument_type=itype, segment="MCX-OPT", exchange="MCX",
        ))
    session.commit()
    yield session
    session.close()


def test_future_matches_option_not_nearest(fut_session):
    """The OCT option settles into OCTFUT, even though SEPFUT expires sooner."""
    inst = resolve_underlying_future(
        fut_session, "CRUDEOILM", "MCX", date(2026, 10, 15)
    )
    assert inst.tradingsymbol == "CRUDEOILM26OCTFUT"


def test_future_exact_expiry_match(fut_session):
    inst = resolve_underlying_future(
        fut_session, "CRUDEOILM", "MCX", date(2026, 9, 17)
    )
    assert inst.tradingsymbol == "CRUDEOILM26SEPFUT"


def test_future_falls_back_to_nearest_without_expiry(fut_session):
    """Callers that only need a price series pass None and get the front month."""
    inst = resolve_underlying_future(fut_session, "CRUDEOILM", "MCX", None)
    assert inst.tradingsymbol == "CRUDEOILM26SEPFUT"


def test_future_falls_back_when_no_contract_survives(fut_session):
    """An option outliving every listed future still gets a forward, not None."""
    inst = resolve_underlying_future(
        fut_session, "CRUDEOILM", "MCX", date(2027, 6, 1)
    )
    assert inst.tradingsymbol == "CRUDEOILM26SEPFUT"


def test_future_none_when_underlying_unknown(fut_session):
    assert resolve_underlying_future(fut_session, "SILVERM", "MCX", None) is None


def test_legs_resolve_to_their_own_month(fut_session):
    inst = resolve_future_for_legs(
        fut_session, "CRUDEOILM", "MCX",
        ["CRUDEOILM26OCT9400CE", "CRUDEOILM26OCT9400PE"],
    )
    assert inst.tradingsymbol == "CRUDEOILM26OCTFUT"


def test_legs_mixed_months_use_the_nearest(fut_session):
    """Near legs dominate the book's delta, so they set the pricing forward."""
    inst = resolve_future_for_legs(
        fut_session, "CRUDEOILM", "MCX",
        ["CRUDEOILM26NOV9600CE", "CRUDEOILM26OCT9400PE"],
    )
    assert inst.tradingsymbol == "CRUDEOILM26OCTFUT"


def test_legs_empty_falls_back_to_front(fut_session):
    inst = resolve_future_for_legs(fut_session, "CRUDEOILM", "MCX", [])
    assert inst.tradingsymbol == "CRUDEOILM26SEPFUT"


def test_legs_unknown_symbol_falls_back_to_front(fut_session):
    inst = resolve_future_for_legs(
        fut_session, "CRUDEOILM", "MCX", ["CRUDEOILM26DEC9999CE"]
    )
    assert inst.tradingsymbol == "CRUDEOILM26SEPFUT"
