"""Telegram push for new actionable recommendations.

Reuses the existing TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID settings (no-op when
empty). Telegram was chosen over web push for the iOS "on the go" requirement
because it's already in the stack, needs zero APNs/VAPID setup, and the
dashboard PWA covers the view/approve side.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import requests

log = logging.getLogger(__name__)

_TIMEOUT = 5


# A real bot token is "<numeric bot id>:<secret>". The VM ran for months on a
# 59-character value with no colon: Telegram answered every send with HTTP 404,
# and all three senders swallowed it, so no alert ever reached the phone and
# nothing said so. Every send now goes through here and records its outcome.
_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")

_health: dict[str, Any] = {"ok": None, "detail": "", "at": None}
_warned: set[str] = set()


def token_problem(settings: Any) -> str | None:
    """Why alerts cannot be delivered, or None if nothing is known to be wrong.

    Unset credentials are a choice, not a fault, so they return None; a token
    that cannot be valid, or a send Telegram refused, is a fault.
    """
    token = (settings.TELEGRAM_BOT_TOKEN or "").strip()
    if not token or not settings.TELEGRAM_CHAT_ID:
        return None
    if not _TOKEN_RE.match(token):
        return "TELEGRAM_BOT_TOKEN is malformed (expected <bot id>:<secret>)"
    if _health["ok"] is False:
        return _health["detail"]
    return None


def health() -> dict[str, Any]:
    return dict(_health)


def _record(ok: bool, detail: str) -> None:
    from datetime import datetime, timezone
    _health.update(ok=ok, detail=detail, at=datetime.now(timezone.utc).isoformat())
    if not ok and detail not in _warned:
        # Once per distinct failure: loud enough to find in `docker logs`,
        # quiet enough not to bury the log when every hedge tick alerts.
        _warned.add(detail)
        log.error("[notify] telegram alerts are NOT being delivered: %s", detail)


def send_telegram(settings: Any, text: str, *, html: bool = True) -> bool:
    """Send one message. `html=False` for text that may carry a bare `<`
    (hedge alerts quote "|δ|<…"), which Telegram's HTML mode rejects."""
    token = settings.TELEGRAM_BOT_TOKEN
    chat_id = settings.TELEGRAM_CHAT_ID
    if not token or not chat_id:
        return False
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if html:
        payload["parse_mode"] = "HTML"
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=_TIMEOUT,
        )
    except Exception as exc:
        log.warning("[notify] telegram send failed: %s", exc)
        return False
    if resp.status_code == 200:
        _record(True, "")
        return True
    reason = {404: "bot token rejected (HTTP 404) - get a new one from @BotFather",
              401: "bot token unauthorized (HTTP 401)",
              400: "chat id or message rejected (HTTP 400)",
              403: "bot blocked by the chat (HTTP 403)"}.get(
        resp.status_code, f"HTTP {resp.status_code}")
    _record(False, reason)
    return False


def notify_recommendation(settings: Any, rec_dict: dict) -> bool:
    """Push only actionable, sufficiently confident recommendations —
    NO_TRADE and low-confidence outputs stay in the dashboard, not the phone."""
    if rec_dict.get("direction") == "NO_TRADE":
        return False
    conf = rec_dict.get("confidence") or 0.0
    if conf < settings.COMMODITY_NOTIFY_MIN_CONFIDENCE:
        return False
    strikes = ", ".join(rec_dict.get("strikes") or []) or "—"
    # Prefer the plain-language line: this lands on a phone lock screen, where
    # the dense reasoning_summary is unreadable at a glance.
    why = rec_dict.get("headline") or rec_dict.get("reasoning_summary") or ""
    text = (
        f"<b>{rec_dict['commodity']}</b> — {rec_dict['direction']} "
        f"{rec_dict['strategy_type']} (conf {conf:.0%})\n"
        f"Strikes: {strikes}\n"
        f"{why[:400]}\n\n"
        f"Open the dashboard to approve/reject. Recommendation "
        f"#{rec_dict.get('id', '?')}"
    )
    return send_telegram(settings, text)
