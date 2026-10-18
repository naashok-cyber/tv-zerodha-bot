"""Live-price wake-up for the NG hedges (/control `ng_tick`, off by default).

The band engine checks every 2 min and the F-move engine every minute, so a
move that happens between checks goes unseen. On 2026-10-16 F fell 299.8 →
295.3 inside the 17:50 minute; the hedges acted at 17:50:50 and 17:51 after
most of it. A 10-s replay of that evening put the saving at ~₹8.7k.

This module adds no hedging logic of its own. It listens to the WebSocket
ticks the OrderWatcher already receives (no REST quota) and, when the future
the NG options settle into has moved `wake_move_inr` since the last wake — or
has crossed the F-move engine's trigger from its anchor — it asks APScheduler
to run the existing `ng_delta_hedge` and `ng_fmove_hedge` jobs *now*. Each
engine then applies its own band, cooldown, margin ladder and roll exactly as
on a scheduled tick. Running them through the scheduler (rather than calling
them from this thread) keeps `max_instances=1`: a wake can never overlap a
scheduled run of the same job.

Which future to watch comes from the engines themselves: both call `watch()`
with the contract they resolved (rule 15 — the one the options settle into).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

SLUG = "ng_tick"
JOB_IDS = ("ng_delta_hedge", "ng_fmove_hedge")
_PREFIX = "[ng_tick]"
_CFG_TTL = 5.0          # re-resolve tunables / F-move anchor at most this often


class TickTrigger:
    def __init__(
        self,
        settings_fn: Callable[[], Any],
        subscribe_fn: Optional[Callable[[list[int]], None]] = None,
        wake_fn: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings_fn = settings_fn
        self._subscribe_fn = subscribe_fn
        self._wake_fn = wake_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._token: Optional[int] = None
        self._symbol: str = ""
        self._ref_F: Optional[float] = None
        self._last_wake = float("-inf")
        self._crossed_anchor: Optional[float] = None
        self._cfg: Optional[dict] = None
        self._anchor: Optional[float] = None
        self._cfg_at = float("-inf")
        self.wakes = 0

    # ── wiring ────────────────────────────────────────────────────────────────

    def set_wake_fn(self, fn: Callable[[str], None]) -> None:
        self._wake_fn = fn

    def set_subscribe_fn(self, fn: Callable[[list[int]], None]) -> None:
        self._subscribe_fn = fn

    def watch(self, instrument_token: int, tradingsymbol: str) -> None:
        """Called by the NG engines with the future they resolved. Subscribes
        the token on change; a roll to the next month resets the reference."""
        with self._lock:
            if instrument_token == self._token:
                return
            self._token, self._symbol = instrument_token, tradingsymbol
            self._ref_F = None
            self._crossed_anchor = None
        log.info("%s watching %s (token %s)", _PREFIX, tradingsymbol, instrument_token)
        if self._subscribe_fn is not None:
            try:
                self._subscribe_fn([instrument_token])
            except Exception:
                log.exception("%s subscribe %s failed", _PREFIX, tradingsymbol)

    # ── config (cached; the tick path must stay cheap) ────────────────────────

    def _refresh(self, now: float) -> None:
        if now - self._cfg_at < _CFG_TTL:
            return
        self._cfg_at = now
        from app import hedge_tunables

        s = self._settings_fn()
        try:
            self._cfg = {
                **hedge_tunables.all_effective(s, SLUG),
                "fm_trigger": float(hedge_tunables.all_effective(s, "ng_fmove")["trigger_inr"]),
            }
        except Exception:
            log.exception("%s tunables unavailable", _PREFIX)
            self._cfg = None
            return
        self._anchor = None
        try:
            from app.ng_fmove_hedge import _state_path
            with open(_state_path(s)) as f:
                st = json.load(f)
            if st.get("fut_symbol") in (None, self._symbol):
                a = st.get("F_anchor")
                self._anchor = float(a) if a else None
        except Exception:
            pass

    # ── tick path ─────────────────────────────────────────────────────────────

    def on_ticks(self, ticks: list[dict]) -> None:
        """Runs on the WebSocket thread. Never raises, never blocks on I/O
        beyond a cached state read every few seconds."""
        try:
            self._on_ticks(ticks)
        except Exception:
            log.exception("%s tick handling failed", _PREFIX)

    def _on_ticks(self, ticks: list[dict]) -> None:
        token = self._token
        if token is None:
            return
        F = None
        for t in ticks:
            if t.get("instrument_token") == token:
                F = float(t.get("last_price") or 0) or F
        if not F:
            return
        now = self._clock()
        with self._lock:
            self._refresh(now)
            cfg = self._cfg
            if not cfg or not int(cfg["enabled"]):
                self._ref_F = F
                return
            if self._ref_F is None:
                self._ref_F = F
                return
            moved = abs(F - self._ref_F)
            anchor = self._anchor
            crossed = (
                anchor is not None
                and abs(F - anchor) >= cfg["fm_trigger"]
                and self._crossed_anchor != anchor
            )
            if moved < float(cfg["wake_move_inr"]) and not crossed:
                return
            if now - self._last_wake < float(cfg["min_gap_sec"]):
                return
            reason = (f"F-move trigger crossed ({F:.2f} vs anchor {anchor:.2f})" if crossed
                      else f"F moved {F - self._ref_F:+.2f} since {self._ref_F:.2f}")
            self._ref_F = F
            self._last_wake = now
            if crossed:
                self._crossed_anchor = anchor
            self.wakes += 1
        log.warning("%s WAKE %s @ F=%.2f — %s", _PREFIX, self._symbol, F, reason)
        self._wake()

    def _wake(self) -> None:
        if self._wake_fn is None:
            return
        from app import delta_hedge
        delta_hedge.request_run("NATURALGAS")   # bypass the band's 2-min cadence once
        for job_id in JOB_IDS:
            try:
                self._wake_fn(job_id)
            except Exception:
                log.exception("%s wake %s failed", _PREFIX, job_id)


_TRIGGER: Optional[TickTrigger] = None


def set_trigger(t: Optional[TickTrigger]) -> None:
    global _TRIGGER
    _TRIGGER = t


def get_trigger() -> Optional[TickTrigger]:
    return _TRIGGER


def watch(instrument_token: Any, tradingsymbol: str) -> None:
    """Engine-side hook; a no-op when no trigger is installed (tests, scripts)."""
    t = _TRIGGER
    if t is None or not instrument_token:
        return
    try:
        t.watch(int(instrument_token), tradingsymbol)
    except Exception:
        log.exception("%s watch(%s) failed", _PREFIX, tradingsymbol)
