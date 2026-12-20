from __future__ import annotations

import logging
from decimal import ROUND_DOWN, Decimal
from typing import Any

from app.config import get_settings
from app.storage import ClosedTrade, Order, Position

log = logging.getLogger(__name__)


class RiskHaltError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def compute_option_qty(
    capital_per_trade: Decimal,
    option_ltp: Decimal,
    lot_size: Decimal,
) -> int:
    """Return qty (units) affordable within capital_per_trade.

    Sizing rule:
    - Trade the maximum number of whole lots that fit within capital_per_trade.
    - If the total cost of the computed lots exceeds capital_per_trade (e.g. due
      to rounding or a last-price drift), cap at exactly 1 lot.
    - Return 0 if even 1 lot is unaffordable (caller should try lower delta).
    """
    if option_ltp <= 0 or lot_size <= 0:
        return 0
    lots = (capital_per_trade / option_ltp / lot_size).to_integral_value(rounding=ROUND_DOWN)
    qty = int(lots) * int(lot_size)
    if qty < int(lot_size):
        return 0
    # Safety cap: if total cost exceeds capital (rounding/drift), fall back to 1 lot
    if option_ltp * Decimal(str(qty)) > capital_per_trade:
        return int(lot_size)
    return qty


def compute_equity_qty(
    capital_per_trade: Decimal,
    price: Decimal,
) -> int:
    """qty = floor(capital / price); 0 if fewer than 1 share can be bought."""
    if price <= 0:
        return 0
    qty = int((capital_per_trade / price).to_integral_value(rounding=ROUND_DOWN))
    return qty if qty >= 1 else 0


def compute_futures_qty(
    capital_risk: Decimal,
    sl_distance: Decimal,
    lot_size: Decimal,
) -> int:
    """qty = floor(capital_risk / sl_distance / lot_size) * lot_size; 0 if < 1 lot."""
    if capital_risk <= 0 or sl_distance <= 0 or lot_size <= 0:
        return 0
    lots = (capital_risk / sl_distance / lot_size).to_integral_value(rounding=ROUND_DOWN)
    qty = int(lots) * int(lot_size)
    return qty if qty >= int(lot_size) else 0


def daily_loss_remaining(db: Any, today_ist: Any, dry_run: bool = False) -> Decimal:
    """Return remaining daily loss allowance; floored at 0. Injects today_ist — no internal clock.

    dry_run scopes the calculation to trades of that mode so paper losses never
    consume the live budget (and vice versa)."""
    import app.state as state
    settings = get_settings()
    cap = Decimal(str(state.get_max_daily_loss(float(settings.MAX_DAILY_LOSS))))

    today_start = today_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        db.query(ClosedTrade.pnl)
        .filter(
            ClosedTrade.closed_at >= today_start,
            ClosedTrade.pnl < 0,
            ClosedTrade.dry_run == dry_run,
        )
        .all()
    )
    losses_abs = sum(abs(Decimal(str(r[0]))) for r in rows)
    if not dry_run:
        losses_abs += sum((abs(v) for v in _hedge_pnl(db, today_start).values() if v < 0),
                          Decimal("0"))
    remaining = cap - losses_abs
    return remaining if remaining > Decimal("0") else Decimal("0")


def daily_realized_pnl(db: Any, today_ist: Any, dry_run: bool = False) -> Decimal:
    """Return total realized PnL for today (positive = profit, negative = loss)."""
    today_start = today_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        db.query(ClosedTrade.pnl)
        .filter(ClosedTrade.closed_at >= today_start, ClosedTrade.dry_run == dry_run)
        .all()
    )
    total = sum((Decimal(str(r[0])) for r in rows), Decimal("0"))
    if not dry_run:
        total += sum(_hedge_pnl(db, today_start).values(), Decimal("0"))
    return total


def _hedge_pnl(db: Any, today_start: Any) -> dict[str, Decimal]:
    """Today's realized hedge P&L by symbol (live only — hedges are tagged, so
    they never become ClosedTrade rows). An unreadable ledger counts as no
    hedge P&L and says so: it must not take the whole risk gate down."""
    from app import ledger
    try:
        return {k: Decimal(str(v)) for k, v in
                ledger.hedge_realized_pnl(db, ledger._aware(today_start)).items()}
    except Exception as exc:
        log.warning("hedge P&L unavailable for the daily-loss check: %s", exc)
        return {}


def check_risk_gates(db: Any, today_ist: Any, consecutive_limit: int = 5, dry_run: bool = False) -> None:
    """Raise RiskHaltError if any gate is breached, scoped to trades of the given mode."""
    remaining = daily_loss_remaining(db, today_ist, dry_run=dry_run)
    if remaining == Decimal("0"):
        raise RiskHaltError("daily loss cap exhausted")

    rows = (
        db.query(ClosedTrade.pnl)
        .filter(ClosedTrade.dry_run == dry_run)
        .order_by(ClosedTrade.closed_at.desc())
        .all()
    )
    consecutive = 0
    for (pnl,) in rows:
        if Decimal(str(pnl)) < Decimal("0"):
            consecutive += 1
        else:
            break
    if consecutive >= consecutive_limit:
        raise RiskHaltError(f"consecutive losing trades: {consecutive}")



def record_trade_result(
    db: Any,
    order_id: str,
    pnl: Decimal,
    closed_at_ist: Any,
) -> None:
    """Upsert a ClosedTrade row with the realized PnL for the entry order identified by order_id."""
    order = db.query(Order).filter(Order.kite_order_id == order_id).first()
    if order is None:
        return
    position = db.query(Position).filter(Position.order_id == order.id).first()
    if position is None:
        return
    # `pnl` covers the slice that just closed; a partially-booked position also
    # carries an earlier realized amount that belongs in the same trade result.
    from app.storage import booked_partial_pnl
    total_pnl = float(pnl) + booked_partial_pnl(position)
    ct = db.query(ClosedTrade).filter(ClosedTrade.position_id == position.id).first()
    if ct is not None:
        ct.pnl = total_pnl
        ct.closed_at = closed_at_ist
    else:
        from app.storage import trade_meta_for_order
        strategy_id, entry_dry_run = trade_meta_for_order(db, order)
        ct = ClosedTrade(
            position_id=position.id,
            exchange=position.exchange,
            tradingsymbol=position.tradingsymbol,
            entry_premium=position.entry_premium,
            exit_premium=0.0,
            pnl=total_pnl,
            exit_reason="GTT_FILLED",
            opened_at=position.opened_at,
            closed_at=closed_at_ist,
            strategy_id=strategy_id,
            dry_run=entry_dry_run,
        )
        db.add(ct)
