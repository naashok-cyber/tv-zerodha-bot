"""Shared hedge order ladder: SELL option → BUY opposite option → futures.

`hedge_core.process_underlying` has carried this chain inline since the NG band
engine was written, but every other engine placed a single order and gave up on
rejection — a margin-blocked tick left the book unhedged with nothing but a
Telegram to show for it. This module is that chain, callable from any engine.

Rung order, and why:
  1. SELL the deficit-side option. Earns premium, so the hedge pays for itself.
     Blocked when margin is short — MCX shorts lock SPAN + exposure.
  2. BUY the opposite-type option. Costs premium but locks no margin, so it
     clears when rung 1 is margin-blocked. Also adds long γ back to a short-γ
     book.
  3. Futures. δ=±1/unit exactly, no γ/θ/vega, but the coarsest instrument on the
     ladder — one lot is `lot_units` of δ. On underlyings whose residual
     tolerance is finer than that (silver: 5 kg/lot against ~1 kg tolerance) a
     futures hedge overshoots and the book ping-pongs; pass
     `allow_futures=False` there.

Each rung re-solves its own lot count. Delta-per-lot differs by rung, so reusing
rung 1's size would over- or under-hedge — that bug is why the sizing lives here
and not at the call site.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

log = logging.getLogger(__name__)


@dataclass
class LadderResult:
    """Outcome of one ladder run. `order_id is None` means every rung failed."""
    order_id: Optional[str] = None
    mode: str = "NOT_ATTEMPTED"
    instrument: Any = None
    side: str = ""
    qty: int = 0
    added_delta: float = 0.0
    action_desc: str = ""
    rung: str = "NONE"

    @property
    def ok(self) -> bool:
        return self.order_id is not None


def _pick_atm(session: Any, name: str, exchange: str, expiry: Any,
              opt_type: str, F: float) -> Any:
    from app.storage import Instrument

    candidates = (
        session.query(Instrument)
        .filter(
            Instrument.name == name,
            Instrument.instrument_type == opt_type,
            Instrument.exchange == exchange,
            Instrument.expiry == expiry,
        )
        .all()
    )
    if not candidates:
        return None
    return min(candidates, key=lambda inst: abs(float(inst.strike or 0) - F))


def _size_lots(excess: float, delta_per_unit: float, lot_units: int, cap: int,
               rounding: str) -> int:
    """Lots for one rung. `rounding="round"` keeps the F-move engines' sizing:
    they target δ=0 rather than a band edge, so ceil systematically overshoots
    and flips the sign."""
    from app.hedge_core import _lots_for

    if rounding != "round":
        return _lots_for(excess, delta_per_unit, lot_units, cap)
    per_lot = abs(delta_per_unit) * lot_units
    if per_lot <= 0 or excess <= 0:
        return 1
    return max(1, min(int(cap), round(excess / per_lot)))


def _delta_per_unit(kite: Any, inst: Any, exchange: str, F: float, T: float,
                    prefix: str) -> Optional[float]:
    from app.greeks import compute_delta
    from app.orders import throttled_quote_call

    full = f"{exchange}:{inst.tradingsymbol}"
    try:
        ltp = float(
            throttled_quote_call(kite.ltp, [full]).get(full, {}).get("last_price") or 0
        )
    except Exception as exc:
        log.warning("%s [LADDER] LTP for %s failed: %s", prefix, inst.tradingsymbol, exc)
        return None
    if ltp <= 0:
        return None
    return compute_delta(inst, ltp, F, T).delta


def execute(
    *,
    kite: Any,
    session: Any,
    settings: Any,
    name: str,
    exchange: str,
    opt_expiry: Any,
    F: float,
    T: float,
    lot_units: int,
    total_delta: float,
    excess: float,
    max_lots: int,
    prefix: str,
    allow_futures: bool = True,
    lot_rounding: str = "ceil",
) -> LadderResult:
    """Run SELL → BUY-opposite → futures until one fills.

    `total_delta` is the book's signed delta in underlying units; `excess` is how
    much of it this hedge should remove. Positive delta means the book is long,
    so the deficit side is CE (sell calls) and the opposite is PE (buy puts).
    """
    from app.expiry_resolver import resolve_underlying_future
    from app.hedge_core import _limit_then_market

    res = LadderResult()
    sell_type = "CE" if total_delta > 0 else "PE"
    buy_type = "PE" if total_delta > 0 else "CE"

    # ── Rung 1: SELL the deficit-side option ────────────────────────────────
    sell_inst = _pick_atm(session, name, exchange, opt_expiry, sell_type, F)
    if sell_inst is not None:
        d_unit = _delta_per_unit(kite, sell_inst, exchange, F, T, prefix)
        if d_unit is None:
            log.warning("%s [LADDER-1] δ unsolvable for %s — skipping to BUY rung",
                        prefix, sell_inst.tradingsymbol)
            res.mode = "INSUFFICIENT_FUNDS"  # force fall-through
        else:
            lots = _size_lots(excess, d_unit, lot_units, max_lots, lot_rounding)
            qty = lots * sell_inst.lot_size
            added = -qty * d_unit * lot_units
            log.info(
                "%s [LADDER-1] SELL %d lot %s (δ_unit=%+.4f, adds %+.2f) → proj δ=%+.2f",
                prefix, lots, sell_inst.tradingsymbol, d_unit, added, total_delta + added,
            )
            oid, mode = _limit_then_market(kite, sell_inst, "SELL", qty, settings)
            res.mode = mode
            if oid is not None:
                return LadderResult(
                    oid, mode, sell_inst, "SELL", qty, added,
                    f"SELL {lots} lot {sell_inst.tradingsymbol}", "SELL_OPTION",
                )
            log.warning("%s [LADDER-1] SELL %s failed (%s)",
                        prefix, sell_inst.tradingsymbol, mode)
    else:
        log.warning("%s [LADDER-1] no %s instrument at expiry %s",
                    prefix, sell_type, opt_expiry)
        res.mode = "INSUFFICIENT_FUNDS"

    # ── Rung 2: BUY the opposite-type option ────────────────────────────────
    # Only worth trying when margin was the blocker; a rejected order for any
    # other reason (bad expiry, frozen contract) will fail the same way here.
    if res.mode != "INSUFFICIENT_FUNDS":
        return res

    buy_inst = _pick_atm(session, name, exchange, opt_expiry, buy_type, F)
    if buy_inst is not None:
        d_unit = _delta_per_unit(kite, buy_inst, exchange, F, T, prefix)
        if d_unit is None:
            log.warning("%s [LADDER-2] δ unsolvable for %s — trying futures",
                        prefix, buy_inst.tradingsymbol)
        else:
            lots = _size_lots(excess, d_unit, lot_units, max_lots, lot_rounding)
            qty = lots * buy_inst.lot_size
            # BUY adds +qty × δ_unit × units. δ_PE is negative, so buying puts
            # reduces a positive book delta; δ_CE is positive and lifts a
            # negative one.
            added = qty * d_unit * lot_units
            log.info(
                "%s [LADDER-2] margin-blocked SELL → BUY %d lot %s "
                "(δ_unit=%+.4f, adds %+.2f) → proj δ=%+.2f",
                prefix, lots, buy_inst.tradingsymbol, d_unit, added, total_delta + added,
            )
            oid, mode = _limit_then_market(kite, buy_inst, "BUY", qty, settings)
            if oid is not None:
                return LadderResult(
                    oid, mode, buy_inst, "BUY", qty, added,
                    f"BUY {lots} lot {buy_inst.tradingsymbol}", "BUY_OPPOSITE",
                )
            res.mode = mode
            log.warning("%s [LADDER-2] BUY %s failed (%s)",
                        prefix, buy_inst.tradingsymbol, mode)
    else:
        log.warning("%s [LADDER-2] no %s instrument at expiry %s",
                    prefix, buy_type, opt_expiry)

    # ── Rung 3: futures ─────────────────────────────────────────────────────
    if not allow_futures:
        log.warning(
            "%s [LADDER-3] futures rung disabled for %s (one lot = %d units of δ "
            "would overshoot the residual band) — no hedge applied",
            prefix, name, lot_units,
        )
        return res

    # Hedge with the contract the options settle into, not the nearest one —
    # a different month leaves the basis unhedged (see resolve_underlying_future).
    fut_inst = resolve_underlying_future(session, name, exchange, opt_expiry)
    if fut_inst is None:
        log.error("%s [LADDER-3] no FUT instrument for expiry %s", prefix, opt_expiry)
        return res

    fut_side = "SELL" if total_delta > 0 else "BUY"
    fut_lots = _size_lots(excess, 1.0, lot_units, max_lots, lot_rounding)
    fut_qty = fut_lots * fut_inst.lot_size
    fut_added = (-1 if fut_side == "SELL" else 1) * fut_qty * lot_units
    log.info(
        "%s [LADDER-3] options blocked → %s %d lot %s (adds %+.2f) → proj δ=%+.2f",
        prefix, fut_side, fut_lots, fut_inst.tradingsymbol, fut_added,
        total_delta + fut_added,
    )
    oid, mode = _limit_then_market(kite, fut_inst, fut_side, fut_qty, settings)
    if oid is not None:
        return LadderResult(
            oid, mode, fut_inst, fut_side, fut_qty, fut_added,
            f"{fut_side} {fut_lots} lot {fut_inst.tradingsymbol}", "FUTURES",
        )
    res.mode = mode
    log.error("%s [LADDER] all rungs failed (mode=%s, δ=%+.2f)",
              prefix, mode, total_delta)
    return res
