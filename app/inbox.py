"""One queue for everything waiting on a human yes or no.

Three engines ask for approval and, until this module existed, each asked in a
different place: a wing hedge on the Straddle Defense card of /control, a voice
order in the Quick Trade panel, a commodity recommendation on its own agents
page. Three inboxes means the one that is not open is the one that expires, and
every one of these expires — a voice token in 60 seconds, a hedge proposal in
minutes, a recommendation when the session it was computed for is over.

What merges here is the *surface*. Each decision still travels back to the
endpoint that already owns it, with that endpoint's own confirm token and its
own audit trail; `Decide` carries the transport rather than hiding it, and
nothing in this module can approve anything by itself.

Pure: the caller supplies the session and the settings, and the collectors read
rows and in-process state. No Kite call, no quote, no write.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.config import IST

log = logging.getLogger(__name__)

HEDGE = "hedge"
VOICE = "voice"
AGENT = "agent"

# Ordered worst-first: whichever source a reader trusts least should not be the
# one they have to scroll past. Voice tokens die in a minute, so they lead.
_SOURCE_LABEL = {
    VOICE: "Voice",
    HEDGE: "Straddle Defense",
    AGENT: "Commodity Agents",
}
_SOURCE_ORDER = (VOICE, HEDGE, AGENT)


@dataclass(frozen=True)
class Decide:
    """How one answer travels back to the engine that asked.

    `form` posts urlencoded fields the way the existing /control forms do, so
    it works with JavaScript off. `json` posts a JSON body and needs inbox.js.
    `confirm_first` marks the agent flow, where an untokened POST returns the
    confirm token that the real POST must carry.
    """

    kind: str                                   # form | json
    url: str
    fields: tuple[tuple[str, Any], ...] = ()
    confirm_first: bool = False


@dataclass(frozen=True)
class PendingDecision:
    source: str
    key: str                                    # unique across sources
    title: str
    detail: str
    approve: Decide
    reject: Decide
    expires_at: datetime | None = None
    expires_in_sec: int | None = None
    paper: bool = False
    blocked: str = ""                           # non-empty ⇒ approve is refused
    meta: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    @property
    def source_label(self) -> str:
        return _SOURCE_LABEL.get(self.source, self.source)

    @property
    def expiring(self) -> bool:
        """Under two minutes left — the reader has to answer now, not later."""
        return self.expires_in_sec is not None and self.expires_in_sec <= 120


def _secs_until(when: datetime | None, now: datetime) -> int | None:
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=now.tzinfo)
    return max(0, int((when - now).total_seconds()))


def _hedge_pending(session: Any, now: datetime) -> list[PendingDecision]:
    """Wing hedges straddle_defense proposed and has not executed."""
    from app.storage import HedgeAction

    out: list[PendingDecision] = []
    rows = (session.query(HedgeAction)
            .filter(HedgeAction.status == "PROPOSED")
            .order_by(HedgeAction.id.desc()).limit(20).all())
    for h in rows:
        # A proposal whose TTL has run out is not pending: straddle_defense
        # refuses to act on it and flips it to EXPIRED on its next sweep. An
        # Approve button that is certain to fail belongs in no queue.
        left = _secs_until(h.expires_at, now)
        if left == 0 and h.expires_at is not None:
            continue
        cost = h.est_cost or 0.0
        out.append(PendingDecision(
            source=HEDGE,
            key=f"hedge:{h.id}",
            title=f"Buy wings on {h.underlying}",
            detail=(f"BUY {h.ce_symbol} + {h.pe_symbol} "
                    f"qty {h.quantity} ≈ ₹{cost:,.0f}"),
            approve=Decide("form", "/control/straddle-defense/hedge/decision",
                           (("action_id", h.id), ("token", h.confirm_token),
                            ("decision", "approve"))),
            reject=Decide("form", "/control/straddle-defense/hedge/decision",
                          (("action_id", h.id), ("token", h.confirm_token),
                           ("decision", "reject"))),
            expires_at=h.expires_at,
            expires_in_sec=left,
            paper=bool(h.dry_run),
            meta=(("trigger", h.trigger or "-"),),
        ))
    return out


def _voice_pending() -> list[PendingDecision]:
    """Spoken orders parsed and held for confirmation.

    The store is in-process and its TTL is enforced on read, so `expire_all()`
    runs first: a token that died while the page was open must not be offered
    as something the reader can still approve.
    """
    from app.voice.pending import get_store

    store = get_store()
    store.expire_all()
    out: list[PendingDecision] = []
    for v in store.list_active():
        tok = v.get("token") or ""
        qty = v.get("quantity")
        low = bool(v.get("low_confidence"))
        conf = v.get("confidence")
        title = f"{v.get('action') or 'Order'} {v.get('underlying') or ''}".strip()
        detail = v.get("transcript") or v.get("action_type") or ""
        meta: list[tuple[str, str]] = []
        if qty:
            meta.append(("qty", str(qty)))
        if conf is not None:
            meta.append(("heard", f"{float(conf) * 100:.0f}%"))
        if low:
            meta.append(("confidence", "low"))
        out.append(PendingDecision(
            source=VOICE,
            key=f"voice:{tok}",
            title=title or "Voice order",
            detail=detail,
            approve=Decide("json", "/control/voice/proxy/confirm",
                           (("confirmation_token", tok), ("approved", True))),
            reject=Decide("json", "/control/voice/proxy/confirm",
                          (("confirmation_token", tok), ("approved", False))),
            expires_in_sec=v.get("expires_in_sec"),
            meta=tuple(meta),
        ))
    return out


def _agent_pending(session: Any) -> list[PendingDecision]:
    """Commodity recommendations the debate produced and nobody has answered.

    A risk-vetoed recommendation stays listed but cannot be approved — the
    decision endpoint 409s it, and an Approve button that always fails is worse
    than one that is visibly disabled with the reason on it.
    """
    from app.commodity_agents.storage import CommodityRecommendation

    out: list[PendingDecision] = []
    rows = (session.query(CommodityRecommendation)
            .filter(CommodityRecommendation.status == "PROPOSED",
                    CommodityRecommendation.direction != "NO_TRADE")
            .order_by(CommodityRecommendation.id.desc()).limit(20).all())
    for r in rows:
        lots = r.suggested_lots or 1
        out.append(PendingDecision(
            source=AGENT,
            key=f"agent:{r.id}",
            title=f"{r.direction} {r.strategy_type.replace('_', ' ')} on {r.commodity}",
            detail=(r.headline or r.reasoning_summary or "")[:220],
            approve=Decide("json", "/commodity-agents/decision",
                           (("recommendation_id", r.id), ("action", "approve"),
                            ("lots", lots)), confirm_first=True),
            reject=Decide("json", "/commodity-agents/decision",
                          (("recommendation_id", r.id), ("action", "reject")),
                          confirm_first=True),
            blocked="risk-guard vetoed" if r.risk_vetoed else "",
            meta=(("lots", str(lots)),
                  ("confidence", f"{r.confidence * 100:.0f}%" if r.confidence is not None else "-")),
        ))
    return out


def collect(session: Any, now: datetime | None = None) -> list[PendingDecision]:
    """Everything waiting on an answer, soonest-to-expire first.

    A collector that raises is logged and skipped rather than taking the page
    down with it: an inbox missing one source still shows the other two, and a
    /control that 500s because the voice store hiccupped is a worse failure
    than a hedge proposal the reader has to approve from its own card.
    """
    now = now or datetime.now(IST)
    out: list[PendingDecision] = []
    for name, fn in (("voice", _voice_pending),
                     ("hedge", lambda: _hedge_pending(session, now)),
                     ("agent", lambda: _agent_pending(session))):
        try:
            out.extend(fn())
        except Exception as exc:
            log.warning("inbox: %s source unavailable: %s", name, exc)
    # Soonest deadline first; anything without one after everything with one.
    out.sort(key=lambda d: (d.expires_in_sec is None,
                            d.expires_in_sec if d.expires_in_sec is not None else 0,
                            _SOURCE_ORDER.index(d.source) if d.source in _SOURCE_ORDER else 9))
    return out
