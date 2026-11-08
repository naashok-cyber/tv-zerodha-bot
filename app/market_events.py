"""Scheduled market events per scrip, for the tape tiles and /payoff status line.

Display-only. Two sources:

* **Weekly rules** computed in US Eastern time, so the IST clock time follows
  US daylight saving on its own (EIA storage is 20:00 IST in summer, 21:00 in
  winter). Federal-holiday weeks shift these reports a day — the badge says
  "usual time", it doesn't claim to know the holiday calendar.
* **One-off events** (CPI, FOMC, RBI policy, OPEC…) in `data/market_events.json`,
  added from /payoff. Kept as data rather than hard-coded: release calendars
  move, and a wrong hard-coded date is worse than none.

The NG 18:00 IST window is a pattern, not a release: NG vol shocks cluster
there in the bot's own 1-min history (see the MCX vol-characteristics notes).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import IST

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
EVENTS_PATH_DEFAULT = "data/market_events.json"
_ALL = "ALL"

# (scrips, weekday Mon=0, local time, tz, title, kind)
WEEKLY: tuple[tuple[tuple[str, ...], int, dtime, Any, str, str], ...] = (
    (("NATURALGAS",), 3, dtime(10, 30), ET, "EIA gas storage", "release"),
    (("CRUDEOILM",), 2, dtime(10, 30), ET, "EIA crude inventories", "release"),
    (("NATURALGAS",), 0, dtime(18, 0), IST, "18:00 shock window", "pattern"),
    (("NATURALGAS",), 1, dtime(18, 0), IST, "18:00 shock window", "pattern"),
    (("NATURALGAS",), 2, dtime(18, 0), IST, "18:00 shock window", "pattern"),
    (("NATURALGAS",), 3, dtime(18, 0), IST, "18:00 shock window", "pattern"),
    (("NATURALGAS",), 4, dtime(18, 0), IST, "18:00 shock window", "pattern"),
)

_lock = threading.Lock()


def _weekly_instances(start: datetime, end: datetime) -> list[dict]:
    out = []
    for scrips, wd, t, tz, title, kind in WEEKLY:
        d: date = start.astimezone(tz).date() - timedelta(days=1)
        last: date = end.astimezone(tz).date() + timedelta(days=1)
        while d <= last:
            if d.weekday() == wd:
                at = datetime.combine(d, t, tzinfo=tz).astimezone(IST)
                if start <= at <= end:
                    out.append({"scrips": list(scrips), "at": at, "title": title, "kind": kind,
                                "id": None})
            d += timedelta(days=1)
    return out


def load_custom(path: Optional[str] = None) -> list[dict]:
    path = path or EVENTS_PATH_DEFAULT
    try:
        with open(path) as f:
            rows = json.load(f)
        return [r for r in rows if isinstance(r, dict)]
    except FileNotFoundError:
        return []
    except Exception:
        log.exception("[events] could not read %s", path)
        return []


def _save_custom(rows: list[dict], path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rows, f, indent=2)
    os.replace(tmp, path)


def add_custom(title: str, at_ist: str, scrips: list[str], path: Optional[str] = None) -> dict:
    """`at_ist` is 'YYYY-MM-DDTHH:MM' in IST. `scrips` empty → all scrips."""
    path = path or EVENTS_PATH_DEFAULT
    title = (title or "").strip()[:60]
    if not title:
        raise ValueError("title required")
    at = datetime.fromisoformat(at_ist)
    at = at.replace(tzinfo=IST) if at.tzinfo is None else at.astimezone(IST)
    row = {"id": uuid.uuid4().hex[:10], "title": title,
           "at": at.isoformat(timespec="minutes"),
           "scrips": [s.upper() for s in scrips if s] or [_ALL]}
    with _lock:
        rows = load_custom(path)
        cutoff = datetime.now(IST) - timedelta(days=2)
        rows = [r for r in rows if _parse(r.get("at")) and _parse(r["at"]) >= cutoff]
        rows.append(row)
        _save_custom(rows, path)
    return row


def remove_custom(event_id: str, path: Optional[str] = None) -> bool:
    path = path or EVENTS_PATH_DEFAULT
    with _lock:
        rows = load_custom(path)
        kept = [r for r in rows if r.get("id") != event_id]
        if len(kept) == len(rows):
            return False
        _save_custom(kept, path)
    return True


def _parse(s: Any) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return d.replace(tzinfo=IST) if d.tzinfo is None else d.astimezone(IST)


def upcoming(scrips: list[str], now: Optional[datetime] = None, horizon_h: float = 72.0,
             path: Optional[str] = None, lookback_min: float = 30.0) -> dict[str, list[dict]]:
    """Events per scrip from `lookback_min` ago to `horizon_h` ahead, soonest first.
    A just-passed event stays listed briefly — the move often lands after it."""
    now = (now or datetime.now(IST)).astimezone(IST)
    start, end = now - timedelta(minutes=lookback_min), now + timedelta(hours=horizon_h)
    evs = _weekly_instances(start, end)
    for r in load_custom(path):
        at = _parse(r.get("at"))
        if at is None or not (start <= at <= end):
            continue
        evs.append({"scrips": r.get("scrips") or [_ALL], "at": at, "title": r.get("title", ""),
                    "kind": "custom", "id": r.get("id")})
    out: dict[str, list[dict]] = {s: [] for s in scrips}
    for e in sorted(evs, key=lambda x: x["at"]):
        row = {"title": e["title"], "kind": e["kind"], "id": e["id"],
               "at": e["at"].isoformat(timespec="minutes"),
               "in_min": round((e["at"] - now).total_seconds() / 60.0)}
        for s in scrips:
            if _ALL in e["scrips"] or s in e["scrips"]:
                out[s].append(row)
    return out
