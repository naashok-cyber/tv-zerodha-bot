"""Deep-ITM roll — the first rung of the NG band + F-move and SILVERM hedges.

When a hedge fires, the shorts on the losing side have usually gone in the
money. A deep-ITM short (|δ| ≥ 0.65) has little time value left to earn but
carries nearly a futures position's δ, and it locks SPAN margin. The SELL-first
ladder answered that by adding *more* shorts on the other side — more γ, more
margin — and on 2026-10-16 both CE sells were margin-rejected mid-crash.

This rung instead:
  1. buys back losing-side shorts at |δ| ≥ `itm_delta`, most ITM first, and
  2. only if the buy-back overshoots past flat, SELLs same-type ATM lots to
     pull δ back — sized by δ, never more lots than were bought back.

The (buy-back lots, sell lots) pair is chosen by exhaustive search (the space is
tiny): the fewest lots that land |δ| inside `tol`, ties to the smaller |δ|.
Matching lot counts one-for-one is *not* neutral — an ITM lot carries ~0.73 of
δ against ATM's ~0.47, so a 10-for-10 roll left 2026-10-16's book at +1144.

The SELL half is skipped (buy-back only) while a vega-guard IV episode is open
in any mode, inside `min_days_for_sell` of expiry, once `sell_rolls_per_day`
rolls have sold today, or when the ATM book is too wide. Nothing qualifying →
`try_roll` returns None and the caller runs its normal ladder.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

log = logging.getLogger(__name__)

SLUG = "ng_roll"


@dataclass(frozen=True)
class RollConfig:
    itm_delta: float
    max_buyback_lots: int
    sell_rolls_per_day: int
    min_days_for_sell: float
    max_spread_pct: float


def config(settings: Any, slug: str = SLUG) -> Optional[RollConfig]:
    """This tick's roll config, or None while the rung is switched off.

    `slug` picks the scrip's tunables block (`ng_roll`, `silverm_roll`)."""
    from app import hedge_tunables

    t = hedge_tunables.all_effective(settings, slug)
    if not int(t["enabled"]):
        return None
    return RollConfig(
        itm_delta=float(t["itm_delta"]),
        max_buyback_lots=int(t["max_buyback_lots"]),
        sell_rolls_per_day=int(t["sell_rolls_per_day"]),
        min_days_for_sell=float(t["min_days_for_sell"]),
        max_spread_pct=float(t["max_spread_pct"]),
    )


# ── pure pieces (unit-tested) ────────────────────────────────────────────────

@dataclass
class RollLeg:
    sym: str
    inst: Any
    qty: int        # signed lots (MCX option lot_size = 1)
    delta: float    # per unit
    bid: float = 0.0
    ask: float = 0.0


@dataclass
class RollPlan:
    buybacks: list[tuple[RollLeg, int]]   # (leg, lots to buy back)
    sell: Optional[RollLeg]               # ATM leg to SELL, or None
    sell_lots: int
    delta_before: float
    delta_after: float

    @property
    def buyback_lots(self) -> int:
        return sum(n for _, n in self.buybacks)

    @property
    def lots_traded(self) -> int:
        return self.buyback_lots + self.sell_lots

    def describe(self) -> str:
        parts = [f"BUY {n} {l.sym}" for l, n in self.buybacks]
        if self.sell is not None and self.sell_lots:
            parts.append(f"SELL {self.sell_lots} {self.sell.sym}")
        return " + ".join(parts)


def spread_ok(bid: float, ask: float, max_pct: float) -> bool:
    """A one-sided or crossed book is not tradable at a known cost."""
    if bid <= 0 or ask <= 0 or ask < bid:
        return False
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid * 100.0 <= max_pct


def plan(
    total_delta: float,
    legs: list[RollLeg],
    lot_units: int,
    tol: float,
    itm_delta: float,
    max_buyback_lots: int,
    max_spread_pct: float,
    sell: Optional[RollLeg] = None,
) -> Optional[RollPlan]:
    """Best (buy-back, sell) pair, or None when no deep-ITM losing short exists
    or no combination improves |δ|.

    Buying back a short adds +δ_unit × units per lot; selling adds −δ_unit ×
    units. A losing short is one whose position δ has the book's sign.
    """
    if total_delta == 0:
        return None
    sgn = 1.0 if total_delta > 0 else -1.0

    eligible = [
        l for l in legs
        if l.qty < 0
        and abs(l.delta) >= itm_delta
        and sgn * (l.qty * l.delta) > 0
        and spread_ok(l.bid, l.ask, max_spread_pct)
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda l: abs(l.delta), reverse=True)

    # One entry per lot, most ITM first, capped.
    seq: list[RollLeg] = []
    for l in eligible:
        for _ in range(abs(l.qty)):
            if len(seq) >= max_buyback_lots:
                break
            seq.append(l)

    sell_add = 0.0
    if sell is not None:
        sell_add = -sell.delta * lot_units
        # Only a same-direction pull-back is a valid correction, and never
        # re-sell a strike this roll is buying back.
        if sgn * sell_add <= 0 or any(sell.sym == l.sym for l in eligible):
            sell = None

    best: tuple | None = None   # (feasible_rank, lots, |after|, k, m, after)
    after_k = total_delta
    for k in range(1, len(seq) + 1):
        after_k += seq[k - 1].delta * lot_units
        for m in range(0, (k if sell is not None else 0) + 1):
            after = after_k + m * sell_add
            key = (0, k + m, abs(after)) if abs(after) <= tol else (1, abs(after), k + m)
            if best is None or key < best[0]:
                best = (key, k, m, after)

    if best is None:
        return None
    _, k, m, after = best
    if abs(after) >= abs(total_delta):
        return None

    counts: dict[str, int] = {}
    for l in seq[:k]:
        counts[l.sym] = counts.get(l.sym, 0) + 1
    buybacks = [(l, counts[l.sym]) for l in eligible if l.sym in counts]
    return RollPlan(buybacks, sell if m else None, m, total_delta, after)


# ── state (sell-roll counter, per underlying, resets daily) ──────────────────

def _state_path(settings: Any) -> str:
    return getattr(settings, "NG_ITM_ROLL_STATE_PATH", "data/ng_itm_roll_state.json")


def _load_state(settings: Any, today: str) -> dict:
    path = _state_path(settings)
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception:
        data = {}
    return data if data.get("date") == today else {"date": today}


def _save_state(settings: Any, s: dict) -> None:
    path = _state_path(settings)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump(s, f, indent=2)
    except Exception as exc:
        log.error("[itm_roll] failed to save state %s: %s", path, exc)


# ── live wiring ──────────────────────────────────────────────────────────────

def _book(quote: dict) -> tuple[float, float, float]:
    d = (quote or {}).get("depth") or {}
    bid = float(((d.get("buy") or [{}])[0] or {}).get("price") or 0)
    ask = float(((d.get("sell") or [{}])[0] or {}).get("price") or 0)
    return bid, ask, float((quote or {}).get("last_price") or 0)


def legs_from(per_leg: list[tuple], quotes: dict, exchange: str) -> list[RollLeg]:
    """`per_leg` rows are (sym, inst, qty, delta_per_unit, ...) as hedge_core builds them."""
    out = []
    for row in per_leg:
        sym, inst, qty, d_unit = row[0], row[1], int(row[2]), float(row[3])
        bid, ask, _ = _book(quotes.get(f"{exchange}:{sym}") or {})
        out.append(RollLeg(sym, inst, qty, d_unit, bid, ask))
    return out


def _episode_open(settings: Any, underlying: str) -> bool:
    """Any vega-guard episode, ALERT included — the roll is new behaviour, so it
    does not get to sell into rising IV just because the guard is shadowing."""
    from app import vega_guard

    return bool((vega_guard._load(settings).get(underlying.lower()) or {}).get("episode"))


def _mirror_position(session: Any, exchange: str, sym: str, signed_qty: int,
                     now: datetime, prefix: str) -> None:
    from app.storage import ClosedTrade, Order, Position

    pos = (
        session.query(Position)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(
            Position.tradingsymbol == sym,
            Position.exchange == exchange,
            ClosedTrade.id == None,  # noqa: E711
            Order.dry_run == False,  # noqa: E712 — real hedge must not mutate paper rows
        )
        .first()
    )
    if pos is None:
        log.warning("%s [ROLL] no open Position row for %s — squareoff still closes "
                    "it via kite.positions", prefix, sym)
        return
    old = pos.quantity
    pos.quantity = old + signed_qty
    pos.last_updated_at = now
    session.commit()
    log.info("%s [ROLL] Position.id=%d qty %d → %d", prefix, pos.id, old, pos.quantity)


@dataclass
class RollResult:
    ok: bool
    dry_run: bool = False
    delta_after: float = 0.0
    desc: str = ""
    sold: bool = False
    order_ids: list = field(default_factory=list)


def try_roll(
    *,
    kite: Any,
    session: Any,
    settings: Any,
    cfg: RollConfig,
    underlying: str,
    exchange: str,
    opt_expiry: Any,
    F: float,
    T: float,
    lot_units: int,
    total_delta: float,
    tol: float,
    legs: list[RollLeg],
    prefix: str,
    now: datetime,
) -> Optional[RollResult]:
    """Plan and place one roll. None = nothing to roll (run the normal ladder).
    A result with ok=False and no dry_run means every buy-back failed — the
    caller should also fall through to its ladder."""
    from app.greeks import compute_delta
    from app.hedge_core import _limit_then_market, _telegram_notify
    from app.hedge_ladder import _pick_atm
    from app.orders import throttled_quote_call

    st = _load_state(settings, now.date().isoformat())
    sold_today = int(st.get(f"{underlying.lower()}_sell_rolls", 0))
    days_left = T * 365.25

    block = []
    if sold_today >= cfg.sell_rolls_per_day:
        block.append(f"{sold_today}/{cfg.sell_rolls_per_day} sell-rolls today")
    if days_left < cfg.min_days_for_sell:
        block.append(f"{days_left:.1f}d to expiry < {cfg.min_days_for_sell:g}")
    if _episode_open(settings, underlying):
        block.append("vega episode open")

    sell_leg: Optional[RollLeg] = None
    if not block:
        typ = "PE" if total_delta > 0 else "CE"
        inst = _pick_atm(session, underlying, exchange, opt_expiry, typ, F)
        if inst is None:
            block.append(f"no ATM {typ}")
        else:
            full = f"{exchange}:{inst.tradingsymbol}"
            try:
                bid, ask, ltp = _book(throttled_quote_call(kite.quote, [full]).get(full) or {})
            except Exception as exc:
                log.warning("%s [ROLL] ATM quote %s failed: %s", prefix, inst.tradingsymbol, exc)
                bid = ask = ltp = 0.0
            px = (bid + ask) / 2.0 if bid > 0 and ask > 0 else ltp
            d = compute_delta(inst, px, F, T).delta if px > 0 else None
            if d is None:
                block.append(f"δ unsolvable for {inst.tradingsymbol}")
            elif not spread_ok(bid, ask, cfg.max_spread_pct):
                block.append(f"{inst.tradingsymbol} spread too wide ({bid}/{ask})")
            else:
                sell_leg = RollLeg(inst.tradingsymbol, inst, 0, d, bid, ask)

    p = plan(total_delta, legs, lot_units, tol, cfg.itm_delta, cfg.max_buyback_lots,
             cfg.max_spread_pct, sell_leg)
    if p is None:
        log.info("%s [ROLL] no deep-ITM losing short (|δ| ≥ %.2f, spread ≤ %.1f%%) "
                 "improves δ=%+.0f — normal ladder", prefix, cfg.itm_delta,
                 cfg.max_spread_pct, total_delta)
        return None

    sell_note = f" (SELL blocked: {'; '.join(block)})" if block else ""
    log.info("%s [ROLL] plan: %s → δ %+.0f → %+.0f (tol ±%.0f)%s",
             prefix, p.describe(), p.delta_before, p.delta_after, tol, sell_note)

    if settings.DRY_RUN:
        _telegram_notify(settings, f"{underlying} ITM-roll DRY: would {p.describe()}\n"
                                   f"  δ {p.delta_before:+.0f} → {p.delta_after:+.0f}{sell_note}")
        return RollResult(ok=False, dry_run=True, delta_after=p.delta_after, desc=p.describe())

    # Buy-backs first: they free the margin the sell will need.
    after = total_delta
    done: list[str] = []
    oids: list = []
    filled = 0
    all_filled = True
    for leg, n in p.buybacks:
        qty = n * leg.inst.lot_size
        oid, mode = _limit_then_market(kite, leg.inst, "BUY", qty, settings)
        if oid is None:
            log.warning("%s [ROLL] BUY-back %d %s failed (%s) — stopping", prefix, n, leg.sym, mode)
            all_filled = False
            break
        oids.append(oid)
        filled += n
        after += n * leg.delta * lot_units
        done.append(f"BUY {n} {leg.sym}")
        _mirror_position(session, exchange, leg.sym, qty, now, prefix)

    if not filled:
        _telegram_notify(settings, f"{underlying} ITM-roll FAILED: no buy-back filled "
                                   f"({p.describe()}) — falling back to the ladder")
        return RollResult(ok=False)

    sold = False
    m = p.sell_lots
    if p.sell is not None and not all_filled:
        # Re-solve against what actually filled; still never more than bought back.
        add = -p.sell.delta * lot_units
        m = min(range(0, filled + 1), key=lambda j: abs(after + j * add))
    if p.sell is not None and m > 0:
        qty = m * p.sell.inst.lot_size
        oid, mode = _limit_then_market(kite, p.sell.inst, "SELL", qty, settings)
        if oid is None:
            log.warning("%s [ROLL] SELL %d %s failed (%s) — buy-back stands, δ %+.0f",
                        prefix, m, p.sell.sym, mode, after)
        else:
            oids.append(oid)
            after += -m * p.sell.delta * lot_units
            done.append(f"SELL {m} {p.sell.sym}")
            sold = True
            _mirror_position(session, exchange, p.sell.sym, -qty, now, prefix)
            st[f"{underlying.lower()}_sell_rolls"] = sold_today + 1

    st[f"{underlying.lower()}_rolls"] = int(st.get(f"{underlying.lower()}_rolls", 0)) + 1
    _save_state(settings, st)

    desc = " + ".join(done)
    log.info("%s [ROLL] done: %s → est δ %+.0f", prefix, desc, after)
    _telegram_notify(
        settings,
        f"{underlying} ITM-roll: {desc}\n"
        f"  δ before: {total_delta:+.0f} → est after: {after:+.0f}\n"
        f"  deep-ITM at |δ| ≥ {cfg.itm_delta:.2f}{sell_note}",
    )
    return RollResult(ok=True, delta_after=after, desc=desc, sold=sold, order_ids=oids)
