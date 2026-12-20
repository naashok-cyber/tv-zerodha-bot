from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)


@dataclass
class EntryFilledEvent:
    kite_order_id: str
    fill_price: float
    fill_qty: int
    data: dict = field(default_factory=dict)


@dataclass
class GttFilledEvent:
    kite_order_id: str
    tradingsymbol: str
    fill_price: float
    fill_qty: int
    transaction_type: str   # "SELL" for long exits, "BUY" for short covers
    data: dict = field(default_factory=dict)


# Kite order tags whose fills are not GTT exits: fair_exec handles its own, and
# "hedge" (orders.HEDGE_TAG) marks a hedge order — booking one as a straddle
# leg's exit also squared off the paired leg at the broker.
IGNORED_TAGS: frozenset[str] = frozenset({"fairexec", "hedge"})


class OrderWatcher:
    """Wraps KiteTicker to watch for order postbacks and tick data.

    Inject a ticker_factory to avoid real websocket connections in tests.
    Inject on_entry_filled to handle entry fills without coupling to orders.py.
    Inject on_gtt_filled to handle GTT exit fills.
    """

    def __init__(
        self,
        on_entry_filled: Callable[[EntryFilledEvent], None] | None = None,
        on_gtt_filled: Callable[[GttFilledEvent], None] | None = None,
        on_tick_callback: Callable[[list[dict]], None] | None = None,
        ticker_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._on_entry_filled = on_entry_filled
        self._on_gtt_filled = on_gtt_filled
        self._on_tick_callback = on_tick_callback
        self._ticker_factory = ticker_factory or _default_ticker_factory
        self._ticker: Any = None
        self._subscribed_tokens: set[int] = set()
        self._full_mode_tokens: set[int] = set()
        self._pinned_tokens: set[int] = set()
        self._watched_order_ids: set[str] = set()
        self._pending_timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()
        self._started: bool = False
        # Connection state for the watchdog (app.main): True between on_connect
        # and on_close; `_down_since` = monotonic time the feed last went down.
        self.connected: bool = False
        self._down_since: float | None = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self, api_key: str, access_token: str) -> None:
        if self._started:
            log.warning("OrderWatcher.start() called but already started; ignoring")
            return
        self._started = True
        # Down until on_connect proves otherwise — a start that never connects
        # (2026-11-12) must look down to the watchdog, not "never started".
        import time as _t
        self.connected = False
        self._down_since = _t.monotonic()
        self._ticker = self._ticker_factory(api_key=api_key, access_token=access_token)
        self._ticker.on_connect = self.on_connect
        self._ticker.on_close = self.on_close
        self._ticker.on_error = self.on_error
        self._ticker.on_reconnect = self.on_reconnect
        self._ticker.on_noreconnect = self.on_noreconnect
        self._ticker.on_order_update = self.on_order_update
        self._ticker.on_ticks = self.on_ticks
        self._connect()

    def _connect(self) -> None:
        """Start the ticker on Twisted's reactor thread.

        KiteTicker.connect() only *runs* the reactor when it isn't running; if
        it already is (any restart after the first start), connect() just calls
        connectWS() — from *our* thread. Twisted isn't thread-safe: with every
        connection dead the reactor sits idle in select() and never picks the
        request up. That is how the 07:45 auto-login restart on 2026-11-12
        logged nothing and left the feed dead all day. callFromThread wakes it.
        """
        try:
            from twisted.internet import reactor
        except ImportError:                      # pragma: no cover — kiteconnect pulls twisted in
            reactor = None
        if reactor is not None and reactor.running:
            reactor.callFromThread(self._ticker.connect, threaded=True)
        else:
            self._ticker.connect(threaded=True)

    def down_for(self) -> float:
        """Seconds the feed has been disconnected (0 while connected or never started)."""
        import time as _t
        if self.connected or self._down_since is None:
            return 0.0
        return _t.monotonic() - self._down_since

    def restart(self, api_key: str, access_token: str) -> None:
        """Stop any existing ticker and start fresh with new credentials.

        Call this after a fresh Kite OAuth login so the watcher picks up the
        new access token even if it previously gave up reconnecting.
        """
        if self._ticker is not None:
            old = self._ticker
            # Detach first: the old socket's close/reconnect events arrive after
            # the new ticker is up and would mark the *new* feed as down.
            for cb in ("on_connect", "on_close", "on_error", "on_reconnect",
                       "on_noreconnect", "on_order_update", "on_ticks"):
                try:
                    setattr(old, cb, None)
                except Exception:
                    pass
            try:
                old.close()
            except Exception:
                pass
            self._ticker = None
        self._started = False
        self.start(api_key=api_key, access_token=access_token)

    # ── Entry order tracking ──────────────────────────────────────────────────

    def watch_order(self, kite_order_id: str, kite_fetcher: Callable[[], Any] | None = None) -> None:
        """Register an entry order to watch for fill confirmation.

        kite_fetcher: zero-arg callable returning a KiteConnect instance.
        If provided, a fallback poll fires after 7 s in case the WebSocket
        postback is delayed or missed.
        """
        with self._lock:
            self._watched_order_ids.add(kite_order_id)
        if kite_fetcher is not None:
            timer = threading.Timer(7.0, self._fallback_check, args=(kite_order_id, kite_fetcher))
            with self._lock:
                self._pending_timers[kite_order_id] = timer
            timer.start()

    def _fallback_check(self, kite_order_id: str, kite_fetcher: Callable[[], Any]) -> None:
        """Poll Kite order history if the WebSocket postback has not arrived yet."""
        with self._lock:
            if kite_order_id not in self._watched_order_ids:
                return  # WebSocket already handled it
        try:
            kite = kite_fetcher()
            history = kite.order_history(kite_order_id)
        except Exception as exc:
            log.error("Fallback poll: order_history(%s) failed — %s", kite_order_id, exc)
            return
        for update in reversed(history):
            if update.get("status") == "COMPLETE":
                with self._lock:
                    if kite_order_id not in self._watched_order_ids:
                        return  # WebSocket fired between our check and now
                    self._watched_order_ids.discard(kite_order_id)
                    self._pending_timers.pop(kite_order_id, None)
                log.info(
                    "Fallback poll: order %s COMPLETE (WebSocket missed) fill_price=%.4f",
                    kite_order_id, float(update.get("average_price", 0)),
                )
                event = EntryFilledEvent(
                    kite_order_id=kite_order_id,
                    fill_price=float(update.get("average_price", 0.0)),
                    fill_qty=int(update.get("filled_quantity", 0)),
                    data=update,
                )
                if self._on_entry_filled is not None:
                    self._on_entry_filled(event)
                return
        log.warning(
            "Fallback poll: order %s not yet COMPLETE after 7 s — still watching for WebSocket",
            kite_order_id,
        )

    def unwatch_order(self, kite_order_id: str) -> None:
        with self._lock:
            self._watched_order_ids.discard(kite_order_id)
            timer = self._pending_timers.pop(kite_order_id, None)
        if timer:
            timer.cancel()

    # ── Subscription management ───────────────────────────────────────────────

    def subscribe(self, instrument_tokens: list[int]) -> None:
        self._subscribed_tokens.update(instrument_tokens)
        if self._ticker is not None:
            self._ticker.subscribe(instrument_tokens)
            # A fresh subscribe drops a token back to quote mode server-side;
            # re-assert FULL for any token another consumer asked depth for.
            if self._full_mode_tokens.intersection(instrument_tokens):
                self._apply_full_mode()

    def pin(self, instrument_tokens: list[int]) -> None:
        """Subscribe and protect from `unsubscribe`.

        Trailing SL unsubscribes a position's token when its trade closes. A
        future that is also the live tape's (or a hedge's) price source must
        keep ticking after an NG futures trade on the same contract closes.
        """
        self._pinned_tokens.update(instrument_tokens)
        self.subscribe(instrument_tokens)

    def unpin(self, instrument_tokens: list[int]) -> None:
        for token in instrument_tokens:
            self._pinned_tokens.discard(token)

    def unsubscribe(self, instrument_tokens: list[int]) -> None:
        tokens = [t for t in instrument_tokens if t not in self._pinned_tokens]
        if not tokens:
            return
        for token in tokens:
            self._subscribed_tokens.discard(token)
            self._full_mode_tokens.discard(token)
        if self._ticker is not None:
            self._ticker.unsubscribe(tokens)

    def subscribe_full(self, instrument_tokens: list[int]) -> None:
        """Subscribe in FULL mode — adds 5-level market depth to each tick.

        Needed by the order-flow recorder, which classifies volume by comparing
        the traded price against the prevailing best bid/ask. Full mode is a
        superset of quote mode, so every existing consumer (trailing SL) keeps
        working; the only cost is a fatter packet (184 B vs 44 B).
        """
        if not instrument_tokens:
            return
        self._full_mode_tokens.update(instrument_tokens)
        self.subscribe(instrument_tokens)
        self._apply_full_mode()

    def _apply_full_mode(self) -> None:
        if self._ticker is None or not self._full_mode_tokens:
            return
        try:
            mode = getattr(self._ticker, "MODE_FULL", "full")
            self._ticker.set_mode(mode, list(self._full_mode_tokens))
        except Exception:
            log.exception("Could not set FULL mode on %d token(s)", len(self._full_mode_tokens))

    # ── KiteTicker callbacks ──────────────────────────────────────────────────

    def on_connect(self, ws: Any, response: Any) -> None:
        self.connected = True
        self._down_since = None
        log.info("Ticker connected")
        if self._subscribed_tokens:
            self._ticker.subscribe(list(self._subscribed_tokens))
        self._apply_full_mode()

    def on_close(self, ws: Any, code: Any, reason: Any) -> None:
        self._mark_down()
        log.info("Ticker closed: code=%s reason=%s", code, reason)

    def on_error(self, ws: Any, code: Any, reason: Any) -> None:
        log.error("Ticker error: code=%s reason=%s", code, reason)

    def on_reconnect(self, ws: Any, attempts_count: int) -> None:
        log.warning("Ticker reconnecting, attempt %d", attempts_count)
        if self._subscribed_tokens and self._ticker is not None:
            self._ticker.subscribe(list(self._subscribed_tokens))
            self._apply_full_mode()

    def _mark_down(self) -> None:
        import time as _t
        if self.connected or self._down_since is None:
            self._down_since = _t.monotonic()
        self.connected = False

    def on_noreconnect(self, ws: Any) -> None:
        self._mark_down()
        log.error("Ticker gave up reconnecting")
        self._started = False  # allow restart() after a fresh login

    def on_order_update(self, ws: Any, data: dict) -> None:
        order_id = str(data.get("order_id", ""))
        status = data.get("status", "")
        log.info("Order update: id=%s status=%s", order_id, status)

        # Ledger first, before any filter below: the replay must see every fill
        # on the account — manual, GTT-triggered and tagged ones included.
        try:
            from app import ledger
            ledger.record_order_update(data)
        except Exception:
            log.exception("ledger record failed for order %s", order_id)

        if status != "COMPLETE":
            return

        # Orders the bot places outside the entry→GTT flow carry a tag. Without
        # this, a fill on a symbol the bot also holds would be booked as that
        # position's GTT exit (ClosedTrade + straddle paired-leg squareoff).
        if str(data.get("tag") or "") in IGNORED_TAGS:
            log.info("Order update: id=%s tag=%s — not a GTT exit, ignored", order_id, data.get("tag"))
            return

        with self._lock:
            is_entry = order_id in self._watched_order_ids
            if is_entry:
                self._watched_order_ids.discard(order_id)
                timer = self._pending_timers.pop(order_id, None)
            else:
                timer = None

        if timer:
            timer.cancel()

        if is_entry:
            event = EntryFilledEvent(
                kite_order_id=order_id,
                fill_price=float(data.get("average_price", 0.0)),
                fill_qty=int(data.get("filled_quantity", 0)),
                data=data,
            )
            if self._on_entry_filled is not None:
                self._on_entry_filled(event)
        else:
            # GTT exit fill — handles both long exits (SELL) and short covers (BUY)
            event = GttFilledEvent(
                kite_order_id=order_id,
                tradingsymbol=str(data.get("tradingsymbol", "")),
                fill_price=float(data.get("average_price", 0.0)),
                fill_qty=int(data.get("filled_quantity", 0)),
                transaction_type=str(data.get("transaction_type", "SELL")),
                data=data,
            )
            if self._on_gtt_filled is not None:
                self._on_gtt_filled(event)

    def on_ticks(self, ws: Any, ticks: list[dict]) -> None:
        if self._on_tick_callback is not None:
            try:
                self._on_tick_callback(ticks)
            except Exception:
                log.exception("on_tick_callback raised")
        log.debug("Received %d ticks", len(ticks))


def _default_ticker_factory(api_key: str, access_token: str) -> Any:
    from kiteconnect import KiteTicker
    return KiteTicker(api_key=api_key, access_token=access_token)
