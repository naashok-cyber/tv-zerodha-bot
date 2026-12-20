from __future__ import annotations

import os
from datetime import date, datetime

from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.config import get_settings


class Base(DeclarativeBase):
    pass


class Instrument(Base):
    """Kite instruments master — refreshed daily from api.kite.trade/instruments."""

    __tablename__ = "instruments"

    instrument_token: Mapped[int] = mapped_column(Integer, primary_key=True)
    exchange_token: Mapped[int] = mapped_column(Integer, nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    expiry: Mapped[date | None] = mapped_column(Date, nullable=True)
    strike: Mapped[float | None] = mapped_column(Float, nullable=True)
    tick_size: Mapped[float] = mapped_column(Float, nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    instrument_type: Mapped[str] = mapped_column(String(8), nullable=False)
    segment: Mapped[str] = mapped_column(String(16), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)


class Alert(Base):
    """Inbound TradingView webhook — one row per unique signal."""

    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_alerts_idempotency"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tv_ticker: Mapped[str] = mapped_column(String(64), nullable=False)
    tv_exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)   # BUY / SELL / EXIT / TRAIL
    order_type: Mapped[str | None] = mapped_column(String(16))
    entry_price: Mapped[float | None] = mapped_column(Float)
    stop_loss: Mapped[float | None] = mapped_column(Float)
    sl_percent: Mapped[float | None] = mapped_column(Float)
    atr: Mapped[float | None] = mapped_column(Float)
    quantity_hint: Mapped[int | None] = mapped_column(Integer)
    product: Mapped[str] = mapped_column(String(8), nullable=False)
    tv_time: Mapped[str | None] = mapped_column(String(32))    # {{timenow}} from TradingView
    bar_time: Mapped[str | None] = mapped_column(String(32))   # {{time}} from TradingView
    interval: Mapped[str | None] = mapped_column(String(8))
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    raw_payload: Mapped[str] = mapped_column(Text, nullable=False)
    processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    orders: Mapped[list[Order]] = relationship("Order", back_populates="alert")
    strike_decisions: Mapped[list[StrikeDecision]] = relationship("StrikeDecision", back_populates="alert")
    errors: Mapped[list[AppError]] = relationship("AppError", back_populates="alert")


class Order(Base):
    """Outbound Kite order call — one row per place_order() invocation."""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("alerts.id"), nullable=False, index=True)
    kite_order_id: Mapped[str | None] = mapped_column(String(32))   # null in DRY_RUN
    variety: Mapped[str] = mapped_column(String(16), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(4), nullable=False)   # BUY / SELL
    order_type: Mapped[str] = mapped_column(String(8), nullable=False)
    product: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[float | None] = mapped_column(Float)
    trigger_price: Mapped[float | None] = mapped_column(Float)
    market_protection: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    fill_price: Mapped[float | None] = mapped_column(Float)
    fill_qty: Mapped[int | None] = mapped_column(Integer)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    raw_response: Mapped[str | None] = mapped_column(Text)
    straddle_id: Mapped[str | None] = mapped_column(String(36))   # links both legs of a straddle

    alert: Mapped[Alert] = relationship("Alert", back_populates="orders")
    position: Mapped[Position | None] = relationship("Position", back_populates="order", uselist=False)
    gtts: Mapped[list[Gtt]] = relationship("Gtt", back_populates="order")


class Gtt(Base):
    """GTT OCO record — placed after entry fills, modified on breakeven/trail."""

    __tablename__ = "gtts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False, index=True)
    kite_gtt_id: Mapped[int | None] = mapped_column(Integer)   # null in DRY_RUN
    gtt_type: Mapped[str] = mapped_column(String(8), nullable=False)   # OCO / SINGLE
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    sl_trigger: Mapped[float] = mapped_column(Float, nullable=False)
    target_trigger: Mapped[float] = mapped_column(Float, nullable=False)
    sl_order_price: Mapped[float] = mapped_column(Float, nullable=False)
    target_order_price: Mapped[float] = mapped_column(Float, nullable=False)
    last_price_at_placement: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    modification_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    order: Mapped[Order] = relationship("Order", back_populates="gtts")
    position: Mapped[Position | None] = relationship("Position", back_populates="gtt", uselist=False)


class Position(Base):
    """Open position state — source of truth for breakeven/trail decisions."""

    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False, unique=True)
    gtt_id: Mapped[int | None] = mapped_column(ForeignKey("gtts.id"))
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False)
    instrument_type: Mapped[str] = mapped_column(String(4), nullable=False)   # CE / PE / FUT / EQ
    # For options: option LTP at fill. For NATURALGAS futures: future price at fill.
    entry_premium: Mapped[float] = mapped_column(Float, nullable=False)
    current_sl: Mapped[float] = mapped_column(Float, nullable=False)   # mirrors active GTT SL leg
    breakeven_moved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trail_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Excursion extremes seen by the trailing manager while registered
    # (MAE/MFE inputs; None when trailing never saw a tick for this position).
    max_favorable_price: Mapped[float | None] = mapped_column(Float)
    max_adverse_price: Mapped[float | None] = mapped_column(Float)
    # Partial profit booking: `quantity` above is what remains open, so the
    # already-realized slice is banked here and folded into the final
    # ClosedTrade (position_id is unique — one ClosedTrade per position).
    partial_booked_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    partial_booked_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    partial_booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship("Order", back_populates="position")
    gtt: Mapped[Gtt | None] = relationship("Gtt", back_populates="position")
    closed_trade: Mapped[ClosedTrade | None] = relationship(
        "ClosedTrade", back_populates="position", uselist=False
    )


class ClosedTrade(Base):
    """Finalized trade — written when SL/target hits or manual exit."""

    __tablename__ = "closed_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    position_id: Mapped[int] = mapped_column(ForeignKey("positions.id"), nullable=False, unique=True)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    entry_premium: Mapped[float] = mapped_column(Float, nullable=False)
    exit_premium: Mapped[float] = mapped_column(Float, nullable=False)
    pnl: Mapped[float] = mapped_column(Float, nullable=False)
    # SL_HIT / TARGET_HIT / MANUAL_EXIT / SQUAREOFF / KILL_SWITCH
    exit_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Denormalized from the entry Alert/Order so per-strategy and paper-vs-live
    # analytics never need the 3-table join at read time.
    strategy_id: Mapped[str | None] = mapped_column(String(64))
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    position: Mapped[Position] = relationship("Position", back_populates="closed_trade")


class IvSnapshot(Base):
    """Per-minute straddle MTM + mean leg IV — written by straddle_defense_job.

    The IV series is the expansion-confirmation signal (rising for N samples);
    MTM feeds the drawdown-from-peak trigger and the /control defense card."""

    __tablename__ = "iv_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False)
    straddle_key: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    mtm: Mapped[float | None] = mapped_column(Float)
    iv_pct: Mapped[float | None] = mapped_column(Float)


class PnlSnapshot(Base):
    """Intraday P&L sample — written every 5 min by the scheduler during market
    hours to power the /control Today-card sparkline."""

    __tablename__ = "pnl_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    realized: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    open_mtm: Mapped[float | None] = mapped_column(Float)   # null when no Kite session


class HedgeAction(Base):
    """Straddle-defense wing hedge — one row per proposed/placed BUY-wing pair.

    Lifecycle: PROPOSED → ACTIVE → UNWOUND (happy path); PROPOSED → REJECTED /
    EXPIRED when the user declines or the TTL lapses; FAILED when placement
    errored. suspended_gtts holds the short legs' GTT parameters (JSON) so the
    stops can be restored exactly when the wings come off."""

    __tablename__ = "hedge_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    straddle_key: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False, default="MCX")
    mode: Mapped[str] = mapped_column(String(12), nullable=False)      # SEMI_AUTO / AUTO / MANUAL
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)   # reactive / prehedge / manual
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="PROPOSED")
    ce_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    pe_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)     # Kite qty per wing leg
    est_cost: Mapped[float] = mapped_column(Float, nullable=False)     # ₹ premium at proposal
    entry_cost: Mapped[float | None] = mapped_column(Float)            # ₹ actually paid
    exit_value: Mapped[float | None] = mapped_column(Float)            # ₹ recovered at unwind
    pnl: Mapped[float | None] = mapped_column(Float)                   # exit_value − entry_cost
    ce_order_id: Mapped[str | None] = mapped_column(String(32))
    pe_order_id: Mapped[str | None] = mapped_column(String(32))
    suspended_gtts: Mapped[str | None] = mapped_column(Text)           # JSON restore params
    confirm_token: Mapped[str | None] = mapped_column(String(64))
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    unwound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class KiteSession(Base):
    """Kite access-token lifecycle — kite_session.py writes encrypted ciphertext."""

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Encrypted by kite_session.py before storage; column holds ciphertext, never plaintext.
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class StrikeDecision(Base):
    """Full audit trail for every strike-selection run — all candidates logged."""

    __tablename__ = "strike_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[int | None] = mapped_column(ForeignKey("alerts.id"), nullable=True, index=True)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False)
    expiry: Mapped[str] = mapped_column(String(16), nullable=False)   # ISO date, e.g. "2026-05-01"
    flag: Mapped[str] = mapped_column(String(1), nullable=False)      # "c" or "p"
    target_delta: Mapped[float] = mapped_column(Float, nullable=False)
    # JSON array of all candidate strikes with their delta, IV, LTP, OI, spread.
    candidates_json: Mapped[str] = mapped_column(Text, nullable=False)
    selected_tradingsymbol: Mapped[str | None] = mapped_column(String(64))
    selected_strike: Mapped[float | None] = mapped_column(Float)
    selected_delta: Mapped[float | None] = mapped_column(Float)
    selected_iv: Mapped[float | None] = mapped_column(Float)
    selected_ltp: Mapped[float | None] = mapped_column(Float)
    rejection_reason: Mapped[str | None] = mapped_column(Text)   # set when no valid strike found
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    alert: Mapped[Alert] = relationship("Alert", back_populates="strike_decisions")


class AppError(Base):
    """Caught exceptions — written for every error that reaches the top-level handler."""

    __tablename__ = "errors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[int | None] = mapped_column(ForeignKey("alerts.id"))
    error_type: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    traceback: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    alert: Mapped[Alert | None] = relationship("Alert", back_populates="errors")


class WebAuthnCredential(Base):
    """Single-row table — the admin's registered biometric credential."""

    __tablename__ = "webauthn_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True, index=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WebSession(Base):
    """Browser session issued after successful WebAuthn or password login."""

    __tablename__ = "web_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Who signed in. NULL for the env owner login, dev mode and Basic auth.
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AppUser(Base):
    """A person who may sign in to *this* instance (each instance has its own).

    Created only from the shell (``python -m app.users add NAME``), never from a
    web form. ``pw_hash`` is scrypt (see app/users.py); no plaintext is stored.
    """

    __tablename__ = "app_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pw_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class OrderFlowBar(Base):
    """One completed order-flow bar — the per-bar totals of a footprint.

    Written by app/orderflow.py from live Kite ticks. Volume is split into
    buy/sell by the quote rule (trade price vs the prevailing best bid/ask),
    which is how order flow is derived for NSE/MCX — neither exchange
    publishes an aggressor flag.
    """

    __tablename__ = "orderflow_bars"
    __table_args__ = (
        UniqueConstraint("instrument_token", "bucket_ts", name="uq_of_bar_token_ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instrument_token: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    bucket_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    bar_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    row_size: Mapped[float] = mapped_column(Float, nullable=False)
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    buy_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sell_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # running-delta extremes inside the bar — the Δmax/Δmin of a real footprint
    max_delta: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    min_delta: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    poc_price: Mapped[float | None] = mapped_column(Float)
    tick_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    cells: Mapped[list[OrderFlowCell]] = relationship(
        "OrderFlowCell", back_populates="bar", cascade="all, delete-orphan",
    )

    @property
    def delta(self) -> float:
        return (self.buy_qty or 0.0) - (self.sell_qty or 0.0)


class OrderFlowCell(Base):
    """One price row of one order-flow bar: bid (sell) × ask (buy) quantity."""

    __tablename__ = "orderflow_cells"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bar_id: Mapped[int] = mapped_column(ForeignKey("orderflow_bars.id"), nullable=False, index=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)   # lower bound of the row
    bid_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    ask_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    bar: Mapped[OrderFlowBar] = relationship("OrderFlowBar", back_populates="cells")


class StockIvSnapshot(Base):
    """One ATM IV reading per NFO underlying per scan — written by iv_scanner.

    Distinct from IvSnapshot, which is straddle-position-scoped. This table is
    universe-scoped (every F&O name, held or not) and is what accumulates the
    history that IV percentile needs; until it has ~60 sessions the scanner
    ranks on iv_hv_ratio instead."""

    __tablename__ = "stock_iv_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    expiry: Mapped[date | None] = mapped_column(Date, nullable=True)
    fut_price: Mapped[float | None] = mapped_column(Float)
    atm_strike: Mapped[float | None] = mapped_column(Float)
    ce_iv_pct: Mapped[float | None] = mapped_column(Float)
    pe_iv_pct: Mapped[float | None] = mapped_column(Float)
    atm_iv_pct: Mapped[float | None] = mapped_column(Float)   # mean of the two legs
    hv20_pct: Mapped[float | None] = mapped_column(Float)     # copied from StockHv at scan time
    iv_hv_ratio: Mapped[float | None] = mapped_column(Float)
    iv_percentile: Mapped[float | None] = mapped_column(Float)  # null until history is deep enough
    # Liquidity context — the reason a row is or isn't trustworthy.
    ce_spread_pct: Mapped[float | None] = mapped_column(Float)
    pe_spread_pct: Mapped[float | None] = mapped_column(Float)
    min_oi: Mapped[int | None] = mapped_column(Integer)
    skipped_reason: Mapped[str | None] = mapped_column(String(32))


class StockHv(Base):
    """One row per underlying per day: realised-vol baseline + that day's IV close.

    Two jobs write here — the pre-open HV job fills hv20/hv60, and the same job
    rolls the previous session's last StockIvSnapshot into atm_iv_close_pct.
    Keeping the daily IV close here (rather than reading it back out of the
    intraday table) is what lets StockIvSnapshot stay on a 5-day retention while
    the percentile distribution keeps a full year: 216 rows/day, not 16k."""

    __tablename__ = "stock_hv"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    underlying: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    as_of: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    hv20_pct: Mapped[float | None] = mapped_column(Float)
    hv60_pct: Mapped[float | None] = mapped_column(Float)
    atm_iv_close_pct: Mapped[float | None] = mapped_column(Float)

    __table_args__ = (
        UniqueConstraint("underlying", "as_of", name="uq_stock_hv_underlying_day"),
    )


# ── Shared session factory (set by main.py lifespan; used by webauthn_routes) ─

_factory: Any = None


def _register_factory(factory: Any) -> None:
    global _factory
    _factory = factory


def get_db_session() -> Any:
    if _factory is None:
        raise RuntimeError("DB session factory not registered")
    with _factory() as sess:
        yield sess


def trade_meta_for_order(session: Any, order: Any) -> tuple[str | None, bool]:
    """(strategy_id, dry_run) for a ClosedTrade, derived from its entry Order.

    Every ClosedTrade creation site should pass these through so per-strategy
    and paper-vs-live analytics work without join-time archaeology.
    """
    if order is None:
        return None, False
    strategy_id = None
    if order.alert_id is not None:
        row = session.query(Alert.strategy_id).filter(Alert.id == order.alert_id).first()
        strategy_id = row[0] if row else None
    return strategy_id, bool(order.dry_run)


def trade_meta_for_position(session: Any, position: Any) -> tuple[str | None, bool]:
    """(strategy_id, dry_run) for a ClosedTrade when only the Position is at hand."""
    if position is None:
        return None, False
    order = session.query(Order).filter(Order.id == position.order_id).first()
    return trade_meta_for_order(session, order)


def booked_partial_pnl(position: Any) -> float:
    """P&L already banked on this position by partial profit booking.

    Every ClosedTrade site adds this to the P&L of the closing slice, so a
    partially-booked trade reports its whole result rather than only the
    remainder. Zero for positions that were never partially booked.
    """
    if position is None:
        return 0.0
    return float(getattr(position, "partial_booked_pnl", 0.0) or 0.0)


class LedgerEvent(Base):
    """Append-only record of what happened to the book (app/ledger.py).

    Phase 1 of the Aegis plan: written *next to* the existing tables and JSON
    state files, read by nothing that trades. Rows are never updated or
    deleted. `dedupe_key` makes re-recording the same broker fact a no-op
    (a fill seen on the socket and again in the 15-min backfill); SQLite lets
    any number of rows carry NULL there.
    """

    __tablename__ = "ledger_events"
    __table_args__ = (
        UniqueConstraint("instance", "dedupe_key", name="uq_ledger_dedupe"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    instance: Mapped[str] = mapped_column(String(16), nullable=False, default="A", index=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    source: Mapped[str | None] = mapped_column(String(96))
    kite_order_id: Mapped[str | None] = mapped_column(String(32), index=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(64))
    exchange: Mapped[str | None] = mapped_column(String(8))
    tradingsymbol: Mapped[str | None] = mapped_column(String(64))
    product: Mapped[str | None] = mapped_column(String(8))
    side: Mapped[str | None] = mapped_column(String(4))
    qty: Mapped[int | None] = mapped_column(Integer)
    price: Mapped[float | None] = mapped_column(Float)
    payload: Mapped[str | None] = mapped_column(Text)


def init_db(database_url: str | None = None) -> Engine:
    """Create SQLAlchemy engine and all tables.

    For SQLite file URLs, creates the parent directory automatically so the
    caller never needs to pre-create data/.
    """
    # Register commodity-agent tables on Base before create_all (lazy import
    # here avoids a circular import at module load).
    import app.commodity_agents.storage  # noqa: F401

    url = database_url or get_settings().DATABASE_URL
    if url.startswith("sqlite:///") and not url.endswith(":memory:"):
        path = url[len("sqlite:///"):]
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    if "sqlite" in url:
        # timeout=30: wait up to 30s for a write lock before raising OperationalError.
        # WAL journal mode lets readers proceed concurrently with the one active writer.
        connect_args = {"check_same_thread": False, "timeout": 30}
        engine = create_engine(url, connect_args=connect_args)
        with engine.connect() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL"))
            conn.execute(text("PRAGMA busy_timeout=30000"))
            conn.commit()
    else:
        engine = create_engine(url)
    Base.metadata.create_all(engine)
    _migrate(engine)
    return engine


def _migrate(engine: Engine) -> None:
    """Apply additive schema changes not handled by create_all (new nullable columns)."""
    migrations = [
        "ALTER TABLE orders ADD COLUMN straddle_id VARCHAR(36)",
        "ALTER TABLE web_sessions ADD COLUMN username VARCHAR(64)",
        "ALTER TABLE commodity_agent_runs ADD COLUMN analytics_json TEXT",
        "ALTER TABLE commodity_recommendations ADD COLUMN realized_move_pct FLOAT",
        "ALTER TABLE commodity_recommendations ADD COLUMN outcome VARCHAR(16)",
        "ALTER TABLE commodity_recommendations ADD COLUMN suggested_lots INTEGER",
        "ALTER TABLE commodity_recommendations ADD COLUMN headline TEXT",
        "ALTER TABLE commodity_recommendations ADD COLUMN plain_reasons_json TEXT",
        "ALTER TABLE commodity_trade_journal ADD COLUMN slippage_pct FLOAT",
        "ALTER TABLE commodity_trade_journal ADD COLUMN mae_pct FLOAT",
        "ALTER TABLE commodity_trade_journal ADD COLUMN mfe_pct FLOAT",
        "ALTER TABLE positions ADD COLUMN max_favorable_price FLOAT",
        "ALTER TABLE positions ADD COLUMN max_adverse_price FLOAT",
        "ALTER TABLE positions ADD COLUMN partial_booked_qty INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN partial_booked_pnl FLOAT NOT NULL DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN partial_booked_at DATETIME",
        "ALTER TABLE closed_trades ADD COLUMN strategy_id VARCHAR(64)",
        "ALTER TABLE closed_trades ADD COLUMN dry_run BOOLEAN NOT NULL DEFAULT 0",
        # IV charts read the newest N samples per scrip; without this every
        # request sorted all ~14k rows of that scrip (2026-11-12).
        "CREATE INDEX IF NOT EXISTS ix_commodity_agent_runs_commodity_started "
        "ON commodity_agent_runs (commodity, started_at)",
        # Backfill legacy rows from the entry chain (position → order → alert).
        # WHERE clauses make these no-ops on every boot after the first.
        """UPDATE closed_trades SET strategy_id = (
             SELECT alerts.strategy_id FROM positions
             JOIN orders ON orders.id = positions.order_id
             JOIN alerts ON alerts.id = orders.alert_id
             WHERE positions.id = closed_trades.position_id
           ) WHERE strategy_id IS NULL""",
        """UPDATE closed_trades SET dry_run = (
             SELECT COALESCE(orders.dry_run, 0) FROM positions
             JOIN orders ON orders.id = positions.order_id
             WHERE positions.id = closed_trades.position_id
           ) WHERE dry_run = 0 AND EXISTS (
             SELECT 1 FROM positions
             JOIN orders ON orders.id = positions.order_id
             WHERE positions.id = closed_trades.position_id AND orders.dry_run = 1
           )""",
    ]
    with engine.connect() as conn:
        for stmt in migrations:
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception:
                pass  # column already exists — ignore
