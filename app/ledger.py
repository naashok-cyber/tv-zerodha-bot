"""Append-only event ledger — Aegis Phase 1, written in shadow.

What it is for: the bot's picture of its own book is spread over the `orders`
/ `positions` tables (which drift — see the flat-book rule), 17 JSON state
files and the hedge engines' memories. None of them can answer "what did we
send, what filled, and does that add up to what Kite holds?". The ledger
records three kinds of fact, each tagged with the instance that owns it:

* ``ORDER_PLACED`` / ``ORDER_ERROR`` — every call to Kite's ``place_order``,
  written by ``app/gateway.py`` with the engine that made it (``source``) and
  anything its shadow checks would have refused.
* ``FILL`` / ``ORDER_REJECTED`` / ``ORDER_CANCELLED`` — every terminal order
  update for the account, from the order socket and, as a backstop for socket
  gaps, from ``kite.orders()`` in the reconcile job. Manual and GTT-triggered
  orders land here too, which is what lets a replay add up.
* ``SNAPSHOT`` — ``kite.positions()`` at the first reconcile of each day.

``reconcile`` replays the oldest snapshot of the last week plus every fill
after it and compares the result with what Kite reports now. A week of
zero unexplained differences is Phase 1's exit check.

Rules this module keeps:

* **It never raises into a caller.** A ledger write sits on the order path;
  a locked database or a bad payload must cost a log line, not an order.
* **Nothing that places orders reads it.** Turning ``LEDGER_ENABLED`` off
  changes no order the bot places. One guard does read it: hedge orders carry
  Kite tag ``orders.HEDGE_TAG`` and are no longer booked as ``ClosedTrade``
  rows, so ``hedge_realized_pnl`` is how their losses reach the daily-loss cap.
* **Rows are never updated or deleted.** Re-recording the same broker fact is
  made a no-op by ``dedupe_key`` + a unique index, not by checking first.
"""
from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy.exc import IntegrityError

from app.config import IST, get_settings

log = logging.getLogger(__name__)

__all__ = [
    "configure", "append", "record_order_update", "origin_of", "backfill_from_kite",
    "snapshot_positions", "replay", "reconcile", "recent", "hedge_realized_pnl",
    "hedge_days",
]

_factory: Callable[[], Any] | None = None
_lock = threading.Lock()
# kite_order_id -> engine that placed it, for the misbooking check. Bounded by
# a day's orders; cleared when it passes _ORIGIN_CAP so a long-lived process
# cannot grow it without limit.
_origins: dict[str, str] = {}
_ORIGIN_CAP = 5000
_last_mismatch: set[str] = set()

_TERMINAL = {"COMPLETE": "FILL", "REJECTED": "ORDER_REJECTED", "CANCELLED": "ORDER_CANCELLED"}


def configure(session_factory: Callable[[], Any] | None) -> None:
    global _factory
    _factory = session_factory


def _enabled() -> bool:
    try:
        return bool(get_settings().LEDGER_ENABLED) and _factory is not None
    except Exception:
        return False


def _instance() -> str:
    try:
        return str(get_settings().INSTANCE_ID or "A")
    except Exception:
        return "A"


def append(kind: str, *, source: str | None = None, kite_order_id: str | None = None,
           dedupe_key: str | None = None, exchange: str | None = None,
           tradingsymbol: str | None = None, product: str | None = None,
           side: str | None = None, qty: int | None = None, price: float | None = None,
           payload: dict | None = None, ts: datetime | None = None) -> bool:
    """Write one event. True if a row was added, False if skipped or a duplicate."""
    if kite_order_id and source and kind == "ORDER_PLACED":
        if len(_origins) > _ORIGIN_CAP:
            _origins.clear()
        _origins[str(kite_order_id)] = source
    if not _enabled():
        return False
    from app.storage import LedgerEvent
    row = LedgerEvent(
        ts=ts or datetime.now(IST), instance=_instance(), kind=kind,
        source=(source or None) and source[:96],
        kite_order_id=str(kite_order_id) if kite_order_id else None,
        dedupe_key=dedupe_key, exchange=exchange, tradingsymbol=tradingsymbol,
        product=product, side=side, qty=int(qty) if qty is not None else None,
        price=float(price) if price is not None else None,
        payload=json.dumps(payload, default=str) if payload else None,
    )
    try:
        with _lock, _factory() as s:
            s.add(row)
            s.commit()
        return True
    except IntegrityError:
        return False                      # already recorded — the point of dedupe_key
    except Exception as exc:
        log.warning("[ledger] %s write failed: %s", kind, exc)
        return False


def origin_of(kite_order_id: str) -> str | None:
    """The engine that placed this order through the gateway in this process."""
    return _origins.get(str(kite_order_id))


def _fill_ts(data: dict) -> datetime | None:
    raw = data.get("exchange_update_timestamp") or data.get("exchange_timestamp") \
        or data.get("order_timestamp")
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=IST)
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=IST)
        except ValueError:
            return None
    return None


def record_order_update(data: dict, *, via: str = "socket") -> bool:
    """Record a terminal order update (socket postback or a kite.orders() row)."""
    status = str(data.get("status") or "")
    kind = _TERMINAL.get(status)
    oid = str(data.get("order_id") or "")
    if kind is None or not oid:
        return False
    filled = int(data.get("filled_quantity") or 0)
    if kind == "FILL" and filled <= 0:
        return False
    return append(
        kind, source=_origins.get(oid) or (f"tag:{data['tag']}" if data.get("tag") else "external"),
        kite_order_id=oid, dedupe_key=f"{kind}:{oid}",
        exchange=data.get("exchange"), tradingsymbol=data.get("tradingsymbol"),
        product=data.get("product"), side=data.get("transaction_type"),
        qty=filled if kind == "FILL" else int(data.get("quantity") or 0),
        price=float(data.get("average_price") or 0.0) if kind == "FILL" else None,
        payload={"via": via, "tag": data.get("tag"), "order_type": data.get("order_type"),
                 "status_message": data.get("status_message")},
        ts=_fill_ts(data),
    )


def backfill_from_kite(kite: Any) -> int:
    """Record any terminal order today's socket missed. Returns rows added."""
    added = 0
    for o in kite.orders() or []:
        if record_order_update(o, via="backfill"):
            added += 1
    return added


def _key(exchange: Any, symbol: Any, product: Any) -> str:
    return f"{exchange}:{symbol}:{product}"


def _kite_net(kite: Any) -> dict[str, int]:
    net = (kite.positions() or {}).get("net", []) or []
    return {_key(p.get("exchange"), p.get("tradingsymbol"), p.get("product")):
            int(p.get("quantity") or 0) for p in net if int(p.get("quantity") or 0) != 0}


def snapshot_positions(kite: Any) -> dict[str, int]:
    pos = _kite_net(kite)
    append("SNAPSHOT", source="reconcile", payload={"positions": pos},
           dedupe_key=f"SNAPSHOT:{datetime.now(IST).date().isoformat()}")
    return pos


def _rows(session: Any, since: datetime, kinds: tuple[str, ...]) -> list[Any]:
    from app.storage import LedgerEvent
    return (session.query(LedgerEvent)
            .filter(LedgerEvent.instance == _instance(), LedgerEvent.kind.in_(kinds),
                    LedgerEvent.ts >= since)
            .order_by(LedgerEvent.ts, LedgerEvent.id).all())


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=IST)


def replay(days: int = 7) -> tuple[dict[str, int], datetime | None, int]:
    """Positions implied by the oldest snapshot in `days` plus every later fill.

    Returns (positions, snapshot time, fills applied). With no snapshot yet the
    replay has no starting book and returns ({}, None, 0).
    """
    if _factory is None:
        return {}, None, 0
    since = datetime.now(IST) - timedelta(days=days)
    with _factory() as s:
        snaps = _rows(s, since, ("SNAPSHOT",))
        if not snaps:
            return {}, None, 0
        base = snaps[0]
        base_ts = _aware(base.ts)
        book: dict[str, int] = defaultdict(int)
        book.update(json.loads(base.payload or "{}").get("positions", {}))
        n = 0
        for f in _rows(s, base_ts, ("FILL",)):
            if _aware(f.ts) <= base_ts:
                continue
            signed = int(f.qty or 0) * (1 if (f.side or "").upper() == "BUY" else -1)
            book[_key(f.exchange, f.tradingsymbol, f.product)] += signed
            n += 1
    return {k: v for k, v in book.items() if v != 0}, base_ts, n


def _expired(key: str) -> bool:
    """A leg that left the book by expiry has no fill — that is not a mismatch."""
    if _factory is None:
        return False
    from app.storage import Instrument
    exchange, symbol, _ = key.split(":", 2)
    with _factory() as s:
        inst = (s.query(Instrument)
                .filter(Instrument.tradingsymbol == symbol, Instrument.exchange == exchange)
                .first())
    exp = getattr(inst, "expiry", None) if inst is not None else None
    return exp is not None and exp < datetime.now(IST).date()


def reconcile(kite: Any, days: int = 7) -> dict:
    """Backfill missed fills, snapshot once a day, replay, compare with Kite.

    A difference is reported as *persistent* only when the previous run saw
    it too: a fill can land in `positions()` a moment before its order update,
    and one run's race is not a fault.
    """
    global _last_mismatch
    added = backfill_from_kite(kite)
    snapshot_positions(kite)              # no-op after the first run of the day
    implied, base_ts, n_fills = replay(days)
    live = _kite_net(kite)
    diffs = {}
    for k in sorted(set(implied) | set(live)):
        if implied.get(k, 0) != live.get(k, 0) and not (k not in live and _expired(k)):
            diffs[k] = {"ledger": implied.get(k, 0), "kite": live.get(k, 0)}
    persistent = sorted(set(diffs) & _last_mismatch)
    _last_mismatch = set(diffs)
    out = {
        "instance": _instance(),
        "snapshot_at": base_ts.isoformat() if base_ts else None,
        "fills_replayed": n_fills, "backfilled": added,
        "positions_kite": len(live), "matches": not diffs,
        "diffs": diffs, "persistent": persistent,
    }
    append("RECONCILE", source="reconcile",
           payload={k: out[k] for k in ("snapshot_at", "fills_replayed", "backfilled",
                                        "matches", "diffs", "persistent")})
    if persistent:
        log.warning("[ledger] replay disagrees with Kite on %s", ", ".join(persistent))
    return out


def run_reconcile_job(settings: Any) -> None:
    """Scheduler entry point. Never raises: a failed check is a log line."""
    if not getattr(settings, "LEDGER_ENABLED", True):
        return
    try:
        from app.kite_session import get_session_manager
        kite = get_session_manager().get_kite()
        res = reconcile(kite)
        log.info("[ledger] reconcile: matches=%s fills=%d backfilled=%d diffs=%d",
                 res["matches"], res["fills_replayed"], res["backfilled"], len(res["diffs"]))
    except Exception as exc:
        log.warning("[ledger] reconcile failed: %s", exc)


def recent(limit: int = 100, kinds: tuple[str, ...] | None = None) -> list[dict]:
    if _factory is None:
        return []
    from app.storage import LedgerEvent
    with _factory() as s:
        q = s.query(LedgerEvent).filter(LedgerEvent.instance == _instance())
        if kinds:
            q = q.filter(LedgerEvent.kind.in_(kinds))
        rows = q.order_by(LedgerEvent.id.desc()).limit(limit).all()
        return [{
            "id": r.id, "ts": _aware(r.ts).isoformat(), "kind": r.kind, "source": r.source,
            "kite_order_id": r.kite_order_id, "symbol": r.tradingsymbol, "side": r.side,
            "qty": r.qty, "price": r.price,
            "payload": json.loads(r.payload) if r.payload else None,
        } for r in rows]


# ── Hedge P&L ────────────────────────────────────────────────────────────────

def _payload(row: Any) -> dict:
    try:
        return json.loads(row.payload) if row.payload else {}
    except (TypeError, ValueError):
        return {}


def _hedge_rows(session: Any, kind: str, since: datetime,
                until: datetime | None) -> list[Any]:
    from app.orders import HEDGE_TAG
    rows = [r for r in _rows(session, since, (kind,))
            if _payload(r).get("tag") == HEDGE_TAG]
    if until is not None:
        rows = [r for r in rows if _aware(r.ts) < until]
    return rows


def hedge_realized_pnl(session: Any, since: datetime,
                       until: datetime | None = None) -> dict[str, float]:
    """Realized ₹ P&L of tagged hedge fills in [since, until), by tradingsymbol.

    Each symbol's fills are matched first-in-first-out against what was open
    before them: the bot's live ``Position`` on that symbol (at its entry
    premium) and earlier hedge fills. A hedge buying back part of a short
    straddle leg therefore realizes (entry premium − buyback price) × qty, the
    same figure the watcher used to book as that leg's ``ClosedTrade``. A hedge
    still open realizes nothing yet. MCX prices are per unit, so MCX symbols
    are scaled by ``MCX_LOT_UNITS``. Live fills only: paper hedges never reach
    Kite, so they never produce a fill.
    """
    from app.storage import ClosedTrade, Instrument, Order, Position

    fills = _hedge_rows(session, "FILL", since, until)
    if not fills:
        return {}
    syms = sorted({f.tradingsymbol for f in fills if f.tradingsymbol})
    units = get_settings().MCX_LOT_UNITS

    seeds: dict[str, list[tuple[datetime, int, float]]] = defaultdict(list)
    underlying: dict[str, str] = {}
    pos_rows = (
        session.query(Position, Order.transaction_type)
        .join(Order, Order.id == Position.order_id)
        .outerjoin(ClosedTrade, ClosedTrade.position_id == Position.id)
        .filter(Position.tradingsymbol.in_(syms), Order.dry_run == False,  # noqa: E712
                (ClosedTrade.id == None) | (ClosedTrade.closed_at >= since))  # noqa: E711
        .all()
    )
    for pos, side in pos_rows:
        sign = 1 if str(side).upper() == "BUY" else -1
        seeds[pos.tradingsymbol].append(
            (_aware(pos.opened_at), sign * int(pos.quantity), float(pos.entry_premium)))
        underlying[pos.tradingsymbol] = pos.underlying
    for s in seeds.values():
        s.sort(key=lambda t: t[0])

    def _mult(f: Any) -> int:
        if (f.exchange or "").upper() != "MCX":
            return 1
        name = underlying.get(f.tradingsymbol)
        if name is None:
            inst = (session.query(Instrument.name)
                    .filter(Instrument.tradingsymbol == f.tradingsymbol).first())
            name = inst[0] if inst else ""
            underlying[f.tradingsymbol] = name
        return int(units.get(name, 1))

    out: dict[str, float] = {}
    lots: dict[str, list[list[float]]] = defaultdict(list)   # [signed qty, price]
    for f in fills:
        sym = f.tradingsymbol
        ts = _aware(f.ts)
        pending = seeds.get(sym, [])
        while pending and pending[0][0] <= ts:
            _, q, px = pending.pop(0)
            lots[sym].append([float(q), px])
        qty = float(f.qty or 0) * (1 if (f.side or "").upper() == "BUY" else -1)
        price = float(f.price or 0.0)
        realized = 0.0
        book = lots[sym]
        while qty and book and (book[0][0] > 0) != (qty > 0):
            take = min(abs(qty), abs(book[0][0]))
            lot_sign = 1 if book[0][0] > 0 else -1
            realized += lot_sign * (price - book[0][1]) * take
            book[0][0] -= lot_sign * take
            qty += lot_sign * take
            if not book[0][0]:
                book.pop(0)
        if qty:
            book.append([qty, price])
        if realized:
            out[sym] = out.get(sym, 0.0) + realized * _mult(f)
    return {k: round(v, 2) for k, v in out.items()}


def hedge_days(session: Any, days: int = 7, now: datetime | None = None) -> list[dict]:
    """Per-day hedge activity, newest first: orders sent, fills, realized ₹."""
    now = _aware(now or datetime.now(IST))
    out = []
    for back in range(max(1, min(int(days), 31))):
        start = (now - timedelta(days=back)).replace(hour=0, minute=0, second=0,
                                                     microsecond=0)
        end = start + timedelta(days=1)
        placed = _hedge_rows(session, "ORDER_PLACED", start, end)
        fills = _hedge_rows(session, "FILL", start, end)
        pnl = hedge_realized_pnl(session, start, end) if fills else {}
        out.append({"date": start.date().isoformat(), "orders": len(placed),
                    "fills": len(fills), "realized": round(sum(pnl.values()), 2),
                    "by_symbol": pnl})
    return out
