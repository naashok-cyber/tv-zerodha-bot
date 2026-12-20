from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Iterable
from urllib.parse import quote
import secrets
import threading
import traceback

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone  # timezone used in _auth_guard
from decimal import Decimal
from math import floor
from typing import Any

from cachetools import TTLCache
from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from markupsafe import Markup
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.risk as risk
import app.state as state
from app import assets, inbox, render, structures
from app.auth import IPBlockedError, RateLimitError, check_ip, check_rate_limit
from app.config import IST, Settings, get_settings
from app.expiry_resolver import NoEligibleExpiryError, resolve_expiry
from app.kite_session import get_session_manager
from app import tape_ui as _tape_ui
from app.orders import (cancel_gtt, modify_gtt, open_legs, place_entry, place_gtt_oco,
                        square_off)
from app.scheduler import daily_session_check, get_last_checked_at, make_scheduler, refresh_instruments_job
from app.storage import (
    Alert, AppError, ClosedTrade, Gtt, Instrument, Order, PnlSnapshot, Position,
    WebSession, _register_factory, init_db,
)
from app.strike_selector import NoValidStrikeError, select_strike
from app.symbol_mapper import _MCX_COMMODITY_NAMES as _MCX_NAMES, resolve_underlying
from app.schemas import AlertPayload
from app.watcher import EntryFilledEvent, GttFilledEvent, OrderWatcher

log = logging.getLogger(__name__)


def _dry_run(settings: Settings) -> bool:
    """Effective dry-run flag: state override (paper-mode toggle) beats .env."""
    return state.is_paper_mode(settings.DRY_RUN)


def _parse_hhmm(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


# ── Module-level singletons ────────────────────────────────────────────────────
_SessionFactory: Any = None
_watcher: OrderWatcher | None = None
_trailing_manager: Any = None  # TrailingSlManager; typed as Any to avoid circular-import annotation
_idempotency_cache: TTLCache = TTLCache(maxsize=10_000, ttl=86_400)

# Keyed by kite_order_id; carries sl/target distances for the EntryFilledEvent callback.
_pending_order_meta: dict[str, dict] = {}

_scheduler: Any = None


# ── Risk guard helpers ────────────────────────────────────────────────────────

def _realised_loss_today(session: Any, paper: bool = False) -> float:
    """Total realised loss (positive ₹) today IST, scoped to paper or live trades."""
    today_start = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        session.query(ClosedTrade.pnl)
        .filter(
            ClosedTrade.closed_at >= today_start,
            ClosedTrade.pnl < 0,
            ClosedTrade.dry_run == paper,
        )
        .all()
    )
    return abs(sum(r[0] for r in rows))


def _realised_pnl_today(session: Any, paper: bool = False) -> float:
    """Net realised P&L (signed ₹) today IST, scoped to paper or live trades."""
    today_start = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        session.query(ClosedTrade.pnl)
        .filter(ClosedTrade.closed_at >= today_start, ClosedTrade.dry_run == paper)
        .all()
    )
    return float(sum(r[0] for r in rows if r[0] is not None))


def _open_position_count(session: Any, paper: bool = False) -> int:
    return (
        session.query(Position)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(ClosedTrade.id == None, Order.dry_run == paper)  # noqa: E711
        .count()
    )


def _trades_today_count(session: Any, paper: bool = False) -> int:
    """Distinct entry signals that produced an order today, scoped by mode.

    Counts distinct alerts (not orders) so a 2-leg straddle is one trade —
    matching the old Alert-based count — while letting paper trades stop
    consuming the live day's trade budget after a mode toggle."""
    today_start = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return (
        session.query(Order.alert_id)
        .join(Alert, Alert.id == Order.alert_id)
        .filter(
            Alert.action.in_(["BUY", "SELL"]),
            Order.placed_at >= today_start,
            Order.dry_run == paper,
        )
        .distinct()
        .count()
    )


def _fetch_adx_for_underlying(underlying: Any, settings: Any, kite: Any, session: Any, now: datetime) -> float | None:
    """Fetch ADX for `underlying` from Kite historical data.

    Used by RANGE_SELL when the TV alert omits the adx field. Returns None on any failure.
    NSE indices use the spot index instrument; MCX uses the near-month futures contract.
    """
    from app.adx import compute_adx

    period = settings.ADX_PERIOD
    interval = settings.ADX_CANDLE_INTERVAL
    interval_mins = int(interval.replace("minute", "").replace("min", "")) if "min" in interval else 1
    n_candles = period * 3 + 5

    if underlying.segment == "MCX":
        instr = (
            session.query(Instrument)
            .filter(
                Instrument.name == underlying.name,
                Instrument.instrument_type == "FUT",
                Instrument.exchange == "MCX",
                Instrument.expiry >= now.date(),
            )
            .order_by(Instrument.expiry)
            .first()
        )
    else:
        # NSE/BFO indices: spot_source is like "NSE:NIFTY 50"
        parts = underlying.spot_source.split(":", 1)
        exch, ts = (parts[0], parts[1]) if len(parts) == 2 else ("NSE", parts[0])
        instr = (
            session.query(Instrument)
            .filter(Instrument.exchange == exch, Instrument.tradingsymbol == ts)
            .first()
        )

    if instr is None:
        log.warning("RANGE_SELL ADX: no instrument found for %s", underlying.name)
        return None

    # Look back 7 calendar days so weekends/holidays never cause a candle shortage.
    # 7 days ≈ 5 trading days × 375 NSE min = 187 10-min candles, well above n_candles=47.
    from_dt = now - timedelta(days=7)
    try:
        raw = kite.historical_data(instr.instrument_token, from_dt, now, interval)
    except Exception as exc:
        log.warning("RANGE_SELL ADX: historical_data failed for %s: %s", underlying.name, exc)
        return None

    if not raw:
        log.warning("RANGE_SELL ADX: empty candles for %s", underlying.name)
        return None

    adx = compute_adx(raw, period=period)
    log.info(
        "RANGE_SELL ADX(%d) %s on %s = %s",
        period, underlying.name, interval,
        f"{adx:.2f}" if adx is not None else "None",
    )
    return adx


def _consecutive_losses(session: Any, paper: bool = False) -> int:
    rows = (
        session.query(ClosedTrade.exit_reason)
        .filter(ClosedTrade.dry_run == paper)
        .order_by(ClosedTrade.closed_at.desc())
        .all()
    )
    count = 0
    for (reason,) in rows:
        if reason == "SL_HIT":
            count += 1
        else:
            break
    return count


def _check_risk_guards(session: Any, settings: Settings) -> tuple[bool, str]:
    # Guards evaluate trades of the active mode only, so a paper session
    # exercises the same guard behavior live trading would see — and paper
    # losses never block live entries after a mode toggle (or vice versa).
    paper = _dry_run(settings)
    if state.is_emergency_stop():
        return False, "EMERGENCY STOP is active"
    loss = _realised_loss_today(session, paper=paper)
    effective_loss_cap = state.get_max_daily_loss(settings.MAX_DAILY_LOSS_ABS)
    if loss >= effective_loss_cap:
        return False, f"daily loss ₹{loss:.2f} >= limit ₹{effective_loss_cap:.2f}"
    trades = _trades_today_count(session, paper=paper)
    eff_max_trades = state.get_max_trades_per_day(settings.MAX_TRADES_PER_DAY)
    if trades >= eff_max_trades:
        return False, f"trades today {trades} >= MAX_TRADES_PER_DAY {eff_max_trades}"
    positions = _open_position_count(session, paper=paper)
    eff_max_positions = state.get_max_open_positions(settings.MAX_OPEN_POSITIONS)
    if positions >= eff_max_positions:
        return False, f"open positions {positions} >= MAX_OPEN_POSITIONS {eff_max_positions}"
    losses = _consecutive_losses(session, paper=paper)
    eff_consec_limit = state.get_consecutive_losses_limit(settings.CONSECUTIVE_LOSSES_LIMIT)
    if losses >= eff_consec_limit:
        return False, f"consecutive losses {losses} >= CONSECUTIVE_LOSSES_LIMIT {eff_consec_limit}"
    return True, ""


def _round_to_tick(price: float, tick: float) -> float:
    """Round price to nearest valid tick boundary (handles MCX 0.05/0.10 ticks)."""
    if tick <= 0:
        return round(price, 2)
    return round(round(price / tick) * tick, 2)


# The scorecard buckets trades by the engine that placed them, and structures
# group open legs by the same key — one definition, imported by both.
_scorecard_group = structures.program_of


# ── EntryFilledEvent callback ─────────────────────────────────────────────────

def _on_entry_filled(event: EntryFilledEvent) -> None:
    """Consume a fill event: persist Position, place GTT OCO."""
    if _SessionFactory is None:
        log.error("_on_entry_filled fired but _SessionFactory is None")
        return
    settings = get_settings()
    with _SessionFactory() as session:
        order = (
            session.query(Order)
            .filter(Order.kite_order_id == event.kite_order_id)
            .first()
        )
        if order is None:
            log.error("EntryFilledEvent: no Order row for kite_order_id=%s", event.kite_order_id)
            return

        now = datetime.now(IST)
        order.status = "COMPLETE"
        order.fill_price = event.fill_price
        order.fill_qty = event.fill_qty
        order.updated_at = now

        meta = _pending_order_meta.pop(event.kite_order_id, {})
        instrument_type = meta.get("instrument_type", "CE")
        entry_side = meta.get("entry_side", "BUY")

        instrument = (
            session.query(Instrument)
            .filter(
                Instrument.tradingsymbol == order.tradingsymbol,
                Instrument.exchange == order.exchange,
            )
            .first()
        )
        if instrument is None:
            log.error("_on_entry_filled: Instrument %s/%s not found", order.exchange, order.tradingsymbol)
            session.commit()
            return

        fill_price = event.fill_price
        rr = state.get_rr_ratio(settings.RR_RATIO)
        if instrument_type == "EQ":
            sl_distance = fill_price * settings.EQUITY_SL_PCT
            target_distance = rr * sl_distance
            sl_price = fill_price - sl_distance
            target_price = fill_price + target_distance
        elif instrument_type == "FUT":
            # sl_distance is always price-per-unit (FUTURES_SL_PCT × fill_price).
            # Do NOT pull from meta — the NG branch stored the lot-scaled INR value
            # which, subtracted from fill_price, produces a negative trigger price.
            sl_distance = fill_price * settings.FUTURES_SL_PCT
            target_distance = rr * sl_distance
            if entry_side == "BUY":
                sl_price = fill_price - sl_distance
                target_price = fill_price + target_distance
            else:  # short futures
                sl_price = fill_price + sl_distance
                target_price = fill_price - target_distance
        else:  # CE / PE options
            # Straddle legs use a wider per-leg SL (default 3× entry premium)
            # to avoid premature exits from normal vol spikes.  Non-straddle
            # legs use the standard SL_PREMIUM_PCT.
            if meta.get("straddle_id") and entry_side == "SELL":
                sl_pct = settings.STRADDLE_PER_LEG_SL_MULTIPLIER - 1.0
            else:
                sl_pct = state.get_sl_pct(settings.SL_PREMIUM_PCT)
            sl_risk_pct = fill_price * sl_pct          # percentage-based SL distance
            qty = event.fill_qty

            # Ensure the SL band is wide enough that max INR loss >= ₹1000.
            # MCX options have lot_size=1 in instruments CSV but each lot represents
            # MCX_LOT_UNITS underlying units (e.g. 10 barrels for CRUDEOILM).
            # Use effective monetary qty so the floor is per-unit price distance, not per-lot.
            _mcx_units = (
                settings.MCX_LOT_UNITS.get(meta.get("underlying", order.tradingsymbol), 1)
                if order.exchange == "MCX" else 1
            )
            _eff_qty = qty * _mcx_units

            # Fixed ₹ bands (e.g. EMA analyzer): translate the rupee SL/target into
            # premium-point distances so max loss/gain at the GTT triggers is the
            # requested ₹ amount. Falls back to the %-based bands when absent.
            _sl_inr = meta.get("sl_inr")
            _target_inr = meta.get("target_inr")
            _fixed_bands = bool(_sl_inr and _target_inr and _eff_qty > 0)
            if _fixed_bands:
                sl_distance = max(_sl_inr / _eff_qty, 1.0)
                target_distance = max(_target_inr / _eff_qty, 1.0)
            else:
                # Ensure the SL band is wide enough that max INR loss >= ₹1000.
                _MIN_GTT_LOSS_INR = 1000.0
                min_loss_dist = _MIN_GTT_LOSS_INR / _eff_qty if _eff_qty > 0 else sl_risk_pct
                sl_distance = max(sl_risk_pct, min_loss_dist, 1.0)
                # Target keeps original %-based distance (preserves R:R intent) with ₹1 floor.
                target_distance = max(rr * sl_risk_pct, 1.0)

            if entry_side == "BUY":
                # Long: SL when premium falls, target when it rises
                sl_price = max(fill_price - sl_distance, 0.05)
                target_price = fill_price + target_distance
            else:
                # Short (written option): SL when premium rises, target when it falls
                sl_price = fill_price + sl_distance
                if _fixed_bands:
                    target_price = max(fill_price - target_distance, 0.05)
                else:
                    # Formula target: % drops as premium rises (quicker exit on expensive options).
                    # /control override takes priority when explicitly set.
                    _manual_pct = state.get_sell_options_profit_pct(None)
                    if _manual_pct is not None:
                        _profit_pct = _manual_pct
                    else:
                        _profit_pct = max(
                            settings.SELL_OPTIONS_PROFIT_FLOOR,
                            settings.SELL_OPTIONS_PROFIT_BASE - fill_price * settings.SELL_OPTIONS_PROFIT_SLOPE,
                        )
                    target_price = max(fill_price * (1.0 - _profit_pct), 0.05)
                    log.info(
                        "_on_entry_filled: %s fill=%.2f profit_target=%.0f%% → target=%.2f",
                        order.tradingsymbol, fill_price, _profit_pct * 100, target_price,
                    )

        # Round SL and target to the instrument's minimum tick size so GTT
        # trigger prices are always valid tradeable prices (MCX tick: 0.05–0.10).
        _tick = (instrument.tick_size or 0.01) if instrument else 0.01
        sl_price = _round_to_tick(sl_price, _tick)
        target_price = _round_to_tick(target_price, _tick)
        # Re-apply floors after rounding (options premiums must stay positive).
        if instrument_type not in ("EQ", "FUT"):
            sl_price = max(sl_price, _tick)
            target_price = max(target_price, _tick)

        position = Position(
            order_id=order.id,
            exchange=order.exchange,
            tradingsymbol=order.tradingsymbol,
            underlying=meta.get("underlying", order.tradingsymbol),
            instrument_type=instrument_type,
            entry_premium=fill_price,
            current_sl=sl_price,
            quantity=event.fill_qty,
            lot_size=instrument.lot_size,
            opened_at=now,
            last_updated_at=now,
        )
        session.add(position)
        session.flush()  # get position.id

        # Pre-compute buffered GTT limits so place call AND Gtt row store the same values.
        from app.orders import compute_oco_limits
        _sl_limit_d, _tgt_limit_d = compute_oco_limits(
            sl_price, target_price, entry_side, settings.OCO_SLIPPAGE_BUFFER_PCT,
        )

        kite_gtt_id = None
        gtt_error: str | None = None
        if not _dry_run(settings):
            from decimal import Decimal
            kite_client = get_session_manager().get_kite()

            # Pre-check: fetch current LTP to detect if the GTT band is already breached.
            # For a short option this happens when the premium collapses to/below the
            # target trigger before we can place the GTT (cheap options, ~5-min delay).
            _ltp_now: float | None = None
            _needs_immediate_exit = False
            try:
                _ltp_data = kite_client.ltp(f"{order.exchange}:{order.tradingsymbol}")
                _ltp_now = float(_ltp_data[f"{order.exchange}:{order.tradingsymbol}"]["last_price"])
                if entry_side == "SELL":
                    _needs_immediate_exit = _ltp_now >= sl_price or _ltp_now <= target_price
                else:
                    _needs_immediate_exit = _ltp_now <= sl_price or _ltp_now >= target_price
                if _needs_immediate_exit:
                    log.warning(
                        "_on_entry_filled: LTP %.4f already outside GTT band "
                        "[%.4f–%.4f] for %s — will square off immediately",
                        _ltp_now, target_price, sl_price, order.tradingsymbol,
                    )
            except Exception as _ltp_exc:
                log.warning(
                    "_on_entry_filled: LTP pre-fetch failed for %s: %s",
                    order.tradingsymbol, _ltp_exc,
                )

            if not _needs_immediate_exit:
                try:
                    kite_gtt_id = place_gtt_oco(
                        kite_client,
                        instrument,
                        event.fill_qty,
                        sl_trigger=Decimal(str(sl_price)),
                        sl_limit=_sl_limit_d,
                        target_trigger=Decimal(str(target_price)),
                        target_limit=_tgt_limit_d,
                        last_price=Decimal(str(fill_price)),
                        product=order.product,
                        entry_side=entry_side,
                    )
                except Exception as exc:
                    gtt_error = str(exc)
                    _needs_immediate_exit = "trigger already met" in str(exc).lower()
                    log.error(
                        "_on_entry_filled: GTT placement failed for %s — %s. %s",
                        order.tradingsymbol, exc,
                        "Attempting immediate square-off." if _needs_immediate_exit
                        else "Position saved without SL; manual intervention required.",
                        exc_info=True,
                    )
                    session.add(AppError(
                        alert_id=order.alert_id,
                        error_type="GttPlacementError",
                        message=f"GTT OCO failed for {order.tradingsymbol}: {exc}",
                        traceback=traceback.format_exc(),
                        occurred_at=now,
                    ))

            # Square off immediately if the GTT band was already breached (either from
            # the LTP pre-check or a "Trigger already met" rejection from Kite).
            if _needs_immediate_exit:
                try:
                    _sq_order_id = square_off(
                        kite_client, instrument, event.fill_qty,
                        product=order.product, entry_side=entry_side,
                    )
                    _sq_msg = (
                        f"GTT band [{target_price:.4f}–{sl_price:.4f}] already breached "
                        f"(LTP {_ltp_now}); immediate square-off order {_sq_order_id}"
                    )
                    log.info("_on_entry_filled: %s for %s", _sq_msg, order.tradingsymbol)
                    gtt_error = ((gtt_error + " | ") if gtt_error else "") + _sq_msg
                except Exception as _sq_exc:
                    _sq_msg = (
                        f"GTT band breached AND immediate square-off FAILED "
                        f"for {order.tradingsymbol}: {_sq_exc}"
                    )
                    log.error("_on_entry_filled: CRITICAL — %s", _sq_msg, exc_info=True)
                    gtt_error = ((gtt_error + " | ") if gtt_error else "") + _sq_msg
                    session.add(AppError(
                        alert_id=order.alert_id,
                        error_type="GttPlacementError",
                        message=_sq_msg,
                        traceback=traceback.format_exc(),
                        occurred_at=now,
                    ))
        else:
            log.info(
                "_on_entry_filled DRY_RUN [%s]: would place GTT OCO sl=%.4f target=%.4f for %s",
                entry_side, sl_price, target_price, order.tradingsymbol,
            )

        gtt = Gtt(
            order_id=order.id,
            kite_gtt_id=kite_gtt_id,
            gtt_type="OCO",
            exchange=order.exchange,
            tradingsymbol=order.tradingsymbol,
            sl_trigger=sl_price,
            target_trigger=target_price,
            sl_order_price=float(_sl_limit_d),
            target_order_price=float(_tgt_limit_d),
            last_price_at_placement=fill_price,
            status="ACTIVE" if (not _dry_run(settings) and gtt_error is None) else ("GTT_FAILED" if gtt_error else "DRY_RUN"),
            placed_at=now,
            updated_at=now,
            dry_run=_dry_run(settings),
        )
        session.add(gtt)
        session.flush()  # get gtt.id

        position.gtt_id = gtt.id
        session.commit()

        # Start trailing the SL via live ticks (only for real GTTs, not dry-run, and when enabled)
        if _trailing_manager is not None and kite_gtt_id is not None and state.is_trailing_enabled():
            if instrument_type == "EQ":
                trail_sl_pct = settings.EQUITY_SL_PCT
            elif instrument_type == "FUT":
                trail_sl_pct = settings.FUTURES_SL_PCT
            elif meta.get("straddle_id") and entry_side == "SELL":
                trail_sl_pct = settings.STRADDLE_PER_LEG_SL_MULTIPLIER - 1.0
            else:
                trail_sl_pct = state.get_sl_pct(settings.SL_PREMIUM_PCT)
            _trailing_manager.register(
                tradingsymbol=order.tradingsymbol,
                instrument_token=instrument.instrument_token,
                exchange=order.exchange,
                entry_side=entry_side,
                sl_pct=trail_sl_pct,
                qty=event.fill_qty,
                product=order.product,
                target_price=target_price,
                initial_sl=sl_price,
                fill_price=fill_price,
                gtt_db_id=gtt.id,
                kite_gtt_id=kite_gtt_id,
                tick_size=(instrument.tick_size or 0.01) if instrument else 0.01,
            )
            if _watcher is not None:
                _watcher.subscribe([instrument.instrument_token])


# ── Restore trailing SL after restart ────────────────────────────────────────

def _restore_trailing_sl() -> None:
    """Re-register TrailingSL for all open positions after a container restart.

    Trailing state is in-memory only; every restart wipes it.  This function
    reads active GTTs from the DB and re-registers them so the trailing SL
    resumes from where it left off without widening any already-locked SL.
    """
    if _trailing_manager is None or _watcher is None or _SessionFactory is None:
        return
    settings = get_settings()
    try:
        with _SessionFactory() as session:
            from app.storage import Gtt, Instrument, Order, Position
            rows = (
                session.query(Position, Gtt, Order)
                .join(Gtt, Position.gtt_id == Gtt.id)
                .join(Order, Position.order_id == Order.id)
                .filter(Gtt.status == "ACTIVE", Gtt.dry_run == False)  # noqa: E712
                .all()
            )
            restored = 0
            for pos, gtt, order in rows:
                instr = (
                    session.query(Instrument)
                    .filter(
                        Instrument.tradingsymbol == pos.tradingsymbol,
                        Instrument.exchange == pos.exchange,
                    )
                    .first()
                )
                if instr is None:
                    log.warning(
                        "_restore_trailing_sl: instrument not found %s/%s — skipping",
                        pos.exchange, pos.tradingsymbol,
                    )
                    continue

                # Match sl_pct logic from _on_entry_filled
                if pos.instrument_type == "EQ":
                    sl_pct = settings.EQUITY_SL_PCT
                elif pos.instrument_type == "FUT":
                    sl_pct = settings.FUTURES_SL_PCT
                elif order.straddle_id and order.transaction_type == "SELL":
                    sl_pct = settings.STRADDLE_PER_LEG_SL_MULTIPLIER - 1.0
                else:
                    sl_pct = state.get_sl_pct(settings.SL_PREMIUM_PCT)

                current_sl = float(gtt.sl_trigger)
                entry_side = order.transaction_type

                # Derive the implied best_price from the current (trailed) SL so
                # the manager resumes from the correct anchor rather than the original fill.
                # For SELL: current_sl = best_price × (1 + sl_pct)  → best_price = current_sl / (1 + sl_pct)
                # For BUY:  current_sl = best_price × (1 − sl_pct)  → best_price = current_sl / (1 − sl_pct)
                if entry_side == "SELL":
                    implied_best = current_sl / (1.0 + sl_pct)
                else:
                    denom = 1.0 - sl_pct
                    implied_best = current_sl / denom if denom > 0 else current_sl

                _trailing_manager.register(
                    tradingsymbol=pos.tradingsymbol,
                    instrument_token=instr.instrument_token,
                    exchange=pos.exchange,
                    entry_side=entry_side,
                    sl_pct=sl_pct,
                    qty=order.quantity,
                    product=order.product,
                    target_price=float(gtt.target_trigger),
                    initial_sl=current_sl,
                    fill_price=implied_best,
                    gtt_db_id=gtt.id,
                    kite_gtt_id=gtt.kite_gtt_id,
                    tick_size=float(instr.tick_size or 0.01),
                )
                _watcher.subscribe([instr.instrument_token])
                restored += 1

        log.info("_restore_trailing_sl: re-registered %d open position(s)", restored)
    except Exception as exc:
        log.error("_restore_trailing_sl: failed — %s", exc, exc_info=True)


# ── GttFilledEvent callback ───────────────────────────────────────────────────

def _on_gtt_filled(event: GttFilledEvent) -> None:
    """Consume a GTT exit fill: compute PnL and persist via risk.record_trade_result."""
    if _SessionFactory is None:
        log.error("_on_gtt_filled fired but _SessionFactory is None")
        return
    with _SessionFactory() as session:
        position = (
            session.query(Position)
            .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
            .filter(
                Position.tradingsymbol == event.tradingsymbol,
                ClosedTrade.id == None,  # noqa: E711
            )
            .first()
        )
        if position is None:
            log.warning("_on_gtt_filled: no open position for %s", event.tradingsymbol)
            return

        entry_order = session.query(Order).filter(Order.id == position.order_id).first()
        if entry_order is None:
            log.error("_on_gtt_filled: no Order for position %d", position.id)
            return

        # Shadow check (Aegis Phase 1): a GTT exit is placed by Kite, never by
        # the gateway. An order the gateway *did* place landing here is a bot
        # order — a hedge buyback, typically — being booked as this position's
        # exit, with the straddle pair squared off below. Recorded, not stopped.
        from app import ledger as _ledger
        _bot_src = _ledger.origin_of(event.kite_order_id)
        if _bot_src is not None:
            log.warning("_on_gtt_filled: order %s from %s booked as exit of %s (straddle=%s)",
                        event.kite_order_id, _bot_src, event.tradingsymbol,
                        entry_order.straddle_id)
            _ledger.append("BOT_ORDER_AS_EXIT", source=_bot_src,
                           kite_order_id=event.kite_order_id,
                           dedupe_key=f"BOT_ORDER_AS_EXIT:{event.kite_order_id}",
                           tradingsymbol=event.tradingsymbol, side=event.transaction_type,
                           qty=event.fill_qty, price=event.fill_price,
                           payload={"position_id": position.id,
                                    "position_qty": position.quantity,
                                    "straddle_id": entry_order.straddle_id})

        entry_price = Decimal(str(position.entry_premium))
        fill_price = Decimal(str(event.fill_price))
        qty = Decimal(str(event.fill_qty))
        # MCX: LTP and fill prices are per underlying unit; qty is in lots.
        # Multiply by units-per-lot to get true INR PnL.
        mcx_units = Decimal(str(
            get_settings().MCX_LOT_UNITS.get(position.underlying, 1)
            if position.exchange == "MCX" else 1
        ))

        if event.transaction_type == "SELL":
            pnl = (fill_price - entry_price) * qty * mcx_units
        else:
            pnl = -(fill_price - entry_price) * qty * mcx_units

        # Look up instrument token before committing so we can unregister trailing
        _instr_token: int | None = None
        if _trailing_manager is not None:
            instr = (
                session.query(Instrument)
                .filter(
                    Instrument.tradingsymbol == event.tradingsymbol,
                    Instrument.exchange == position.exchange,
                )
                .first()
            )
            _instr_token = instr.instrument_token if instr else None

        now = datetime.now(IST)
        risk.record_trade_result(session, entry_order.kite_order_id, pnl, now)
        # Capture before commit expires the ORM object
        _straddle_id: str | None = entry_order.straddle_id
        _entry_kite_order_id: str = entry_order.kite_order_id
        session.commit()
        log.info(
            "_on_gtt_filled: %s pnl=%.2f order=%s",
            event.tradingsymbol, float(pnl), _entry_kite_order_id,
        )

    # Stop trailing now that the position is closed
    if _trailing_manager is not None and _instr_token is not None:
        _trailing_manager.unregister(_instr_token)
        if _watcher is not None:
            _watcher.unsubscribe([_instr_token])

    # ── Straddle paired-leg exit ──────────────────────────────────────────────
    # When one straddle leg is stopped out, immediately close the other leg too.
    # The backtest strategy exits BOTH legs the moment either leg hits 1.5× entry.
    if _straddle_id and _SessionFactory is not None:
        try:
            kite = get_session_manager().get_kite()
        except Exception as _exc:
            log.error("_on_gtt_filled: cannot get kite for paired-leg exit: %s", _exc)
            kite = None

        if kite is not None:
            with _SessionFactory() as session2:
                sibling_orders = (
                    session2.query(Order)
                    .filter(
                        Order.straddle_id == _straddle_id,
                        Order.kite_order_id != _entry_kite_order_id,
                    )
                    .all()
                )
                for sib_order in sibling_orders:
                    sib_pos = (
                        session2.query(Position)
                        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
                        .filter(
                            Position.order_id == sib_order.id,
                            ClosedTrade.id == None,  # noqa: E711
                        )
                        .first()
                    )
                    if sib_pos is None:
                        continue  # already closed

                    sib_instr = (
                        session2.query(Instrument)
                        .filter(
                            Instrument.tradingsymbol == sib_pos.tradingsymbol,
                            Instrument.exchange == sib_pos.exchange,
                        )
                        .first()
                    )
                    if sib_instr is None:
                        log.error(
                            "_on_gtt_filled: paired-leg instrument not found for %s",
                            sib_pos.tradingsymbol,
                        )
                        continue

                    # Cancel active GTT on sibling
                    sib_gtt = (
                        session2.query(Gtt)
                        .filter(Gtt.order_id == sib_order.id, Gtt.status == "ACTIVE")
                        .first()
                    )
                    if sib_gtt and sib_gtt.kite_gtt_id:
                        try:
                            cancel_gtt(kite, sib_gtt.kite_gtt_id)
                        except Exception as _exc:
                            log.warning(
                                "_on_gtt_filled: cancel GTT %d for paired leg %s failed: %s",
                                sib_gtt.kite_gtt_id, sib_pos.tradingsymbol, _exc,
                            )
                        sib_gtt.status = "CANCELLED"
                        sib_gtt.updated_at = datetime.now(IST)

                    # Unregister trailing SL for sibling
                    if _trailing_manager is not None and sib_instr:
                        try:
                            _trailing_manager.unregister(sib_instr.instrument_token)
                        except Exception:
                            pass

                    # Fetch LTP for a limit exit; fall back to MARKET
                    limit_px: float | None = None
                    try:
                        q_key = f"{sib_pos.exchange}:{sib_pos.tradingsymbol}"
                        q = kite.quote([q_key])
                        ltp = float(q.get(q_key, {}).get("last_price", 0.0))
                        if ltp > 0:
                            from app.symbol_mapper import round_to_tick
                            tick = float(sib_instr.tick_size) if sib_instr.tick_size else 0.05
                            limit_px = round_to_tick(ltp * 1.005, tick)
                    except Exception as _exc:
                        log.warning(
                            "_on_gtt_filled: LTP fetch failed for paired leg %s — using MARKET: %s",
                            sib_pos.tradingsymbol, _exc,
                        )

                    try:
                        sq_id = square_off(
                            kite, sib_instr, sib_pos.quantity,
                            product=sib_order.product or "NRML",
                            entry_side=sib_order.transaction_type or "SELL",
                            limit_price=limit_px,
                        )
                        now2 = datetime.now(IST)
                        from app.storage import booked_partial_pnl, trade_meta_for_order
                        _sib_sid, _sib_dry = trade_meta_for_order(session2, sib_order)
                        ct = ClosedTrade(
                            position_id=sib_pos.id,
                            exchange=sib_pos.exchange,
                            tradingsymbol=sib_pos.tradingsymbol,
                            entry_premium=sib_pos.entry_premium,
                            exit_premium=0.0,
                            pnl=booked_partial_pnl(sib_pos),
                            exit_reason="straddle_paired_sl_exit",
                            opened_at=sib_pos.opened_at,
                            closed_at=now2,
                            strategy_id=_sib_sid,
                            dry_run=_sib_dry,
                        )
                        session2.add(ct)
                        log.info(
                            "_on_gtt_filled: paired-leg %s closed sq_order=%s (straddle_id=%s)",
                            sib_pos.tradingsymbol, sq_id, _straddle_id[:8],
                        )
                    except Exception as _exc:
                        log.error(
                            "_on_gtt_filled: paired-leg squareoff failed for %s: %s",
                            sib_pos.tradingsymbol, _exc,
                            exc_info=True,
                        )
                session2.commit()


# ── Short straddle executor ───────────────────────────────────────────────────

def _process_straddle(alert_id: int, entry_data: dict, settings: Settings) -> None:
    """Place a short straddle: SELL CE + SELL PE simultaneously on MCX Natural Gas.

    Called as a BackgroundTask from execute_voice_straddle().  Uses
    ThreadPoolExecutor so both legs hit the exchange at the same instant.
    _on_entry_filled handles GTT OCO placement per leg once fills arrive.
    """
    import uuid as _uuid
    from concurrent.futures import ThreadPoolExecutor

    if _SessionFactory is None:
        log.error("_process_straddle: _SessionFactory is None")
        return

    with _SessionFactory() as session:
        alert = session.get(Alert, alert_id)
        if alert is None:
            log.error("_process_straddle: Alert %d not found", alert_id)
            return

        now = datetime.now(IST)
        dry = _dry_run(settings)
        product = settings.PRODUCT_TYPE.value

        # Risk gates (straddle needs 2 new positions)
        ok, reason = _check_risk_guards(session, settings)
        if not ok:
            log.warning("_process_straddle %d blocked: %s", alert_id, reason)
            alert.processed = True
            session.commit()
            return

        current_pos = _open_position_count(session)
        eff_max_pos = state.get_max_open_positions(settings.MAX_OPEN_POSITIONS)
        if current_pos + 2 > eff_max_pos:
            log.warning(
                "_process_straddle %d blocked: would open 2 positions "
                "(current=%d max=%d)", alert_id, current_pos, eff_max_pos,
            )
            alert.processed = True
            session.commit()
            return

        # Resolve instrument rows from symbols stored in pending_entry
        ce_sym = entry_data.get("_straddle_ce_symbol", "")
        pe_sym = entry_data.get("_straddle_pe_symbol", "")
        if not ce_sym or not pe_sym:
            log.error("_process_straddle %d: missing CE/PE symbols in entry_data", alert_id)
            alert.processed = True
            session.commit()
            return

        _straddle_exchange = entry_data.get("exchange", "MCX")
        ce_instr = (
            session.query(Instrument)
            .filter(Instrument.tradingsymbol == ce_sym, Instrument.exchange == _straddle_exchange)
            .first()
        )
        pe_instr = (
            session.query(Instrument)
            .filter(Instrument.tradingsymbol == pe_sym, Instrument.exchange == _straddle_exchange)
            .first()
        )
        if ce_instr is None or pe_instr is None:
            log.error(
                "_process_straddle %d: instrument(s) not found CE=%s PE=%s",
                alert_id, ce_sym, pe_sym,
            )
            alert.processed = True
            session.commit()
            return

        quantity  = int(entry_data.get("quantity", 1))
        total_qty = ce_instr.lot_size * quantity
        underlying = entry_data.get("underlying", ce_instr.name)
        force_spread = bool(entry_data.get("_straddle_force_spread", False))

        # Execution-time re-validation (spread only; margin already checked at transcribe)
        if not dry and not force_spread:
            try:
                from app.voice.straddle import validate_straddle
                _kite_check = get_session_manager().get_kite()
                _sv = validate_straddle(
                    underlying, quantity, _kite_check, session, settings, now,
                    exchange=entry_data.get("exchange", "MCX"),
                )
                if not _sv.margin_ok:
                    log.error(
                        "_process_straddle %d: margin now insufficient at execution (%s) — aborting",
                        alert_id, _sv.block_reason,
                    )
                    alert.processed = True
                    session.commit()
                    return
                if not _sv.spread_ok:
                    log.warning(
                        "_process_straddle %d: spread deteriorated at execution (%s) — proceeding (force)",
                        alert_id, _sv.block_reason,
                    )
            except Exception as exc:
                log.warning("_process_straddle %d: re-validation skipped (%s)", alert_id, exc)

        # Defined-risk entry: wings go on BEFORE the shorts, so the position is
        # never naked. straddle_id is minted here because the wings are tagged
        # with it and recorded against it once the shorts fill.
        straddle_id = str(_uuid.uuid4())
        wing_plan = None
        if state.is_entry_wings_enabled(settings.STRADDLE_ENTRY_WINGS_ENABLED):
            from app.entry_wings import attach_entry_wings
            try:
                _wing_kite = get_session_manager().get_kite()
            except Exception as _wexc:
                _wing_kite = None
                log.warning("_process_straddle %d: no Kite session for wings (%s)", alert_id, _wexc)
            wing_plan, wing_block = attach_entry_wings(
                session, settings,
                underlying=underlying, exchange=_straddle_exchange,
                ce_short_symbol=ce_sym, pe_short_symbol=pe_sym,
                quantity=total_qty, product=product, kite=_wing_kite, dry=dry,
            )
            if wing_block is not None:
                log.error("_process_straddle %d aborted — wings required but %s",
                          alert_id, wing_block)
                try:
                    from app.commodity_agents.notify import send_telegram
                    send_telegram(settings, (
                        f"\U0001f6d1 <b>{underlying} straddle skipped</b> — "
                        f"defined-risk wings unavailable: {wing_block}"
                    ))
                except Exception:
                    pass
                alert.processed = True
                session.commit()
                return

        # Place both legs concurrently
        ce_kite_id = pe_kite_id = None
        ce_err = pe_err = None

        if not dry:
            kite_client = get_session_manager().get_kite()
            timeout = settings.STRADDLE_FILL_TIMEOUT_SECS

            def _place(instr):
                return place_entry(kite_client, instr, "SELL", total_qty, "MARKET", product)

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_ce = pool.submit(_place, ce_instr)
                fut_pe = pool.submit(_place, pe_instr)
                try:
                    ce_kite_id = fut_ce.result(timeout=timeout)
                except Exception as exc:
                    ce_err = str(exc)
                    log.error("_process_straddle %d: CE placement failed: %s", alert_id, exc)
                try:
                    pe_kite_id = fut_pe.result(timeout=timeout)
                except Exception as exc:
                    pe_err = str(exc)
                    log.error("_process_straddle %d: PE placement failed: %s", alert_id, exc)

            # Partial fill compensation: cancel the filled leg if the other failed
            if ce_kite_id and not pe_kite_id:
                log.error(
                    "_process_straddle %d: CE filled but PE failed (%s) — cancelling CE %s",
                    alert_id, pe_err, ce_kite_id,
                )
                try:
                    kite_client.cancel_order(variety="regular", order_id=ce_kite_id)
                except Exception as exc:
                    log.error(
                        "_process_straddle %d: CRITICAL — cannot cancel CE %s: %s "
                        "— MANUAL INTERVENTION REQUIRED", alert_id, ce_kite_id, exc,
                    )
                if wing_plan is not None:
                    from app.entry_wings import reverse_entry_wings
                    reverse_entry_wings(wing_plan, kite_client, product)
                alert.processed = True
                session.commit()
                return

            if pe_kite_id and not ce_kite_id:
                log.error(
                    "_process_straddle %d: PE filled but CE failed (%s) — cancelling PE %s",
                    alert_id, ce_err, pe_kite_id,
                )
                try:
                    kite_client.cancel_order(variety="regular", order_id=pe_kite_id)
                except Exception as exc:
                    log.error(
                        "_process_straddle %d: CRITICAL — cannot cancel PE %s: %s "
                        "— MANUAL INTERVENTION REQUIRED", alert_id, pe_kite_id, exc,
                    )
                if wing_plan is not None:
                    from app.entry_wings import reverse_entry_wings
                    reverse_entry_wings(wing_plan, kite_client, product)
                alert.processed = True
                session.commit()
                return

            if not ce_kite_id and not pe_kite_id and wing_plan is not None:
                log.error("_process_straddle %d: both short legs failed — reversing wings", alert_id)
                from app.entry_wings import reverse_entry_wings
                reverse_entry_wings(wing_plan, kite_client, product)
                wing_plan = None
                alert.processed = True
                session.commit()
                return
        else:
            # Paper straddle: simulate both leg fills at LTP so Position/Gtt
            # rows exist and the paper monitor can manage exits. Falls back to
            # stub Order rows (no fill) when quotes are unavailable.
            _paper_ltps: dict[str, float] = {}
            try:
                from app.paper_trading import new_paper_order_id
                _kite_q = get_session_manager().get_kite()
                _q_keys = [f"{_straddle_exchange}:{ce_sym}", f"{_straddle_exchange}:{pe_sym}"]
                _quotes = _kite_q.ltp(_q_keys)
                _paper_ltps["CE"] = float(_quotes[_q_keys[0]]["last_price"])
                _paper_ltps["PE"] = float(_quotes[_q_keys[1]]["last_price"])
                ce_kite_id = new_paper_order_id()
                pe_kite_id = new_paper_order_id()
                log.info(
                    "_process_straddle %d DRY_RUN — simulated SELL %s @ %.2f + SELL %s @ %.2f qty=%d product=%s",
                    alert_id, ce_sym, _paper_ltps["CE"], pe_sym, _paper_ltps["PE"], total_qty, product,
                )
            except Exception as _exc:
                _paper_ltps.clear()
                log.warning(
                    "_process_straddle %d DRY_RUN — quotes unavailable (%s); recording stub: "
                    "would SELL %s + SELL %s qty=%d product=%s",
                    alert_id, _exc, ce_sym, pe_sym, total_qty, product,
                )

        # straddle_id (minted above, before the wings) links the Order rows
        for kite_oid, instr_type in [(ce_kite_id, "CE"), (pe_kite_id, "PE")]:
            if kite_oid:
                _pending_order_meta[kite_oid] = {
                    "instrument_type": instr_type,
                    "entry_side": "SELL",
                    "underlying": underlying,
                    "straddle_id": straddle_id,
                    "dry_run": dry,
                }

        now2 = datetime.now(IST)
        status = "PENDING" if not dry else "DRY_RUN"
        for kite_oid, sym, instr in [
            (ce_kite_id, ce_sym, ce_instr),
            (pe_kite_id, pe_sym, pe_instr),
        ]:
            o = Order(
                alert_id=alert_id,
                kite_order_id=kite_oid,
                variety="regular",
                exchange=_straddle_exchange,
                tradingsymbol=sym,
                transaction_type="SELL",
                order_type="MARKET",
                product=product,
                quantity=total_qty,
                status=status,
                placed_at=now2,
                updated_at=now2,
                dry_run=dry,
                straddle_id=straddle_id,
            )
            session.add(o)

        # Wings are recorded only now: the shorts are on, so the HedgeAction
        # that marks this straddle as already-hedged is accurate.
        if wing_plan is not None:
            from app.entry_wings import record_entry_wings
            record_entry_wings(
                session, settings, wing_plan, wing_plan.get("orders", {}),
                straddle_key=straddle_id, now=now2, dry=dry, product=product,
            )

        alert.processed = True
        session.commit()

        if dry:
            # Simulated fills — same handler as live: Position + DRY_RUN Gtt rows.
            for kite_oid, instr_type in [(ce_kite_id, "CE"), (pe_kite_id, "PE")]:
                if kite_oid and instr_type in _paper_ltps:
                    _on_entry_filled(EntryFilledEvent(
                        kite_order_id=kite_oid,
                        fill_price=_paper_ltps[instr_type],
                        fill_qty=total_qty,
                    ))
        elif _watcher is not None:
            for kite_oid in [ce_kite_id, pe_kite_id]:
                if kite_oid:
                    _watcher.watch_order(kite_oid, kite_fetcher=get_session_manager().get_kite)
        else:
            log.error("_process_straddle %d: _watcher is None — GTTs will NOT be placed", alert_id)

        log.info(
            "_process_straddle %d complete: straddle_id=%s CE=%s PE=%s dry=%s",
            alert_id, straddle_id[:8], ce_kite_id, pe_kite_id, dry,
        )


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _SessionFactory, _watcher, _trailing_manager, _scheduler
    if _SessionFactory is None:
        from sqlalchemy.orm import sessionmaker
        engine = init_db(get_settings().DATABASE_URL)
        _SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
        _register_factory(_SessionFactory)
        from app import ledger as _ledger
        _ledger.configure(_SessionFactory)
        from app.trade_review import register_hook as _register_trade_review
        _register_trade_review(_SessionFactory, get_settings())
    from app.commodity_agents.notify import token_problem as _tg_problem
    if (_tg := _tg_problem(get_settings())):
        log.info("[startup] telegram alerts off: %s", _tg)   # not used; no strip pill
    from app.trailing import TrailingSlManager
    _trailing_manager = TrailingSlManager(
        session_factory=_SessionFactory,
        kite_fetcher=get_session_manager().get_kite,
    )
    # Order-flow recorder shares the one tick stream with trailing SL. Trailing
    # runs FIRST and the recorder's own on_ticks swallows its exceptions, so a
    # footprint bug can never delay an SL update.
    from app.orderflow import OrderFlowRecorder, set_recorder
    _orderflow = OrderFlowRecorder(
        session_factory=_SessionFactory,
        settings=get_settings(),
        enabled_fn=lambda: state.is_orderflow_enabled(get_settings().ORDERFLOW_ENABLED),
        symbols_fn=lambda: state.get_orderflow_symbols(get_settings().ORDERFLOW_SYMBOLS),
    )
    set_recorder(_orderflow)

    # Live-price wake for the NG hedges. Last in the fan-out: it only ever
    # asks the scheduler to run a job early, never trades on this thread.
    from app.tick_trigger import TickTrigger, set_trigger
    _tick_trigger = TickTrigger(settings_fn=get_settings)
    set_trigger(_tick_trigger)

    # Live futures tape (/control Home tiles, /payoff). Read-only cache of the
    # same ticks; after the wake so it can never delay a hedge.
    from app.live_tape import LiveTape, set_tape
    from app.commodity_agents.notify import send_telegram as _tape_telegram
    _live_tape = LiveTape(
        session_factory=_SessionFactory,
        settings_fn=get_settings,
        kite_fn=lambda: get_session_manager().get_kite(),
        notify_fn=lambda text: _tape_telegram(get_settings(), text),
    )
    set_tape(_live_tape)

    # Fair-price order placement for /payoff (user-initiated; live gated by FAIR_EXEC_LIVE_ENABLED).
    from app.fair_exec import FairExecutor, set_executor
    set_executor(FairExecutor(
        session_factory=_SessionFactory,
        settings_fn=get_settings,
        kite_fn=lambda: get_session_manager().get_kite(),
        notify_fn=lambda text: _tape_telegram(get_settings(), text),
    ))

    def _fan_out_ticks(ticks: list[dict]) -> None:
        _trailing_manager.on_ticks(ticks)
        _orderflow.on_ticks(ticks)
        _tick_trigger.on_ticks(ticks)
        _live_tape.on_ticks(ticks)

    _watcher = OrderWatcher(
        on_entry_filled=_on_entry_filled,
        on_gtt_filled=_on_gtt_filled,
        on_tick_callback=_fan_out_ticks,
    )
    # Order matters: load_overrides_from_disk() FIRST so module-default
    # globals are replaced by persisted values. set_trade_mode() triggers a
    # save, so calling it before load would write the empty in-memory state
    # to disk and wipe everything the user persisted.
    state.load_overrides_from_disk()
    if not state.get_trade_mode():
        state.set_trade_mode(get_settings().TRADE_MODE.value)
    def _watcher_restart(api_key: str, access_token: str) -> None:
        if _watcher is not None:
            _watcher.restart(api_key=api_key, access_token=access_token)
            _live_tape.start_background()   # no-op once running

    def _watcher_subscribe_full(tokens: list[int]) -> None:
        if _watcher is not None:
            _watcher.subscribe_full(tokens)

    _scheduler = make_scheduler(
        session_factory=_SessionFactory,
        watcher_restart_fn=_watcher_restart,
        watcher_subscribe_full_fn=_watcher_subscribe_full,
    )
    _scheduler.start()

    def _wake_job(job_id: str, delay_s: float = 0.0) -> None:
        # Bringing next_run_time forward keeps APScheduler's max_instances=1:
        # a wake can't overlap a scheduled run of the same job. The cron
        # trigger recomputes the following fire time as usual afterwards. A
        # delayed wake never pushes back a run that was already due sooner.
        job = _scheduler.get_job(job_id)
        if job is None:
            return
        target = datetime.now(IST) + timedelta(seconds=delay_s)
        if delay_s > 0 and job.next_run_time is not None and job.next_run_time <= target:
            return
        job.modify(next_run_time=target)

    _tick_trigger.set_wake_fn(_wake_job)
    if _watcher is not None:
        _tick_trigger.set_subscribe_fn(_watcher.subscribe)

        def _tape_subscribe(tokens: list[int]) -> None:
            # Pinned: a closing trade on the same contract must not unsubscribe
            # it. FULL mode for the spread on the tiles (a dozen tokens).
            _watcher.pin(tokens)
            _watcher.subscribe_full(tokens)

        _live_tape.set_subscribe_fn(_tape_subscribe)
    daily_session_check(now=datetime.now(IST))
    # Start watcher immediately if a valid token is already stored, so fill
    # events are not missed after a container restart (the watcher is also
    # started in /kite/callback for fresh OAuth logins).
    if not state.SESSION_INVALID:
        try:
            result = get_session_manager()._load_token()
            if result is not None:
                _stored_token, _ = result
                _watcher.start(
                    api_key=get_settings().KITE_API_KEY,
                    access_token=_stored_token,
                )
                log.info("OrderWatcher started at startup with stored token")
                _restore_trailing_sl()
                # Subscribe the tape now (and re-resolve every few minutes) so
                # ticks, sparklines and price alerts run with no page open.
                _live_tape.start_background()
        except Exception as _exc:
            log.warning("Could not start OrderWatcher at startup: %s", _exc)
    # Feed watchdog: the Kite WebSocket feeds trailing SL, live-price hedge
    # wakes, fill events and the tape. On 2026-11-12 it died at 05:40 IST
    # (overnight drop → 403 on an expired token → gave up) and the 07:45
    # post-login restart never connected, so it stayed dead all session.
    # Keys on *disconnected* (not "no ticks"), so a holiday morning with a
    # connected but silent feed never triggers it.
    def _feed_watchdog() -> None:
        import time as _t
        from app.live_tape import market_open
        from app.commodity_agents.notify import send_telegram
        last_restart = float("-inf")
        alerted = False
        while True:
            _t.sleep(30)
            try:
                w = _watcher
                now_ = datetime.now(IST)
                if w is None or state.SESSION_INVALID or not (
                        market_open("MCX", now_) or market_open("NFO", now_)):
                    continue
                down = w.down_for()
                if down < 120:
                    alerted = False
                    continue
                if _t.monotonic() - last_restart < 300:
                    continue
                stored = get_session_manager()._load_token()
                if stored is None:
                    continue
                log.warning("[feed_watchdog] Kite feed down %.0f s in market hours — restarting", down)
                last_restart = _t.monotonic()
                _watcher_restart(get_settings().KITE_API_KEY, stored[0])
                if not alerted:
                    alerted = True
                    send_telegram(get_settings(), (
                        f"⚠️ Kite live feed was down {down / 60:.0f} min during market hours — "
                        "restarted it. Trailing SL, live-price hedge wakes and the tape depend on it."))
            except Exception:
                log.exception("[feed_watchdog] check failed")

    threading.Thread(target=_feed_watchdog, name="feed-watchdog", daemon=True).start()
    # Run instrument refresh in a background thread so the server starts
    # accepting webhooks immediately instead of blocking for 30+ seconds.
    loop = asyncio.get_event_loop()
    loop.run_in_executor(None, refresh_instruments_job, _SessionFactory)
    yield
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)


app = FastAPI(title="tv-zerodha-bot", version="0.1.0", lifespan=lifespan)

# Unauthenticated on purpose: the stylesheet is not a secret and the login
# page needs it before a session exists. Nothing under app/static/ is
# generated from user or account data.
app.mount("/static", assets.HashedStatic(directory=assets.STATIC_DIR), name="static")

_security = HTTPBasic(auto_error=False)

from app.webauthn_routes import router as _webauthn_router  # noqa: E402
app.include_router(_webauthn_router)

from app.routes.voice import router as _voice_router  # noqa: E402
from app.routes.admin_voice import router as _admin_voice_router  # noqa: E402
app.include_router(_voice_router)
app.include_router(_admin_voice_router)

from app.commodity_agents.routes import router as _commodity_agents_router  # noqa: E402
app.include_router(_commodity_agents_router)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    body = await request.body()
    log.error(
        "422 validation error on %s | content-type=%r | body=%r | errors=%s",
        request.url.path,
        request.headers.get("content-type", "<missing>"),
        body[:500],
        exc.errors(),
    )
    safe_errors = [
        {**e, "input": e["input"].decode("utf-8", errors="replace") if isinstance(e.get("input"), bytes) else e.get("input")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": safe_errors})


# ── Dependencies ──────────────────────────────────────────────────────────────

def get_current_settings() -> Settings:
    return get_settings()


def get_db_session() -> Any:
    if _SessionFactory is None:
        raise RuntimeError("Database not initialized — lifespan must run first")
    with _SessionFactory() as session:
        yield session


def _auth_guard(
    request: Request,
    response: Response,
    credentials: HTTPBasicCredentials | None = Depends(_security),
    settings: Settings = Depends(get_current_settings),
    db: Session = Depends(get_db_session),
) -> None:
    # 1. Valid session cookie (WebAuthn or password login)
    token = request.cookies.get("zb_session")
    if token:
        ws = (
            db.query(WebSession)
            .filter(
                WebSession.token == token,
                WebSession.expires_at > datetime.now(timezone.utc),
            )
            .first()
        )
        if ws:
            request.state.user = ws.username or ""
            return

    # 2. Dev mode — no env password AND no person added (app/users.py). Once
    #    anyone is added the instance needs a login even without an env password.
    from app import users as _users
    if not _users.login_required(db, settings):
        _stamp_session(db, response)
        return

    # 3. HTTP Basic Auth — issue a session cookie so Face ID setup works immediately
    if credentials is not None:
        ok = secrets.compare_digest(
            credentials.username, settings.DASHBOARD_USERNAME
        ) and secrets.compare_digest(credentials.password, settings.DASHBOARD_PASSWORD)
        if ok:
            _stamp_session(db, response)
            return

    # 4. Redirect to login page
    raise HTTPException(
        status_code=303,
        headers={"Location": "/login"},
        detail="Authentication required",
    )


def _stamp_session(db: Session, response: Response) -> None:
    """Issue a 12-hour session cookie if the request doesn't already have one."""
    token = secrets.token_hex(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=12)
    db.add(WebSession(token=token, created_at=datetime.now(timezone.utc), expires_at=expires))
    db.commit()
    response.set_cookie(
        key="zb_session",
        value=token,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=12 * 3600,
        path="/",
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _build_alert_row(payload: AlertPayload, raw: str, ikey: str) -> Alert:
    return Alert(
        received_at=payload.timestamp,
        strategy_id=payload.alert_id,
        tv_ticker=payload.symbol,
        tv_exchange="",
        action=payload.action,
        order_type=None,
        entry_price=float(payload.price),
        stop_loss=None,
        sl_percent=None,
        atr=None,
        quantity_hint=None,
        product="NRML",
        tv_time=payload.timestamp.isoformat(),
        bar_time=None,
        interval=payload.timeframe,
        idempotency_key=ikey,
        raw_payload=raw,
        processed=False,
    )


# ── Background task ───────────────────────────────────────────────────────────

def _fail_alert(session: Any, alert: Alert, error_type: str, exc: BaseException) -> None:
    """Persist an AppError row, leave alert.processed=False, and log with traceback.

    Caller must commit() after this returns — keeps commit ownership at the call site.
    alert.processed is intentionally NOT set to True so the /dashboard shows the alert
    as unhandled and operators know it needs attention.
    """
    log.error("Alert %d [%s]: %s", alert.id, error_type, exc, exc_info=True)
    session.add(AppError(
        alert_id=alert.id,
        error_type=error_type,
        message=str(exc),
        traceback=traceback.format_exc(),
        occurred_at=datetime.now(IST),
    ))




def _process_alert(alert_id: int, alert_data: AlertPayload, settings: Settings) -> None:
    with _SessionFactory() as session:
        alert = session.get(Alert, alert_id)
        if alert is None:
            log.error("Alert %d not found in DB (background task)", alert_id)
            return

        underlying = resolve_underlying(alert_data.symbol, settings=settings)
        now = alert_data.timestamp
        product = settings.PRODUCT_TYPE.value

        if underlying.name in settings.WEBHOOK_BLOCKED_UNDERLYINGS:
            log.warning(
                "Alert %d: %s is in WEBHOOK_BLOCKED_UNDERLYINGS — skipping",
                alert_id, underlying.name,
            )
            alert.processed = True
            session.commit()
            return

        # ── Stock mode routing (toggleable from /control) ─────────────────────
        # For non-indexed NSE symbols (stocks), the /control STOCK_MODE toggle
        # decides whether BUY/SELL trades as EQUITY (CNC) or F&O OPTIONS.
        # Index symbols (segment NFO/BFO) and MCX commodities (segment MCX) are
        # untouched — they always route as today. Default "FNO" preserves the
        # pre-existing webhook behavior so this is a no-op until the toggle flips.
        if (
            alert_data.action in ("BUY", "SELL")
            and underlying.segment == "NSE"
        ):
            _stock_mode = state.get_stock_mode()
            if _stock_mode == "EQUITY" and alert_data.instrument_type != "EQUITY":
                alert_data = alert_data.model_copy(update={"instrument_type": "EQUITY"})
                log.info(
                    "Alert %d: STOCK_MODE=EQUITY → routing %s as equity CNC",
                    alert_id, underlying.name,
                )
            elif _stock_mode == "FNO" and alert_data.instrument_type != "OPTIONS":
                alert_data = alert_data.model_copy(update={"instrument_type": "OPTIONS"})
                log.info(
                    "Alert %d: STOCK_MODE=FNO → routing %s as options",
                    alert_id, underlying.name,
                )

        if alert_data.action == "TRAIL":
            log.info(
                "Alert %d: TRAIL action ignored — tick-based trailing SL is active automatically",
                alert_id,
            )
            alert.processed = True
            session.commit()
            return

        if state.is_emergency_stop():
            log.warning("Alert %d: EMERGENCY STOP active — all trading halted", alert_id)
            alert.processed = True
            session.commit()
            return

        if not _dry_run(settings):
            token_info = get_session_manager().get_token_info()
            if not token_info["is_valid"] or state.SESSION_INVALID:
                reason = token_info.get("reason") or "session marked invalid by scheduler"
                log.warning(
                    "Alert %d: order blocked — %s. Re-login at /kite/login",
                    alert_id, reason,
                )
                state.set_session_invalid(True)
                alert.processed = True
                session.commit()
                return

        # Risk gates run in BOTH modes, scoped to that mode's trades — a paper
        # session exercises the same halt behavior live trading would see.
        try:
            risk.check_risk_gates(
                session, now,
                state.get_consecutive_losses_limit(settings.CONSECUTIVE_LOSSES_LIMIT),
                dry_run=_dry_run(settings),
            )
        except risk.RiskHaltError as exc:
            log.warning("Alert %d: risk halt — %s", alert_id, exc.reason)
            alert.processed = True
            session.commit()
            return

        # ── Daily profit target circuit breaker ───────────────────────────────
        _profit_target = state.get_daily_profit_target(settings.DAILY_PROFIT_TARGET)
        if _profit_target > 0:
            _today_pnl = risk.daily_realized_pnl(session, now, dry_run=_dry_run(settings))
            if _today_pnl >= Decimal(str(_profit_target)):
                log.info(
                    "Alert %d: blocked — daily profit target ₹%.0f reached (realized ₹%.0f)",
                    alert_id, _profit_target, float(_today_pnl),
                )
                alert.processed = True
                session.commit()
                return

        # ── Time-of-day entry filter ──────────────────────────────────────────
        # Voice orders are manual commands — skip the time gate.
        _is_voice = bool(alert.strategy_id and alert.strategy_id.startswith(("voice_", "straddle_")))
        if alert_data.action in ("BUY", "SELL") and not _is_voice:
            _entry_start = _parse_hhmm(state.get_entry_window_start(settings.ENTRY_WINDOW_START))
            # MCX commodities trade until 23:30 IST — use a separate end cutoff.
            _raw = alert_data.symbol.upper().split(":")[-1]
            if _raw.endswith("1!"):
                _raw = _raw[:-2]
            _is_mcx = _raw in _MCX_NAMES or _raw in settings.NATURAL_GAS_NAMES
            _mcx_end = "23:00"
            _entry_end = _parse_hhmm(_mcx_end if _is_mcx else state.get_entry_window_end(settings.ENTRY_WINDOW_END))
            _window_end_label = _mcx_end if _is_mcx else settings.ENTRY_WINDOW_END
            _now_time = now.time().replace(second=0, microsecond=0)
            if not (_entry_start <= _now_time <= _entry_end):
                log.info(
                    "Alert %d: blocked — outside entry window [%s–%s] at %s",
                    alert_id, settings.ENTRY_WINDOW_START, _window_end_label,
                    now.strftime("%H:%M"),
                )
                alert.processed = True
                session.commit()
                return

        # ── EQUITY (CNC) entry ────────────────────────────────────────────────
        # MCX symbols (CRUDEOILM, GOLD, etc.) sometimes arrive with instrument_type="EQUITY"
        # due to a TradingView alert template misconfiguration. Guard against misrouting them.
        if alert_data.instrument_type == "EQUITY" and underlying.segment != "MCX":
            if alert_data.action == "SELL":
                # SELL on equity = exit the long position; fall through to EXIT handler below
                log.info("Alert %d: EQUITY SELL → routing to EXIT for %s", alert_id, underlying.name)
                alert_data = alert_data.model_copy(update={"action": "EXIT", "symbol": underlying.name})
            else:
                if alert_data.action != "BUY":
                    log.warning(
                        "Alert %d: EQUITY unsupported action %s — skipping",
                        alert_id, alert_data.action,
                    )
                    alert.processed = True
                    session.commit()
                    return

                eq_instrument = (
                    session.query(Instrument)
                    .filter(
                        Instrument.tradingsymbol == underlying.name,
                        Instrument.exchange == "NSE",
                        Instrument.instrument_type == "EQ",
                    )
                    .first()
                )
                if eq_instrument is None:
                    log.error(
                        "Alert %d: EQUITY — %s not found in NSE instruments table",
                        alert_id, underlying.name,
                    )
                    alert.processed = True
                    session.commit()
                    return

                if not _dry_run(settings):
                    kite_client = get_session_manager().get_kite()
                    q_key = f"NSE:{underlying.name}"
                    q = kite_client.quote(q_key)
                    ltp = float(q[q_key]["last_price"])
                else:
                    ltp = float(alert_data.price)

                risk_amount = Decimal(str(state.get_capital_per_trade(settings.CAPITAL_PER_TRADE))) * settings.RISK_PCT
                sl_per_share = Decimal(str(ltp)) * Decimal(str(settings.EQUITY_SL_PCT))
                qty = floor(float(risk_amount / sl_per_share)) if sl_per_share > 0 else 0
                qty = min(qty, state.get_max_lots(settings.MAX_LOTS_PER_TRADE))
                if qty < 1:
                    log.warning(
                        "Alert %d: EQUITY sizing — 0 shares at ltp=%.2f risk_amount=%.0f",
                        alert_id, ltp, float(risk_amount),
                    )
                    alert.processed = True
                    session.commit()
                    return

                _eq_lp = alert_data.limit_price
                _eq_ot = "LIMIT" if _eq_lp else "MARKET"
                _eq_paper = _dry_run(settings)
                kite_order_id = None
                if not _eq_paper:
                    kite_order_id = place_entry(kite_client, eq_instrument, "BUY", qty, _eq_ot, "CNC", price=_eq_lp)
                else:
                    from app.paper_trading import new_paper_order_id
                    kite_order_id = new_paper_order_id()
                    log.info(
                        "Alert %d: DRY_RUN — simulated BUY %d shares %s %s CNC at ltp=%.2f (%s)",
                        alert_id, qty, eq_instrument.tradingsymbol, _eq_ot, ltp, kite_order_id,
                    )
                if kite_order_id:
                    _pending_order_meta[kite_order_id] = {
                        "instrument_type": "EQ",
                        "underlying": underlying.name,
                        "dry_run": _eq_paper,
                    }

                order = Order(
                    alert_id=alert_id,
                    kite_order_id=kite_order_id,
                    variety="regular",
                    exchange=eq_instrument.exchange,
                    tradingsymbol=eq_instrument.tradingsymbol,
                    transaction_type="BUY",
                    order_type=_eq_ot,
                    price=float(_eq_lp) if _eq_lp else None,
                    product="CNC",
                    quantity=qty,
                    status="PENDING" if not _eq_paper else "DRY_RUN",
                    placed_at=now,
                    updated_at=now,
                    dry_run=_eq_paper,
                )
                session.add(order)
                session.flush()

                alert.processed = True
                session.commit()
                # Register AFTER commit so _on_entry_filled can find the Order row.
                if kite_order_id and _eq_paper:
                    _on_entry_filled(EntryFilledEvent(
                        kite_order_id=kite_order_id,
                        fill_price=float(_eq_lp) if _eq_lp else ltp,
                        fill_qty=qty,
                    ))
                elif kite_order_id:
                    if _watcher is not None:
                        _watcher.watch_order(kite_order_id, kite_fetcher=get_session_manager().get_kite)
                    else:
                        log.error(
                            "Alert %d: _watcher is None — GTT will not be placed for %s",
                            alert_id, eq_instrument.tradingsymbol,
                        )
                return

        # ── EXIT ──────────────────────────────────────────────────────────────
        if alert_data.action == "EXIT":
            ts = underlying.name
            # Scope to the active mode: a paper EXIT must never DB-close a live
            # position (its GTT would stay armed at Kite while we think it's flat).
            position = (
                session.query(Position)
                .join(Order, Position.order_id == Order.id)
                .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
                .filter(
                    Position.tradingsymbol == ts,
                    ClosedTrade.id == None,  # noqa: E711
                    Order.dry_run == _dry_run(settings),
                )
                .first()
            )
            if position is None:
                log.warning("Alert %d: EXIT — no open position found for %s", alert_id, ts)
                alert.processed = True
                session.commit()
                return

            gtt = (
                session.query(Gtt)
                .filter(Gtt.order_id == position.order_id, Gtt.status != "CANCELLED")
                .first()
            )
            instrument = (
                session.query(Instrument)
                .filter(Instrument.tradingsymbol == ts, Instrument.exchange == position.exchange)
                .first()
            )

            # Use the product stored on the original entry order so that CNC
            # equity exits use CNC (not the global NRML options product type).
            entry_order = session.query(Order).filter(Order.id == position.order_id).first()
            exit_product = entry_order.product if entry_order else product

            _exit_premium = 0.0
            _exit_pnl = 0.0
            if not _dry_run(settings):
                kite_client = get_session_manager().get_kite()
                if gtt and gtt.kite_gtt_id:
                    cancel_gtt(kite_client, gtt.kite_gtt_id)
                if gtt:
                    gtt.status = "CANCELLED"
                if instrument:
                    square_off(kite_client, instrument, position.quantity, exit_product)
            else:
                # Paper exit: mark to LTP so the simulated trade has a real PnL.
                log.info("Alert %d: DRY_RUN — EXIT %s qty=%d product=%s at LTP", alert_id, ts, position.quantity, exit_product)
                if gtt:
                    gtt.status = "CANCELLED"
                try:
                    from app.paper_trading import paper_pnl
                    _q_key = f"{position.exchange}:{ts}"
                    _kite_q = get_session_manager().get_kite()
                    _exit_premium = float(_kite_q.ltp([_q_key])[_q_key]["last_price"])
                    _exit_pnl = paper_pnl(
                        entry_order.transaction_type if entry_order else "BUY",
                        position.entry_premium, _exit_premium, position.quantity,
                        position.exchange, position.underlying or ts, settings,
                    )
                except Exception as _exc:
                    log.warning("Alert %d: paper EXIT LTP unavailable for %s (%s) — recording pnl=0", alert_id, ts, _exc)

            from app.storage import booked_partial_pnl, trade_meta_for_order
            _exit_sid, _exit_dry = trade_meta_for_order(session, entry_order)
            ct = ClosedTrade(
                position_id=position.id,
                exchange=position.exchange,
                tradingsymbol=position.tradingsymbol,
                entry_premium=position.entry_premium,
                exit_premium=_exit_premium,
                pnl=_exit_pnl + booked_partial_pnl(position),
                exit_reason="MANUAL_EXIT",
                opened_at=position.opened_at,
                closed_at=now,
                strategy_id=_exit_sid,
                dry_run=_exit_dry,
            )
            session.add(ct)
            alert.processed = True
            session.commit()
            return

        # ── Options entry (NFO + MCX; also NG when option_type is explicit) ──
        trade_mode = state.get_trade_mode()
        if alert_data.option_type in ("CE", "PE"):
            # Voice command with explicit option type: honor it directly
            flag = alert_data.option_type
            entry_side = "SELL" if alert_data.action == "SELL" else "BUY"
        elif trade_mode == "BUY_OPTIONS":
            flag = "CE" if alert_data.action == "BUY" else "PE"
            entry_side = "BUY"
        elif trade_mode == "SELL_OPTIONS":
            # Write the opposite type (PE on BUY signal, CE on SELL signal)
            flag = "PE" if alert_data.action == "BUY" else "CE"
            entry_side = "SELL"
        else:  # RANGE_SELL: sell same-direction when ranging; fall back to SELL_OPTIONS when trending; skip if ADX unavailable
            adx_threshold = state.get_adx_threshold(settings.ADX_THRESHOLD)
            adx_value = alert_data.adx

            if adx_value is None:
                # TV didn't send ADX — fetch it from Kite on ADX_CANDLE_INTERVAL
                _rs_kite = get_session_manager().get_kite()
                adx_value = _fetch_adx_for_underlying(underlying, settings, _rs_kite, session, now)

            if adx_value is None:
                # ADX still unavailable (e.g. insufficient candles at market open) → skip
                log.warning(
                    "Alert %d: RANGE_SELL ADX unavailable — skipping trade",
                    alert_id,
                )
                alert.processed = True
                session.commit()
                return
            elif adx_value < adx_threshold:
                # Ranging market: sell same-direction (contrarian)
                log.info(
                    "Alert %d: RANGE_SELL ADX=%.1f < %.1f (ranging) — sell %s",
                    alert_id, adx_value, adx_threshold,
                    "CE" if alert_data.action == "BUY" else "PE",
                )
                flag = "CE" if alert_data.action == "BUY" else "PE"
                entry_side = "SELL"
            else:
                # Trending (ADX >= threshold) → fall back to SELL_OPTIONS
                log.info(
                    "Alert %d: RANGE_SELL ADX=%.1f >= %.1f (trending) — falling back to SELL_OPTIONS",
                    alert_id, adx_value, adx_threshold,
                )
                flag = "PE" if alert_data.action == "BUY" else "CE"
                entry_side = "SELL"
        # Block new SELL_OPTIONS entries on weekly expiry day (voice = manual override, skip)
        _is_voice_order = bool(alert.strategy_id and alert.strategy_id.startswith(("voice_", "straddle_")))
        if entry_side == "SELL" and state.get_no_entry_on_expiry_day(settings.NO_ENTRY_ON_EXPIRY_DAY) and not _is_voice_order:
            _is_expiry = (
                session.query(Instrument)
                .filter(
                    Instrument.name == underlying.name,
                    Instrument.exchange.in_(["NSE", "NFO"]),
                    Instrument.expiry == now.date(),
                    Instrument.instrument_type.in_(["CE", "PE"]),
                )
                .first()
            ) is not None
            if _is_expiry:
                log.info(
                    "Alert %d: blocked — expiry day for %s, no new SELL_OPTIONS",
                    alert_id, underlying.name,
                )
                alert.processed = True
                session.commit()
                return
        log.info("[%s] Alert %d: %s signal → %s %s", trade_mode, alert_id, alert_data.action, entry_side, flag)
        if alert_data.option_type in ("CE", "PE"):
            # Voice explicit: derive delta from entry_side, not bot trade_mode
            target_delta = settings.SELL_OPTIONS_TARGET_DELTA if entry_side == "SELL" else settings.TARGET_DELTA
            delta_fallbacks = settings.SELL_OPTIONS_DELTA_FALLBACK_STEPS if entry_side == "SELL" else settings.DELTA_FALLBACK_STEPS
        else:
            _is_buying = trade_mode == "BUY_OPTIONS"
            target_delta = settings.TARGET_DELTA if _is_buying else settings.SELL_OPTIONS_TARGET_DELTA
            delta_fallbacks = settings.DELTA_FALLBACK_STEPS if _is_buying else settings.SELL_OPTIONS_DELTA_FALLBACK_STEPS

        # Paper mode runs the FULL pipeline — expiry, strike selection, sizing,
        # then a simulated fill at LTP — so a paper session produces the same
        # decisions and a real track record. Falls back to a stub Order only
        # when there's no Kite session for market data.
        _paper = _dry_run(settings)
        if _paper:
            _paper_session_ok = False
            try:
                _paper_session_ok = (
                    bool(get_session_manager().get_token_info().get("is_valid"))
                    and not state.SESSION_INVALID
                )
            except Exception:
                pass
            if _paper_session_ok:
                log.info(
                    "[%s] Alert %d: DRY_RUN — simulating %s %s option for %s "
                    "(segment=%s) via full pipeline",
                    trade_mode, alert_id, entry_side, flag, underlying.name, underlying.segment,
                )
            else:
                log.info(
                    "[%s] Alert %d: DRY_RUN — no Kite session for simulation; "
                    "recording stub: would %s %s option for %s (segment=%s)",
                    trade_mode, alert_id, entry_side, flag, underlying.name, underlying.segment,
                )
                order = Order(
                    alert_id=alert_id,
                    kite_order_id=None,
                    variety="regular",
                    exchange=underlying.segment,
                    tradingsymbol=underlying.name,
                    transaction_type=entry_side,
                    order_type="MARKET",
                    product=product,
                    quantity=0,
                    status="DRY_RUN",
                    placed_at=now,
                    updated_at=now,
                    dry_run=True,
                )
                session.add(order)
                alert.processed = True
                session.commit()
                return

        kite_client = get_session_manager().get_kite()

        # MCX commodities have no quotable spot index (unlike NSE:NIFTY 50).
        # Quote the near-month FUT tradingsymbol as a spot-price proxy instead.
        if underlying.segment == "MCX":
            mcx_spot_instr = (
                session.query(Instrument)
                .filter(
                    Instrument.name == underlying.name,
                    Instrument.instrument_type == "FUT",
                    Instrument.exchange == "MCX",
                    Instrument.expiry >= now.date(),
                )
                .order_by(Instrument.expiry)
                .first()
            )
            if mcx_spot_instr is None:
                log.error("Alert %d: no MCX FUT found for spot price of %s", alert_id, underlying.name)
                alert.processed = True
                session.commit()
                return
            spot_key = f"MCX:{mcx_spot_instr.tradingsymbol}"
            spot_quote = kite_client.quote(spot_key)
            spot_ltp = float(spot_quote[spot_key]["last_price"])
        else:
            spot_quote = kite_client.quote(underlying.spot_source)
            spot_ltp = float(spot_quote[underlying.spot_source]["last_price"])

        try:
            resolved = resolve_expiry(
                underlying.name, session, instrument_type=flag,
                segment=underlying.segment, now=now, settings=settings,
            )
        except NoEligibleExpiryError as exc:
            _fail_alert(session, alert, "NoEligibleExpiryError", exc)
            session.commit()
            return

        if alert_data.strike:
            # Voice command with specific strike: look up instrument directly
            from types import SimpleNamespace as _NS
            _vi = (
                session.query(Instrument)
                .filter(
                    Instrument.name == underlying.name,
                    Instrument.instrument_type == flag,
                    Instrument.exchange == underlying.segment,
                    Instrument.expiry == resolved.expiry_date,
                    Instrument.strike == float(alert_data.strike),
                )
                .first()
            )
            if _vi is None:
                _fail_alert(
                    session, alert, "NoValidStrikeError",
                    ValueError(
                        f"No {flag} at strike {alert_data.strike} for "
                        f"{underlying.name} expiry {resolved.expiry_date}"
                    ),
                )
                session.commit()
                return
            _vq_key = f"{underlying.segment}:{_vi.tradingsymbol}"
            option_ltp = float(kite_client.quote(_vq_key)[_vq_key]["last_price"])
            selection = _NS(instrument=_vi, option_ltp=option_ltp)
            lot_size = _vi.lot_size
        else:
            try:
                selection = select_strike(
                    underlying.name,
                    resolved.expiry_date,
                    flag,
                    kite_client,
                    spot_ltp,
                    session,
                    alert_id=alert_id,
                    segment=underlying.segment,
                    target_delta=target_delta,
                    settings=settings,
                )
            except NoValidStrikeError as exc:
                _fail_alert(session, alert, "NoValidStrikeError", exc)
                session.commit()
                return

            lot_size = selection.instrument.lot_size
            option_ltp = float(selection.option_ltp)
        # MCX: Kite quotes LTP per underlying unit (barrel/gram/kg) but orders are placed in lots.
        # Multiply by units-per-lot so sizing reflects the true premium per lot.
        mcx_units = settings.MCX_LOT_UNITS.get(underlying.name, 1) if underlying.segment == "MCX" else 1

        # Risk-based sizing: cap position so loss at SL ≤ capital_risk (mirrors NG futures).
        # For NSE (mcx_units=1): sl_per_unit = ltp×SL_PCT; compute_futures_qty divides by lot_size.
        # For MCX (lot_size=1):  sl_per_unit = ltp×mcx_units×SL_PCT (= risk per Kite lot directly).
        daily_remaining_opt = risk.daily_loss_remaining(session, now, dry_run=_dry_run(settings))
        capital_risk_opt = min(
            Decimal(str(state.get_capital_per_trade(settings.CAPITAL_PER_TRADE))) * settings.RISK_PCT,
            daily_remaining_opt,
        )
        sl_per_unit = Decimal(str(option_ltp * mcx_units)) * Decimal(str(state.get_sl_pct(settings.SL_PREMIUM_PCT)))
        qty = risk.compute_futures_qty(capital_risk_opt, sl_per_unit, Decimal(str(lot_size)))

        if qty < lot_size and alert_data.strike:
            # User explicitly named a strike — honour it at minimum 1 lot, don't override.
            log.warning(
                "Alert %d: explicit strike %s — risk budget ₹%.0f < 1 lot cost; "
                "placing minimum 1 lot as requested (strike override not allowed for voice)",
                alert_id, selection.instrument.tradingsymbol, float(capital_risk_opt),
            )
            qty = lot_size

        if qty < lot_size:
            log.warning(
                "Alert %d: options sizing — 0 lots at ltp=%.4f mcx_units=%d risk_budget=%.0f; "
                "retrying with lower deltas %s",
                alert_id, option_ltp, mcx_units,
                float(capital_risk_opt), delta_fallbacks,
            )
            fallback_selection = None
            for fallback_delta in delta_fallbacks:
                if fallback_delta >= target_delta:
                    continue
                try:
                    candidate = select_strike(
                        underlying.name,
                        resolved.expiry_date,
                        flag,
                        kite_client,
                        spot_ltp,
                        session,
                        alert_id=alert_id,
                        segment=underlying.segment,
                        target_delta=fallback_delta,
                        settings=settings,
                    )
                except NoValidStrikeError:
                    log.warning(
                        "Alert %d: no valid strike at fallback delta=%.2f",
                        alert_id, fallback_delta,
                    )
                    continue
                fallback_sl_per_unit = (
                    Decimal(str(float(candidate.option_ltp) * mcx_units))
                    * Decimal(str(state.get_sl_pct(settings.SL_PREMIUM_PCT)))
                )
                fallback_qty = risk.compute_futures_qty(
                    capital_risk_opt,
                    fallback_sl_per_unit,
                    Decimal(str(candidate.instrument.lot_size)),
                )
                if fallback_qty >= candidate.instrument.lot_size:
                    log.info(
                        "Alert %d: fallback delta=%.2f → %s ltp=%.4f fits risk_budget=%.0f",
                        alert_id, fallback_delta, candidate.instrument.tradingsymbol,
                        candidate.option_ltp, float(capital_risk_opt),
                    )
                    fallback_selection = candidate
                    break

            if fallback_selection is None:
                # Risk budget too small for any delta — force 1 lot at primary strike
                # rather than rejecting the trade entirely.
                log.info(
                    "Alert %d: risk budget ₹%.0f too small for any delta %s — forcing 1 lot at %s",
                    alert_id, float(capital_risk_opt), delta_fallbacks,
                    selection.instrument.tradingsymbol,
                )
                qty = lot_size  # selection already points to primary strike
            else:
                selection = fallback_selection
                lot_size = selection.instrument.lot_size
                option_ltp = float(selection.option_ltp)
                sl_per_unit = (
                    Decimal(str(option_ltp * mcx_units)) * Decimal(str(state.get_sl_pct(settings.SL_PREMIUM_PCT)))
                )
                qty = risk.compute_futures_qty(capital_risk_opt, sl_per_unit, Decimal(str(lot_size)))

        # Voice commands carry an explicit lot count (quantity_hint) — honor it
        # instead of the risk-based sizing above. TV alerts use risk sizing.
        if alert_data.option_type in ("CE", "PE") and alert.quantity_hint and alert.quantity_hint > 0:
            qty = min(alert.quantity_hint, state.get_max_lots(settings.MAX_LOTS_PER_TRADE)) * lot_size
        else:
            qty = min(qty, state.get_max_lots(settings.MAX_LOTS_PER_TRADE) * lot_size)

        lots_count = qty // lot_size
        total_premium = option_ltp * mcx_units * qty
        log.info(
            "[%s] Alert %d: placing %d lot(s) %s @ ltp=%.2f → total ₹%.0f (risk_budget=%.0f)",
            trade_mode, alert_id, lots_count, selection.instrument.tradingsymbol,
            option_ltp, total_premium, float(capital_risk_opt),
        )

        _opt_lp = alert_data.limit_price
        _opt_ot = "LIMIT" if _opt_lp else "MARKET"
        if _paper:
            from app.paper_trading import new_paper_order_id
            kite_order_id = new_paper_order_id()
            log.info(
                "[%s] Alert %d: DRY_RUN — simulated %s %d lot(s) %s @ %.2f (%s)",
                trade_mode, alert_id, entry_side, lots_count,
                selection.instrument.tradingsymbol,
                float(_opt_lp) if _opt_lp else option_ltp, kite_order_id,
            )
        else:
            kite_order_id = place_entry(
                kite_client, selection.instrument, entry_side, qty, _opt_ot, product, price=_opt_lp
            )
        if kite_order_id:
            _pending_order_meta[kite_order_id] = {
                "instrument_type": flag,
                "underlying": underlying.name,
                "entry_side": entry_side,
                "dry_run": _paper,
                # Fixed ₹ GTT bands (e.g. EMA analyzer); None ⇒ %-based bands.
                "sl_inr": float(alert_data.sl_inr) if alert_data.sl_inr else None,
                "target_inr": float(alert_data.target_inr) if alert_data.target_inr else None,
            }

        order = Order(
            alert_id=alert_id,
            kite_order_id=kite_order_id,
            variety="regular",
            exchange=selection.instrument.exchange,
            tradingsymbol=selection.instrument.tradingsymbol,
            transaction_type=entry_side,
            order_type=_opt_ot,
            price=float(_opt_lp) if _opt_lp else None,
            product=product,
            quantity=qty,
            status="DRY_RUN" if _paper else "PENDING",
            placed_at=now,
            updated_at=now,
            dry_run=_paper,
        )
        session.add(order)
        session.flush()

        alert.processed = True
        session.commit()
        # Register AFTER commit so _on_entry_filled can find the Order row.
        # MARKET orders fill in milliseconds; committing first closes the race.
        if kite_order_id:
            if _paper:
                # Simulated fill at LTP (or the requested limit) — same handler
                # as a live fill: Position + DRY_RUN Gtt row, no Kite calls.
                _on_entry_filled(EntryFilledEvent(
                    kite_order_id=kite_order_id,
                    fill_price=float(_opt_lp) if _opt_lp else option_ltp,
                    fill_qty=qty,
                ))
            elif _watcher is not None:
                _watcher.watch_order(kite_order_id, kite_fetcher=get_session_manager().get_kite)
            else:
                log.error(
                    "Alert %d: _watcher is None — GTT will not be placed for %s",
                    alert_id, selection.instrument.tradingsymbol,
                )


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.post("/webhook", status_code=202)
async def webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Settings = Depends(get_current_settings),
    session: Session = Depends(get_db_session),
) -> dict:
    client_ip = _get_client_ip(request)

    try:
        check_ip(client_ip, allowed_ips=settings.TV_ALLOWED_IPS)
    except IPBlockedError:
        raise HTTPException(status_code=401, detail="IP not in allowlist")

    try:
        check_rate_limit(client_ip)
    except RateLimitError:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    # TradingView sends Content-Type: text/plain even for JSON bodies, so we
    # must parse manually instead of relying on FastAPI's automatic JSON binding.
    from starlette.requests import ClientDisconnect
    try:
        raw_body = await request.body()
    except ClientDisconnect:
        log.error("webhook: TradingView disconnected before body was delivered (ClientDisconnect) — alert lost")
        return Response(status_code=499)  # client closed request
    try:
        payload = AlertPayload.model_validate(json.loads(raw_body))
    except json.JSONDecodeError as exc:
        log.error(
            "webhook parse error | content-type=%r | body=%r | error=%s",
            request.headers.get("content-type", "<missing>"),
            raw_body[:500],
            exc,
        )
        raise HTTPException(status_code=422, detail=f"Invalid JSON: {exc}")
    except Exception as exc:
        log.error(
            "webhook validation error | content-type=%r | body=%r | error=%s",
            request.headers.get("content-type", "<missing>"),
            raw_body[:500],
            exc,
        )
        raise HTTPException(status_code=422, detail=str(exc))

    ikey = payload.alert_id
    if ikey in _idempotency_cache:
        return {"status": "duplicate"}
    _idempotency_cache[ikey] = True

    alert_row = _build_alert_row(payload, payload.model_dump_json(), ikey)
    session.add(alert_row)
    try:
        session.commit()
        session.refresh(alert_row)
    except IntegrityError:
        session.rollback()
        return {"status": "duplicate"}

    trades_today = _trades_today_count(session)
    eff_max_trades_wh = state.get_max_trades_per_day(settings.MAX_TRADES_PER_DAY)
    if trades_today >= eff_max_trades_wh:
        log.warning(
            "Alert %d: Max daily trades reached (%d/%d) — rejecting",
            alert_row.id, trades_today, eff_max_trades_wh,
        )
        return {"status": "rejected", "reason": "max_daily_trades"}

    background_tasks.add_task(_process_alert, alert_row.id, payload, settings)

    return {"status": "queued", "alert_id": alert_row.id}


@app.get("/kite/login")
async def kite_login() -> Response:
    """Redirect the browser to Kite's OAuth login page.

    After the user authenticates, Kite redirects to KITE_REDIRECT_URL/kite/callback
    with ?status=success&request_token=<token>.
    """
    from kiteconnect import KiteConnect
    settings = get_settings()
    kite = KiteConnect(api_key=settings.KITE_API_KEY)
    login_url = kite.login_url()
    return Response(
        status_code=302,
        headers={"Location": login_url},
    )


@app.get("/kite/callback")
async def kite_callback(status: str = "unknown", request_token: str = "") -> Response:
    if status != "success" or not request_token:
        raise HTTPException(
            status_code=400,
            detail=f"Kite callback failed: status={status!r}",
        )
    try:
        access_token = get_session_manager().handle_callback(request_token)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Token exchange failed: {exc}")
    settings = get_settings()
    if _watcher is not None:
        _watcher.restart(api_key=settings.KITE_API_KEY, access_token=access_token)
        from app.live_tape import get_tape
        if (tape := get_tape()) is not None:
            tape.start_background()
    # Validate the fresh token immediately so SESSION_INVALID is cleared and
    # checked_at reflects the actual login time, not the stale startup check.
    daily_session_check()
    return Response(
        content="<html><body><h2>Login complete. You may close this window.</h2></body></html>",
        media_type="text/html",
    )


@app.get("/healthz")
async def healthz(settings: Settings = Depends(get_current_settings)) -> dict:
    token_age_hours = None
    try:
        result = get_session_manager()._load_token()
        if result is not None:
            _, created_at = result
            age = datetime.now(timezone.utc) - created_at.astimezone(timezone.utc)
            token_age_hours = round(age.total_seconds() / 3600, 2)
    except Exception:
        pass
    return {"status": "ok", "token_age_hours": token_age_hours, "dry_run": settings.DRY_RUN}


# — PWA assets (no auth required) ——————————————————————————————————————————

def _make_icon_png(size: int) -> bytes:
    """Generate a solid Apple-blue PNG icon using only stdlib (no Pillow)."""
    import struct, zlib as _zlib
    r, g, b = 0x00, 0x7A, 0xFF
    row = bytes([0] + [r, g, b] * size)
    raw = row * size
    compressed = _zlib.compress(raw, 9)
    def _chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", _zlib.crc32(body) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


@app.get("/manifest.json")
async def pwa_manifest() -> Response:
    import json as _json
    manifest = {
        "name": "ZeroBot",
        "short_name": "ZeroBot",
        "description": "Zerodha Algo Trading Bot",
        "start_url": "/control",
        "display": "standalone",
        "background_color": "#F2F2F7",
        "theme_color": "#007AFF",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return Response(content=_json.dumps(manifest), media_type="application/manifest+json")


@app.get("/icon-192.png")
async def icon_192() -> Response:
    return Response(content=_make_icon_png(192), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon-512.png")
async def icon_512() -> Response:
    return Response(content=_make_icon_png(512), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


# Precached assets. The stylesheet used to travel inside the cached HTML, so
# offline pages were styled for free; now that it is a separate request the
# worker has to hold it too, or a cached page renders as unstyled markup.
_SW_ASSETS = ("app.css",)


def _sw_js() -> str:
    """The service worker, with this build's asset URLs baked in.

    The cache name carries the asset fingerprint so a deploy that changes the
    stylesheet produces a different worker body. Browsers compare bytes to
    decide whether to install; an unchanged worker would keep serving the
    previous deploy's CSS out of the old cache indefinitely.
    """
    shell = ["/control", "/book"]
    shell += [assets.url(name) for name in _SW_ASSETS]
    return (
        f"const CACHE='zerobot-v4-{assets.fingerprint(*_SW_ASSETS)}';"
        f"const SHELL={json.dumps(shell)};"
        "self.addEventListener('install',e=>{"
        "e.waitUntil(caches.open(CACHE).then(c=>c.addAll(SHELL).catch(()=>{})));"
        "self.skipWaiting()});"
        "self.addEventListener('activate',e=>{"
        "e.waitUntil(caches.keys().then(keys=>Promise.all("
        "keys.filter(k=>k!==CACHE).map(k=>caches.delete(k)))));"
        "self.clients.claim()});"
        "self.addEventListener('fetch',e=>{"
        "if(e.request.method!=='GET')return;"
        "if((e.request.headers.get('accept')||'').indexOf('text/event-stream')>=0)return;"
        "e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)))});"
    )


@app.get("/sw.js")
async def service_worker() -> Response:
    return Response(
        content=_sw_js(),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, no-store"},
    )





# ── Volatility grid — every tracked scrip charted at once on /control ────────
# Display names for the tiles; anything not listed falls back to the raw
# commodity key, so adding a scrip to COMMODITY_AGENTS_COMMODITIES can never
# break the grid — it just renders unprettified until a label is added here.
# The M suffix is load-bearing: these are the *mini* contracts (CRUDEOILM,
# GOLDM, SILVERM), which is what the agents sample and what the tile actually
# charts. Labelling them "Crude Oil"/"Gold"/"Silver" read as the full-size
# contracts and made the grid look like it was plotting the wrong instrument.
_VOL_LABELS = {
    "NATURALGAS": "Natural Gas",
    "CRUDEOILM": "Crude Oil M",
    "GOLDM": "Gold M",
    "SILVERM": "Silver M",
    "NIFTY": "Nifty",
    "BANKNIFTY": "Bank Nifty",
}


def _fts(ts: datetime) -> datetime:
    """Attach IST to a naive timestamp so cross-timezone comparisons are safe."""
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=IST)


def _safety_sheet(estop: bool) -> str:
    return render.render("safety_sheet.html", estop=estop)


# Risk-parameter overrides counted by the "N overrides" pill. Hedge tunables are
# counted separately, per engine, on their own cards — rolling them in here made
# the pill read 20-something and stop meaning anything.
_RISK_OVERRIDE_KEYS: tuple[str, ...] = (
    "max_lots", "max_daily_loss", "sl_pct", "rr_ratio", "daily_profit_target",
    "sell_options_profit_pct", "entry_window_start", "entry_window_end",
    "no_entry_on_expiry_day", "max_trades_per_day", "max_open_positions",
    "capital_per_trade", "consecutive_losses_limit", "adx_threshold",
)


def _override_count(overrides: dict) -> int:
    return sum(1 for k in _RISK_OVERRIDE_KEYS if overrides.get(k) is not None)


def _status_strip(settings: Settings) -> tuple[str, str]:
    """Emergency-stop banner + annunciator pill strip — shown on every page.

    Pure in-memory state/settings reads (no DB session needed), so _shell()
    can call this for every route without threading a session through.
    """
    from app.voice.config import is_voice_enabled

    estop = state.is_emergency_stop()
    paper = _dry_run(settings)
    trade_mode = state.get_trade_mode()
    overrides = state.get_all_overrides()

    try:
        sess_valid = bool(get_session_manager().get_token_info()["is_valid"])
    except Exception:
        sess_valid = False

    mode_pill = "pg" if trade_mode == "BUY_OPTIONS" else ("pr" if trade_mode == "SELL_OPTIONS" else "pa")
    paper_pill = "pa" if paper else "pp"
    paper_label = "PAPER MODE" if paper else "LIVE TRADING"
    sess_pill = "pg" if sess_valid else "pr"

    from app import switches as _sw

    def spill(label: str, on: bool, key: str = "") -> str:
        # Registry pills carry their key so switch.js can repaint them after an
        # in-place toggle; without it the strip kept the state the page loaded
        # with, which is the one thing an always-visible annunciator must not do.
        attr = f" data-strip='{key}' data-strip-label='{label}'" if key else ""
        return (f"<span class='pill {'pg' if on else 'pm'}'{attr}><span class='sdot'></span>"
                f"{label} {'ON' if on else 'OFF'}</span>")

    n_ovr = _override_count(overrides)

    strip_html = (
        "<div class='strip'>"
        + f"<span class='pill {paper_pill}'><span class='sdot'></span>{paper_label}</span>"
        + f"<span class='pill {sess_pill}' id='pill-kite'><span class='sdot'></span>Kite {'OK' if sess_valid else 'INVALID'}</span>"
        + f"<span class='pill {mode_pill}'><span class='sdot'></span>{trade_mode.replace('_', ' ')}</span>"
        # Straight off the registry, so a pill can no longer disagree with the
        # row that flipped it. The old list read SCHEDULED_STRADDLE_ENABLED
        # from .env and kept showing OFF after the switch turned it on.
        + "".join(spill(_sw.strip_label(s["key"]), s["on"], s["key"])
                  for s in _sw.strip_states(settings))
        + spill("Voice", is_voice_enabled())
        + (f"<span class='pill pa'><span class='sdot'></span>{n_ovr} overrides</span>" if n_ovr else "")
        + "</div>"
    )
    stop_banner = (
        "<div class='sbanner'>&#x26D4; EMERGENCY STOP ACTIVE &mdash; No new trades will execute</div>"
        if estop else ""
    )
    return stop_banner, strip_html


_DASH = "&mdash;"


def _hesc(s: str | None) -> str:
    """Escape a DB string for the hand-built markup in this module.

    Templates autoescape; these routes build strings, so anything that came out
    of the database goes through here — a tradingsymbol or a strategy_id is not
    trusted markup just because the bot wrote it.

    Quotes are escaped too: the markup in this module writes attributes in
    single quotes, so a value carrying one would end the attribute early.
    """
    return ((s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;"))


def _fts_short(ts: datetime | None) -> str:
    return ts.strftime("%m/%d %H:%M") if ts else _DASH


def _pcls(v: float | None) -> str:
    return "" if v is None else ("ok" if v >= 0 else "bd")


def _rup2(v: float | None, signed: bool = False) -> str:
    """A rupee amount to paise — the price column format the whole Book uses."""
    if v is None:
        return _DASH
    return f"&#x20B9;{v:+.2f}" if signed else f"&#x20B9;{v:.2f}"


def _activity_feed_html(session: Session) -> str:
    """Alerts / orders / GTTs / exits / errors in the last 48h — Closed tab."""
    feed_cutoff = datetime.now(IST) - timedelta(hours=48)

    feed: list[tuple[datetime, str, str]] = []
    for a in (session.query(Alert).filter(Alert.received_at >= feed_cutoff)
              .order_by(Alert.received_at.desc()).limit(30)):
        feed.append((_fts(a.received_at), "alert",
                     f"{_hesc(a.action)} {_hesc(a.tv_ticker)}"
                     f" <span class='fdim'>&middot; {_hesc(a.strategy_id)}</span>"))
    for o in (session.query(Order).filter(Order.placed_at >= feed_cutoff)
              .order_by(Order.placed_at.desc()).limit(30)):
        fill = f" @ {o.fill_price:.2f}" if o.fill_price else ""
        feed.append((_fts(o.placed_at), "order",
                     f"{_hesc(o.transaction_type)} {_hesc(o.tradingsymbol)} &times;{o.quantity}"
                     f" <span class='fdim'>&middot; {_hesc(o.status)}{fill}</span>"))
    for g in (session.query(Gtt).filter(Gtt.placed_at >= feed_cutoff)
              .order_by(Gtt.placed_at.desc()).limit(30)):
        feed.append((_fts(g.placed_at), "gtt",
                     f"OCO {_hesc(g.tradingsymbol)} <span class='fdim'>&middot; "
                     f"SL {g.sl_trigger:g} / tgt {g.target_trigger:g}"
                     f" &middot; {_hesc(g.status)}</span>"))
    for t in (session.query(ClosedTrade).filter(ClosedTrade.closed_at >= feed_cutoff)
              .order_by(ClosedTrade.closed_at.desc()).limit(30)):
        t_pnl = t.pnl or 0
        feed.append((_fts(t.closed_at), "exit",
                     f"{_hesc(t.tradingsymbol)} closed "
                     f"<b class='{'ok' if t_pnl >= 0 else 'bd'}'>"
                     f"{'+' if t_pnl >= 0 else '&minus;'}&#8377;{abs(t_pnl):,.0f}</b>"
                     f" <span class='fdim'>&middot; {_hesc(t.exit_reason)}</span>"))
    for e in (session.query(AppError).filter(AppError.occurred_at >= feed_cutoff)
              .order_by(AppError.occurred_at.desc()).limit(30)):
        feed.append((_fts(e.occurred_at), "err",
                     f"{_hesc(e.error_type)} <span class='fdim'>&middot; "
                     f"{_hesc((e.message or '')[:120])}</span>"))
    feed.sort(key=lambda it: it[0], reverse=True)
    feed = feed[:30]
    _FTAG = {"alert": "ALERT", "order": "ORDER", "gtt": "GTT", "exit": "EXIT", "err": "ERR"}
    return "".join(
        f"<li data-k='{kind}'>"
        f"<span class='ft'>{ts.astimezone(IST).strftime('%d %b %H:%M')}</span>"
        f"<span class='ftag ft-{kind}'>{_FTAG[kind]}</span>"
        f"<span class='fe'>{msg}</span></li>"
        for ts, kind, msg in feed
    ) or ("<li><span class='fe' style='text-align:center;color:#aaa'>"
          "No activity in the last 48h</span></li>")


def _performance_blocks(session: Session) -> tuple[str, str, list[list]]:
    """90-day tiles + Mon-Fri P&L heatmap + daily series — History tab.

    Returns (tiles_html, heatmap_html, perf_days) — perf_days seeds the
    client-side equity-curve chart (window.__perf).
    """
    perf_cutoff = datetime.now(IST) - timedelta(days=90)
    closed_rows = (
        session.query(ClosedTrade.closed_at, ClosedTrade.pnl)
        .filter(
            ClosedTrade.closed_at >= perf_cutoff,
            ClosedTrade.dry_run == False,  # noqa: E712
        )
        .order_by(ClosedTrade.closed_at.asc())
        .all()
    )
    daily_pnl: dict[str, float] = {}
    pnls: list[float] = []
    for ts, pnl in closed_rows:
        if pnl is None:
            continue
        day_key = _fts(ts).astimezone(IST).date().isoformat()
        daily_pnl[day_key] = daily_pnl.get(day_key, 0.0) + pnl
        pnls.append(pnl)
    n_trades = len(pnls)
    wins = [p for p in pnls if p > 0]
    gross_w = sum(wins)
    gross_l = abs(sum(p for p in pnls if p < 0))
    win_rate = len(wins) / n_trades * 100 if n_trades else None
    profit_factor = gross_w / gross_l if gross_l > 0 else None
    expectancy = sum(pnls) / n_trades if n_trades else None
    _cum = _peak = 0.0
    max_dd = 0.0
    for p in pnls:
        _cum += p
        _peak = max(_peak, _cum)
        max_dd = min(max_dd, _cum - _peak)
    perf_days = sorted((k, round(v)) for k, v in daily_pnl.items())

    def _tile(val: str, label: str, cls: str = "") -> str:
        return (f"<div class='tile'><div class='tv2 {cls}'>{val}</div>"
                f"<div class='tl2'>{label}</div></div>")

    tiles_html = (
        _tile(f"{win_rate:.0f}%" if win_rate is not None else "&mdash;", "win rate")
        + _tile(f"{profit_factor:.2f}" if profit_factor is not None else "&mdash;", "profit factor")
        + _tile((f"{'+' if expectancy > 0 else ('&minus;' if expectancy < 0 else '')}"
                 f"&#8377;{abs(expectancy):,.0f}") if expectancy is not None else "&mdash;",
                "expectancy / trade",
                "ok" if (expectancy or 0) > 0 else ("bd" if (expectancy or 0) < 0 else ""))
        + _tile(f"&minus;&#8377;{abs(max_dd):,.0f}" if max_dd < 0 else "&#8377;0",
                "max drawdown", "bd" if max_dd < 0 else "")
        + _tile(f"{n_trades}", "closed trades")
    )

    # P&L calendar: 6 ISO weeks × Mon–Fri, server-rendered cells
    today_d = datetime.now(IST).date()
    monday = today_d - timedelta(days=today_d.weekday())
    hm_weeks = [monday - timedelta(weeks=w) for w in range(5, -1, -1)]
    hm_max = max((abs(v) for v in daily_pnl.values()), default=0.0)
    hm_cells: list[str] = []
    for dow in range(5):
        for wk in hm_weeks:
            d = wk + timedelta(days=dow)
            v = daily_pnl.get(d.isoformat())
            if d > today_d or v is None:
                hm_cells.append(f"<div title='{d.strftime('%d %b')}'></div>")
            else:
                alpha = 0.2 + 0.8 * min(1.0, abs(v) / hm_max) if hm_max else 0.2
                colour = (f"rgba(52,199,89,{alpha:.2f})" if v > 0
                          else (f"rgba(255,59,48,{alpha:.2f})" if v < 0 else ""))
                style = f" style='background:{colour}'" if colour else ""
                sign = "+" if v > 0 else ("-" if v < 0 else "")
                hm_cells.append(
                    f"<div{style} title='{d.strftime('%d %b')} &middot; "
                    f"{sign}&#8377;{abs(v):,.0f}'></div>")
    hm_html = "<div class='hm'>" + "".join(hm_cells) + "</div>"
    return tiles_html, hm_html, perf_days


# The deploy-small-then-scale gate: a strategy earns size only after ~30 live
# trading days of positive evidence.
_SCORE_PROVEN_DAYS = 30


def _scorecard_html(session: Session) -> str:
    """Per-strategy stats over 90 days, paper vs live — History tab."""
    perf_cutoff = datetime.now(IST) - timedelta(days=90)

    def inr_s(v: float) -> str:
        sign = "+" if v > 0 else ("&minus;" if v < 0 else "")
        return f"{sign}&#8377;{abs(v):,.0f}"
    sc_rows = (
        session.query(
            ClosedTrade.strategy_id, ClosedTrade.dry_run,
            ClosedTrade.closed_at, ClosedTrade.pnl,
        )
        .filter(ClosedTrade.closed_at >= perf_cutoff)
        .order_by(ClosedTrade.closed_at.asc())
        .all()
    )
    _sc_groups: dict[tuple[str, bool], dict] = {}
    for _sid, _sdry, _sts, _spnl in sc_rows:
        if _spnl is None:
            continue
        _key = (_scorecard_group(_sid), bool(_sdry))
        g = _sc_groups.setdefault(_key, {"pnls": [], "days": set()})
        g["pnls"].append(_spnl)
        g["days"].add(_fts(_sts).astimezone(IST).date())

    def _sc_stats(g: dict) -> dict:
        _pnls = g["pnls"]
        _n = len(_pnls)
        _wins = sum(1 for p in _pnls if p > 0)
        _cum = _pk = 0.0
        _dd = 0.0
        for p in _pnls:
            _cum += p
            _pk = max(_pk, _cum)
            _dd = min(_dd, _cum - _pk)
        return {
            "n": _n,
            "win_rate": _wins / _n * 100 if _n else 0.0,
            "expectancy": sum(_pnls) / _n if _n else 0.0,
            "total": sum(_pnls),
            "max_dd": _dd,
            "days": len(g["days"]),
        }

    def _sc_name(sid: str) -> str:
        label = {
            "tv_webhook": "TV webhook",
            "voice": "voice",
            "voice_straddle": "voice straddle",
            "manual": "manual / other",
        }.get(sid, sid)
        if sid.startswith("sched_straddle_"):
            label = sid.removeprefix("sched_straddle_") + " straddle"
        elif sid.startswith("ws_"):
            label = sid.removeprefix("ws_").replace("_", " ") + " window"
        return label if len(label) <= 28 else label[:27] + "&hellip;"

    _sc_entries = sorted(
        ((k, _sc_stats(g)) for k, g in _sc_groups.items()),
        key=lambda kv: (kv[0][1], -kv[1]["total"]),  # live first, then total P&L desc
    )
    sc_trs: list[str] = []
    for (_sid, _sdry), st in _sc_entries:
        if _sdry:
            _badge = "<span class='scb scb-p'>&#128221; paper</span>"
        elif st["days"] >= _SCORE_PROVEN_DAYS and st["total"] > 0:
            _badge = f"<span class='scb scb-ok'>proven &middot; {st['days']}d</span>"
        else:
            _badge = f"<span class='scb scb-wn'>proving &middot; {st['days']}/{_SCORE_PROVEN_DAYS}d</span>"
        _exp_cls = "ok" if st["expectancy"] > 0 else ("bd" if st["expectancy"] < 0 else "")
        _tot_cls = "ok" if st["total"] > 0 else ("bd" if st["total"] < 0 else "")
        sc_trs.append(
            "<tr>"
            f"<td class='scn'>{_sc_name(_sid)}</td>"
            f"<td>{_badge}</td>"
            f"<td>{st['n']}</td>"
            f"<td>{st['win_rate']:.0f}%</td>"
            f"<td class='{_exp_cls}'>{inr_s(st['expectancy'])}</td>"
            f"<td class='{_tot_cls}'>{inr_s(st['total'])}</td>"
            f"<td class='bd'>{('&minus;&#8377;' + format(abs(st['max_dd']), ',.0f')) if st['max_dd'] < 0 else '&#8377;0'}</td>"
            "</tr>"
        )
    return (
        "<div class='sct-wrap'><table class='sct'>"
        "<tr><th>strategy</th><th></th><th>trades</th><th>win</th>"
        "<th>expect/tr</th><th>total P&amp;L</th><th>max DD</th></tr>"
        + "".join(sc_trs)
        + "</table></div>"
        if sc_trs else
        "<div style='color:#aaa;text-align:center;padding:12px 0'>"
        "No closed trades in the last 90 days</div>"
    )


def _today_snapshots(session: Session) -> list[list]:
    """Intraday P&L snapshots (today) seeding the Home hero sparkline."""
    _snap_start = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        [_fts(r.at).astimezone(IST).strftime("%H:%M"),
         round(r.realized + (r.open_mtm or 0.0))]
        for r in (session.query(PnlSnapshot)
                  .filter(PnlSnapshot.at >= _snap_start)
                  .order_by(PnlSnapshot.at.asc()).all())
    ]


# Bottom tab bar: key, href, label, icon. The SVG is inline path data rather
# than an icon font or a sprite sheet — four glyphs is not worth a second
# request on a phone. Three tabs are panels inside /control and link to it by
# hash; Book is a page of its own, which is why the href travels with the tab
# instead of being assembled in the template.
_TABS: tuple[tuple[str, str, str, Markup], ...] = (
    ("home", "/control#home", "Home",
     Markup("<path d='M4 11.5 12 4l8 7.5'/><path d='M6 10v9h12v-9'/>")),
    ("markets", "/control#markets", "Markets",
     Markup("<path d='M4 16l5-5 4 4 7-8'/><path d='M15 7h6v6'/>")),
    ("settings", "/control#settings", "Settings",
     Markup("<path d='M4 7h10M18 7h2M4 17h2M8 17h12'/>"
            "<circle cx='16' cy='7' r='2.3'/><circle cx='6' cy='17' r='2.3'/>")),
    ("book", "/book", "Book",
     Markup("<path d='M5 5h14v14H5z'/><path d='M5 9.5h14M9.5 5v14'/>")),
)


def _shell(active: str, content: str, settings: Settings, wide: bool = False, refresh: bool = False,
           live: bool = False) -> str:
    """Wrap page content in the shared topbar / status strip / bottom tab bar / CSS.

    refresh=True adds a 120s meta-refresh; live=True shows the updated-at
    stamp without the meta refresh (the page polls its own JSON instead).
    `active` is one of the 4 tabs (home/markets/settings/book). Home/Markets/
    Settings are swipeable panels *within* /control (see control_page); the
    tab bar links there as /control#<tab> so it still works — as a normal
    page load landing on the right panel — from every other page. Book is a
    page of its own, and every remaining admin/debug page (Order Flow, Status,
    the agent pages) passes active="book" because that is where their links
    live.
    """
    stop_banner, strip_html = _status_strip(settings)
    return render.render(
        "shell.html",
        active=active,
        tabs=_TABS,
        wrap_cls="wrap wrap-lg" if wide else "wrap wrap-sm",
        refresh=refresh,
        stamp=refresh or live,
        estop=state.is_emergency_stop(),
        stop_banner=render.safe(stop_banner),
        strip=render.safe(strip_html),
        content=render.safe(content),
    )


# ── Inbox — the one place anything waits for a yes or no ─────────────────────

def _inbox_card(session: Session) -> tuple[str, int]:
    """The pending-decision queue, and how many rows are in it.

    Every row's buttons post to the endpoint that already owns that decision —
    `app/inbox.py` carries the transport rather than hiding it — so the audit
    trail and the confirm tokens are unchanged. What moved is where the reader
    finds them: a hedge proposal used to be approvable only from the Straddle
    Defense card, a voice order only from Quick Trade, a recommendation only
    from the agents page, and the queue you are not looking at is the one that
    expires.
    """
    items = inbox.collect(session)
    if not items:
        return ("<div class='card'><div class='ct'>Inbox</div>"
                "<div class='strc-e'>Nothing waiting on you.</div></div>"), 0

    rows = []
    for d in items:
        left = _inbox_btn(d, d.approve, "approve")
        right = _inbox_btn(d, d.reject, "reject")
        chips = "".join(f"<span class='ibx-k'>{_hesc(k)} {_hesc(v)}</span>"
                        for k, v in d.meta)
        if d.expires_in_sec is not None:
            chips += (f"<span class='ibx-k{' bd' if d.expiring else ''}'>"
                      f"{_mmss(d.expires_in_sec)} left</span>")
        rows.append(
            f"<div class='ibx{' ibx-x' if d.expiring else ''}' data-key='{_hesc(d.key)}'>"
            f"<div class='ibx-h'><span class='ibx-s'>{_hesc(d.source_label)}</span>"
            f"<b>{_hesc(d.title)}</b>"
            + ("<span class='pill pa'>PAPER</span>" if d.paper else "")
            + "</div>"
            f"<div class='ibx-d'>{_hesc(d.detail)}</div>"
            + (f"<div class='ibx-m'>{chips}</div>" if chips else "")
            + f"<div class='ibx-b'>{left}{right}</div></div>"
        )
    return ("<div class='card'><div class='ct'>Inbox"
            f"<span class='ct-note'>{len(items)} waiting</span></div>"
            + "".join(rows) + "</div>"), len(items)


def _mmss(secs: int) -> str:
    return f"{secs // 60}:{secs % 60:02d}" if secs >= 60 else f"{secs}s"


def _inbox_btn(d: "inbox.PendingDecision", how: "inbox.Decide", kind: str) -> str:
    """One Approve or Reject control, in whichever transport its engine speaks.

    The hedge flow is a plain form so it survives with JavaScript off, the way
    it always has. The voice and agent flows are JSON endpoints — those buttons
    carry their payload in a data attribute and inbox.js posts it.
    """
    approve = kind == "approve"
    cls = "bg2" if approve else "br2"
    label = "Approve" if approve else "Reject"
    if approve and d.blocked:
        return (f"<button class='btn bm' type='button' disabled>{_hesc(d.blocked)}</button>")
    if how.kind == "form":
        hidden = "".join(
            f"<input type='hidden' name='{_hesc(k)}' value='{_hesc(str(v))}'>"
            for k, v in how.fields)
        return (f"<form method='post' action='{how.url}' style='margin:0'>{hidden}"
                f"<button class='btn {cls}' type='submit'>{label}</button></form>")
    body = json.dumps(dict(how.fields))
    return (f"<button class='btn {cls}' type='button' data-ibx='{how.url}' "
            f"data-ibx-body='{_hesc(body)}'"
            + (" data-ibx-confirm='1'" if how.confirm_first else "")
            + f">{label}</button>")


# ── /book — Positions, Orders, GTTs, Closed and Signals in one page ──────────
#
# These were five pages: five table vocabularies, five day-filter bars, no way
# to ask "only CRUDEOILM", and a bottom tab whose whole job was holding links
# to them. They are five segments of one page now. The old URLs still answer —
# they sit in the service worker's cached shell and on the home screen of any
# phone that installed this as an app — but they redirect here.

_BOOK_SEGS: tuple[tuple[str, str], ...] = (
    ("positions", "Positions"), ("orders", "Orders"), ("gtts", "GTTs"),
    ("closed", "Closed"), ("signals", "Signals"),
)

_BOOK_DAYS: tuple[tuple[int, str], ...] = (
    (1, "Today"), (3, "3D"), (7, "7D"), (0, "All"),
)

# Pages that are still their own thing, listed at the foot of the Book. They
# used to be link-tiles on a tab of their own; three links do not earn a tab.
_BOOK_LINKS: tuple[tuple[str, str, str], ...] = (
    ("/payoff", "Payoff", "Live payoff curves &amp; &plusmn;3% P&amp;L tables per scrip"),
    ("/iv", "IV Screen", "F&amp;O implied vol ranked against realised"),
    ("/iv-hourly", "IV by Hour", "ATM IV expanding or contracting, hour by hour, last 7 sessions"),
    ("/orderflow", "Order Flow", "Live bid&times;ask footprint from the tick stream"),
    ("/commodity-agents/dashboard", "Agents", "Commodity AI recommendations"),
    ("/commodity-agents/desk", "Desk", "Commodity agents trading desk"),
)


def _sym_underlying(sym: str | None) -> str:
    """The underlying, read off the tradingsymbol's leading letters.

    Kite tradingsymbols are <NAME><expiry><strike><CE|PE>, so everything before
    the first digit is the name; equities have no digits and are their own
    underlying. Read off the string rather than joined against `instruments`,
    which would drop any symbol the daily refresh has not seen yet — a filter
    chip that silently hides rows is worse than no chip at all.
    """
    if not sym:
        return "?"
    m = re.match(r"[A-Z&-]+", sym.upper())
    return m.group(0) if m else sym.upper()


def _book_unders(syms: Iterable[str | None]) -> list[str]:
    return sorted({_sym_underlying(x) for x in syms if x})


def _book_url(seg: str, days: int, u: str, **extra: object) -> str:
    """A Book URL, safe to drop straight into an href.

    `u` arrives from the query string and is echoed back into the day chips of
    whatever view it filtered, so it is percent-encoded here rather than at the
    call sites — an apostrophe in it would otherwise close the attribute these
    URLs are written into. `seg` is whitelisted and the rest are ints.
    """
    q = f"/book?seg={seg}&days={days}"
    if u:
        q += f"&u={quote(u, safe='')}"
    return q + "".join(f"&{k}={v}" for k, v in extra.items() if v)


def _book_bar(seg: str, days: int, u: str, unders: list[str], count: int,
              **extra: object) -> str:
    """Segment switcher, day range, row count and underlying chips.

    Chips are built from the rows actually in view, never from a configured
    list, so a chip cannot offer a filter that comes back empty. Positions get
    neither: those rows are live, and book.js builds their chips from the same
    payload it draws them from.
    """
    segs = "".join(
        f"<a href='{_book_url(k, days, u)}' class='{'on' if k == seg else ''}'>{lbl}</a>"
        for k, lbl in _BOOK_SEGS
    )
    bar = f"<div class='bookbar'><span class='seg'>{segs}</span></div>"
    if seg == "positions":
        return bar
    day_chips = "".join(
        f"<a href='{_book_url(seg, d, u, **extra)}' "
        f"class='fchip{' on' if d == days else ''}'>{lbl}</a>"
        for d, lbl in _BOOK_DAYS
    )
    plural = "" if count == 1 else "s"
    out = (bar + "<div class='fchips'>" + day_chips
           + f"<span class='bookn'>{count} row{plural}</span></div>")
    if len(unders) > 1:
        out += (
            "<div class='fchips'>"
            + f"<a href='{_book_url(seg, days, '', **extra)}' "
            + f"class='fchip{'' if u else ' on'}'>All</a>"
            + "".join(
                f"<a href='{_book_url(seg, days, x, **extra)}' "
                f"class='fchip{' on' if x == u else ''}'>{_hesc(x)}</a>"
                for x in unders)
            + "</div>"
        )
    return out


def _book_table(title: str, headers: str, body: str, empty: str,
                note: str = "") -> str:
    """One card, one table, one empty state — the Book's only table shape."""
    inner = (f"<table><thead><tr>{headers}</tr></thead><tbody>{body}</tbody></table>"
             if body else f"<div class='strc-e'>{empty}</div>")
    return (f"<div class='card'><div class='ct'>{title}</div>"
            f"<div class='booktw'>{inner}</div>"
            + (f"<div class='strc-f'>{note}</div>" if note else "")
            + "</div>")


def _seg_positions() -> str:
    """Live rows, drawn by book.js from the one positions endpoint."""
    return (
        "<div class='card'><div class='ct'>Open Positions"
        "<span class='ct-note'>grouped into structures</span></div>"
        "<div class='fchips' id='pos-chips'></div>"
        "<div id='pos-wrap'><div id='pos-msg' class='strc-e'>"
        "Loading live positions&hellip;</div></div></div>"
    )


def _seg_orders(session: Session, days: int, u: str) -> tuple[str, list[str], int]:
    """Every order beside the position, the stop and the outcome it became."""
    q = (
        session.query(Order, Position, Gtt, ClosedTrade)
        .outerjoin(Position, Position.order_id == Order.id)
        .outerjoin(Gtt, Gtt.order_id == Order.id)
        .outerjoin(ClosedTrade, ClosedTrade.position_id == Position.id)
    )
    if days > 0:
        q = q.filter(Order.placed_at >= datetime.now(IST) - timedelta(days=days))
    rows = q.order_by(Order.placed_at.desc()).limit(200).all()
    unders = _book_unders(o.tradingsymbol for o, _p, _g, _c in rows)
    if u:
        rows = [r for r in rows if _sym_underlying(r[0].tradingsymbol) == u]

    def badge(order: Order, ct: ClosedTrade | None) -> str:
        if ct is not None:
            return (f"<span class='pill {'pg' if (ct.pnl or 0) >= 0 else 'pr'}'>"
                    f"{_hesc(ct.exit_reason) or 'CLOSED'}</span>")
        if order.status == "DRY_RUN":
            return "<span class='pill pa'>PAPER</span>"
        if order.status in ("PENDING", "COMPLETE"):
            return "<span class='pill pb'>OPEN</span>"
        return f"<span class='pill pm'>{_hesc(order.status)}</span>"

    body = ""
    for order, pos, gtt, ct in rows:
        pnl = ct.pnl if ct else None
        lots = (pos.quantity // pos.lot_size) if (pos and pos.lot_size) else (order.quantity or 0)
        body += (
            "<tr>"
            f"<td>{_fts_short(order.placed_at)}</td>"
            f"<td class='bsym'>{_hesc(order.tradingsymbol)}</td>"
            f"<td>{order.transaction_type}</td>"
            f"<td class='tr'>{lots}</td>"
            f"<td class='tr'>{_rup2(pos.entry_premium if pos else None)}</td>"
            f"<td class='tr bd'>{_rup2(gtt.sl_trigger if gtt else None)}</td>"
            f"<td class='tr ok'>{_rup2(gtt.target_trigger if gtt else None)}</td>"
            f"<td class='tr {_pcls(pnl)}'>{_rup2(pnl, signed=True)}</td>"
            f"<td>{badge(order, ct)}</td></tr>"
        )

    total = sum((ct.pnl or 0) for _o, _p, _g, ct in rows if ct is not None)
    n_open = sum(1 for _o, pos, _g, ct in rows if pos is not None and ct is None)
    n_closed = sum(1 for _o, _p, _g, ct in rows if ct is not None)
    note = (f"Period P&amp;L <b class='{_pcls(total)}'>&#x20B9;{total:+,.0f}</b>"
            f" &middot; open <b>{n_open}</b> &middot; closed <b>{n_closed}</b>")
    html = _book_table(
        "Orders",
        "<th>Time</th><th>Symbol</th><th>Side</th><th class='tr'>Lots</th>"
        "<th class='tr'>Entry</th><th class='tr'>SL</th><th class='tr'>Target</th>"
        "<th class='tr'>P&amp;L</th><th>Status</th>",
        body, "No orders in this window.", note)
    return html, unders, len(rows)


def _seg_gtts(session: Session, settings: Settings, days: int, u: str,
              show_all: int) -> tuple[str, list[str], int]:
    """GTT rows beside their live Kite status."""
    q = session.query(Gtt).order_by(Gtt.placed_at.desc())
    if not show_all:
        q = q.filter(Gtt.status == "ACTIVE")
    if days > 0:
        q = q.filter(Gtt.placed_at >= datetime.now(IST) - timedelta(days=days))
    rows = q.limit(200).all()
    unders = _book_unders(g.tradingsymbol for g in rows)
    if u:
        rows = [g for g in rows if _sym_underlying(g.tradingsymbol) == u]

    live_map: dict[int, str] = {}
    if not _dry_run(settings):
        try:
            for g in get_session_manager().get_kite().get_gtts():
                live_map[g["id"]] = g["status"]
        except Exception as exc:
            log.warning("book: could not fetch live GTTs from Kite: %s", exc)

    def pill(status: str) -> str:
        return "pg" if status == "ACTIVE" else ("pa" if status == "DRY_RUN" else "pr")

    body = "".join(
        "<tr>"
        f"<td class='bsym'>{_hesc(r.tradingsymbol)}</td>"
        f"<td class='tr bd'>{_rup2(r.sl_trigger)}</td>"
        f"<td class='tr ok'>{_rup2(r.target_trigger)}</td>"
        f"<td class='tr'>{_rup2(r.last_price_at_placement)}</td>"
        f"<td><span class='pill {pill(r.status)}'>{_hesc(r.status)}</span></td>"
        f"<td class='tc fdim'>{live_map.get(r.kite_gtt_id, 'N/A') if r.kite_gtt_id else _DASH}</td>"
        f"<td>{_fts_short(r.placed_at)}</td></tr>"
        for r in rows
    )
    flip = _book_url("gtts", days, u, show_all=(0 if show_all else 1))
    html = _book_table(
        "GTT / Stop-Loss Orders",
        "<th>Symbol</th><th class='tr'>SL</th><th class='tr'>Target</th>"
        "<th class='tr'>At placement</th><th>DB</th><th class='tc'>Kite</th><th>Placed</th>",
        body,
        "No GTTs in this window." if show_all else "No active GTTs in this window.",
        "Kite column: <b>active</b> the stop is live &middot; <b>triggered</b> it fired"
        " &middot; <b>N/A</b> not found (fired and cleaned up, or GTT_FAILED)."
        f" <a href='{flip}'>{'Active only' if show_all else 'Show every status'}</a>",
    )
    return html, unders, len(rows)


def _seg_closed(session: Session, days: int,
                u: str) -> tuple[str, list[str], int, int]:
    """Closed trades, under the 90-day review they are the raw material for."""
    q = session.query(ClosedTrade)
    if days > 0:
        q = q.filter(ClosedTrade.closed_at >= datetime.now(IST) - timedelta(days=days))
    rows = q.order_by(ClosedTrade.closed_at.desc()).limit(200).all()
    unders = _book_unders(r.tradingsymbol for r in rows)
    if u:
        rows = [r for r in rows if _sym_underlying(r.tradingsymbol) == u]

    total = sum((r.pnl or 0) for r in rows if not r.dry_run)
    n_paper = sum(1 for r in rows if r.dry_run)
    body = "".join(
        f"<tr><td>{_fts_short(r.closed_at)}</td>"
        f"<td class='bsym'>{_hesc(r.tradingsymbol)}"
        f"{' &#128221;' if r.dry_run else ''}</td>"
        f"<td class='tr {_pcls(r.pnl or 0)}'>{_rup2(r.pnl or 0, signed=True)}</td>"
        f"<td>{_hesc(r.exit_reason)}</td></tr>"
        for r in rows
    )
    note = (f"Live P&amp;L <b class='{_pcls(total)}'>&#x20B9;{total:+,.0f}</b>"
            + (f" &middot; {n_paper} paper trade(s) excluded from it" if n_paper else ""))

    tiles_html, hm_html, perf_days = _performance_blocks(session)
    review = (
        "<div class='card'><div class='ct'>Performance &mdash; 90 days</div>"
        "<div class='tiles'>" + tiles_html + "</div>"
        "<div id='eq-chart' style='padding:6px 18px 4px'></div>"
        "<div class='hmwrap'><div class='hmlbl'>Daily P&amp;L &middot; last 6 weeks"
        " &middot; rows Mon&rarr;Fri</div>" + hm_html + "</div></div>"
        "<div class='card'><div class='ct'>Strategies &mdash; 90 days"
        f"<span class='ct-note'>scale after {_SCORE_PROVEN_DAYS} live days</span></div>"
        + _scorecard_html(session) + "</div>"
        "<div class='card'><div class='ct'>Activity &mdash; 48h</div>"
        "<div class='fchips'>"
        "<button class='fchip on' data-f='all'>All</button>"
        "<button class='fchip' data-f='alert'>Alerts</button>"
        "<button class='fchip' data-f='order'>Orders</button>"
        "<button class='fchip' data-f='gtt'>GTTs</button>"
        "<button class='fchip' data-f='exit'>Exits</button>"
        "<button class='fchip' data-f='err'>Errors</button>"
        "</div><ul class='feed' id='feed'>" + _activity_feed_html(session) + "</ul></div>"
    )
    html = _book_table(
        "Closed Trades",
        "<th>Closed</th><th>Symbol</th><th class='tr'>P&amp;L</th><th>Reason</th>",
        body, "Nothing closed in this window.", note) + review
    return html, unders, len(rows), perf_days


def _seg_signals(session: Session, days: int, u: str) -> tuple[str, list[str], int]:
    """The raw TradingView webhook log — what the bot was told, before it acted."""
    q = session.query(Alert)
    if days > 0:
        q = q.filter(Alert.received_at >= datetime.now(IST) - timedelta(days=days))
    rows = q.order_by(Alert.received_at.desc()).limit(200).all()
    unders = _book_unders(a.tv_ticker for a in rows)
    if u:
        rows = [a for a in rows if _sym_underlying(a.tv_ticker) == u]
    body = "".join(
        f"<tr><td>{_fts_short(r.received_at)}</td>"
        f"<td class='bsym'>{_hesc(r.tv_ticker)}</td><td>{_hesc(r.action)}</td>"
        f"<td class='fdim'>{_hesc(r.strategy_id)}</td>"
        f"<td><span class='pill {'pg' if r.processed else 'pa'}'>"
        f"{'PROCESSED' if r.processed else 'PENDING'}</span></td></tr>"
        for r in rows
    )
    html = _book_table(
        "Signals",
        "<th>Received</th><th>Ticker</th><th>Action</th><th>Strategy</th><th>State</th>",
        body, "No webhooks in this window.")
    return html, unders, len(rows)


@app.get("/api/inbox")
async def api_inbox(
    _: None = Depends(_auth_guard),
    session: Session = Depends(get_db_session),
) -> JSONResponse:
    """Count and headlines only — the buttons are server-rendered on /control.

    control-live.js polls this for the badge; a decision that arrives between
    page loads has to show up without one, which is the whole point of a queue
    whose rows expire in a minute.
    """
    items = inbox.collect(session)
    return JSONResponse({
        "count": len(items),
        "expiring": sum(1 for d in items if d.expiring),
        "items": [{"key": d.key, "source": d.source, "title": d.title,
                   "expires_in_sec": d.expires_in_sec} for d in items],
    })


@app.get("/api/app/inbox")
async def aegis_inbox(
    _: None = Depends(_auth_guard),
    session: Session = Depends(get_db_session),
) -> JSONResponse:
    """The queue with its answers, for /app to approve or reject in place.

    Separate from /api/inbox on purpose: that one is polled by the badge on
    every page and carries no confirm tokens. This is fetched only by the app
    that renders the buttons, the same thing /control does server-side.
    """
    items = inbox.collect(session)
    return JSONResponse({
        "count": len(items),
        "expiring": sum(1 for d in items if d.expiring),
        "items": [{"key": d.key, "source": d.source, "title": d.title,
                   "expires_in_sec": d.expires_in_sec, "detail": d.detail,
                   "blocked": d.blocked, "paper": d.paper,
                   "approve": _decide_json(d.approve), "reject": _decide_json(d.reject)}
                  for d in items],
    }, headers={"Cache-Control": "no-store"})


def _decide_json(dec: "inbox.Decide") -> dict:
    return {"kind": dec.kind, "url": dec.url, "fields": dict(dec.fields),
            "confirm_first": dec.confirm_first}


@app.get("/book")
async def book_page(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    seg: str = Query(default="positions"),
    days: int = Query(default=1, ge=0),
    u: str = Query(default="", max_length=32),
    show_all: int = Query(default=0, ge=0, le=1),
) -> Response:
    """The whole trade record, in five segments of one page."""
    if seg not in {k for k, _lbl in _BOOK_SEGS}:
        seg = "positions"
    extra: dict[str, object] = {}
    scripts = ""
    unders: list[str] = []
    count = 0

    if seg == "orders":
        cards, unders, count = _seg_orders(session, days, u)
    elif seg == "gtts":
        cards, unders, count = _seg_gtts(session, settings, days, u, show_all)
        extra = {"show_all": show_all}
    elif seg == "closed":
        cards, unders, count, perf_days = _seg_closed(session, days, u)
        scripts = ("<script>" + f"window.__perf={json.dumps({'days': perf_days})};"
                   + "</script>" + assets.script("history-live.js"))
    elif seg == "signals":
        cards, unders, count = _seg_signals(session, days, u)
    else:
        cards = _seg_positions()
        scripts = assets.script("book.js")

    links = "<div class='morelinks'>" + "".join(
        f"<a class='mltile' href='{href}'><b>{label}</b><span>{desc}</span></a>"
        for href, label, desc in _BOOK_LINKS
    ) + "</div>"

    return Response(
        content=_shell("book",
                       _book_bar(seg, days, u, unders, count, **extra)
                       + cards + links + scripts,
                       settings, wide=True, live=True),
        media_type="text/html",
    )


# The pages the Book replaced. They stay reachable — they are in the service
# worker's cached shell and on installed home screens — and answer 302 rather
# than 301 so a later change of address is not cached forever in a browser.

def _book_redirect(seg: str, days: int) -> RedirectResponse:
    return RedirectResponse(_book_url(seg, days, ""), status_code=302)


@app.get("/orders")
async def orders_page(days: int = Query(default=1, ge=0)) -> RedirectResponse:
    return _book_redirect("orders", days)


@app.get("/gtts")
async def gtts_page(days: int = Query(default=2, ge=0)) -> RedirectResponse:
    return _book_redirect("gtts", days)


@app.get("/history")
async def history(days: int = Query(default=1, ge=0)) -> RedirectResponse:
    return _book_redirect("closed", days)


@app.get("/dashboard")
async def dashboard(days: int = Query(default=2, ge=0)) -> RedirectResponse:
    return _book_redirect("signals", days)


def _of_num(v: float) -> str:
    a = abs(v)
    if a >= 1e7:
        return f"{v / 1e7:.2f}Cr"
    if a >= 1e5:
        return f"{v / 1e5:.2f}L"
    if a >= 1000:
        return f"{v / 1000:.1f}K"
    return f"{v:.0f}"


def _orderflow_grid(bars: list[dict], max_rows: int = 34) -> str:
    """Render the footprint as a horizontally scrollable price-aligned grid.

    Rows are shared across every bar so the ladder lines up; when the session
    range needs more rows than fit, adjacent rows are merged rather than
    windowed, so nothing disappears off the top or bottom.
    """
    if not bars:
        return ("<div style='padding:24px 18px;color:var(--ink3);font-size:13px'>"
                "No bars recorded yet. The recorder writes one bar a minute while "
                "the market is open and the WebSocket is connected.</div>")

    row_size = bars[-1]["row_size"] or 0.05
    lo = min(r["row"] for b in bars for r in b["rows"])
    hi = max(r["row"] for b in bars for r in b["rows"])
    span = hi - lo + 1
    group = max(1, -(-span // max_rows))          # ceil division
    n_rows = -(-span // group)

    # bar index -> {display row -> [bid, ask, buy_imb, sell_imb, is_poc]}
    grids: list[dict[int, list]] = []
    for bar in bars:
        g: dict[int, list] = {}
        for r in bar["rows"]:
            d = (r["row"] - lo) // group
            cell = g.setdefault(d, [0.0, 0.0, False, False, False])
            cell[0] += r["bid"]
            cell[1] += r["ask"]
            cell[2] = cell[2] or r["buy_imb"]
            cell[3] = cell[3] or r["sell_imb"]
            cell[4] = cell[4] or r["poc"]
        grids.append(g)

    px_h = 18
    axis = ["<div class='ofax'><div class='ofhd'>&nbsp;</div>"]
    for d in range(n_rows - 1, -1, -1):
        price = (lo + d * group) * row_size
        axis.append(f"<div class='ofpx' style='height:{px_h}px'>{price:g}</div>")
    axis.append("<div class='ofhd'>&Delta;</div></div>")

    cols = []
    for bar, g in zip(bars, grids):
        col = [f"<div class='ofcol'><div class='ofhd'>{bar['ts'].strftime('%H:%M')}</div>"]
        for d in range(n_rows - 1, -1, -1):
            cell = g.get(d)
            if cell is None:
                col.append(f"<div class='ofc e' style='height:{px_h}px'></div>")
                continue
            bid, ask, bi, si, poc = cell
            cls = "ofc" + (" bi" if bi else "") + (" si" if si else "") + (" poc" if poc else "")
            col.append(
                f"<div class='{cls}' style='height:{px_h}px'>"
                f"<span class='l'>{_of_num(bid)}</span>"
                f"<span class='r'>{_of_num(ask)}</span></div>"
            )
        delta = bar["delta"]
        col.append(
            f"<div class='offt' style='color:{'var(--ok)' if delta >= 0 else 'var(--bd)'}'>"
            f"{'+' if delta >= 0 else '−'}{_of_num(abs(delta))}</div></div>"
        )
        cols.append("".join(col))

    return ("<div class='ofwrap'><div class='ofgrid'>"
            + "".join(axis) + "".join(cols) + "</div></div>")


@app.get("/orderflow")
async def orderflow_page(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    symbol: str = Query(default=""),
    bars: int = Query(default=14, ge=1, le=60),
) -> Response:
    """Footprint reconstructed from the live Kite tick stream (app/orderflow.py)."""
    from app.orderflow import load_footprint, session_stats, stacked_levels

    tracked = state.get_orderflow_symbols(settings.ORDERFLOW_SYMBOLS)
    active = (symbol or (tracked[0] if tracked else "NATURALGAS")).upper()
    enabled = state.is_orderflow_enabled(settings.ORDERFLOW_ENABLED)

    rows = load_footprint(
        session, active, limit=bars,
        imbalance_ratio=settings.ORDERFLOW_IMBALANCE_RATIO,
        min_cell_pct=settings.ORDERFLOW_IMBALANCE_MIN_PCT,
    )
    stats = session_stats(session, active)
    levels = stacked_levels(rows, stack_len=settings.ORDERFLOW_STACK_LEN)

    picker = "<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px'>" + "".join(
        f"<a href='/orderflow?symbol={s}&amp;bars={bars}' class='btn "
        f"{'bp' if s == active else 'bm'}' style='text-decoration:none'>{s}</a>"
        for s in (tracked or [active])
    ) + "</div>"

    if not enabled:
        banner = ("<div class='card' style='padding:11px 18px;margin-bottom:12px;"
                  "font-size:12px;color:var(--ink3)'>Recorder is <b>OFF</b> — no new bars "
                  "are being written. Turn it on under Settings &rarr; Recording.</div>")
    else:
        banner = ""

    d = stats["delta"]
    summary = (
        "<div class='ofsum'>"
        f"<span>session &Delta; <b style='color:{'var(--ok)' if d >= 0 else 'var(--bd)'}'>"
        f"{'+' if d >= 0 else '−'}{_of_num(abs(d))}</b></span>"
        f"<span>buy <b>{_of_num(stats['buy'])}</b></span>"
        f"<span>sell <b>{_of_num(stats['sell'])}</b></span>"
        f"<span>bars <b>{stats['bars']}</b></span>"
        + (f"<span>last <b>{stats['last_price']:g}</b></span>" if stats["last_price"] else "")
        + (f"<span>updated <b>{stats['updated'].strftime('%H:%M')}</b></span>"
           if stats["updated"] else "")
        + "</div>"
    )

    lv_html = ""
    if levels:
        lv_html = (
            "<div class='card'><div class='ct'>Stacked imbalances</div>"
            "<table><thead><tr><th>Time</th><th>Side</th><th>Zone</th>"
            "<th class='tr'>Rows</th></tr></thead><tbody>"
            + "".join(
                f"<tr><td>{lv['ts'].strftime('%H:%M')}</td>"
                f"<td class=\"{'ok' if lv['side'] == 'buy' else 'bd'}\">{lv['side'].upper()}</td>"
                f"<td>{lv['low']:g} – {lv['high']:g}</td>"
                f"<td class='tr'>{lv['rows']}</td></tr>"
                for lv in reversed(levels[-12:])
            )
            + "</tbody></table></div>"
        )

    legend = (
        "<div style='padding:0 18px 14px;font-size:11px;color:var(--ink3);line-height:1.6'>"
        "Each cell is <span style='color:var(--bd)'>bid</span> &times; "
        "<span style='color:var(--ok)'>ask</span> — volume that hit the bid vs lifted "
        "the ask, classified by comparing each print against the live book. "
        "Green/red tint = 3&times; diagonal imbalance, amber outline = bar POC."
        "</div>"
    )

    content = (
        assets.stylesheet("orderflow.css")
        + picker + banner
        + "<div class='card'><div class='ct'>Footprint &mdash; " + active
        + f" &middot; {settings.ORDERFLOW_BAR_SECONDS}s bars</div>"
        + summary + _orderflow_grid(rows) + legend + "</div>"
        + lv_html
    )
    return Response(
        content=_shell("book", content, settings, wide=True, refresh=True),
        media_type="text/html",
    )


def _iv_rank_key(row: dict, sort: str) -> float:
    """Sort key. Rows without the sorted metric fall to the bottom, never the top —
    a null must not read as 'most extreme'."""
    if sort == "iv":
        v = row.get("atm_iv_pct")
    elif sort == "percentile":
        v = row.get("iv_percentile")
    else:
        v = row.get("iv_hv_ratio")
    return v if v is not None else float("-inf")


@app.get("/iv")
async def iv_screen_page(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    sort: str = Query(default="ratio"),
    show_skipped: int = Query(default=0, ge=0, le=1),
    limit: int = Query(default=60, ge=10, le=250),
) -> Response:
    """F&O ATM implied vol ranked against realised vol (app/iv_scanner.py)."""
    from app.iv_scanner import latest_scan

    enabled = state.is_iv_scanner_enabled(settings.IV_SCANNER_ENABLED)
    at, rows = latest_scan(session)

    usable = [r for r in rows if not r["skipped_reason"]]
    skipped = [r for r in rows if r["skipped_reason"]]
    shown = sorted(usable, key=lambda r: _iv_rank_key(r, sort), reverse=True)[:limit]

    if not enabled:
        banner = ("<div class='card' style='padding:11px 18px;margin-bottom:12px;"
                  "font-size:12px;color:var(--ink3)'>Screener is <b>OFF</b> — no new scans "
                  "are being written. Turn it on under Settings &rarr; Background Jobs.</div>")
    elif not rows:
        banner = ("<div class='card' style='padding:11px 18px;margin-bottom:12px;"
                  "font-size:12px;color:var(--ink3)'>No scan recorded yet — the first one "
                  "lands within 5 minutes of market open.</div>")
    else:
        banner = ""

    have_pct = sum(1 for r in usable if r["iv_percentile"] is not None)
    if not have_pct and usable:
        banner += (
            "<div class='card' style='padding:11px 18px;margin-bottom:12px;font-size:12px;"
            "color:var(--ink3)'>IV percentile needs "
            f"{settings.IV_SCANNER_PERCENTILE_MIN_SESSIONS} sessions of history and is still "
            "filling in — rank by <b>IV/HV</b> until then. A high ratio means options are "
            "pricing more movement than the stock has actually delivered.</div>"
        )

    picker = "<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px'>" + "".join(
        f"<a href='/iv?sort={key}&amp;show_skipped={show_skipped}&amp;limit={limit}' "
        f"class='btn {'bp' if sort == key else 'bm'}' style='text-decoration:none'>{label}</a>"
        for key, label in (("ratio", "IV / HV"), ("iv", "Raw IV"), ("percentile", "IV %ile"))
    ) + (
        f"<a href='/iv?sort={sort}&amp;show_skipped={0 if show_skipped else 1}&amp;limit={limit}' "
        f"class='btn {'bp' if show_skipped else 'bm'}' style='text-decoration:none'>"
        f"Illiquid ({len(skipped)})</a>"
    ) + "</div>"

    summary = (
        "<div class='ofsum'>"
        f"<span>scanned <b>{len(rows)}</b></span>"
        f"<span>usable <b>{len(usable)}</b></span>"
        f"<span>illiquid <b>{len(skipped)}</b></span>"
        + (f"<span>updated <b>{at.astimezone(IST).strftime('%H:%M')}</b></span>" if at else "")
        + "</div>"
    )

    def _f(v: float | None, suffix: str = "", dp: int = 1) -> str:
        return "—" if v is None else f"{v:.{dp}f}{suffix}"

    body_rows = "".join(
        "<tr>"
        f"<td><b>{r['underlying']}</b></td>"
        f"<td class='tr'>{_f(r['atm_iv_pct'], '%')}</td>"
        f"<td class='tr'>{_f(r['hv20_pct'], '%')}</td>"
        f"<td class='tr'><b class=\"{'ok' if (r['iv_hv_ratio'] or 0) >= settings.IV_SCANNER_ALERT_IV_HV else ''}\">"
        f"{_f(r['iv_hv_ratio'], 'x', 2)}</b></td>"
        f"<td class='tr'>{_f(r['iv_percentile'], '', 0)}</td>"
        f"<td class='tr'>{_f(r['spread_pct'], '%')}</td>"
        f"<td class='tr'>{('%g' % r['atm_strike']) if r['atm_strike'] else '—'}</td>"
        f"<td class='tr'>{r['expiry'].strftime('%d %b') if r['expiry'] else '—'}</td>"
        "</tr>"
        for r in shown
    )

    table = (
        "<div class='card'><div class='ct'>Ranked by "
        + {"ratio": "IV / HV20", "iv": "raw IV", "percentile": "IV percentile"}.get(sort, "IV / HV20")
        + "</div>" + summary
        + "<table><thead><tr><th>Symbol</th><th class='tr'>ATM IV</th>"
        "<th class='tr'>HV20</th><th class='tr'>IV/HV</th><th class='tr'>%ile</th>"
        "<th class='tr'>Spread</th><th class='tr'>Strike</th><th class='tr'>Expiry</th>"
        "</tr></thead><tbody>" + (body_rows or "<tr><td colspan='8'>No usable rows.</td></tr>")
        + "</tbody></table>"
        "<div style='padding:0 18px 14px;font-size:11px;color:var(--ink3);line-height:1.6'>"
        "IV is solved from the ATM call and put <b>mid</b> price against the front-month "
        "<b>future</b> (Black-76). HV20 is 20-day close-to-close realised vol, annualised. "
        "<b>IV/HV above 1 means options are pricing more movement than the stock has "
        "delivered</b> — the usual short-premium screen. Raw IV alone is not comparable "
        "across names."
        "</div></div>"
    )

    skipped_html = ""
    if show_skipped and skipped:
        skipped_html = (
            "<div class='card'><div class='ct'>Excluded &mdash; not tradeable</div>"
            "<table><thead><tr><th>Symbol</th><th class='tr'>ATM IV</th>"
            "<th class='tr'>Spread</th><th class='tr'>Min OI</th><th>Reason</th>"
            "</tr></thead><tbody>"
            + "".join(
                f"<tr><td>{r['underlying']}</td>"
                f"<td class='tr'>{_f(r['atm_iv_pct'], '%')}</td>"
                f"<td class='tr'>{_f(r['spread_pct'], '%')}</td>"
                f"<td class='tr'>{r['min_oi'] if r['min_oi'] is not None else '—'}</td>"
                f"<td class='bd'>{r['skipped_reason']}</td></tr>"
                for r in sorted(skipped, key=lambda x: x["underlying"])
            )
            + "</tbody></table>"
            "<div style='padding:0 18px 14px;font-size:11px;color:var(--ink3);line-height:1.6'>"
            "These are held back on purpose. A wide or one-sided book still produces an IV "
            "number, but it is an artifact of illiquidity rather than a real vol signal — and "
            "it would otherwise sort straight to the top of a high-IV screen."
            "</div></div>"
        )

    content = assets.stylesheet("orderflow.css") + picker + banner + table + skipped_html
    return Response(
        content=_shell("book", content, settings, wide=True, refresh=True),
        media_type="text/html",
    )


@app.get("/api/orderflow/{underlying}")
async def orderflow_api(
    underlying: str,
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    bars: int = Query(default=14, ge=1, le=120),
) -> dict:
    """JSON footprint — same shape the page renders, for charts or export."""
    from app.orderflow import load_footprint, session_stats

    rows = load_footprint(
        session, underlying, limit=bars,
        imbalance_ratio=settings.ORDERFLOW_IMBALANCE_RATIO,
        min_cell_pct=settings.ORDERFLOW_IMBALANCE_MIN_PCT,
    )
    stats = session_stats(session, underlying)
    return {
        "underlying": underlying.upper(),
        "enabled": state.is_orderflow_enabled(settings.ORDERFLOW_ENABLED),
        "bar_seconds": settings.ORDERFLOW_BAR_SECONDS,
        "session": {
            "bars": stats["bars"], "buy": stats["buy"], "sell": stats["sell"],
            "delta": stats["delta"], "cvd": stats["cvd"],
            "last_price": stats["last_price"],
            "updated": stats["updated"].isoformat() if stats["updated"] else None,
        },
        "bars": [
            {**b, "ts": b["ts"].isoformat()}
            for b in rows
        ],
    }


# ── /control ad-hoc IV probe — any F&O symbol on demand ──────────────────────
# See app/iv_adhoc.py for the fetch/solve/plot pipeline and cache/concurrency
# model. Rendered on the /control Markets tab.

@app.post("/control/iv-adhoc/fetch")
async def iv_adhoc_fetch(
    _: None = Depends(_auth_guard),
    symbol: str = Form(...),
    days: int = Form(default=30),
    strikes: int = Form(default=5),
) -> Response:
    from app.iv_adhoc import start_job
    try:
        job = start_job(symbol, days=days, strikes_half=strikes)
    except ValueError as exc:
        return Response(
            status_code=302,
            headers={"Location": f"/control?adhoc_err={str(exc)[:80]}#markets"},
        )
    return Response(
        status_code=302,
        headers={"Location": f"/control?adhoc={job.key}#markets"},
    )


@app.get("/control/iv-adhoc/status.json")
async def iv_adhoc_status(
    key: str = Query(...),
    _: None = Depends(_auth_guard),
) -> JSONResponse:
    from app.iv_adhoc import get_job
    job = get_job(key)
    if not job:
        return JSONResponse({"error": "job not found"}, status_code=404)
    return JSONResponse(job.public())


@app.get("/control/iv-adhoc/plot.png")
async def iv_adhoc_plot(
    key: str = Query(...),
    _: None = Depends(_auth_guard),
) -> Response:
    from app.iv_adhoc import get_job
    job = get_job(key)
    if not job or not job.png_path or not job.png_path.exists():
        raise HTTPException(status_code=404, detail="plot not ready")
    return FileResponse(job.png_path, media_type="image/png",
                        headers={"Cache-Control": "private, max-age=1800"})


@app.get("/control/iv-adhoc/data.csv")
async def iv_adhoc_csv(
    key: str = Query(...),
    _: None = Depends(_auth_guard),
) -> Response:
    from app.iv_adhoc import get_job
    job = get_job(key)
    if not job or not job.csv_path or not job.csv_path.exists():
        raise HTTPException(status_code=404, detail="csv not ready")
    return FileResponse(job.csv_path, media_type="text/csv",
                        filename=job.csv_path.name)

@app.get("/status")
async def status_page(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Legacy status page — redirects to /control."""
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/trade-mode/toggle")
async def toggle_trade_mode(
    _: None = Depends(_auth_guard),
) -> Response:
    new_mode = state.toggle_trade_mode()
    log.info("Trade mode toggled to %s", new_mode)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/stock-mode/toggle")
async def toggle_stock_mode(
    _: None = Depends(_auth_guard),
) -> Response:
    new_mode = state.toggle_stock_mode()
    log.info("Stock mode toggled to %s", new_mode)
    return Response(status_code=302, headers={"Location": "/control"})


# ── /control — unified dashboard ──────────────────────────────────────────────


def _todays_schedule(settings: Settings) -> tuple[str, str]:
    """Render today's automated-job rail for /control.

    Returns (rail_html, next_label) where next_label describes the first
    upcoming enabled job ("NATURALGAS straddle ×1 in 41m") or "" if none left.
    """
    entries, next_label, weekend_day = _schedule_entries(settings)
    rows: list[str] = []
    for e in entries:
        cls, status = {"off": ("r-off", "off"), "done": ("r-done", "&#x2713;"),
                       "next": ("r-next", "&#x25CF; next")}.get(e["status"], ("", "&ndash;"))
        note_html = f" <span style='color:#AEAEB2'>&middot; {e['note']}</span>" if e["note"] else ""
        rows.append(
            f"<li class='{cls}' data-t='{e['t']}' data-en='{1 if e['enabled'] else 0}'>"
            f"<span class='rt'>{e['hhmm']}</span>"
            f"<span class='re'>{e['label']}{note_html}</span>"
            f"<span class='rs'>{status}</span></li>"
        )
    weekend = (
        "<li><span class='rt'></span><span class='re' style='color:#C93400'>"
        "Weekend &mdash; markets closed; cron jobs idle</span><span class='rs'></span></li>"
        if weekend_day else ""
    )
    return "<ul class='rail'>" + weekend + "".join(rows) + "</ul>", next_label


def _schedule_entries(settings: Settings) -> tuple[list[dict], str, bool]:
    """Today's automated jobs, in time order, each with its status
    (off / done / next / later). Labels and notes are HTML fragments.
    Returns (entries, next_label, is_weekend)."""
    from app import switches as _sw
    from app.window_straddle import WINDOW_STRADDLE_CFG

    now = datetime.now(IST)
    today_wd = now.weekday()

    items: list[tuple[int, str, str, bool, str]] = []

    def add(hhmm: str, label: str, enabled: bool = True, note: str = "") -> None:
        try:
            h, m = str(hhmm).split(":")
            t = int(h) * 60 + int(m)
        except (ValueError, AttributeError):
            return
        items.append((t, f"{int(h):02d}:{int(m):02d}", label, enabled, note))

    add(settings.KITE_AUTO_LOGIN_TIME, "Kite auto-login", settings.PYOTP_AUTO_LOGIN)
    add(f"{settings.SCHEDULER_HOUR_IST:02d}:{settings.SCHEDULER_MINUTE_IST:02d}", "Session check")
    add("08:30", "Instrument refresh")
    ws_on = state.is_window_straddle_enabled()
    for und, cfg in WINDOW_STRADDLE_CFG.items():
        for entry_hhmm, exit_hhmm, allowed_days in cfg["windows"]:
            if today_wd in allowed_days:
                add(entry_hhmm, f"{und} window straddle &times;{cfg['qty']}", ws_on)
                add(exit_hhmm, f"{und} window straddle exit", ws_on)
    add(settings.EXPIRY_DAY_SQUAREOFF_TIME, "Expiry-day squareoff", True, "expiry days only")
    add(settings.NSE_SQUAREOFF_TIME, "NSE EOD squareoff")
    if settings.STRADDLE_DEFENSE_PREHEDGE_TIME:
        add(settings.STRADDLE_DEFENSE_PREHEDGE_TIME, "Straddle-defense pre-hedge window",
            state.is_straddle_defense_enabled(settings.STRADDLE_DEFENSE_ENABLED), "reminder")
    # Registry, not .env: the rail used to greyed-out the 22:05 straddle all
    # evening after the switch had turned it on for the night.
    sched_on = _sw.is_on("scheduled_straddle", settings)
    add(settings.NG_STRADDLE_TIME,
        f"NATURALGAS straddle &times;{settings.NG_STRADDLE_QTY}", sched_on,
        f"ADX&lt;{settings.NG_STRADDLE_ADX_THRESHOLD:g} gate")
    add(settings.STRADDLE_SQUAREOFF_TIME, "Sched. straddle squareoff", sched_on)
    add(settings.MCX_SQUAREOFF_TIME, "MCX EOD squareoff")

    items.sort(key=lambda it: (it[0], it[2]))
    now_m = now.hour * 60 + now.minute

    entries: list[dict] = []
    next_label = ""
    for t, hhmm, label, enabled, note in items:
        if not enabled:
            status = "off"
        elif t <= now_m:
            status = "done"
        elif not next_label:
            status = "next"
            dt_min = t - now_m
            plain = label.replace("&times;", "×")
            next_label = (f"{plain} in {dt_min // 60}h {dt_min % 60:02d}m"
                          if dt_min >= 60 else f"{plain} in {dt_min}m")
        else:
            status = "later"
        entries.append({"t": t, "hhmm": hhmm, "label": label, "enabled": enabled,
                        "note": note, "status": status})
    return entries, next_label, today_wd >= 5


def _switch_rows(settings: Settings, extras: dict[str, str] | None = None) -> str:
    """Every switch on the page, grouped, generated from `app/switches.py`.

    One row shape for all fifteen: name, state pill, live subtitle, action
    button. The rows that used to be written by hand drifted apart — some said
    RUNNING/STOPPED, others ON/OFF, three carried a subtitle quoting a trigger
    the engine had stopped using. Generating them means a new engine is one
    registry entry and no markup.

    `extras` injects per-switch controls that are not on/off — the defense mode
    button, the scrip chip pickers — keyed by switch key, rendered beside the
    action button. Keeping them out of the registry keeps HTML out of it.

    A switch carrying `tunables_slug` gets that engine's thresholds as a drawer
    directly beneath its row. They used to live in a separate "Rebalance
    Triggers" section further down the tab, so every hedge was listed twice and
    the two lists had to be matched up by eye.
    """
    from app import switches as _sw

    extras = extras or {}
    states = {s["key"]: s for s in _sw.all_states(settings)}
    out: list[str] = []

    for gkey, gtitle in _sw.GROUPS:
        rows: list[str] = []
        for sw in _sw.SWITCHES:
            if sw.group != gkey:
                continue
            st = states[sw.key]
            on = st["on"]
            pill = "pg" if on else ("pr" if sw.danger else "pm")
            # Danger switches say Start/Stop — they run something. The rest say
            # Enable/Disable, because nothing starts ticking when you tap them.
            action = ("Stop" if on else "Start") if sw.danger else ("Disable" if on else "Enable")
            btn_cls = ("br2" if on else "bg2") if sw.danger else ("ba" if on else "bg2")
            dbl = (" <span class='pill pa'>DOUBLE-HEDGING</span>"
                   if st["conflicts"] else "")
            warn = (
                "<br><b>both engines on &mdash; same book hedged twice, "
                "no shared state</b>" if st["conflicts"] else ""
            )
            ovr = (" <span style='color:#f0a500;font-size:.72em'>(overridden)</span>"
                   if st["overridden"] else "")
            rows.append(
                f"<div class='mdr' data-switch='{sw.key}'><div class='mdl'>{sw.label}"
                f"&ensp;<span class='pill {pill}' data-sw-pill>{st['word']}</span>{dbl}{ovr}"
                f"<span style='font-size:.70em;color:var(--ink3)' data-sw-sub>"
                f"&ensp;{st['subtitle']}{warn}</span></div>"
                "<div style='display:flex;gap:6px'>"
                + extras.get(sw.key, "")
                + f"<form method='post' action='/api/switch/{sw.key}' "
                  "class='swform' style='margin:0'>"
                  f"<input type='hidden' name='on' value='{'false' if on else 'true'}'>"
                  f"<button class='btn {btn_cls}' type='submit' data-sw-btn>{action}</button>"
                  "</form></div></div>"
            )
            if sw.tunables_slug:
                rows.append(_tunable_drawer(settings, sw.tunables_slug))
        if rows:
            note = _sw.GROUP_NOTES.get(gkey, "")
            out.append(
                f"<div class='card'><div class='ct'>{gtitle}</div>"
                + (f"<div class='cnote'>{note}</div>" if note else "")
                + "".join(rows) + "</div>"
            )
    return "".join(out)




def _engine_extras(settings: Settings) -> dict[str, str]:
    """Row extras for the engines that are more than on/off.

    GOLDM's two fallback tiers and the fast-move guards' Mode / Reset buttons
    are not switches of their own: each refines the engine whose row they sit
    on, so they ride along as extras instead of becoming rows.
    """
    # T2 = BUY-option rung, T3 = FUT rung — the engine's ladder order.
    t2 = state.is_goldm_hedge_fallback_buyopt_enabled(settings.GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED)
    t3 = state.is_goldm_hedge_fallback_fut_enabled(settings.GOLDM_HEDGE_FALLBACK_FUT_ENABLED)

    def _post(action: str, label: str, cls: str = "bn") -> str:
        return (f"<form method='post' action='{action}' style='margin:0'>"
                f"<button class='btn {cls}' type='submit'>{label}</button></form>")

    return {
        "goldm_hedge": (
            _post("/control/goldm-hedge/fallback-buyopt/toggle",
                  "T2 off" if t2 else "T2 on", "bg2" if t2 else "ba")
            + _post("/control/goldm-hedge/fallback-fut/toggle",
                    "T3 off" if t3 else "T3 on", "bg2" if t3 else "ba")
        ),
        "silverm_fastmove": (_post("/control/silverm-fastmove/mode", "Mode")
                             + _post("/control/silverm-fastmove/reset", "Reset")),
        "goldm_fastmove": (_post("/control/goldm-fastmove/mode", "Mode")
                           + _post("/control/goldm-fastmove/reset", "Reset")),
    }


def _fair_exec_card(settings: Settings) -> str:
    """Fair-price execution: read-only, because its live gate is env-only
    (FAIR_EXEC_LIVE_ENABLED, like STRADDLE_DEFENSE_AUTO_EXECUTE)."""
    live = bool(settings.FAIR_EXEC_LIVE_ENABLED)
    return (
        "<div class='card'><div class='ct'>Execution</div>"
        f"<div class='mdr'><div class='mdl'>Fair-price orders&ensp;"
        f"<span class='pill {'pg' if live else 'pr'}'>{'LIVE' if live else 'OFF'}</span>"
        f"<span style='font-size:.70em;color:var(--ink3)'>&ensp;/payoff &rarr; What-if &rarr; "
        f"Place at fair &middot; sells fair &rarr; fair &minus;{settings.FAIR_BAND_PCT:g}%, buys up to "
        f"+{settings.FAIR_BAND_PCT:g}% &middot; {settings.FAIR_EXEC_MAX_REPRICES} re-prices / "
        f"{settings.FAIR_EXEC_REPRICE_SEC:g}s, then cancel &middot; set in .env "
        "(FAIR_EXEC_LIVE_ENABLED)</span></div>"
        "<a href='/payoff' class='btn bn' style='text-decoration:none'>Open</a></div></div>"
    )


def _tunable_drawer(settings: Settings, slug: str) -> str:
    """One hedge engine's rebalance thresholds, as a drawer under its own row.

    Every row is `<label> <input> <unit>` in the same `pr2`/`pl`/`pi`/`pu` shape
    as the Risk Parameters drawer, so the mobile sizing (44px rows, 16px inputs —
    anything smaller makes iOS zoom on focus) comes for free.

    The units are the point of showing them: NG's band is mmBtu, crude's is
    barrels, silver's residual is kg and the F-move triggers are rupees. They are
    not interchangeable, and a card that showed bare numbers would invite typing
    crude's ₹300 into NG's band.
    """
    from app import hedge_tunables

    eng = hedge_tunables.get_engine(slug)
    if eng is None:                       # registry drift — better blank than a 500
        log.warning("[control] switch points at unknown tunables engine %r", slug)
        return ""

    def _fmt(t: Any, v: float) -> str:
        """Rupees read as a prefix (₹300, ₹3,000/kg); every other unit suffixes."""
        if t.unit.startswith("&#8377;"):
            return f"&#8377;{v:,.0f}{t.unit[len('&#8377;'):]}"
        if t.unit == "&times;":
            return f"{v:g}&times;"
        return f"{v:g} {t.unit}"

    vals = hedge_tunables.all_effective(settings, eng.slug)
    n_ovr = sum(1 for t in eng.tunables if hedge_tunables.is_overridden(eng.slug, t.key))

    rows: list[str] = []
    for t in eng.tunables:
        val = vals[t.key]
        shown = f"{val:d}" if t.kind == "int" else f"{val:g}"
        mark = (
            " <span style='color:#f0a500;font-size:.72em'>(overridden)</span>"
            if hedge_tunables.is_overridden(eng.slug, t.key) else ""
        )
        note = (
            f"<div style='font-size:.68em;color:var(--ink3);line-height:1.3'>{t.note}</div>"
            if t.note else ""
        )
        rows.append(
            f"<div class='pr2'><div class='pl'>{t.label}{mark}{note}</div>"
            f"<input class='pi' type='number' name='{t.key}' value='{shown}' "
            f"min='{t.lo:g}' max='{t.hi:g}' step='{t.step:g}'>"
            f"<div class='pu'>{t.unit}</div></div>"
        )

    # Summary line: the first two knobs are the ones that decide when a
    # rebalance fires, so the drawer answers "what is this hedging on?" while
    # collapsed — the row above it has already said whether it runs at all.
    summary = " &middot; ".join(
        f"{t.label.lower()} <b>{_fmt(t, vals[t.key])}</b>"
        for t in eng.tunables[:2]
    )

    return (
        f"<details class='cfgd tuned' data-tunables='{eng.slug}'><summary>"
        + "<div class='tuned-h'>Rebalance triggers"
        + (f"<span class='pill pa' style='margin-left:8px'>{n_ovr} overridden</span>"
           if n_ovr else "")
        + "</div>"
        + f"<div class='cfg-sum'>{summary} &middot; tap to edit</div>"
        + f"<div class='cfg-sum tuned-sub'>{eng.subtitle}</div>"
        + "</summary>"
        + f"<form method='post' action='/control/hedge/{eng.slug}'>"
        + "".join(rows)
        + "<div style='display:flex;gap:8px;padding:12px 18px 16px'>"
        + "<button class='btn bp' type='submit' style='flex:1'>Apply</button>"
        + "<button class='btn bm' type='submit' name='reset' value='1' style='flex:1'>Reset to .env</button>"
        + "</div></form></details>"
    )


@app.get("/control")
async def control_page(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    adhoc: str | None = Query(default=None),
    adhoc_err: str | None = Query(default=None),
) -> Response:
    # ── live state ────────────────────────────────────────────────────────────
    trade_mode = state.get_trade_mode()
    stock_mode = state.get_stock_mode()
    paper = _dry_run(settings)
    estop = state.is_emergency_stop()
    overrides = state.get_all_overrides()

    eff_max_lots        = state.get_max_lots(settings.MAX_LOTS_PER_TRADE)
    eff_max_loss        = state.get_max_daily_loss(settings.MAX_DAILY_LOSS_ABS)
    eff_sl_pct          = state.get_sl_pct(settings.SL_PREMIUM_PCT)
    eff_rr              = state.get_rr_ratio(settings.RR_RATIO)
    eff_profit_target   = state.get_daily_profit_target(settings.DAILY_PROFIT_TARGET)
    eff_sell_ppt        = state.get_sell_options_profit_pct(settings.SELL_OPTIONS_PROFIT_PCT)
    eff_entry_start     = state.get_entry_window_start(settings.ENTRY_WINDOW_START)
    eff_entry_end       = state.get_entry_window_end(settings.ENTRY_WINDOW_END)
    eff_no_expiry       = state.get_no_entry_on_expiry_day(settings.NO_ENTRY_ON_EXPIRY_DAY)
    eff_max_trades      = state.get_max_trades_per_day(settings.MAX_TRADES_PER_DAY)
    eff_max_positions   = state.get_max_open_positions(settings.MAX_OPEN_POSITIONS)
    eff_capital         = state.get_capital_per_trade(settings.CAPITAL_PER_TRADE)
    eff_consec_limit    = state.get_consecutive_losses_limit(settings.CONSECUTIVE_LOSSES_LIMIT)

    # ── today's risk summary (scoped to the active paper/live mode) ───────────
    today_loss = _realised_loss_today(session, paper=paper)
    trades_today = _trades_today_count(session, paper=paper)
    consec = _consecutive_losses(session, paper=paper)
    open_pos = _open_position_count(session, paper=paper)
    loss_pct = (today_loss / eff_max_loss * 100) if eff_max_loss > 0 else 0

    # ── meter helpers ─────────────────────────────────────────────────────────
    def _bar(pct: float) -> tuple[str, str]:
        if pct >= 100:
            return "bbd", "bd"
        if pct >= 60:
            return "bwn", "wn"
        return "bok", "ok"

    loss_pct_c = min(loss_pct, 100)
    loss_bar, loss_vc = _bar(loss_pct)

    trades_pct = (trades_today / eff_max_trades * 100) if eff_max_trades else 0
    trades_bar, trades_vc = _bar(trades_pct)

    pos_pct = (open_pos / eff_max_positions * 100) if eff_max_positions else 0
    pos_bar, pos_vc = _bar(pos_pct)

    consec_pct = (consec / eff_consec_limit * 100) if eff_consec_limit else 0
    consec_bar, consec_vc = _bar(consec_pct)

    # ── badges / buttons ──────────────────────────────────────────────────────
    eff_adx_threshold = state.get_adx_threshold(settings.ADX_THRESHOLD)
    mode_pill    = "pg" if trade_mode == "BUY_OPTIONS" else ("pr" if trade_mode == "SELL_OPTIONS" else "pa")
    mode_display = trade_mode.replace("_", " ")
    stock_pill    = "pa" if stock_mode == "EQUITY" else "pp"
    stock_display = "EQUITY (CNC)" if stock_mode == "EQUITY" else "F&amp;O OPTIONS"
    paper_pill   = "pa" if paper else "pp"
    paper_label  = "PAPER MODE" if paper else "LIVE TRADING"
    paper_lbl    = "Go LIVE" if paper else "Go PAPER"
    paper_cls    = "bg2" if paper else "ba"
    ema_active    = state.get_ema_analyzer_underlyings(settings.EMA_ANALYZER_UNDERLYINGS)
    ema_active_label = ", ".join(ema_active) if ema_active else "none selected"
    ema_chips = "".join(
        "<form method='post' action='/control/ema-analyzer/underlyings' "
        "style='margin:0;display:inline-block'>"
        f"<input type='hidden' name='symbol' value='{_sym}'>"
        f"<button class='btn {'ba' if _sym in ema_active else 'bg2'}' type='submit' "
        "style='padding:8px 12px;font-size:.78em;min-height:44px'>"
        f"{'✓ ' if _sym in ema_active else ''}{_sym}</button></form>"
        for _sym in settings.EMA_ANALYZER_ALLOWED_UNDERLYINGS
    )

    of_active     = state.get_orderflow_symbols(settings.ORDERFLOW_SYMBOLS)
    of_chips = "".join(
        "<form method='post' action='/control/orderflow/symbols' "
        "style='margin:0;display:inline-block'>"
        f"<input type='hidden' name='symbol' value='{_sym}'>"
        f"<button class='btn {'ba' if _sym in of_active else 'bg2'}' type='submit' "
        "style='padding:8px 12px;font-size:.78em;min-height:44px'>"
        f"{'✓ ' if _sym in of_active else ''}{_sym}</button></form>"
        for _sym in settings.ORDERFLOW_ALLOWED_SYMBOLS
    )

    def src(key: str) -> str:
        return (
            " <span style='color:#f0a500;font-size:.72em'>(overridden)</span>"
            if overrides.get(key) is not None else ""
        )

    def src_val(key: str, val: object, default: object) -> str:
        return (
            " <span style='color:#f0a500;font-size:.72em'>(overridden)</span>"
            if val != default else ""
        )

    # ── Kite session status ───────────────────────────────────────────────────
    try:
        token_info = get_session_manager().get_token_info()
        sess_valid = token_info["is_valid"]
        sess_age   = token_info.get("age_hours")
        sess_reason = token_info.get("reason") or ""
    except Exception:
        sess_valid = False
        sess_age   = None
        sess_reason = "unavailable"

    checked_at = get_last_checked_at()
    checked_str = (
        "Checked " + checked_at.astimezone(IST).strftime("%H:%M") if checked_at else "Not checked yet"
    )
    if sess_valid:
        sess_pill  = "pg"
        sess_label = f"Valid&ensp;({sess_age:.1f}h old)" if sess_age is not None else "Valid"
    else:
        sess_pill  = "pr"
        sess_label = f"Invalid &mdash; {sess_reason}" if sess_reason else "Invalid"

    # ── today hero + schedule ─────────────────────────────────────────────────
    def inr(v: float) -> str:
        sign = "+" if v > 0 else ("&minus;" if v < 0 else "")
        return f"{sign}&#8377;{abs(v):,.0f}"

    realized = _realised_pnl_today(session, paper=paper)
    realized_cls = "ok" if realized > 0 else ("bd" if realized < 0 else "")
    loss_headroom = max(eff_max_loss - today_loss, 0)
    rail_html, next_label = _todays_schedule(settings)
    snaps = _today_snapshots(session)

    n_ovr = _override_count(overrides)

    sd_enabled = state.is_straddle_defense_enabled(settings.STRADDLE_DEFENSE_ENABLED)

    # ── straddle defense card ────────────────────────────────────────────────
    sd_trigger = settings.STRADDLE_DEFENSE_DRAWDOWN_TRIGGER
    sd_mode_cfg = state.get_straddle_defense_mode(settings.STRADDLE_DEFENSE_MODE)
    from app.straddle_defense import effective_mode as _sd_eff_mode
    sd_mode = _sd_eff_mode(settings)
    sd_mode_label = (f"{sd_mode_cfg} (unarmed &rarr; SEMI_AUTO)"
                     if sd_mode_cfg == "AUTO" and sd_mode != "AUTO" else sd_mode)
    # two-tap: first click flips the button to "Confirm?", second submits
    _tt = ("onclick=\"if(this.dataset.c!=='1'){this.dataset.c='1';var b=this;"
           "b.dataset.l=b.textContent;b.textContent='Confirm?';"
           "setTimeout(function(){b.dataset.c='';b.textContent=b.dataset.l;},4000);"
           "return false}\"")
    sd_rows: list = []
    if sd_enabled:
        try:
            from app.straddle_defense import current_status as _sd_status
            sd_rows = _sd_status(session, settings)
        except Exception as exc:
            log.warning("straddle-defense status unavailable: %s", exc)
    if not sd_enabled:
        sd_body = ("<div style='padding:13px 16px;font-size:.78em;color:#8E8E93'>"
                   "Monitor stopped &mdash; start it under Settings &rarr; Protection.</div>")
    elif not sd_rows:
        sd_body = ("<div style='padding:13px 16px;font-size:.78em;color:#8E8E93'>"
                   "Watching &mdash; no short straddles tracked today yet.</div>")
    else:
        sd_parts = []
        for r in sd_rows:
            dd = r["drawdown"] or 0.0
            sd_pct = min(dd / sd_trigger * 100, 100) if sd_trigger else 0
            sd_bar, sd_vc = _bar(sd_pct)
            iv_txt = f"{r['iv_pct']:.1f}%" if r["iv_pct"] is not None else "&mdash;"
            arrow = " &#9650; rising" if r["iv_rising"] else ""
            upd = r["at"].astimezone(IST).strftime("%H:%M") if r["at"].tzinfo else r["at"].strftime("%H:%M")
            sd_parts.append(
                f"<div class='mr'><div class='ml'>{r['underlying']}</div>"
                f"<div class='mw'><div class='mb {sd_bar}' style='width:{sd_pct:.0f}%'></div></div>"
                f"<div class='mv {sd_vc}'>&minus;&#8377;{dd:,.0f}&thinsp;/&thinsp;&#8377;{sd_trigger:,.0f}</div></div>"
                f"<div style='padding:0 16px 9px;font-size:.7em;color:#8E8E93'>"
                f"MTM {inr(r['mtm']) if r['mtm'] is not None else '&mdash;'}"
                f" &middot; peak {inr(r['peak']) if r['peak'] is not None else '&mdash;'}"
                f" &middot; IV {iv_txt}{arrow}"
                f" &middot; alerts {r['alerts']}/{settings.STRADDLE_DEFENSE_MAX_ALERTS_PER_DAY}"
                f" &middot; {upd}</div>"
            )
            h = r.get("hedge")
            if h is not None and h["status"] == "ACTIVE":
                cost = h["entry_cost"] if h["entry_cost"] is not None else h["est_cost"]
                sd_parts.append(
                    "<div class='mdr' style='background:var(--gain-soft)'>"
                    f"<div class='mdl'><span class='pill pg'>HEDGED</span>"
                    f"<span style='font-size:.72em;color:var(--ink2)'>&ensp;{h['ce_symbol']} + "
                    f"{h['pe_symbol']} qty {h['quantity']} &middot; cost &#8377;{cost:,.0f}"
                    f"{' &middot; paper' if h['dry_run'] else ''}</span></div>"
                    "<form method='post' action='/control/straddle-defense/unwind' style='margin:0'>"
                    f"<input type='hidden' name='action_id' value='{h['id']}'>"
                    f"<button class='btn br2' type='submit' {_tt}>Unwind</button></form></div>"
                )
            elif h is not None and h["status"] == "PROPOSED":
                exp = (h["expires_at"].astimezone(IST).strftime("%H:%M")
                       if h["expires_at"] is not None and h["expires_at"].tzinfo
                       else (h["expires_at"].strftime("%H:%M") if h["expires_at"] else "?"))
                # Stated here, answered in the Inbox — one Approve button in the
                # app, at the top of the same panel this card sits on.
                sd_parts.append(
                    "<div class='mdr' style='background:var(--warn-soft)'>"
                    f"<div class='mdl'><span class='pill pa'>PROPOSED</span>"
                    f"<span style='font-size:.72em;color:var(--ink2)'>&ensp;BUY {h['ce_symbol']} + "
                    f"{h['pe_symbol']} qty {h['quantity']} &asymp; &#8377;{h['est_cost']:,.0f}"
                    f" &middot; {h['trigger']} &middot; expires {exp}</span></div>"
                    "<a class='btn bn' href='#home'>Inbox</a></div>"
                )
            else:
                sd_parts.append(
                    "<div class='mdr'>"
                    "<div class='mdl'><span style='font-size:.72em;color:#8E8E93'>"
                    "No wings on &mdash; manual hedge builds a proposal to approve</span></div>"
                    "<form method='post' action='/control/straddle-defense/hedge' style='margin:0'>"
                    f"<input type='hidden' name='straddle_key' value='{r['key']}'>"
                    "<button class='btn bn' type='submit'>Hedge now</button></form></div>"
                )
        sd_body = "".join(sd_parts)
    sd_card = (
        "<div class='card'><div class='ct'>Straddle Defense"
        "<span style='margin-left:auto;text-transform:none;letter-spacing:0;color:#8E8E93'>"
        f"drawdown vs trigger &middot; mode {sd_mode_label}</span></div>"
        + sd_body + "</div>"
    )

    # ── volatility grid — one sparkline per tracked scrip (vol-grid.js) ──────
    # Tile skeletons are server-rendered so the panel has its final shape before
    # any fetch lands; JS only fills values. Driven off the configured commodity
    # list rather than a literal, so the grid can't drift from what's sampled.
    vol_scrips = list(settings.COMMODITY_AGENTS_COMMODITIES)
    vol_tiles = "".join(
        "<article class='vgt' data-c='{c}' role='button' tabindex='0' "
        "aria-expanded='false' aria-label='{n} volatility'>"
        "<div class='vgt-h'><b>{n}</b>"
        "<span class='pill pm' data-r='badge'>&hellip;</span></div>"
        "<div class='vgt-n'><span class='vgt-iv' data-r='iv'>&mdash;</span>"
        "<span class='vm-state vm-std' data-r='state'>loading&hellip;</span></div>"
        "<div class='vgt-c'><canvas data-r='cv'></canvas>"
        "<div class='vm-tip' data-r='tip'></div></div>"
        "<div class='vgt-x'>"
        "<div class='cakv'>"
        "<span>24h ago</span><span data-r='open'>&mdash;</span>"
        "<span>Range</span><span data-r='rangev'>&mdash;</span>"
        "<span>Realised vol</span><span data-r='rv'>&mdash;</span>"
        "<span>Premium edge</span><span data-r='vrp'>&mdash;</span>"
        "<span data-r='confk' hidden>Confidence</span><span data-r='conf' hidden>&mdash;</span>"
        "<span data-r='sizek' hidden>Size</span><span data-r='size' hidden>&mdash;</span>"
        "</div>"
        "<div class='vgt-sum' data-r='sum'></div>"
        "<div class='cabtns' data-r='btns'></div>"
        "<div class='vgt-hint'>Drag sideways to zoom &middot; double-tap or Reset zoom for the full range &middot; tap a point to inspect &middot; "
        "only trading-hours samples are plotted</div>"
        "</div></article>".format(c=c, n=_VOL_LABELS.get(c, c))
        for c in vol_scrips
    )
    vol_card = (
        "<div class='card'><div class='ct'>Volatility &amp; Intelligence"
        "<span id='vg-msg' style='margin-left:auto;text-transform:none;"
        "letter-spacing:0;color:var(--ink3)'></span></div>"
        "<div class='vg-head'>"
        "<span class='seg' id='vg-range' role='group' aria-label='Range'>"
        "<button data-d='1'>1D</button><button data-d='3'>3D</button>"
        "<button data-d='7' class='on'>7D</button><button data-d='99'>All</button>"
        "</span>"
        "<button id='vg-collapse' class='btn bn' type='button' "
        "style='display:none;font-size:.72em;padding:5px 10px;white-space:nowrap'>"
        "&#8634; Reset zoom</button>"
        "</div>"
        "<div class='vg-grid' id='vg-grid'>" + vol_tiles + "</div>"
        "<div class='vm-foot'>"
        "<span>Tap a scrip&rsquo;s header to fold or unfold its chart</span>"
        "<span class='vm-legend'>"
        "<span><i style='background:var(--loss-b)'></i>rising &mdash; hurts short vol</span>"
        "<span><i style='background:var(--gain-b)'></i>falling &mdash; theta wins</span>"
        "</span></div></div>"
    )

    inbox_card, inbox_n = _inbox_card(session)

    # ── Home panel — act now: inbox, hero, risk meters, positions, defense ────
    # The Inbox leads because everything in it has a deadline; the hero is the
    # first thing you *read*, but it is never the first thing you must answer.
    home_panel = (
        "<section class='panel' id='home'>"
        + inbox_card
        # today hero — realised is server-rendered; MTM/theta filled by JS
        + "<div class='card'><div class='ct'>Today</div>"
        + f"<div class='hero-pnl {realized_cls}' id='hero-net'>{inr(realized)}</div>"
        + "<div class='hero-sub'>"
        + f"<span>Realized <b id='hero-real' class='{realized_cls}'>{inr(realized)}</b></span>"
        + "<span>Open MTM <b id='hero-mtm'>&mdash;</b></span>"
        + "<span>&Theta;/day <b id='hero-theta'>&mdash;</b></span>"
        + f"<span>Loss budget left <b>&#8377;{loss_headroom:,.0f}</b></span>"
        + "</div>"
        + "<div id='day-spark' style='padding:0 18px 12px'></div>"
        + "</div>"

        # live futures tape — app/tape_ui.py, streamed from /api/tape/stream
        + _tape_ui.home_tape_card()

        # risk summary
        + "<div class='card'><div class='ct'>Today's Risk Summary</div>"
        + f"<div class='mr'><div class='ml'>Daily loss</div>"
        + f"<div class='mw'><div class='mb {loss_bar}' id='m-loss-b' style='width:{loss_pct_c:.0f}%'></div></div>"
        + f"<div class='mv {loss_vc}' id='m-loss-v'>&#x20B9;{today_loss:.0f}&thinsp;/&thinsp;&#x20B9;{eff_max_loss:.0f}</div></div>"
        + f"<div class='mr'><div class='ml'>Trades today</div>"
        + f"<div class='mw'><div class='mb {trades_bar}' id='m-trades-b' style='width:{min(trades_pct,100):.0f}%'></div></div>"
        + f"<div class='mv {trades_vc}' id='m-trades-v'>{trades_today}&thinsp;/&thinsp;{eff_max_trades}</div></div>"
        + f"<div class='mr'><div class='ml'>Open positions</div>"
        + f"<div class='mw'><div class='mb {pos_bar}' id='m-pos-b' style='width:{min(pos_pct,100):.0f}%'></div></div>"
        + f"<div class='mv {pos_vc}' id='m-pos-v'>{open_pos}&thinsp;/&thinsp;{eff_max_positions}</div></div>"
        + f"<div class='mr'><div class='ml'>Consec. losses</div>"
        + f"<div class='mw'><div class='mb {consec_bar}' id='m-consec-b' style='width:{min(consec_pct,100):.0f}%'></div></div>"
        + f"<div class='mv {consec_vc}' id='m-consec-v'>{consec}&thinsp;/&thinsp;{eff_consec_limit}</div></div>"
        + "</div>"

        # open positions — filled by book.js, grouped into structures. The same
        # script draws the Book tab's Positions segment from the same endpoint,
        # so the two surfaces cannot show different books.
        + "<div class='card'><div class='ct'>Open Positions"
        + "<a href='/book' class='ct-more'>Book &rsaquo;</a></div>"
        + "<div class='fchips' id='pos-chips'></div>"
        + "<div id='pos-wrap'>"
        + "<div id='pos-msg' class='strc-e'>Loading live positions&hellip;</div>"
        + "</div></div>"

        + sd_card
        + render.render("trade_log.html")
        + "</section>"
    )

    # ── Markets panel — one card: every scrip's IV chart + its agent verdict ──
    # Commodity Intelligence used to be a second card here showing ATM IV, IV
    # trend and VRP for the same six scrips (and re-fetching iv-history to do
    # it). It's folded into the tiles instead of moved to More: same rows, same
    # numbers, one fetch. Full agent detail still lives at
    # /commodity-agents/dashboard, which More links to.
    # Ad-hoc IV probe: user-driven fetch/plot for any F&O underlying. The result
    # tile is either a bootstrap slot (if ?adhoc=<key> is in the URL — set by
    # /control/iv-adhoc/fetch's redirect) or an inline error banner.
    from html import escape as _h
    adhoc_result = ""
    if adhoc_err:
        adhoc_result = (
            f"<div class='ah-err'>{_h(adhoc_err)}</div>"
        )
    elif adhoc:
        adhoc_result = (
            f"<div id='adhoc-result' data-key='{_h(adhoc)}'>"
            f"<div class='ah-prog'>Queued&hellip;</div></div>"
        )
    adhoc_card = (
        "<div class='card'><div class='ct'>Ad-hoc IV Probe"
        "<span style='margin-left:auto;text-transform:none;letter-spacing:0;"
        "color:var(--ink3);font-size:.75em'>"
        "any F&amp;O underlying &middot; 5-min BSM IV, dynamic ATM"
        "</span></div>"
        "<form method='post' action='/control/iv-adhoc/fetch' class='ah-form'>"
        "<label class='ah-l'>Symbol"
        "<input name='symbol' required autocomplete='off' spellcheck='false' "
        "placeholder='e.g. RELIANCE, SWIGGY, TCS' pattern='[A-Za-z0-9]+' "
        "style='text-transform:uppercase'></label>"
        "<label class='ah-l'>Lookback"
        "<select name='days'>"
        "<option value='7'>7 days</option>"
        "<option value='14'>14 days</option>"
        "<option value='30' selected>30 days</option>"
        "<option value='45'>45 days</option>"
        "</select></label>"
        "<label class='ah-l'>Strikes"
        "<select name='strikes'>"
        "<option value='3'>ATM &plusmn;3</option>"
        "<option value='5' selected>ATM &plusmn;5</option>"
        "<option value='8'>ATM &plusmn;8</option>"
        "</select></label>"
        "<button type='submit' class='btn ba'>Fetch IV</button>"
        "</form>"
        "<div class='ah-hint'>First run for a symbol takes ~30&ndash;60s "
        "(pulls chain + spot + option OHLC). Results cache 30 min.</div>"
        + adhoc_result +
        "</div>"
    )

    payoff_card = (
        "<a class='card' href='/payoff' style='display:flex;align-items:center;gap:12px;"
        "padding:14px 18px;text-decoration:none;color:var(--ink)'>"
        "<div><b style='font-size:15px'>Payoff &amp; scenarios</b>"
        "<div style='font-size:12px;color:var(--ink2);margin-top:2px'>Sensibull-style curves and "
        "&plusmn;3% P&amp;L tables for every scrip&rsquo;s live book</div></div>"
        "<span style='margin-left:auto;color:var(--accent);font-size:20px'>&rsaquo;</span></a>"
    )
    markets_panel = (
        "<section class='panel' id='markets'>" + payoff_card + adhoc_card + vol_card + "</section>"
    )

    # ── Settings panel — configuration, checked occasionally ─────────────────
    settings_panel = (
        "<section class='panel' id='settings'>"
        # today's schedule
        + "<div class='card'><div class='ct'>Today's Schedule"
        + f"<span id='next-job' style='margin-left:auto;text-transform:none;letter-spacing:0;"
        + f"color:var(--accent)'>{('next: ' + next_label) if next_label else ''}</span>"
        + "</div>" + rail_html + "</div>"

        # mode / switches
        + "<div class='card'><div class='ct'>Mode</div>"
        + f"<div class='mdr'><div class='mdl'>Trade Mode&ensp;<span class='pill {mode_pill}'>{mode_display}</span>"
        + ("<span style='font-size:.72em;color:var(--ink3)'>&ensp;ranging: BUY->SELL CE&ensp;SELL->SELL PE&ensp;|&ensp;trending: falls back to SELL_OPTIONS</span>" if trade_mode == "RANGE_SELL" else "")
        + ("<span style='font-size:.72em;color:var(--ink3)'>&ensp;BUY->SELL PE&ensp;SELL->SELL CE</span>" if trade_mode == "SELL_OPTIONS" else "")
        + ("<span style='font-size:.72em;color:var(--ink3)'>&ensp;BUY->BUY CE&ensp;SELL->BUY PE</span>" if trade_mode == "BUY_OPTIONS" else "")
        + "</div>"
        + "<form method='post' action='/trade-mode/toggle' style='margin:0'>"
        + "<button class='btn bn' type='submit'>Cycle</button></form></div>"
        + f"<div class='mdr'><div class='mdl'>Stocks (non-index)&ensp;<span class='pill {stock_pill}'>{stock_display}</span></div>"
        + "<form method='post' action='/control/stock-mode/toggle' style='margin:0'>"
        + "<button class='btn bn' type='submit'>Toggle</button></form></div>"
        + f"<div class='mdr'><div class='mdl'>Paper / Live&ensp;<span class='pill {paper_pill}'>{paper_label}</span></div>"
        # Not a plain submit: the route refuses a flip against an open book and
        # wants the destination named back, so the button has to read the reply.
        + f"<button class='btn {paper_cls}' type='button' id='paper-btn' "
        + f"data-want='{'PAPER' if not paper else 'LIVE'}'>{paper_lbl}</button></div>"
        # Trailing SL and Window Straddle used to sit here as well as in the
        # generated switch groups below; the emergency stop used to sit here as
        # well as behind the top-bar STOP, which is on every page. This card
        # keeps only what is neither: mode, venue and paper/live.
        + "</div>"

        # kite session
        + "<div class='card'><div class='ct'>Kite Session</div>"
        + f"<div class='mdr'><div class='mdl'>Status&ensp;<span class='pill {sess_pill}'>{sess_label}</span>"
        + f"<span style='font-size:.72em;color:var(--ink3)'>&ensp;{checked_str}</span></div>"
        + "<a href='/kite/login' class='btn bn' style='text-decoration:none'>Re-login</a></div>"
        + "</div>"

        # Every on/off control, generated from app/switches.py — programs,
        # protection, hedging and recording, in that reading order. The chip
        # pickers and the defense mode button ride along as row extras.
        + _switch_rows(settings, extras={
            "straddle_defense":
                "<form method='post' action='/control/straddle-defense/mode' "
                "style='margin:0'><button class='btn bn' type='submit'>Mode</button></form>",
            **_engine_extras(settings),
        })
        + _fair_exec_card(settings)
        + "<div class='card'><div class='ct'>Scrip selection</div>"
        + "<div style='display:flex;flex-wrap:wrap;gap:6px;padding:2px 14px 10px'>"
        + f"<span style='font-size:.70em;color:var(--ink3);width:100%'>EMA analyzer &mdash; {ema_active_label}</span>"
        + ema_chips
        + "</div>"
        + "<div style='display:flex;flex-wrap:wrap;gap:6px;padding:2px 14px 12px'>"
        + f"<span style='font-size:.70em;color:var(--ink3);width:100%'>Order flow &mdash; {', '.join(of_active) if of_active else 'none selected'} &middot; <a href='/orderflow' style='color:inherit'>view</a></span>"
        + of_chips
        + "</div>"
        + "</div>"

        # risk params — collapsible drawer; summary shows effective values
        + "<details class='cfgd card'><summary>"
        + "<div class='ct'>Risk Parameters"
        + (f"<span class='pill pa' style='margin-left:8px'>{n_ovr} overridden</span>" if n_ovr else "")
        + "</div>"
        + "<div class='cfg-sum'>"
        + f"lots <b>{eff_max_lots}</b> &middot; loss cap <b>&#8377;{eff_max_loss:,.0f}</b>"
        + f" &middot; SL <b>{eff_sl_pct*100:g}%</b> &middot; R:R <b>{eff_rr:.1f}&times;</b>"
        + f" &middot; capital <b>&#8377;{eff_capital:,.0f}</b>"
        + f" &middot; window <b>{eff_entry_start}&ndash;{eff_entry_end}</b>"
        + " &middot; tap to edit</div>"
        + "</summary>"
        + "<form method='post' action='/control/risk'>"
        + f"<div class='pr2'><div class='pl'>Max lots / trade{src('max_lots')}</div>"
        + f"<input class='pi' type='number' name='max_lots' value='{eff_max_lots}' min='1' max='20' step='1'>"
        + "<div class='pu'>lots</div></div>"
        + f"<div class='pr2'><div class='pl'>Max daily loss{src('max_daily_loss')}</div>"
        + f"<input class='pi' type='number' name='max_daily_loss' value='{eff_max_loss:.0f}' min='500' step='500'>"
        + "<div class='pu'>&#x20B9;</div></div>"
        + f"<div class='pr2'><div class='pl'>SL % (options){src('sl_pct')}</div>"
        + f"<input class='pi' type='number' name='sl_pct' value='{eff_sl_pct*100:.1f}' min='1' max='50' step='0.5'>"
        + "<div class='pu'>%</div></div>"
        + f"<div class='pr2'><div class='pl'>R:R ratio{src('rr_ratio')}</div>"
        + f"<input class='pi' type='number' name='rr_ratio' value='{eff_rr:.1f}' min='0.5' max='10' step='0.1'>"
        + "<div class='pu'>&#xD7;</div></div>"
        + f"<div class='pr2'><div class='pl'>Daily profit target{src('daily_profit_target')}</div>"
        + f"<input class='pi' type='number' name='daily_profit_target' value='{eff_profit_target:.0f}' min='0' step='500'>"
        + "<div class='pu'>&#x20B9;</div></div>"
        + f"<div class='pr2'><div class='pl'>SELL options profit %{src('sell_options_profit_pct')}</div>"
        + f"<input class='pi' type='number' name='sell_options_profit_pct' value='{eff_sell_ppt*100:.0f}' min='5' max='95' step='5'>"
        + "<div class='pu'>%</div></div>"
        + f"<div class='pr2'><div class='pl'>Entry window start{src('entry_window_start')}</div>"
        + f"<input class='pi' type='time' name='entry_window_start' value='{eff_entry_start}' style='width:92px'>"
        + "<div class='pu'></div></div>"
        + f"<div class='pr2'><div class='pl'>Entry window end{src('entry_window_end')}</div>"
        + f"<input class='pi' type='time' name='entry_window_end' value='{eff_entry_end}' style='width:92px'>"
        + "<div class='pu'></div></div>"
        + f"<div class='pr2'><div class='pl'>Block SELL on expiry day{src('no_entry_on_expiry_day')}</div>"
        + f"<select class='pi' name='no_entry_on_expiry_day' style='width:86px'>"
        + f"<option value='1'{' selected' if eff_no_expiry else ''}>Yes</option>"
        + f"<option value='0'{' selected' if not eff_no_expiry else ''}>No</option>"
        + "</select><div class='pu'></div></div>"
        + f"<div class='pr2'><div class='pl'>Max trades / day{src_val('max_trades_per_day', eff_max_trades, settings.MAX_TRADES_PER_DAY)}</div>"
        + f"<input class='pi' type='number' name='max_trades_per_day' value='{eff_max_trades}' min='1' max='50' step='1'>"
        + "<div class='pu'>trades</div></div>"
        + f"<div class='pr2'><div class='pl'>Max open positions{src_val('max_open_positions', eff_max_positions, settings.MAX_OPEN_POSITIONS)}</div>"
        + f"<input class='pi' type='number' name='max_open_positions' value='{eff_max_positions}' min='1' max='20' step='1'>"
        + "<div class='pu'>pos</div></div>"
        + f"<div class='pr2'><div class='pl'>Capital / trade{src_val('capital_per_trade', eff_capital, settings.CAPITAL_PER_TRADE)}</div>"
        + f"<input class='pi' type='number' name='capital_per_trade' value='{eff_capital:.0f}' min='1000' step='1000'>"
        + "<div class='pu'>&#x20B9;</div></div>"
        + f"<div class='pr2'><div class='pl'>Consec. losses limit{src_val('consecutive_losses_limit', eff_consec_limit, settings.CONSECUTIVE_LOSSES_LIMIT)}</div>"
        + f"<input class='pi' type='number' name='consecutive_losses_limit' value='{eff_consec_limit}' min='1' max='20' step='1'>"
        + "<div class='pu'>losses</div></div>"
        + f"<div class='pr2'><div class='pl'>ADX threshold (Range Sell){src_val('adx_threshold', eff_adx_threshold, settings.ADX_THRESHOLD)}</div>"
        + f"<input class='pi' type='number' name='adx_threshold' value='{eff_adx_threshold:.1f}' min='5' max='100' step='1'>"
        + "<div class='pu'>ADX</div></div>"
        + "<div style='display:flex;gap:8px;padding:12px 18px 16px'>"
        + "<button class='btn bp' type='submit' style='flex:1'>Apply</button>"
        + "<button class='btn bm' type='submit' name='reset' value='1' style='flex:1'>Reset to defaults</button>"
        + "</div></form></details>"
        + "</section>"
    )

    swipe_html = (
        "<div class='swipe' id='swipe'>"
        + home_panel + markets_panel + settings_panel
        + "</div>"
        # Fixed-position chrome for the whole carousel, not a card on one panel:
        # the order box is one tap from Markets too, which is where you decide
        # you want one.
        + render.render("trade_sheet.html")
    )

    body = (
        swipe_html
        # seed the live script, then load it
        + "<script>"
        + f"window.__realized={realized:.0f};"
        + f"window.__estop={'true' if estop else 'false'};"
        + f"window.__paper={'true' if paper else 'false'};"
        + f"window.__mode={json.dumps(trade_mode)};"
        + f"window.__snaps={json.dumps(snaps)};"
        + f"window.__inbox={inbox_n};"
        + "</script>"
        + assets.script("book.js")
        + assets.script("control-live.js")
        + _tape_ui.TAPE_CLIENT_JS
        + _tape_ui.PAYOFF_ENGINE_JS
        + _tape_ui.HOME_TAPE_JS
        + assets.script("vol-grid.js")
        + assets.script("iv-adhoc.js")
        + assets.script("switch.js")
        + assets.script("swipe.js")
    )
    return Response(content=_shell("home", body, settings, live=True), media_type="text/html")


# ── Live futures tape + payoff (app/live_tape.py, app/payoff.py, app/tape_ui.py) ──

def _cookie_session_ok(request: Request) -> bool:
    """_auth_guard's session-cookie check, for the SSE stream: that dependency
    holds a DB session open for the life of the response, which for a stream
    is minutes. This one opens and closes its own."""
    settings = get_settings()
    if not settings.DASHBOARD_PASSWORD:
        return True
    token = request.cookies.get("zb_session")
    if not token or _SessionFactory is None:
        return False
    with _SessionFactory() as db:
        return db.query(WebSession).filter(
            WebSession.token == token,
            WebSession.expires_at > datetime.now(timezone.utc),
        ).first() is not None


def _tape_or_503():
    from app.live_tape import get_tape
    tape = get_tape()
    if tape is None:
        raise HTTPException(status_code=503, detail="live tape not running")
    return tape


_TAPE_STREAM_MAX_S = 600   # client reconnects; also re-checks the session cookie


@app.get("/api/tape/stream")
async def tape_stream(request: Request) -> Response:
    """SSE: one snapshot per second from the in-memory tick cache (no Kite REST)."""
    if not _cookie_session_ok(request):
        return Response(status_code=401)
    from starlette.concurrency import run_in_threadpool
    tape = _tape_or_503()
    await run_in_threadpool(tape.refresh)

    async def gen():
        yield "retry: 3000\n\n"
        yield "event: hist\ndata: " + json.dumps(tape.history()) + "\n\n"
        loop = asyncio.get_running_loop()
        start = loop.time()
        n = 0
        while loop.time() - start < _TAPE_STREAM_MAX_S:
            if await request.is_disconnected():
                break
            yield "data: " + json.dumps(tape.snapshot()) + "\n\n"
            n += 1
            if n % 60 == 0:
                await run_in_threadpool(tape.refresh)
            await asyncio.sleep(1.0)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/tape/snapshot.json")
def tape_snapshot(_: None = Depends(_auth_guard)) -> dict:
    """Polling fallback for browsers where EventSource fails."""
    tape = _tape_or_503()
    tape.refresh()
    return tape.snapshot()


@app.get("/api/tape/meta.json")
def tape_meta(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> dict:
    """Slow-moving tile context: contracts, hedge triggers, order flow, ATM IV, events, alerts."""
    from app import live_tape, market_events
    tape = _tape_or_503()
    tape.refresh()
    contracts = tape.contracts()
    out: dict[str, Any] = {"contracts": contracts, "alerts": tape.alerts()}
    for key, fn in (
        ("hedge", lambda: live_tape.hedge_context(settings, contracts)),
        ("orderflow", lambda: live_tape.orderflow_context(session, settings)),
        ("iv", lambda: live_tape.atm_iv_context(session)),
        ("events", lambda: market_events.upcoming(list(live_tape.SCRIPS))),
    ):
        try:
            out[key] = fn()
        except Exception:
            log.exception("[tape] meta %s failed", key)
            out[key] = {}
    return out


@app.post("/api/tape/alerts")
async def tape_alert_add(request: Request, _: None = Depends(_auth_guard)) -> dict:
    tape = _tape_or_503()
    try:
        body = await request.json()
        return tape.add_alert(str(body.get("scrip", "")), float(body.get("level")),
                              str(body.get("note") or ""))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc) or "invalid alert")


@app.post("/api/tape/alerts/{alert_id}/delete")
def tape_alert_delete(alert_id: str, _: None = Depends(_auth_guard)) -> dict:
    return {"removed": _tape_or_503().remove_alert(alert_id)}


@app.get("/api/payoff/books.json")
def payoff_books(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    force: int = Query(default=0),
) -> dict:
    """Per-scrip option books (legs + IVs). Cached 15 s across tabs; one
    kite.positions() + one throttled quote per refresh."""
    from app import payoff
    from app.live_tape import get_tape
    paper = state.is_paper_mode(settings.DRY_RUN)
    kite = None
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        if not paper:
            raise HTTPException(status_code=503, detail="no Kite session")
    try:
        data = payoff.cached_books(kite, _SessionFactory, settings, paper=paper,
                                   tape=get_tape(), force=bool(force))
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("[payoff] build failed")
        raise HTTPException(status_code=502, detail=f"positions unavailable: {exc}")
    # Account-level loss budget — same numbers as the Home risk meter.
    max_loss = float(state.get_max_daily_loss(settings.MAX_DAILY_LOSS_ABS))
    with _SessionFactory() as session:
        today_loss = float(_realised_loss_today(session, paper=paper))
    return {**data, "risk": {"max_loss": max_loss, "today_loss": today_loss,
                             "headroom": max(max_loss - today_loss, 0.0)}}


@app.get("/api/payoff/chain.json")
def payoff_chain(
    scrip: str,
    expiry: str | None = None,
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> dict:
    """±10 strikes for the what-if builder and roll ideas (one throttled quote, cached 20 s)."""
    from app import payoff
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        raise HTTPException(status_code=503, detail="no Kite session")
    try:
        return payoff.cached_chain(kite, _SessionFactory, settings, scrip, expiry)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        log.exception("[payoff] chain %s failed", scrip)
        raise HTTPException(status_code=502, detail=f"chain unavailable: {exc}")


@app.post("/api/payoff/margin")
async def payoff_margin(request: Request, _: None = Depends(_auth_guard)) -> dict:
    """Kite basket margin for a what-if, netted against open positions. Read-only."""
    from starlette.concurrency import run_in_threadpool
    from app import payoff
    body = await request.json()
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        raise HTTPException(status_code=503, detail="no Kite session")
    try:
        return await run_in_threadpool(payoff.basket_margin, kite, list(body.get("orders") or []))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc) or "bad basket")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"margin unavailable: {exc}")


def _fair_exec_or_503():
    from app.fair_exec import get_executor
    ex = get_executor()
    if ex is None:
        raise HTTPException(status_code=503, detail="fair executor not running")
    return ex


@app.post("/api/fair/preview")
async def fair_preview(request: Request, _: None = Depends(_auth_guard)) -> dict:
    """Fair / start / floor per leg + gates + a one-time token. Places nothing."""
    from starlette.concurrency import run_in_threadpool
    body = await request.json()
    ex = _fair_exec_or_503()
    try:
        return await run_in_threadpool(ex.preview, list(body.get("legs") or []))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc) or "bad basket")
    except Exception as exc:
        log.exception("[fair_exec] preview failed")
        raise HTTPException(status_code=502, detail=f"preview failed: {exc}")


@app.post("/api/fair/execute")
async def fair_execute(request: Request, _: None = Depends(_auth_guard)) -> dict:
    """Second tap: starts the fair-price worker for a previewed basket."""
    body = await request.json()
    try:
        return _fair_exec_or_503().start(str(body.get("token") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/api/fair/jobs.json")
def fair_jobs(_: None = Depends(_auth_guard)) -> dict:
    return {"jobs": _fair_exec_or_503().jobs()}


@app.post("/api/fair/jobs/{job_id}/cancel")
def fair_job_cancel(job_id: str, _: None = Depends(_auth_guard)) -> dict:
    return {"cancelled": _fair_exec_or_503().cancel(job_id)}


@app.get("/iv-hourly")
async def iv_hourly_page(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    from app import iv_hourly
    return Response(content=_shell("book", iv_hourly.page_body(), settings, wide=True),
                    media_type="text/html")


@app.get("/api/iv-hourly.json")
def iv_hourly_data(
    scrip: str = "NATURALGAS",
    days: int = Query(default=7, ge=1, le=15),
    _: None = Depends(_auth_guard),
) -> dict:
    """Hourly ATM IV change grid (app/iv_hourly.py) — stored samples + one cached
    60-minute candle fetch for the future's hourly move."""
    from app import iv_hourly
    kite = None
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        pass
    try:
        with _SessionFactory() as session:
            return iv_hourly.grid_for(session, scrip, days, kite=kite)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/events")
async def market_event_add(request: Request, _: None = Depends(_auth_guard)) -> dict:
    from app import market_events
    body = await request.json()
    try:
        return market_events.add_custom(str(body.get("title") or ""), str(body.get("at") or ""),
                                        list(body.get("scrips") or []))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc) or "bad event")


@app.post("/api/events/{event_id}/delete")
def market_event_delete(event_id: str, _: None = Depends(_auth_guard)) -> dict:
    from app import market_events
    return {"removed": market_events.remove_custom(event_id)}


@app.get("/payoff")
async def payoff_page(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    from app import tape_ui
    body = (tape_ui.payoff_page_body(settings.FAIR_BAND_PCT) + tape_ui.TAPE_CLIENT_JS
            + tape_ui.PAYOFF_ENGINE_JS + tape_ui.PAYOFF_PAGE_JS)
    return Response(content=_shell("markets", body, settings, wide=True, live=True),
                    media_type="text/html")


@app.get("/api/control/summary")
async def control_summary(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> dict:
    """Live numbers for /control's 30s poll — meters, hero, session, next job.

    The page reloads itself when emergency_stop / paper / trade_mode change,
    so those are included even though the poll doesn't patch them directly.
    """
    try:
        token_info = get_session_manager().get_token_info()
        sess_valid = bool(token_info["is_valid"])
    except Exception:
        sess_valid = False
    _, next_label = _todays_schedule(settings)
    _paper_now = _dry_run(settings)
    return {
        "realized": _realised_pnl_today(session, paper=_paper_now),
        "today_loss": _realised_loss_today(session, paper=_paper_now),
        "max_loss": state.get_max_daily_loss(settings.MAX_DAILY_LOSS_ABS),
        "trades_today": _trades_today_count(session, paper=_paper_now),
        "max_trades": state.get_max_trades_per_day(settings.MAX_TRADES_PER_DAY),
        "open_positions": _open_position_count(session, paper=_paper_now),
        "max_positions": state.get_max_open_positions(settings.MAX_OPEN_POSITIONS),
        "consec_losses": _consecutive_losses(session),
        "consec_limit": state.get_consecutive_losses_limit(settings.CONSECUTIVE_LOSSES_LIMIT),
        "paper": _dry_run(settings),
        "emergency_stop": state.is_emergency_stop(),
        "trade_mode": state.get_trade_mode(),
        "session_valid": sess_valid,
        "next_label": next_label,
    }


@app.get("/api/switches")
async def list_switches(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> dict:
    """Every switch's live state — one read for the rows and the strip."""
    from app import switches as _sw

    return {
        "groups": [{"key": k, "title": t} for k, t in _sw.GROUPS],
        "switches": _sw.all_states(settings),
    }


@app.post("/api/switch/{key}")
async def set_switch(
    key: str,
    on: bool = Form(...),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> JSONResponse:
    """Apply one switch by registry key.

    Takes the desired state, not a flip, so a retry or a double-tap is safe.
    The response carries the row's whole new appearance — label word, subtitle,
    override dot, conflict warning — so the client patches one row instead of
    reloading the page and losing the user's scroll position.
    """
    from app import switches as _sw

    if _sw.get_switch(key) is None:
        raise HTTPException(status_code=404, detail=f"unknown switch: {key}")
    result = _sw.set_on(key, on, settings)
    return JSONResponse(content=result)


@app.post("/api/flatten")
async def flatten_all(
    confirm: str = Form(...),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> JSONResponse:
    """Cancel every active GTT and market-exit every open leg, shorts first.

    The one control that has to work when the user is not at a screen they can
    read. It reuses the EOD squareoff path rather than issuing its own orders,
    so a leg closed here is recorded, PnL'd and dedup'd exactly like one closed
    at 15:20 — a second exit path would be a second set of bugs.

    Two things it deliberately does NOT do. It does not touch paper positions:
    the squareoff query filters `Order.dry_run == False`, and simulated legs are
    closed by the paper monitor at LTP. And it does not un-set emergency stop —
    flattening is the panic button, so it turns entries OFF and leaves them off
    until the user says otherwise.

    `confirm` must be the literal FLATTEN. A mistyped URL, a replayed request or
    a stray tap on a cached page cannot liquidate the book.
    """
    if confirm != "FLATTEN":
        raise HTTPException(status_code=400, detail="confirm must be FLATTEN")

    from app.scheduler import eod_squareoff_job

    state.set_emergency_stop(True)
    log.warning("[flatten] emergency stop engaged; flattening every exchange")

    closed = 0
    errors: list[str] = []
    if _SessionFactory is None:
        # The stop is already engaged and stays engaged — say so, rather than
        # returning a bare 503 that leaves the user unsure what took effect.
        log.error("[flatten] database not ready — nothing closed")
        return JSONResponse(status_code=503, content={
            "closed": 0, "errors": ["database not ready"],
            "emergency_stop": True, "paper": _dry_run(settings),
        })
    for exchanges in (["MCX"], ["NFO", "NSE"]):
        try:
            closed += eod_squareoff_job(
                _SessionFactory, exchanges, reason="FLATTEN_ALL", shorts_first=True,
            )
        except Exception as exc:
            log.error("[flatten] %s failed: %s", exchanges, exc, exc_info=True)
            errors.append(f"{'/'.join(exchanges)}: {exc}")

    try:
        from app.commodity_agents.notify import send_telegram
        send_telegram(
            settings,
            f"\U0001f6d1 FLATTEN ALL via /control — {closed} leg(s) closed, "
            "emergency stop ENGAGED"
            + (f"\n⚠️ errors: {'; '.join(errors)}" if errors else ""),
        )
    except Exception as exc:
        log.warning("[flatten] telegram notify failed: %s", exc)

    return JSONResponse(content={
        "closed": closed,
        "errors": errors,
        "emergency_stop": True,
        "paper": _dry_run(settings),
    })


@app.post("/control/paper-mode/toggle")
async def toggle_paper_mode(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    confirm: str = Form(""),
) -> Response:
    """Flip PAPER/LIVE, but only against a flat broker book.

    Existing rows keep the dry_run they were stamped with, so the flip does not
    convert an open trade. What it does convert is everything placed *for* that
    trade from here on: flip to PAPER with a live short straddle open and its
    next defensive wing is simulated, leaving the real short legs naked. So the
    flip is refused while any leg is open, and confirmed even when flat.
    """
    current = _dry_run(settings)
    from app import instance as _instance
    if current and not _instance.live_allowed(settings):
        return JSONResponse(
            {"ok": False, "reason": "paper_only_instance",
             "detail": "This instance is paper-only. Set INSTANCE_LIVE_ALLOWED=true in its "
                       ".env and rebuild to allow LIVE."},
            status_code=409,
        )
    try:
        legs = open_legs(get_session_manager().get_kite())
    except Exception as exc:
        log.warning("paper-mode flip refused — positions() unreadable: %s", exc)
        return JSONResponse(
            {"ok": False, "reason": "broker_unreadable", "detail": str(exc)},
            status_code=409,
        )
    if legs:
        syms = ", ".join(sorted({str(p.get("tradingsymbol", "?")) for p in legs}))
        log.warning("paper-mode flip refused — %d open leg(s): %s", len(legs), syms)
        return JSONResponse(
            {"ok": False, "reason": "not_flat", "open": len(legs), "symbols": syms},
            status_code=409,
        )
    if confirm != ("PAPER" if not current else "LIVE"):
        return JSONResponse(
            {"ok": False, "reason": "unconfirmed",
             "need": "PAPER" if not current else "LIVE"},
            status_code=400,
        )
    state.set_paper_mode(not current)
    log.warning("Paper mode toggled to %s", not current)
    return JSONResponse({"ok": True, "paper": not current})


@app.post("/control/emergency-stop/toggle")
async def toggle_emergency_stop(_: None = Depends(_auth_guard)) -> Response:
    new_val = not state.is_emergency_stop()
    state.set_emergency_stop(new_val)
    log.warning("Emergency stop set to %s", new_val)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/trailing/toggle")
async def toggle_trailing(_: None = Depends(_auth_guard)) -> Response:
    new_val = state.toggle_trailing_enabled()
    log.info("Trailing SL toggled to %s", new_val)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/window-straddle/toggle")
async def toggle_window_straddle(_: None = Depends(_auth_guard)) -> Response:
    new_val = state.toggle_window_straddle()
    log.info("Window straddle toggled to %s", new_val)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/partial-booking/toggle")
async def toggle_partial_booking(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    new_val = state.toggle_partial_booking_enabled(settings.PARTIAL_BOOKING_ENABLED)
    log.info("Partial profit booking toggled to %s", new_val)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/entry-wings/toggle")
async def toggle_entry_wings(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    new_val = state.toggle_entry_wings_enabled(settings.STRADDLE_ENTRY_WINGS_ENABLED)
    log.info("Straddle entry wings toggled to %s", new_val)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/ema-analyzer/toggle")
async def toggle_ema_analyzer(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    new_val = state.toggle_ema_analyzer_enabled(settings.EMA_ANALYZER_ENABLED)
    log.info("EMA analyzer toggled to %s", new_val)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/ema-analyzer/underlyings")
async def toggle_ema_analyzer_underlying_route(
    symbol: str = Form(...),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    new_list = state.toggle_ema_analyzer_underlying(
        symbol,
        settings.EMA_ANALYZER_UNDERLYINGS,
        settings.EMA_ANALYZER_ALLOWED_UNDERLYINGS,
    )
    log.info("EMA analyzer scrips now %s (toggled %s)", new_list, symbol)
    return Response(status_code=302, headers={"Location": "/control#settings"})


@app.post("/control/orderflow/toggle")
async def toggle_orderflow(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the order-flow recorder.

    Read-only feature — it records the tick stream and never places an order,
    so unlike the hedge toggles this one does not push a Telegram alert.
    """
    new_val = state.toggle_orderflow_enabled(settings.ORDERFLOW_ENABLED)
    log.info("Order-flow recorder toggled to %s via /control", new_val)
    if new_val and _watcher is not None and _SessionFactory is not None:
        # Subscribe immediately rather than waiting for the next :10 flush, so
        # the first bar lands within a minute of the tap.
        try:
            from app.orderflow import get_recorder
            recorder = get_recorder()
            if recorder is not None:
                with _SessionFactory() as sess:
                    tokens = recorder.resolve_tokens(sess)
                if tokens:
                    _watcher.subscribe_full(tokens)
        except Exception as exc:
            log.warning("Order-flow: immediate subscribe failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control#settings"})


@app.post("/control/iv-scanner/toggle")
async def toggle_iv_scanner(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the F&O IV screener.

    Read-only feature — it scans and ranks, never places an order, so like the
    order-flow toggle it does not push a Telegram alert.
    """
    new_val = state.toggle_iv_scanner_enabled(settings.IV_SCANNER_ENABLED)
    log.info("IV screener toggled to %s via /control", new_val)
    return Response(status_code=302, headers={"Location": "/control#settings"})


@app.post("/control/orderflow/symbols")
async def toggle_orderflow_symbol_route(
    symbol: str = Form(...),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    new_list = state.toggle_orderflow_symbol(
        symbol,
        settings.ORDERFLOW_SYMBOLS,
        settings.ORDERFLOW_ALLOWED_SYMBOLS,
    )
    log.info("Order-flow scrips now %s (toggled %s)", new_list, symbol)
    return Response(status_code=302, headers={"Location": "/control#settings"})


@app.post("/control/ng-hedge/toggle")
async def toggle_ng_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_ng_hedge_enabled(settings.NG_DELTA_HEDGE_ENABLED)
    log.warning("NG delta-hedge toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ NG Delta Hedge {'STARTED' if new_val else 'STOPPED'} via /control",
        )
    except Exception as exc:
        log.warning("NG delta-hedge toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/crude-hedge/toggle")
async def toggle_crude_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop CRUDEOILM delta hedging.

    Runs in the same process as the scheduler, so the in-memory override takes
    effect on the very next due tick (:02, :07, ...) with no restart — and it
    persists to data/state_overrides.json so it survives one.
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_crude_hedge_enabled(settings.CRUDEOILM_HEDGE_ENABLED)
    log.warning("CRUDEOILM delta-hedge toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ CRUDEOILM Delta Hedge {'STARTED' if new_val else 'STOPPED'} via /control",
        )
    except Exception as exc:
        log.warning("CRUDEOILM delta-hedge toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


_ENGINE_TOGGLES = {
    "ng_roll": "NG Deep-ITM Roll",
    "ng_tick": "NG Live-Price Wake",
    "crudeoilm_tick": "CRUDEOILM Live-Price Wake",
    "goldm_tick": "GOLDM Live-Price Wake",
    "silverm_tick": "SILVERM Live-Price Wake",
}


# ── Ledger (Aegis Phase 1, shadow) ───────────────────────────────────────────

@app.get("/api/ledger/events")
async def ledger_events(
    limit: int = 100,
    kind: str | None = None,
    _: None = Depends(_auth_guard),
) -> JSONResponse:
    from app import ledger
    kinds = tuple(k.strip().upper() for k in kind.split(",")) if kind else None
    return JSONResponse({"events": ledger.recent(max(1, min(limit, 1000)), kinds)})


@app.get("/api/guardian/shadow")
async def guardian_shadow(days: int = 10, _: None = Depends(_auth_guard)) -> JSONResponse:
    """Aegis Phase 2: how each Guardian rule has tracked its live engine."""
    from app import guardian
    return JSONResponse(guardian.report(max(1, min(days, 60))))


@app.get("/api/guardian/authority")
async def guardian_authority(_: None = Depends(_auth_guard)) -> JSONResponse:
    """Per book: does its Guardian rule gate orders, and is it ready to."""
    from app.guardian import authority
    return JSONResponse(authority.status())


@app.post("/api/guardian/authority/{book}")
async def guardian_authority_set(book: str, on: bool = Form(...),
                                 _: None = Depends(_auth_guard)) -> JSONResponse:
    """Cut a book over (on) or roll it back (off). On is refused until the
    shadow report marks the book ready; off is always allowed. Deliberately not
    a switches.py row: a registry toggle can't refuse, and this one must."""
    from app.guardian import authority
    try:
        return JSONResponse(authority.set_authority(book, on))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


# ── Aegis app (Phase 3): five tabs over the JSON endpoints above ─────────────
# Book → (switch-key prefixes, Guardian books). A switch belongs to the first
# book whose prefix it starts with; "crude_" is the CRUDEOILM band toggle.
_AEGIS_BOOKS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("NATURALGAS", "Natural Gas", ("ng_",), ("ng_band", "ng_fmove")),
    ("CRUDEOILM", "Crude Oil M", ("crudeoilm_", "crude_"), ("crudeoilm_band", "crudeoilm_fmove")),
    ("GOLDM", "Gold M", ("goldm_",), ("goldm", "goldm_fastmove")),
    ("SILVERM", "Silver M", ("silverm_",), ("silverm", "silverm_fastmove", "silverm_ladder")),
    ("BANKNIFTY", "Bank Nifty", ("bnf_",), ("bnf_band",)),
)


@app.get("/app")
async def aegis_app_page(_: None = Depends(_auth_guard),
                         settings: Settings = Depends(get_current_settings)) -> Response:
    """The Aegis phone app. Data comes from the existing JSON routes; this only
    serves the shell. /control stays reachable alongside it (roadmap: a month)."""
    html = render.render("aegis.html", css=render.safe(assets.stylesheet("aegis.css")),
                         js=render.safe(assets.script("aegis.js")),
                         paper=_dry_run(settings), instance=settings.INSTANCE_ID)
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/app/manifest.json")
async def aegis_manifest() -> Response:
    manifest = {
        "name": "Aegis", "short_name": "Aegis", "description": "Hedged options desk",
        "start_url": "/app", "scope": "/app", "display": "standalone",
        "background_color": "#0B0D10", "theme_color": "#0B0D10",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return Response(content=json.dumps(manifest), media_type="application/manifest+json")


@app.get("/api/me")
async def aegis_me(request: Request, _: None = Depends(_auth_guard),
                   settings: Settings = Depends(get_current_settings)) -> JSONResponse:
    """Who is signed in, which instance this is, and which others the picker offers."""
    from app import instance as _instance
    d = _instance.describe(settings, getattr(request.state, "user", None))
    d["paper"] = _dry_run(settings)
    return JSONResponse(d)


def _aegis_page(request: Request, settings: Settings, page: str, title: str, **ctx: Any) -> Response:
    from app import instance as _instance
    html = render.render(
        "aegis_page.html", css=render.safe(assets.stylesheet("aegis.css")), page=page,
        title=title, me=_instance.current(settings), who=getattr(request.state, "user", None),
        **ctx)
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/instances")
async def aegis_instances(request: Request, _: None = Depends(_auth_guard),
                          settings: Settings = Depends(get_current_settings)) -> Response:
    from app import instance as _instance
    return _aegis_page(request, settings, "instances", "Instances",
                       instances=_instance.describe(settings)["instances"])


@app.get("/setup")
async def aegis_setup(request: Request, _: None = Depends(_auth_guard),
                      settings: Settings = Depends(get_current_settings)) -> Response:
    """Broker setup checklist. Shows only whether each secret is set — never a value."""
    from app import instance as _instance
    try:
        token = get_session_manager().get_token_info()
    except Exception as exc:
        token = {"is_valid": False, "reason": str(exc)[:80]}
    auto = bool(settings.PYOTP_AUTO_LOGIN and settings.KITE_USER_ID and settings.KITE_PASSWORD
                and settings.KITE_TOTP_SECRET)
    checks = [("API key set", bool(settings.KITE_API_KEY)),
              ("API secret set", bool(settings.KITE_API_SECRET)),
              ("Daily auto-login set", auto)]
    missing = [k for k in ("KITE_API_KEY", "KITE_API_SECRET") if not getattr(settings, k)]
    if not auto:
        missing += [k for k in ("KITE_USER_ID", "KITE_PASSWORD", "KITE_TOTP_SECRET")
                    if not getattr(settings, k)]
    base = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https":
        base = base.replace("http://", "https://", 1)
    return _aegis_page(request, settings, "setup", "Broker setup", checks=checks,
                       token=token, missing=missing, callback=base + "/kite/callback",
                       paper=_dry_run(settings), live_allowed=_instance.live_allowed(settings))


def _tunables_json(settings: Settings, slug: str) -> dict | None:
    """One engine's thresholds for the app: value, .env default, bounds, unit."""
    from app import hedge_tunables
    eng = hedge_tunables.get_engine(slug)
    if eng is None:
        return None
    try:
        vals = hedge_tunables.all_effective(settings, slug)
    except Exception:
        log.exception("[aegis] tunables for %s failed", slug)
        return None
    items = []
    for t in eng.tunables:
        try:
            default = t.coerce(getattr(settings, t.env_attr))
        except Exception:
            default = None
        items.append({"key": t.key, "label": t.label, "unit": t.unit, "note": t.note,
                      "kind": t.kind, "lo": t.lo, "hi": t.hi, "step": t.step,
                      "value": vals[t.key], "default": default,
                      "overridden": hedge_tunables.is_overridden(slug, t.key)})
    return {"slug": slug, "title": eng.title, "items": items}


def _apply_hedge_tunables(settings: Settings, slug: str, values: dict, reset: bool) -> list[str]:
    """Store one engine's edited thresholds (clamped); a value equal to the .env
    default clears its override. Shared by the /control form and the app."""
    from app import hedge_tunables
    engine = hedge_tunables.get_engine(slug)
    if reset:
        state.clear_hedge_tunables(slug)
        log.info("[hedge_tunables] %s reset to .env defaults", slug)
        return ["reset"]
    applied: list[str] = []
    for tun in engine.tunables:
        raw = str(values.get(tun.key, "")).strip()
        if not raw:
            continue
        val = hedge_tunables.coerce(slug, tun.key, raw)
        if val is None:
            continue
        if val == tun.coerce(getattr(settings, tun.env_attr)):
            state.set_hedge_tunable(slug, tun.key, None)
        else:
            state.set_hedge_tunable(slug, tun.key, val)
            applied.append(f"{tun.key}={val}")
    log.info("[hedge_tunables] %s updated: %s", slug, ", ".join(applied) or "(no changes)")
    return applied


@app.post("/api/tunables/{slug}")
async def aegis_update_tunables(
    slug: str, request: Request, _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> JSONResponse:
    """The app's threshold editor. JSON in ({"values": {...}} or {"reset": true}),
    the engine's resolved thresholds out. Applies from the next rebalance."""
    from app import hedge_tunables
    if hedge_tunables.get_engine(slug) is None:
        return JSONResponse({"error": f"unknown hedge engine {slug!r}"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    values = body.get("values") or {}
    if not isinstance(values, dict):
        return JSONResponse({"error": "values must be an object"}, status_code=400)
    applied = _apply_hedge_tunables(settings, slug, values, bool(body.get("reset")))
    return JSONResponse({"applied": applied, "tunables": _tunables_json(settings, slug)})


def _next_mode(modes: tuple[str, ...], current: str) -> str:
    """What one tap of a cycle button moves to — same rule as the state cyclers."""
    return modes[(modes.index(current) + 1) % len(modes)] if current in modes else modes[0]


def _switch_extras(key: str, settings: Settings) -> list[dict]:
    """The buttons a /control row carries beside its on/off: mode cycles,
    resets and the GOLDM tier toggles. Each posts to the existing route."""
    if key == "silverm_fastmove":
        cur = state.get_silverm_fastmove_mode(settings.SILVERM_FASTMOVE_MODE)
        return [{"label": "Mode", "value": cur, "next": _next_mode(state._SILVERM_FASTMOVE_MODES, cur),
                 "url": "/control/silverm-fastmove/mode", "kind": "cycle",
                 "note": "ALERT only messages; AUTO δ-neutralizes"},
                {"label": "Reset today's fires", "url": "/control/silverm-fastmove/reset", "kind": "action"}]
    if key == "goldm_fastmove":
        cur = state.get_goldm_fastmove_mode(settings.GOLDM_FASTMOVE_MODE)
        return [{"label": "Mode", "value": cur, "next": _next_mode(state._GOLDM_FASTMOVE_MODES, cur),
                 "url": "/control/goldm-fastmove/mode", "kind": "cycle",
                 "note": "ALERT only messages; AUTO squares off the shorts"},
                {"label": "Reset today's fires", "url": "/control/goldm-fastmove/reset", "kind": "action"}]
    if key == "goldm_hedge":
        t2 = state.is_goldm_hedge_fallback_fut_enabled(settings.GOLDM_HEDGE_FALLBACK_FUT_ENABLED)
        t3 = state.is_goldm_hedge_fallback_buyopt_enabled(settings.GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED)
        return [{"label": "Tier 2 · BUY option", "value": "ON" if t3 else "OFF",
                 "url": "/control/goldm-hedge/fallback-buyopt/toggle", "kind": "toggle"},
                {"label": "Tier 3 · futures", "value": "ON" if t2 else "OFF",
                 "url": "/control/goldm-hedge/fallback-fut/toggle", "kind": "toggle"}]
    if key == "straddle_defense":
        from app.straddle_defense import effective_mode as _sd_eff
        mode = state.get_straddle_defense_mode(settings.STRADDLE_DEFENSE_MODE)
        eff = _sd_eff(settings)
        return [{"label": "Mode", "value": mode, "next": _next_mode(state._SD_MODES, mode),
                 "url": "/control/straddle-defense/mode", "kind": "cycle",
                 "note": "" if eff == mode else f"acting as {eff} — AUTO is armed only in .env"}]
    return []


@app.get("/api/app/autopilot")
async def aegis_autopilot(_: None = Depends(_auth_guard),
                          settings: Settings = Depends(get_current_settings)) -> JSONResponse:
    """Per book: its switches (registry rows), Guardian shadow/authority, and
    whether two engines hedge it at once."""
    from app import switches as _sw
    from app.guardian import authority
    rows = _sw.all_states(settings)
    for r in rows:
        sw = _sw.get_switch(r["key"])
        slug = sw.tunables_slug if sw else None
        if slug:
            r["tunables"] = _tunables_json(settings, slug)
        try:
            extras = _switch_extras(r["key"], settings)
        except Exception:
            log.exception("[aegis] extras for %s failed", r["key"])
            extras = []
        if extras:
            r["extras"] = extras
    try:
        guard = authority.status()
    except Exception:
        log.exception("[aegis] guardian status failed")
        guard = {}
    taken: set[str] = set()
    books = []
    for name, label, prefixes, gbooks in _AEGIS_BOOKS:
        mine = [r for r in rows if r["key"] not in taken and r["key"].startswith(prefixes)]
        taken.update(r["key"] for r in mine)
        on = {r["key"] for r in mine if r["on"]}
        band_keys = {k for k in on if k in ("ng_hedge", "crude_hedge")}
        fmove_keys = {k for k in on if "_fmove" in k}
        books.append({
            "name": name, "label": label, "switches": mine,
            "armed": len(on), "double_hedging": bool(band_keys and fmove_keys),
            "guardian": {b: guard.get(b, {}) for b in gbooks},
        })
    other = [r for r in rows if r["key"] not in taken]
    return JSONResponse({"books": books, "other": other,
                         "groups": [{"key": k, "title": t} for k, t in _sw.GROUPS]})


@app.get("/api/app/hedges")
async def aegis_hedges(days: int = 7, _: None = Depends(_auth_guard)) -> JSONResponse:
    """Hedge activity per day from the ledger: tagged orders, fills, realized ₹."""
    from app import ledger
    if _SessionFactory is None:
        return JSONResponse({"days": []})
    def _read() -> list[dict]:
        with _SessionFactory() as s:
            return ledger.hedge_days(s, days)
    try:
        rows = await asyncio.to_thread(_read)
    except Exception as exc:
        log.exception("[aegis] hedge summary failed")
        return JSONResponse({"error": str(exc)[:200]}, status_code=503)
    return JSONResponse({"days": rows,
                         "orders": sum(r["orders"] for r in rows),
                         "fills": sum(r["fills"] for r in rows),
                         "realized": round(sum(r["realized"] for r in rows), 2)})


# ── /app: the rest of the classic desk, as JSON ─────────────────────────────
# Everything below feeds a part of /control that the phone app now shows
# itself. They read the same state getters and tables those pages read, and
# change nothing: every write still goes to the route /control posts to.

# (form field, label, unit, state getter, Settings attr, scale shown → stored)
_RISK_FIELDS: tuple[tuple[str, str, str, str, str, float], ...] = (
    ("max_daily_loss", "Max daily loss", "₹", "get_max_daily_loss", "MAX_DAILY_LOSS_ABS", 1),
    ("max_trades_per_day", "Max trades / day", "trades", "get_max_trades_per_day", "MAX_TRADES_PER_DAY", 1),
    ("max_open_positions", "Max open positions", "positions", "get_max_open_positions", "MAX_OPEN_POSITIONS", 1),
    ("consecutive_losses_limit", "Consecutive-loss limit", "losses", "get_consecutive_losses_limit",
     "CONSECUTIVE_LOSSES_LIMIT", 1),
    ("daily_profit_target", "Daily profit target", "₹", "get_daily_profit_target", "DAILY_PROFIT_TARGET", 1),
    ("max_lots", "Max lots / trade", "lots", "get_max_lots", "MAX_LOTS_PER_TRADE", 1),
    ("capital_per_trade", "Capital / trade", "₹", "get_capital_per_trade", "CAPITAL_PER_TRADE", 1),
    ("sl_pct", "Stop-loss (options)", "%", "get_sl_pct", "SL_PREMIUM_PCT", 100),
    ("rr_ratio", "Reward : risk", "×", "get_rr_ratio", "RR_RATIO", 1),
    ("sell_options_profit_pct", "Sell-options profit", "%", "get_sell_options_profit_pct",
     "SELL_OPTIONS_PROFIT_PCT", 100),
    ("adx_threshold", "ADX threshold (range sell)", "ADX", "get_adx_threshold", "ADX_THRESHOLD", 1),
)


def _plain(html_text: str) -> str:
    import html as _html
    return _html.unescape(re.sub(r"<[^>]+>", "", html_text or ""))


@app.get("/api/app/settings")
async def aegis_settings(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> JSONResponse:
    """Schedule, broker session, risk limits and scrip pickers for /app."""
    from app import instance as _instance
    entries, next_label, weekend = _schedule_entries(settings)
    try:
        info = get_session_manager().get_token_info()
        sess = {"valid": bool(info.get("is_valid")), "age_hours": info.get("age_hours")}
    except Exception as exc:
        sess = {"valid": False, "age_hours": None, "error": str(exc)[:120]}
    if not isinstance(sess.get("age_hours"), (int, float)):
        sess["age_hours"] = None
    risk = []
    for key, label, unit, getter, attr, scale in _RISK_FIELDS:
        default = getattr(settings, attr, None)
        value = getattr(state, getter)(default)
        risk.append({"key": key, "label": label, "unit": unit,
                     "value": None if value is None else round(float(value) * scale, 4),
                     "default": None if default is None else round(float(default) * scale, 4),
                     "overridden": value != default})
    win_s = state.get_entry_window_start(settings.ENTRY_WINDOW_START)
    win_e = state.get_entry_window_end(settings.ENTRY_WINDOW_END)
    no_exp = state.get_no_entry_on_expiry_day(settings.NO_ENTRY_ON_EXPIRY_DAY)
    return JSONResponse({
        "schedule": [{**e, "label": _plain(e["label"]), "note": _plain(e["note"])} for e in entries],
        "next_label": next_label, "weekend": weekend,
        "session": sess,
        "paper": _dry_run(settings), "live_allowed": _instance.live_allowed(settings),
        "risk": risk,
        "entry_window": {"start": win_s, "end": win_e, "no_entry_on_expiry_day": bool(no_exp)},
        "ema": {"active": state.get_ema_analyzer_underlyings(settings.EMA_ANALYZER_UNDERLYINGS),
                "allowed": list(settings.EMA_ANALYZER_ALLOWED_UNDERLYINGS)},
        "orderflow": {"active": state.get_orderflow_symbols(settings.ORDERFLOW_SYMBOLS),
                      "allowed": list(settings.ORDERFLOW_ALLOWED_SYMBOLS)},
        "fair_exec_live": bool(getattr(settings, "FAIR_EXEC_LIVE_ENABLED", False)),
    })


@app.get("/api/app/activity")
async def aegis_activity(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    seg: str = Query(default="orders"),
    days: int = Query(default=1, ge=0, le=365),
) -> JSONResponse:
    """The Book's Orders / GTTs / Closed segments as rows (no webhook Signals)."""
    since = datetime.now(IST) - timedelta(days=days) if days > 0 else None
    out: dict[str, Any] = {"seg": seg, "days": days, "rows": []}
    if seg == "orders":
        q = (session.query(Order, Position, Gtt, ClosedTrade)
             .outerjoin(Position, Position.order_id == Order.id)
             .outerjoin(Gtt, Gtt.order_id == Order.id)
             .outerjoin(ClosedTrade, ClosedTrade.position_id == Position.id))
        if since:
            q = q.filter(Order.placed_at >= since)
        for o, pos, g, ct in q.order_by(Order.placed_at.desc()).limit(200).all():
            if ct is not None:
                status = ct.exit_reason or "CLOSED"
            elif o.status == "DRY_RUN":
                status = "PAPER"
            elif o.status in ("PENDING", "COMPLETE"):
                status = "OPEN"
            else:
                status = o.status
            out["rows"].append({
                "t": o.placed_at.isoformat() if o.placed_at else None,
                "sym": o.tradingsymbol, "side": o.transaction_type,
                "lots": (pos.quantity // pos.lot_size) if (pos and pos.lot_size) else (o.quantity or 0),
                "entry": pos.entry_premium if pos else None,
                "sl": g.sl_trigger if g else None, "target": g.target_trigger if g else None,
                "pnl": ct.pnl if ct else None, "status": status, "paper": bool(o.dry_run)})
    elif seg == "gtts":
        q = session.query(Gtt).filter(Gtt.status == "ACTIVE")
        if since:
            q = q.filter(Gtt.placed_at >= since)
        rows = q.order_by(Gtt.placed_at.desc()).limit(200).all()
        live: dict[int, str] = {}
        if rows and not _dry_run(settings):
            try:
                live = {g["id"]: g["status"] for g in get_session_manager().get_kite().get_gtts()}
            except Exception as exc:
                log.warning("app activity: live GTTs unavailable: %s", exc)
        for g in rows:
            out["rows"].append({
                "t": g.placed_at.isoformat() if g.placed_at else None, "sym": g.tradingsymbol,
                "sl": g.sl_trigger, "target": g.target_trigger, "at": g.last_price_at_placement,
                "status": g.status, "kite": live.get(g.kite_gtt_id) if g.kite_gtt_id else None})
    elif seg == "closed":
        q = session.query(ClosedTrade)
        if since:
            q = q.filter(ClosedTrade.closed_at >= since)
        for r in q.order_by(ClosedTrade.closed_at.desc()).limit(200).all():
            out["rows"].append({"t": r.closed_at.isoformat() if r.closed_at else None,
                                "sym": r.tradingsymbol, "pnl": r.pnl or 0,
                                "reason": r.exit_reason, "paper": bool(r.dry_run)})
        try:
            out["perf_days"] = _performance_blocks(session)[2]
        except Exception:
            log.exception("[app] performance blocks failed")
            out["perf_days"] = []
    else:
        raise HTTPException(status_code=404, detail="unknown segment")
    return JSONResponse(out)


@app.get("/api/iv-screen.json")
async def iv_screen_json(
    session: Session = Depends(get_db_session),
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    sort: str = Query(default="ratio"),
    limit: int = Query(default=25, ge=5, le=250),
) -> JSONResponse:
    """The /iv screener's latest scan, ranked, for the /app Vol tab."""
    from app.iv_scanner import latest_scan
    at, rows = latest_scan(session)
    usable = [r for r in rows if not r["skipped_reason"]]
    ranked = sorted(usable, key=lambda r: _iv_rank_key(r, sort), reverse=True)[:limit]
    clean = [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()} for r in ranked]
    return JSONResponse({
        "enabled": bool(state.is_iv_scanner_enabled(settings.IV_SCANNER_ENABLED)),
        "at": at.isoformat() if hasattr(at, "isoformat") else at,
        "scanned": len(rows), "usable": len(usable), "rows": clean})


@app.post("/api/iv-adhoc")
async def iv_adhoc_start(request: Request, _: None = Depends(_auth_guard)) -> JSONResponse:
    """Same job as /control's Fetch IV form, answered in JSON instead of a redirect."""
    from app.iv_adhoc import start_job
    try:
        body = await request.json()
        job = start_job(str(body.get("symbol") or ""), days=int(body.get("days") or 30),
                        strikes_half=int(body.get("strikes") or 5))
    except (TypeError, ValueError) as exc:
        return JSONResponse({"detail": str(exc)[:200] or "bad request"}, status_code=422)
    return JSONResponse(job.public())


@app.post("/api/ledger/reconcile")
async def ledger_reconcile(_: None = Depends(_auth_guard)) -> JSONResponse:
    """Run the replay check now: backfill, snapshot (once a day), compare."""
    from app import ledger
    try:
        kite = get_session_manager().get_kite()
        res = await asyncio.to_thread(ledger.reconcile, kite)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(res)


@app.post("/control/hedge-engine/{slug}/toggle")
async def toggle_hedge_engine(
    slug: str,
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop a hedge add-on whose on/off lives in its `enabled` tunable.

    Stored as a hedge-tunable override, so it survives a redeploy exactly like
    the values in its Rebalance Triggers card (which shows the same switch).
    """
    from app import hedge_tunables
    from app.commodity_agents.notify import send_telegram

    name = _ENGINE_TOGGLES.get(slug)
    if name is None:
        return Response(status_code=404)
    on = bool(int(hedge_tunables.effective(settings, slug, "enabled")))
    state.set_hedge_tunable(slug, "enabled", 0 if on else 1)
    log.warning("%s toggled to %s via /control", name, not on)
    try:
        send_telegram(settings, f"⚡ {name} {'STOPPED' if on else 'STARTED'} via /control")
    except Exception as exc:
        log.warning("%s toggle: telegram notify failed: %s", name, exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/ng-fmove-hedge/toggle")
async def toggle_ng_fmove_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the NATURALGAS F-move-triggered SELL-options hedge.

    NG's second trigger. Distinct from /control/ng-hedge/toggle, which runs the
    band engine (and gates the half-exit and the straddle ladder). The two
    share no state, so running both hedges the same book twice — the Telegram
    line and the /control row both say so when that happens.
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_ng_fmove_hedge_enabled(settings.NG_FMOVE_HEDGE_ENABLED)
    both = new_val and state.is_ng_hedge_enabled(settings.NG_DELTA_HEDGE_ENABLED)
    log.warning("NATURALGAS fmove-hedge toggled to %s via /control (band engine also on: %s)",
                new_val, both)
    try:
        send_telegram(
            settings,
            f"⚡ NG F-move Hedge {'STARTED' if new_val else 'STOPPED'} via /control"
            + ("\n⚠️ NG band hedge is also RUNNING — same book will be hedged by "
               "both engines, on separate state." if both else ""),
        )
    except Exception as exc:
        log.warning("NG fmove-hedge toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/crudeoilm-fmove-hedge/toggle")
async def toggle_crudeoilm_fmove_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the CRUDEOILM F-move-triggered SELL-options hedge.

    Distinct from the band-based /control/crude-hedge/toggle — this fires on
    front-month FUT movement from the last hedge fill and always SELLs options.
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_crudeoilm_fmove_hedge_enabled(
        settings.CRUDEOILM_FMOVE_HEDGE_ENABLED
    )
    log.warning("CRUDEOILM fmove-hedge toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ CRUDEOILM F-move Hedge {'STARTED' if new_val else 'STOPPED'} via /control",
        )
    except Exception as exc:
        log.warning("CRUDEOILM fmove-hedge toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/silverm-hedge/toggle")
async def toggle_silverm_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the SILVERM F-move-triggered BUY-wing hedge.

    Fires on front-month FUT movement from the last hedge fill and BUYS an
    OTM CE (if book δ<0) or PE (if book δ>0) sized to bring |δ| ≤ residual
    threshold. Never trades futures (5-kg granularity too coarse for silver
    at ₹2L+/kg) and never sells (would deepen short γ).
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_silverm_hedge_enabled(settings.SILVERM_HEDGE_ENABLED)
    log.warning("SILVERM hedge toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ SILVERM Hedge {'STARTED' if new_val else 'STOPPED'} via /control",
        )
    except Exception as exc:
        log.warning("SILVERM hedge toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/silverm-ladder/toggle")
async def toggle_silverm_ladder(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the SILVERM EXPIRY-DAY ladder (SELL-ATM-opposite fallback).

    Fires only when today matches SILVERM_LADDER_ACTIVE_DATE (empty = never).
    On each ±TRIGGER move, SELLs 1 lot new-ATM PE (up) or CE (down). Companion
    to the main SILVERM hedger which no-ops on expiry day.
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_silverm_ladder_enabled(settings.SILVERM_LADDER_ENABLED)
    log.warning("SILVERM ladder toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ SILVERM Expiry Ladder {'STARTED' if new_val else 'STOPPED'} via /control "
            f"(active_date={settings.SILVERM_LADDER_ACTIVE_DATE or 'UNSET'})",
        )
    except Exception as exc:
        log.warning("SILVERM ladder toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/goldm-hedge/toggle")
async def toggle_goldm_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Start/stop the GOLDM F-move-triggered FUT delta hedge.

    Fires on front-month FUT movement from the last hedge fill, rebalances
    delta by BUYing or SELLing GOLDM FUT (each lot = ±10 units of δ, exact).
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_goldm_hedge_enabled(settings.GOLDM_HEDGE_ENABLED)
    log.warning("GOLDM hedge toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ GOLDM Delta Hedge {'STARTED' if new_val else 'STOPPED'} via /control",
        )
    except Exception as exc:
        log.warning("GOLDM hedge toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/goldm-hedge/fallback-fut/toggle")
async def toggle_goldm_hedge_fallback_fut(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Arm/disarm the Tier 2 (SEP FUT) fallback for the GOLDM hedge engine.

    Tier 2 fires when SELL-option (Tier 1) can't — no options in book, expiry
    dust, no strike passes filters, or Kite rejects. Disabling this skips
    straight to Tier 3 (BUY option).
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_goldm_hedge_fallback_fut(settings.GOLDM_HEDGE_FALLBACK_FUT_ENABLED)
    log.warning("GOLDM hedge Tier 2 (FUT fallback) toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ GOLDM Hedge · Tier 2 (FUT) {'ARMED' if new_val else 'DISARMED'} via /control",
        )
    except Exception as exc:
        log.warning("GOLDM T2 toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/silverm-fastmove/mode")
async def cycle_silverm_fastmove_mode(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Cycle the SILVERM fast-move guard mode DISABLED → ALERT → AUTO."""
    from app.commodity_agents.notify import send_telegram

    new_mode = state.cycle_silverm_fastmove_mode(settings.SILVERM_FASTMOVE_MODE)
    log.warning("SILVERM fast-move guard mode cycled to %s via /control", new_mode)
    try:
        send_telegram(
            settings,
            f"⚡ SILVERM Fast-Move Guard mode → {new_mode} via /control",
        )
    except Exception as exc:
        log.warning("SILVERM fastmove mode: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/silverm-fastmove/reset")
async def reset_silverm_fastmove(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Manual reset — zeros fires_today."""
    from app.commodity_agents.notify import send_telegram
    from app.silverm_fastmove_guard import reset_state

    was_changed = reset_state(settings)
    log.warning("SILVERM fast-move guard reset via /control (was_changed=%s)", was_changed)
    if was_changed:
        try:
            send_telegram(settings, "\U0001f6e1 SILVERM Fast-Move RESET via /control")
        except Exception as exc:
            log.warning("SILVERM fastmove reset: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/goldm-fastmove/mode")
async def cycle_goldm_fastmove_mode(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Cycle the GOLDM fast-move guard mode DISABLED → ALERT → AUTO → DISABLED."""
    from app.commodity_agents.notify import send_telegram

    new_mode = state.cycle_goldm_fastmove_mode(settings.GOLDM_FASTMOVE_MODE)
    log.warning("GOLDM fast-move guard mode cycled to %s via /control", new_mode)
    try:
        send_telegram(
            settings,
            f"⚡ GOLDM Fast-Move Guard mode → {new_mode} via /control",
        )
    except Exception as exc:
        log.warning("GOLDM fastmove mode: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/goldm-fastmove/reset")
async def reset_goldm_fastmove_trigger(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Clear a same-day trigger so the guard can fire again. Also re-enables
    the goldm hedge engine (which AUTO turned off on trigger)."""
    from app.commodity_agents.notify import send_telegram
    from app.goldm_fastmove_guard import reset_trigger

    was_triggered = reset_trigger(settings)
    log.warning("GOLDM fast-move guard reset via /control (was_triggered=%s)",
                was_triggered)
    if was_triggered:
        try:
            send_telegram(
                settings,
                "\U0001f6e1 GOLDM Fast-Move Guard RESET via /control — trigger cleared, hedge engine re-armed",
            )
        except Exception as exc:
            log.warning("GOLDM fastmove reset: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/goldm-hedge/fallback-buyopt/toggle")
async def toggle_goldm_hedge_fallback_buyopt(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Arm/disarm the Tier 3 (BUY option) fallback for the GOLDM hedge engine.

    Tier 3 walks ITM strikes on option-expiry day (deep ITM ≈ synthetic FUT),
    ATM+3 OTM otherwise. Fires after Tier 2 (or after Tier 1 if T2 disarmed).
    """
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_goldm_hedge_fallback_buyopt(settings.GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED)
    log.warning("GOLDM hedge Tier 3 (BUY-opt fallback) toggled to %s via /control", new_val)
    try:
        send_telegram(
            settings,
            f"⚡ GOLDM Hedge · Tier 3 (BUY-opt) {'ARMED' if new_val else 'DISARMED'} via /control",
        )
    except Exception as exc:
        log.warning("GOLDM T3 toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/straddle-defense/toggle")
async def toggle_straddle_defense(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    from app.commodity_agents.notify import send_telegram

    new_val = state.toggle_straddle_defense_enabled(settings.STRADDLE_DEFENSE_ENABLED)
    log.warning("straddle-defense monitor toggled to %s via /control", new_val)
    try:
        from app.straddle_defense import effective_mode as _sd_eff
        send_telegram(
            settings,
            f"\U0001f6e1 Straddle Defense monitor {'STARTED' if new_val else 'STOPPED'} via /control "
            f"(mode {_sd_eff(settings)})",
        )
    except Exception as exc:
        log.warning("straddle-defense toggle: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/straddle-defense/mode")
async def cycle_straddle_defense_mode(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    from app.commodity_agents.notify import send_telegram
    from app.straddle_defense import effective_mode as _sd_eff

    new_mode = state.cycle_straddle_defense_mode(settings.STRADDLE_DEFENSE_MODE)
    eff = _sd_eff(settings)
    log.warning("straddle-defense mode cycled to %s (effective %s) via /control", new_mode, eff)
    try:
        note = (" — AUTO is unarmed (STRADDLE_DEFENSE_AUTO_EXECUTE=false), acting as SEMI_AUTO"
                if new_mode == "AUTO" and eff != "AUTO" else "")
        send_telegram(settings, f"\U0001f6e1 Straddle Defense mode: {new_mode}{note}")
    except Exception as exc:
        log.warning("straddle-defense mode: telegram notify failed: %s", exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/straddle-defense/hedge")
async def straddle_defense_manual_hedge(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    db: Session = Depends(get_db_session),
    straddle_key: str = Form(...),
) -> Response:
    """Build a wing-hedge proposal for the straddle; the user then approves it
    on the card (single execution path for manual and automatic hedges)."""
    from app.straddle_defense import propose_hedge

    try:
        action = propose_hedge(db, settings, straddle_key, "manual",
                               datetime.now(IST), "MANUAL")
        db.commit()
        if action is None:
            log.warning("manual hedge for %s: no proposal created (see logs)", straddle_key)
    except Exception as exc:
        db.rollback()
        log.error("manual hedge for %s failed: %s", straddle_key, exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/straddle-defense/hedge/decision")
async def straddle_defense_hedge_decision(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    db: Session = Depends(get_db_session),
    action_id: int = Form(...),
    token: str = Form(...),
    decision: str = Form(...),
) -> Response:
    from app.straddle_defense import decide_hedge

    try:
        ok, msg = decide_hedge(db, settings, action_id, token,
                               decision == "approve", datetime.now(IST))
        db.commit()
        log.warning("hedge decision #%d %s: %s (%s)", action_id, decision, ok, msg)
    except Exception as exc:
        db.rollback()
        log.error("hedge decision #%d failed: %s", action_id, exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/straddle-defense/unwind")
async def straddle_defense_unwind(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    db: Session = Depends(get_db_session),
    action_id: int = Form(...),
) -> Response:
    from app.storage import HedgeAction
    from app.straddle_defense import unwind_hedge

    try:
        action = db.get(HedgeAction, action_id)
        if action is not None:
            unwind_hedge(db, settings, action, datetime.now(IST), reason="manual")
        db.commit()
    except Exception as exc:
        db.rollback()
        log.error("hedge unwind #%d failed: %s", action_id, exc)
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/risk")
async def update_risk(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
    reset: str = Form(default=""),
    max_lots: str = Form(default=""),
    max_daily_loss: str = Form(default=""),
    sl_pct: str = Form(default=""),
    rr_ratio: str = Form(default=""),
    daily_profit_target: str = Form(default=""),
    sell_options_profit_pct: str = Form(default=""),
    entry_window_start: str = Form(default=""),
    entry_window_end: str = Form(default=""),
    no_entry_on_expiry_day: str = Form(default=""),
    max_trades_per_day: str = Form(default=""),
    max_open_positions: str = Form(default=""),
    capital_per_trade: str = Form(default=""),
    consecutive_losses_limit: str = Form(default=""),
    adx_threshold: str = Form(default=""),
) -> Response:
    if reset == "1":
        state.set_max_lots(None)
        state.set_max_daily_loss(None)
        state.set_sl_pct(None)
        state.set_rr_ratio(None)
        state.set_daily_profit_target(None)
        state.set_sell_options_profit_pct(None)
        state.set_entry_window_start(None)
        state.set_entry_window_end(None)
        state.set_no_entry_on_expiry_day(None)
        state.set_max_trades_per_day(None)
        state.set_max_open_positions(None)
        state.set_capital_per_trade(None)
        state.set_consecutive_losses_limit(None)
        state.set_adx_threshold(None)
        log.info("Risk params reset to .env defaults")
    else:
        try:
            if max_lots.strip():
                state.set_max_lots(int(max_lots))
            if max_daily_loss.strip():
                state.set_max_daily_loss(float(max_daily_loss))
            if sl_pct.strip():
                state.set_sl_pct(float(sl_pct) / 100.0)
            if rr_ratio.strip():
                state.set_rr_ratio(float(rr_ratio))
            if daily_profit_target.strip():
                state.set_daily_profit_target(float(daily_profit_target))
            if sell_options_profit_pct.strip():
                state.set_sell_options_profit_pct(float(sell_options_profit_pct) / 100.0)
            if entry_window_start.strip():
                state.set_entry_window_start(entry_window_start.strip())
            if entry_window_end.strip():
                state.set_entry_window_end(entry_window_end.strip())
            if no_entry_on_expiry_day.strip():
                state.set_no_entry_on_expiry_day(no_entry_on_expiry_day == "1")
            if max_trades_per_day.strip():
                state.set_max_trades_per_day(int(max_trades_per_day))
            if max_open_positions.strip():
                state.set_max_open_positions(int(max_open_positions))
            if capital_per_trade.strip():
                state.set_capital_per_trade(float(capital_per_trade))
            if consecutive_losses_limit.strip():
                state.set_consecutive_losses_limit(int(consecutive_losses_limit))
            if adx_threshold.strip():
                state.set_adx_threshold(float(adx_threshold))
            log.info(
                "Risk params updated: max_lots=%s max_loss=%s sl_pct=%s rr=%s "
                "profit_target=%s sell_ppt=%s entry_start=%s entry_end=%s no_expiry=%s "
                "max_trades=%s max_pos=%s capital=%s consec=%s",
                max_lots, max_daily_loss, sl_pct, rr_ratio,
                daily_profit_target, sell_options_profit_pct,
                entry_window_start, entry_window_end, no_entry_on_expiry_day,
                max_trades_per_day, max_open_positions, capital_per_trade, consecutive_losses_limit,
            )
        except ValueError:
            pass
    return Response(status_code=302, headers={"Location": "/control"})


@app.post("/control/hedge/{slug}")
async def update_hedge_tunables(
    slug: str,
    request: Request,
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    """Retune one hedge engine's rebalance thresholds. Applies next rebalance.

    One route for every engine: the form fields are whatever the registry says
    the engine has, so adding an underlying needs no new route. Values are
    clamped by `hedge_tunables.coerce` before they are stored — a band of 0 would
    breach on every tick and drain both the quote bucket and the margin pool, and
    a hand-posted form is not a trusted input.

    Nothing here touches the running engines directly. They re-resolve their
    thresholds at the top of each tick, so an edit lands on the next rebalance
    and never mid-decision.
    """
    from app import hedge_tunables

    engine = hedge_tunables.get_engine(slug)
    if engine is None:
        return Response(status_code=404, content=f"unknown hedge engine {slug!r}")

    form = await request.form()
    # An input matching the .env default clears the override rather than
    # pinning it, so /control keeps showing where the value comes from.
    _apply_hedge_tunables(settings, slug, dict(form), str(form.get("reset", "")) == "1")
    return Response(status_code=302, headers={"Location": "/control#settings"})


# ── Voice proxy — dashboard-auth'd wrappers so browser needs no token ─────────

import httpx as _httpx  # noqa: E402 — already in requirements.txt

_VOICE_BASE = "http://127.0.0.1:8000"


async def _voice_proxy(method: str, path: str, body: bytes, settings) -> Response:
    """Forward a voice API call with server-side token injection."""
    tok = settings.VOICE_AUTH_TOKEN
    if not tok:
        return Response(
            content='{"detail":"VOICE_AUTH_TOKEN not set on server"}',
            status_code=503, media_type="application/json",
        )
    async with _httpx.AsyncClient() as client:
        r = await client.request(
            method, f"{_VOICE_BASE}{path}",
            content=body,
            headers={"Content-Type": "application/json", "X-Voice-Auth-Token": tok},
            timeout=30.0,
        )
    return Response(content=r.content, status_code=r.status_code, media_type="application/json")


@app.post("/control/voice/proxy/transcribe")
async def vp_transcribe(
    request: Request,
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    return await _voice_proxy("POST", "/voice/transcribe", await request.body(), settings)


@app.post("/control/voice/proxy/confirm")
async def vp_confirm(
    request: Request,
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    return await _voice_proxy("POST", "/voice/confirm", await request.body(), settings)


@app.post("/control/voice/proxy/cancel")
async def vp_cancel(
    request: Request,
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    return await _voice_proxy("POST", "/voice/cancel", await request.body(), settings)


@app.get("/control/voice/proxy/status")
async def vp_status(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    admin_tok = settings.ADMIN_AUTH_TOKEN
    if not admin_tok:
        return Response(
            content='{"detail":"ADMIN_AUTH_TOKEN not set on server"}',
            status_code=503, media_type="application/json",
        )
    async with _httpx.AsyncClient() as client:
        r = await client.get(
            f"{_VOICE_BASE}/admin/voice/status",
            headers={"X-Admin-Token": admin_tok},
            timeout=10.0,
        )
    return Response(content=r.content, status_code=r.status_code, media_type="application/json")


@app.post("/control/voice/proxy/toggle")
async def vp_toggle(
    _: None = Depends(_auth_guard),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    admin_tok = settings.ADMIN_AUTH_TOKEN
    if not admin_tok:
        return Response(
            content='{"detail":"ADMIN_AUTH_TOKEN not set on server"}',
            status_code=503, media_type="application/json",
        )
    async with _httpx.AsyncClient() as client:
        r = await client.post(
            f"{_VOICE_BASE}/admin/voice/toggle",
            headers={"X-Admin-Token": admin_tok},
            timeout=10.0,
        )
    return Response(content=r.content, status_code=r.status_code, media_type="application/json")


@app.get("/control/voice/proxy/pending-orders")
async def vp_pending_orders(
    _: None = Depends(_auth_guard),
    session: Session = Depends(get_db_session),
) -> Response:
    today_start = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        session.query(Order)
        .filter(
            Order.order_type == "LIMIT",
            Order.status == "PENDING",
            Order.placed_at >= today_start,
        )
        .order_by(Order.placed_at.desc())
        .all()
    )
    data = [
        {
            "id": r.id,
            "kite_order_id": r.kite_order_id,
            "tradingsymbol": r.tradingsymbol,
            "transaction_type": r.transaction_type,
            "quantity": r.quantity,
            "price": r.price,
            "placed_at": r.placed_at.strftime("%H:%M:%S") if r.placed_at else "--",
            "dry_run": r.dry_run,
        }
        for r in rows
    ]
    return Response(content=json.dumps({"pending_limit_orders": data}), media_type="application/json")


@app.post("/control/voice/proxy/cancel-order")
async def vp_cancel_order(
    request: Request,
    _: None = Depends(_auth_guard),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_current_settings),
) -> Response:
    body = await request.json()
    order_id = body.get("order_id")
    if not order_id:
        return Response(content='{"detail":"order_id required"}', status_code=400, media_type="application/json")
    order = session.get(Order, int(order_id))
    if order is None or order.status != "PENDING":
        return Response(
            content='{"detail":"Order not found or not in PENDING status"}',
            status_code=404, media_type="application/json",
        )
    if not _dry_run(settings) and order.kite_order_id:
        try:
            kite_client = get_session_manager().get_kite()
            kite_client.cancel_order(variety=order.variety, order_id=order.kite_order_id)
        except Exception as exc:
            log.warning("vp_cancel_order: kite cancel failed order_id=%s: %s", order_id, exc)
    order.status = "CANCELLED"
    order.updated_at = datetime.now(IST)
    session.commit()
    return Response(
        content=json.dumps({"status": "cancelled", "order_id": order_id}),
        media_type="application/json",
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/auth/status")
async def auth_status(settings: Settings = Depends(get_current_settings)) -> dict:
    try:
        token_info = get_session_manager().get_token_info()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=f"Session manager not configured: {exc}")
    checked_at = get_last_checked_at()
    return {
        "session_valid": token_info["is_valid"],
        "token_age_hours": token_info["age_hours"],
        "reason": token_info["reason"],
        "dry_run": settings.DRY_RUN,
        "checked_at": checked_at.isoformat() if checked_at is not None else None,
    }
