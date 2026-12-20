"""Cutover: a book's Guardian rule gates its orders.

Every hedge engine tick opens a context (`begin`/`end`) naming its book and
the trace it is filling. Every Kite order goes through `gateway.submit`
(CLAUDE.md rule 19), which calls `check()` before placing. For a book with
authority, `check()` asks the rule — once per tick — and blocks the order
when the rule positively says the tick should not trade (HOLD, ANCHOR,
ADVANCE). The trace is complete by then: each engine records its inputs
before its order path starts.

Fail-open by design. The old engine is the proven one, so anything the rule
cannot judge goes through: an UNKNOWN intent, an order outside any hedge tick
(entries, EOD squareoff, manual trades), orders the band engine delegates to
vega_guard, and any error inside this module.

Authority can only be switched on for a book that `guardian.report()` marks
ready — five clean shadow sessions with a real decision among them. Off is
always allowed and is the rollback.

Stage two of a cutover — deleting the old engine's decision code so the rule
is the only one — is Phase 4, after a book has run under authority cleanly.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from typing import Any

log = logging.getLogger(__name__)

_ACTIVE: ContextVar[dict | None] = ContextVar("guardian_tick", default=None)

# Orders placed inside a hedge tick by code the rule doesn't decide for.
_DELEGATED_ORIGINS = ("vega_guard.",)
_ALLOWS = ("HEDGE", "TRIGGER", "UNKNOWN")


class GuardianVeto(BaseException):
    """The book's rule says this tick must not trade; nothing was sent.

    BaseException on purpose: the order helpers catch `Exception` and treat it
    as a failed rung (LIMIT → MARKET → BUY opposite → futures), so a veto would
    be retried three times and end in a "failed on all paths, add margin"
    alert. It must end the tick instead; each engine's wrapper catches it and
    records the outcome `vetoed`."""


def begin(book: str, trace: dict) -> Token:
    return _ACTIVE.set({"book": book, "trace": trace, "intent": None})


def end(token: Token) -> None:
    try:
        _ACTIVE.reset(token)
    except ValueError:              # reset from another context: just clear it
        _ACTIVE.set(None)


def has_authority(book: str) -> bool:
    from app import state
    return bool(state.get_guardian_authority().get(book))


def check(origin: str) -> str | None:
    """None to let the order through, else why it is vetoed. Never raises."""
    try:
        ctx = _ACTIVE.get()
        if ctx is None or not has_authority(ctx["book"]):
            return None
        if origin.startswith(_DELEGATED_ORIGINS):
            return None
        if ctx["intent"] is None:
            from app import guardian
            rule = guardian.RULES().get(ctx["book"])
            if rule is None:
                return None
            ctx["intent"] = rule(ctx["trace"])
        new = ctx["intent"]
        if new.action in _ALLOWS:
            return None
        return f"{ctx['book']}: rule says {new.action}{':' + new.reason if new.reason else ''}"
    except Exception:
        log.exception("[guardian] authority check failed — letting the order through")
        return None


def set_authority(book: str, on: bool, *, report: dict | None = None) -> dict:
    """Switch one book's authority. On requires the shadow report's `ready`."""
    from app import guardian, state
    if book not in guardian.RULES():
        raise ValueError(f"unknown guardian book: {book}")
    if on:
        rep = report if report is not None else guardian.report()
        b = rep.get("books", {}).get(book)
        if not b or not b.get("ready"):
            streak = b.get("clean_streak", 0) if b else 0
            raise ValueError(f"{book} is not ready: {streak} clean session(s) of 5, "
                             "or no real decision among them")
    state.set_guardian_authority(book, on)
    try:
        from app import ledger
        ledger.append("GUARDIAN_AUTHORITY", source="guardian.authority",
                      payload={"book": book, "on": bool(on)})
    except Exception:
        pass
    log.warning("[guardian] %s authority %s", book, "ON — rule gates orders" if on else "OFF")
    return {"book": book, "authority": bool(on)}


def status(report: dict | None = None) -> dict:
    from app import guardian
    rep = report if report is not None else guardian.report()
    auth = __import__("app.state", fromlist=["x"]).get_guardian_authority()
    out = {}
    for book in guardian.CUTOVER_ORDER:
        b = rep.get("books", {}).get(book, {})
        out[book] = {"authority": bool(auth.get(book)), "ready": bool(b.get("ready")),
                     "clean_streak": b.get("clean_streak", 0)}
    return out


def current() -> Any:
    return _ACTIVE.get()
