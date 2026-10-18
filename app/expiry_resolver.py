from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Iterable

from sqlalchemy.orm import Session

from app.config import IST, Settings, get_settings
from app.symbol_mapper import list_expiries


class NoEligibleExpiryError(Exception):
    """Raised when no expiry meets the selection criteria."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ResolvedExpiry:
    expiry_date: date
    days_to_expiry: int
    rule_used: str      # "NEAREST_WEEKLY" or "NEAREST_MONTHLY"


def _parse_hhmm(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def resolve_expiry(
    underlying: str,
    session: Session,
    instrument_type: str = "CE",
    segment: str = "NFO",
    now: datetime | None = None,
    settings: Settings | None = None,
) -> ResolvedExpiry:
    """Select the nearest eligible expiry for an option (or future) trade.

    underlying:      name like "NIFTY", "RELIANCE", "CRUDEOIL"
    session:         SQLAlchemy session for instrument queries
    instrument_type: "CE"/"PE" for options, "FUT" for Natural Gas
    segment:         "NFO", "BFO", "MCX", or "MCX-OPT" — drives cutoff times
    now:             injected for tests; defaults to datetime.now(IST)

    Raises NoEligibleExpiryError when no expiry survives all filters.
    """
    s = settings or get_settings()
    now_ist = now or datetime.now(IST)
    today = now_ist.date()

    weekly_set = {u.upper() for u in s.WEEKLY_INDICES}
    rule = "NEAREST_WEEKLY" if underlying.upper() in weekly_set else "NEAREST_MONTHLY"

    all_expiries = list_expiries(underlying, instrument_type, session)
    future = sorted(e for e in all_expiries if e >= today)

    if not future:
        raise NoEligibleExpiryError(
            f"No future expiries found for {underlying!r} (instrument_type={instrument_type!r})"
        )

    selected = future[0]

    # Skip-expiry-day: if the nearest expiry is today and we've passed the cutoff, advance.
    if selected == today:
        is_mcx = "MCX" in segment.upper()
        cutoff = _parse_hhmm(s.SKIP_EXPIRY_CUTOFF_MCX if is_mcx else s.SKIP_EXPIRY_CUTOFF_NSE)
        if now_ist.time() > cutoff:
            if len(future) < 2:
                raise NoEligibleExpiryError(
                    f"Expiry {selected} is past {cutoff} cutoff and no subsequent expiry exists"
                )
            selected = future[1]

    days_to_expiry = (selected - today).days

    # Minimum days guard — roll forward to next expiry that meets the threshold.
    upper = underlying.upper()
    min_days = s.MIN_DAYS_TO_EXPIRY_INDEX if upper in weekly_set else s.MIN_DAYS_TO_EXPIRY_STOCK
    if days_to_expiry < min_days:
        eligible = [e for e in future if (e - today).days >= min_days]
        if not eligible:
            raise NoEligibleExpiryError(
                f"No expiry for {underlying!r} meets the {min_days}-day minimum "
                f"(nearest was {selected}, only {days_to_expiry} day(s) away)"
            )
        selected = eligible[0]
        days_to_expiry = (selected - today).days

    return ResolvedExpiry(
        expiry_date=selected,
        days_to_expiry=days_to_expiry,
        rule_used=rule,
    )


def resolve_underlying_future(
    session: Session,
    name: str,
    exchange: str,
    opt_expiry: date | None = None,
):
    """The futures contract an option of `opt_expiry` actually settles into.

    MCX lists options *on futures*, and the option expires a few days before
    the future it references — CRUDEOILM 26OCT options expire 2026-10-15 while
    CRUDEOILM26OCTFUT runs to 2026-10-19. Picking the nearest future instead
    silently prices those options off a different contract month. With crude in
    backwardation that was a 439-point (4.8%) error, which inflated call deltas,
    deflated put deltas, and made a flat 9400 straddle read as -32 bbl short.

    Falls back to the nearest contract when `opt_expiry` is None (callers that
    only need a price series, not a pricing forward) or when no listed future
    survives that long.
    """
    from app.storage import Instrument

    q = session.query(Instrument).filter(
        Instrument.name == name,
        Instrument.instrument_type == "FUT",
        Instrument.exchange == exchange,
        Instrument.expiry != None,  # noqa: E711
    )
    if opt_expiry is not None:
        matched = (
            q.filter(Instrument.expiry >= opt_expiry)
            .order_by(Instrument.expiry.asc())
            .first()
        )
        if matched is not None:
            return matched
    return q.order_by(Instrument.expiry.asc()).first()


def resolve_future_for_legs(
    session: Session,
    name: str,
    exchange: str,
    tradingsymbols: Iterable[str],
):
    """`resolve_underlying_future` keyed off whatever option legs are open.

    Uses the nearest leg expiry: with a mixed-month book the near legs dominate
    the delta, and a near option priced off a far future is the larger error.
    """
    from app.storage import Instrument

    symbols = list(tradingsymbols)
    opt_expiry = None
    if symbols:
        row = (
            session.query(Instrument.expiry)
            .filter(
                Instrument.tradingsymbol.in_(symbols),
                Instrument.expiry != None,  # noqa: E711
            )
            .order_by(Instrument.expiry.asc())
            .first()
        )
        opt_expiry = row[0] if row else None
    return resolve_underlying_future(session, name, exchange, opt_expiry)
