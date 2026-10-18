"""Staleness detection for the MCX futures feed.

On an Indian-market holiday MCX runs the evening session only (open 17:00 or
17:30 IST). Kite still answers `ltp`/`quote` through the dead morning with the
previous session's close, so every engine that anchors on "first tick of the
day" anchors on a price that is hours old. On 2026-09-14 that cost a spurious
CRUDEOILM hedge (anchor 9525 vs real open 9866 → a phantom +341 breach) and
three SILVERM fast-move fires whose whole rolling window was one repeated
stale sample.

Liveness is decided from `last_trade_time`, which MCX populates on the quote
payload — no wall-clock assumption, so a 17:00 or 17:30 open is handled with
no config. When the field is absent we fall back to requiring F to have
actually varied: a price that has never once changed is not a live feed.

Engines keep their own bookkeeping inside their existing state dict (the
`feed_*` keys), so there are no new state files and the daily reset that
already exists clears them.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedStatus:
    live: bool
    F: float
    reason: str
    gap_sec: float
    resumed_after_gap: bool

    @property
    def should_reanchor(self) -> bool:
        return self.live and self.resumed_after_gap


def _parse_ltt(raw: Any) -> Optional[datetime]:
    """kiteconnect hands back a naive datetime in IST; tolerate a string too."""
    from app.config import IST

    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if not isinstance(raw, datetime):
        return None
    return raw.replace(tzinfo=IST) if raw.tzinfo is None else raw.astimezone(IST)


def assess(
    settings: Any,
    fut_quote: dict,
    state: dict,
    now: datetime,
    prefix: str,
) -> FeedStatus:
    """Judge whether the futures feed is live, mutating `state` bookkeeping.

    `fut_quote` is the per-symbol dict from `kite.quote`. The caller is
    responsible for persisting `state` as it normally would.
    """
    F = float((fut_quote or {}).get("last_price") or 0)
    if F <= 0:
        return FeedStatus(False, F, "no price", 0.0, False)

    max_stale = float(getattr(settings, "MCX_FEED_MAX_STALE_SEC", 180))
    ltt = _parse_ltt((fut_quote or {}).get("last_trade_time"))

    prev_F = state.get("feed_last_F")
    varied = bool(state.get("feed_variation_seen")) or (
        prev_F is not None and float(prev_F) != F
    )
    state["feed_last_F"] = F
    state["feed_variation_seen"] = varied

    if ltt is not None:
        age = (now - ltt).total_seconds()
        live = age <= max_stale
        reason = (
            f"last trade {age:.0f}s ago (limit {max_stale:.0f}s)"
            if live
            else f"last trade {ltt:%Y-%m-%d %H:%M:%S} — {age / 60.0:.1f} min old"
        )
    else:
        # No timestamp: a price that has never moved is not a live feed.
        live = varied
        reason = (
            "F varied (no last_trade_time)"
            if live
            else f"F flat at {F:g} and no last_trade_time"
        )

    reanchor_after = float(getattr(settings, "MCX_FEED_REANCHOR_AFTER_MIN", 15)) * 60.0
    last_live_raw = state.get("feed_last_live_at")
    gap_sec = 0.0
    resumed = False

    if live:
        if last_live_raw:
            try:
                gap_sec = (now - datetime.fromisoformat(last_live_raw)).total_seconds()
            except (ValueError, TypeError):
                gap_sec = 0.0
            resumed = gap_sec >= reanchor_after
        state["feed_last_live_at"] = now.isoformat()
    elif last_live_raw:
        try:
            gap_sec = (now - datetime.fromisoformat(last_live_raw)).total_seconds()
        except (ValueError, TypeError):
            gap_sec = 0.0

    if not live:
        log.info("%s [FEED STALE] %s — holding (F=%g)", prefix, reason, F)
    elif resumed:
        log.warning(
            "%s [FEED RESUMED] live after %.1f min gap — re-anchoring at F=%g (%s)",
            prefix, gap_sec / 60.0, F, reason,
        )

    return FeedStatus(live, F, reason, gap_sec, resumed)
