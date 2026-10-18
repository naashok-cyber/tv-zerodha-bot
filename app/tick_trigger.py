"""Live-price wake-up for the MCX hedges (/control `*_tick`, each off by default).

The hedges check on a schedule — NG band every 2 min, CRUDEOILM band every
5 min, the F-move / price-checkpoint engines every minute — so a move that
happens between checks goes unseen. On 2026-10-16 NG fell 299.8 → 295.3 inside
the 17:50 minute; the hedges acted at 17:50:50 and 17:51 after most of it. A
10-s replay of that evening put the saving at ~₹8.7k.

This module adds no hedging logic of its own. It listens to the WebSocket
ticks the OrderWatcher already receives (no REST quota). Per book, when the
future its options settle into has moved `wake_move_inr` since the last wake —
or has crossed the price-trigger engine's threshold from its anchor — it asks
APScheduler to run that book's existing hedge jobs *now*, each applying its own
band / cooldown / margin ladder / roll exactly as on a scheduled tick. Going
through the scheduler (rather than calling the engines from this thread) keeps
`max_instances=1`: a wake never overlaps a scheduled run of the same job.

**Staggered on purpose.** A book with two engines (NG, CRUDEOILM: band +
F-move) wakes the band at once and the second engine `_STAGGER_SEC` later.
Woken together, both would read `positions()` before either fill landed and
hedge the same δ twice.

The GOLDM / SILVERM fast-move guards are not woken: they already poll every
10 s. Which future to watch comes from the engines: each calls `watch()` with
the contract it resolved (rule 15 — the one its options settle into).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

_PREFIX = "[tick_wake]"
_CFG_TTL = 5.0          # re-resolve tunables / anchors at most this often
_STAGGER_SEC = 25.0     # > NG_DELTA_HEDGE_LIMIT_WAIT_SEC (20): the first hedge has filled or gone MARKET


@dataclass(frozen=True)
class Book:
    name: str                            # Instrument.name of the underlying
    slug: str                            # app/hedge_tunables.py registry key
    jobs: tuple[tuple[str, float], ...]  # (scheduler job id, delay s), in order
    band: bool                           # band spec in the dispatcher → request_run(name)
    anchor_path_attr: str                # Settings attr of the price-trigger engine's state file
    anchor_key: str                      # key holding its anchor price
    trigger_slug: str                    # tunable engine holding its ₹ trigger
    trigger_key: str = "trigger_inr"


BOOKS: tuple[Book, ...] = (
    Book("NATURALGAS", "ng_tick",
         (("ng_delta_hedge", 0.0), ("ng_fmove_hedge", _STAGGER_SEC)), True,
         "NG_FMOVE_HEDGE_STATE_PATH", "F_anchor", "ng_fmove"),
    Book("CRUDEOILM", "crudeoilm_tick",
         (("ng_delta_hedge", 0.0), ("crudeoilm_fmove_hedge", _STAGGER_SEC)), True,
         "CRUDEOILM_FMOVE_HEDGE_STATE_PATH", "F_anchor", "crudeoilm_fmove"),
    Book("GOLDM", "goldm_tick", (("goldm_delta_hedge", 0.0),), False,
         "GOLDM_HEDGE_STATE_PATH", "F_checkpoint", "goldm"),
    Book("SILVERM", "silverm_tick", (("silverm_hedge", 0.0),), False,
         "SILVERM_HEDGE_STATE_PATH", "F_anchor", "silverm"),
)
_BY_NAME = {b.name: b for b in BOOKS}


@dataclass
class _Watch:
    book: Book
    token: int
    symbol: str
    ref_F: Optional[float] = None
    last_wake: float = float("-inf")
    crossed_anchor: Optional[float] = None
    cfg: Optional[dict] = None
    anchor: Optional[float] = None
    cfg_at: float = float("-inf")


class TickTrigger:
    def __init__(
        self,
        settings_fn: Callable[[], Any],
        subscribe_fn: Optional[Callable[[list[int]], None]] = None,
        wake_fn: Optional[Callable[[str, float], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings_fn = settings_fn
        self._subscribe_fn = subscribe_fn
        self._wake_fn = wake_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._by_name: dict[str, _Watch] = {}
        self._by_token: dict[int, _Watch] = {}
        self.wakes = 0

    # ── wiring ────────────────────────────────────────────────────────────────

    def set_wake_fn(self, fn: Callable[[str, float], None]) -> None:
        self._wake_fn = fn

    def set_subscribe_fn(self, fn: Callable[[list[int]], None]) -> None:
        self._subscribe_fn = fn

    def watch(self, name: str, instrument_token: int, tradingsymbol: str) -> None:
        """Called by a book's engines with the future they resolved. Subscribes
        on change; a roll to the next month starts a fresh reference."""
        book = _BY_NAME.get(name)
        if book is None:
            return
        with self._lock:
            cur = self._by_name.get(name)
            if cur is not None and cur.token == instrument_token:
                return
            if cur is not None:
                self._by_token.pop(cur.token, None)
            w = _Watch(book, instrument_token, tradingsymbol)
            self._by_name[name] = w
            self._by_token[instrument_token] = w
        log.info("%s watching %s %s (token %s)", _PREFIX, name, tradingsymbol, instrument_token)
        if self._subscribe_fn is not None:
            try:
                self._subscribe_fn([instrument_token])
            except Exception:
                log.exception("%s subscribe %s failed", _PREFIX, tradingsymbol)

    # ── config (cached; the tick path must stay cheap) ────────────────────────

    def _refresh(self, w: _Watch, now: float) -> None:
        if now - w.cfg_at < _CFG_TTL:
            return
        w.cfg_at = now
        from app import hedge_tunables

        s = self._settings_fn()
        b = w.book
        try:
            w.cfg = {
                **hedge_tunables.all_effective(s, b.slug),
                "trigger": float(hedge_tunables.all_effective(s, b.trigger_slug)[b.trigger_key]),
            }
        except Exception:
            log.exception("%s %s tunables unavailable", _PREFIX, b.name)
            w.cfg = None
            return
        w.anchor = None
        try:
            with open(getattr(s, b.anchor_path_attr)) as f:
                st = json.load(f)
            if st.get("fut_symbol") in (None, w.symbol):
                a = st.get(b.anchor_key)
                w.anchor = float(a) if a else None
        except Exception:
            pass

    # ── tick path ─────────────────────────────────────────────────────────────

    def on_ticks(self, ticks: list[dict]) -> None:
        """Runs on the WebSocket thread. Never raises, never blocks on I/O
        beyond a cached state read every few seconds per book."""
        try:
            self._on_ticks(ticks)
        except Exception:
            log.exception("%s tick handling failed", _PREFIX)

    def _on_ticks(self, ticks: list[dict]) -> None:
        if not self._by_token:
            return
        last: dict[int, float] = {}
        for t in ticks:
            tok = t.get("instrument_token")
            if tok in self._by_token:
                px = float(t.get("last_price") or 0)
                if px > 0:
                    last[tok] = px
        for tok, F in last.items():
            self._consider(tok, F)

    def _consider(self, token: int, F: float) -> None:
        now = self._clock()
        with self._lock:
            w = self._by_token.get(token)
            if w is None:
                return
            self._refresh(w, now)
            cfg = w.cfg
            if not cfg or not int(cfg["enabled"]) or w.ref_F is None:
                w.ref_F = F
                return
            moved = abs(F - w.ref_F)
            crossed = (
                w.anchor is not None
                and abs(F - w.anchor) >= cfg["trigger"]
                and w.crossed_anchor != w.anchor
            )
            if moved < float(cfg["wake_move_inr"]) and not crossed:
                return
            if now - w.last_wake < float(cfg["min_gap_sec"]):
                return
            reason = (f"price trigger crossed ({F:g} vs anchor {w.anchor:g})" if crossed
                      else f"F moved {F - w.ref_F:+g} since {w.ref_F:g}")
            w.ref_F = F
            w.last_wake = now
            if crossed:
                w.crossed_anchor = w.anchor
            self.wakes += 1
            book, symbol = w.book, w.symbol
        log.warning("%s WAKE %s %s @ F=%g — %s", _PREFIX, book.name, symbol, F, reason)
        self._wake(book)

    def _wake(self, book: Book) -> None:
        if self._wake_fn is None:
            return
        if book.band:
            from app import delta_hedge
            delta_hedge.request_run(book.name)   # bypass the band cadence once
        for job_id, delay in book.jobs:
            try:
                self._wake_fn(job_id, delay)
            except Exception:
                log.exception("%s wake %s failed", _PREFIX, job_id)


_TRIGGER: Optional[TickTrigger] = None


def set_trigger(t: Optional[TickTrigger]) -> None:
    global _TRIGGER
    _TRIGGER = t


def get_trigger() -> Optional[TickTrigger]:
    return _TRIGGER


def watch(name: str, instrument_token: Any, tradingsymbol: str) -> None:
    """Engine-side hook; a no-op when no trigger is installed (tests, scripts)."""
    t = _TRIGGER
    if t is None or not instrument_token:
        return
    try:
        t.watch(name, int(instrument_token), tradingsymbol)
    except Exception:
        log.exception("%s watch(%s) failed", _PREFIX, tradingsymbol)
