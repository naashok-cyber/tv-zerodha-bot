"""Which instance this process is, which others exist, and the paper-only lock.

An instance is one bot process with its own .env, database, users and broker
token (instance A = the original account; B = a second person's, paper first).
Nothing is shared between instances but the image: the picker only links to
the other instance's own sign-in page.

``INSTANCE_LIVE_ALLOWED=false`` is the paper-only lock. It is checked at the
three places a real broker write can start — ``state.is_paper_mode`` (forces
paper), ``gateway.submit`` (the only ``place_order`` caller) and
``orders.place_gtt_oco`` (the only ``place_gtt`` caller) — so a mis-set switch,
an override file copied from another instance, or a stale paper toggle can't
make a locked instance trade real money.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

log = logging.getLogger(__name__)


class PaperOnlyInstance(RuntimeError):
    """A real broker write was attempted on an instance locked to paper."""


@dataclass(frozen=True)
class Instance:
    id: str
    label: str
    url: str


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from app.config import get_settings
    return get_settings()


def live_allowed(settings: Any = None) -> bool:
    try:
        return bool(getattr(_settings(settings), "INSTANCE_LIVE_ALLOWED", True))
    except Exception:                       # settings unreadable → be safe
        return False


def assert_live_allowed(what: str, settings: Any = None) -> None:
    if not live_allowed(settings):
        s = _settings(settings)
        log.error("[instance %s] refused %s — paper-only instance "
                  "(INSTANCE_LIVE_ALLOWED=false)", getattr(s, "INSTANCE_ID", "?"), what)
        raise PaperOnlyInstance(
            f"instance {getattr(s, 'INSTANCE_ID', '?')} is paper-only: {what} refused")


def instances(settings: Any = None) -> list[Instance]:
    """The picker's list. Always contains this instance, first if unlisted."""
    s = _settings(settings)
    me = str(getattr(s, "INSTANCE_ID", "A") or "A").strip()
    out: list[Instance] = []
    for raw in str(getattr(s, "AEGIS_INSTANCES", "") or "").split(";"):
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) != 3 or not parts[0]:
            continue
        iid, label, url = parts
        if not (url.startswith("https://") or url.startswith("http://localhost")
                or url.startswith("http://127.0.0.1") or url == ""):
            continue                         # no javascript:/data: links in the picker
        out.append(Instance(iid, label or iid, url.rstrip("/")))
    if not any(i.id == me for i in out):
        out.insert(0, Instance(me, current_label(s), ""))
    return out


def current_label(settings: Any = None) -> str:
    s = _settings(settings)
    return str(getattr(s, "INSTANCE_LABEL", "") or "") or f"Instance {getattr(s, 'INSTANCE_ID', 'A')}"


def current(settings: Any = None) -> Instance:
    s = _settings(settings)
    me = str(getattr(s, "INSTANCE_ID", "A") or "A").strip()
    for i in instances(s):
        if i.id == me:
            return Instance(i.id, str(getattr(s, "INSTANCE_LABEL", "") or "") or i.label, i.url)
    return Instance(me, current_label(s), "")


def describe(settings: Any = None, user: Optional[str] = None) -> dict:
    s = _settings(settings)
    me = current(s)
    return {
        "user": user,
        "instance": {"id": me.id, "label": me.label},
        "instances": [{"id": i.id, "label": i.label, "url": i.url, "current": i.id == me.id}
                      for i in instances(s)],
        "live_allowed": live_allowed(s),
    }
