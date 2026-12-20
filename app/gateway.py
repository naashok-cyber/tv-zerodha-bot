"""One door for every order the bot sends to Kite — Aegis Phase 1, in shadow.

Before this, three places called ``kite.place_order``: ``orders.place_entry``,
``orders.square_off`` and ``fair_exec``. Forty-odd engine call sites sit above
them, and none of them left a row the bot could later add up — the hedge
engines in particular wrote no ``Order`` row at all, so on a busy day the
database could not say which of Kite's orders were the bot's.

``submit`` is now the only caller of ``place_order``. Each call:

1. Works out which engine sent it (``source``), from the call stack unless
   the caller says, so no engine had to change to be attributed.
2. Runs the checks the full gateway will enforce — emergency stop, and the
   same engine sending the same order twice inside
   ``GATEWAY_DUPLICATE_WINDOW_SEC`` — and **only records** what they would
   have refused. Phase 1 changes no order; enforcement comes after a week of
   these notes has shown what enforcing would have cost.
3. Places the order exactly as before, through ``orders.backoff_call``.
4. Writes ``ORDER_PLACED`` (or ``ORDER_ERROR``) to the ledger.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Any

from app import ledger

log = logging.getLogger(__name__)

_SKIP = ("app.gateway", "app.orders")
_recent: dict[tuple, float] = {}
_recent_lock = threading.Lock()


def _origin() -> tuple[str, list[str]]:
    """First app frame above the order helpers, plus the app chain above it."""
    chain: list[str] = []
    f = sys._getframe(2)
    while f is not None and len(chain) < 4:
        mod = f.f_globals.get("__name__", "")
        if mod.startswith("app.") and not mod.startswith(_SKIP):
            chain.append(f"{mod[4:]}.{f.f_code.co_name}")
        f = f.f_back
    return (chain[0] if chain else "unknown"), chain


def _shadow_checks(source: str, params: dict) -> list[str]:
    notes: list[str] = []
    try:
        from app import state
        if state.is_emergency_stop():
            notes.append("emergency_stop")
    except Exception:
        pass
    try:
        from app.config import get_settings
        window = float(get_settings().GATEWAY_DUPLICATE_WINDOW_SEC)
    except Exception:
        window = 20.0
    key = (source, params.get("tradingsymbol"), params.get("transaction_type"),
           params.get("quantity"))
    now = time.monotonic()
    with _recent_lock:
        last = _recent.get(key)
        _recent[key] = now
        if len(_recent) > 2000:
            for k in [k for k, t in _recent.items() if now - t > window]:
                _recent.pop(k, None)
    if last is not None and now - last < window:
        notes.append(f"duplicate_within_{window:g}s")
    return notes


def submit(kite: Any, params: dict, *, source: str | None = None) -> str:
    """Place one order. Same return and exceptions as ``kite.place_order``."""
    from app import orders

    src, chain = (source, [source]) if source else _origin()
    notes = _shadow_checks(src, params)
    if notes:
        log.warning("[gateway] %s %s %s x%s — would block in enforce mode: %s",
                    src, params.get("transaction_type"), params.get("tradingsymbol"),
                    params.get("quantity"), ", ".join(notes))
    common = dict(source=src, exchange=params.get("exchange"),
                  tradingsymbol=params.get("tradingsymbol"), product=params.get("product"),
                  side=params.get("transaction_type"), qty=params.get("quantity"),
                  price=params.get("price"))
    payload = {"chain": chain, "order_type": params.get("order_type"),
               "variety": params.get("variety"), "tag": params.get("tag"),
               "trigger_price": params.get("trigger_price"), "would_block": notes}
    from app import instance as _instance
    if not _instance.live_allowed():
        ledger.append("PAPER_LOCK_BLOCK", payload=payload, **common)
        _instance.assert_live_allowed(f"order {params.get('transaction_type')} "
                                      f"{params.get('tradingsymbol')} from {src}")
    from app.guardian import authority as _authority
    veto = _authority.check(src)
    if veto:
        log.error("[gateway] %s %s %s x%s VETOED by Guardian: %s", src,
                  params.get("transaction_type"), params.get("tradingsymbol"),
                  params.get("quantity"), veto)
        ledger.append("GUARDIAN_VETO", payload={**payload, "why": veto}, **common)
        raise _authority.GuardianVeto(veto)
    try:
        order_id = orders.backoff_call(kite.place_order, **params)
    except Exception as exc:
        ledger.append("ORDER_ERROR", payload={**payload, "error": str(exc)[:300]}, **common)
        raise
    ledger.append("ORDER_PLACED", kite_order_id=str(order_id) if order_id else None,
                  dedupe_key=f"ORDER_PLACED:{order_id}" if order_id else None,
                  payload=payload, **common)
    return order_id
