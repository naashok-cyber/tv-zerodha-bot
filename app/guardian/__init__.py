"""Guardian — one policy engine, each hedge a rule. Aegis Phase 2, in shadow.

Today every book has its own engine, and each mixes two jobs: *deciding*
(has F moved far enough, is the book far enough from neutral, is it too close
to the close) and *doing* (quotes, strike walks, LIMIT→MARKET, margin
fallbacks). The Guardian takes over the deciding, one pure rule per book:
an observation goes in, an `Intent` comes out, and nothing in a rule touches
Kite, the database or a state file.

Phase 2 runs the rules in **shadow**. The old engine still trades. On every
tick it records what it saw and what it did (a *trace*), and `shadow()` asks
the book's rule to decide from that same trace — so the comparison costs no
quote, no second cron and no race on the quote bucket. Disagreements are
written to the ledger one by one; agreements are counted.

Rules today: fmove (GOLDM, SILVERM, CRUDEOILM and NG F-move), band (NG and
CRUDEOILM δ band), fastmove (GOLDM and SILVERM fast-move guards), ladder
(SILVERM expiry day), bnf (BANKNIFTY band). Two pieces were already written as
pure planners and need no shadow — comparing a function with itself proves
nothing: `itm_roll.plan` (deep-ITM roll) and `vega_guard.step` / `plan_step`
(IV episodes). They move under app/guardian/ when their callers cut over.

Cutover order (roadmap): GOLDM, SILVERM, CRUDEOILM, NG last. A book cuts over
after five sessions with zero unexplained differences — `report()` says
which books are there.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from app.config import IST

log = logging.getLogger(__name__)

__all__ = ["Intent", "RULES", "shadow", "compare", "report", "begin", "end", "GuardianVeto"]


@dataclass(frozen=True)
class Intent:
    """What a rule wants done this tick.

    action:
      HOLD     — do nothing; `reason` says why (cooldown, below_trigger, ...)
      ANCHOR   — set the reference price, place nothing
      ADVANCE  — move the reference to F without an order (book near neutral)
      HEDGE    — cancel `details["delta"]` of book δ, using `details["tiers"]`
      TRIGGER  — a fast-move guard fires (`details["tiers"]` = [mode])
      UNKNOWN  — the observation is incomplete (a quote failed); no verdict
    """
    action: str
    reason: str = ""
    details: dict = field(default_factory=dict)


# Old-engine outcomes that are data failures, not decisions: the tick gave up
# before it had what a rule needs, so there is nothing to compare.
_DATA_FAILURES = frozenset({
    "kite_unavailable", "positions_failed", "no_future", "f_fetch_failed",
    "f_invalid", "ltp_failed", "no_instrument", "no_priced_legs", "exception",
    "quote_failed", "delta_failed", "no_month",
})
# The band engine handed the tick to vega_guard (its own rule, not yet ported).
_DELEGATED = frozenset({"vega_hedged", "vega_deferred", "vega_rebalance"})
_HOLDS = frozenset({
    "disabled", "estop", "session_invalid", "no_legs", "no_options", "feed_dead",
    "freeze", "daily_cap", "cooldown", "below_trigger", "near_expiry", "vega_guard",
    "inside_band", "reversion", "deferred", "latched", "pre_open",
    "skew_cap",
})
_ADVANCES = frozenset({"near_neutral", "reverting", "dust"})
# Outcomes where the engine decided to hedge but placed nothing for a reason
# that is execution, not policy: paper mode, or a roll that only logged.
# "vetoed": under cutover authority the old engine went to trade and the rule
# blocked it — an old-HEDGE / rule-HOLD difference, recorded as one.
_HEDGE_NOT_PLACED = frozenset({"dry_run", "roll_dry_run", "all_failed", "no_side_legs", "vetoed",
                               "no_atm"})


def _old_intent(outcome: str) -> tuple[str, str, str | None]:
    """(action, reason, executed tier) for what the old engine did."""
    if outcome in _DATA_FAILURES or outcome in _DELEGATED:
        return "UNKNOWN", outcome, None
    if outcome in _HOLDS:
        return "HOLD", outcome, None
    if outcome == "anchor":
        return "ANCHOR", "", None
    if outcome in _ADVANCES:
        return "ADVANCE", outcome, None
    if outcome.startswith("triggered:"):
        return "TRIGGER", "", outcome.split(":", 1)[1]
    if outcome.startswith("hedged:"):
        return "HEDGE", "", outcome.split(":", 1)[1]
    if outcome in _HEDGE_NOT_PLACED:
        return "HEDGE", "", None
    return "UNKNOWN", outcome, None


def compare(new: Intent, outcome: str) -> tuple[str, str]:
    """('agree' | 'differ' | 'inconclusive', why)."""
    old_action, old_reason, tier = _old_intent(outcome)
    if new.action == "UNKNOWN" or old_action == "UNKNOWN":
        return "inconclusive", f"rule={new.action}:{new.reason} old={outcome}"
    if new.action != old_action:
        return "differ", f"rule={new.action}:{new.reason} old={outcome}"
    if new.action in ("HOLD", "ADVANCE") and new.reason != old_reason:
        return "differ", f"{new.action.lower()} reason rule={new.reason} old={old_reason}"
    if (new.action in ("HEDGE", "TRIGGER") and tier is not None and "tiers" in new.details
            and tier not in new.details["tiers"]):
        return "differ", f"old filled via {tier}, rule allows {new.details.get('tiers')}"
    return "agree", ""


def _rules() -> dict[str, Callable[[dict], Intent]]:
    from functools import partial

    from app.guardian import band, bnf, fastmove, fmove, goldm, ladder
    rules: dict[str, Callable[[dict], Intent]] = {
        book: partial(fmove.decide, spec) for book, spec in fmove.SPECS.items()}
    rules["goldm"] = goldm.decide          # its own module, so a test can swap it
    rules["ng_band"] = band.decide
    rules["silverm_ladder"] = ladder.decide
    rules["bnf_band"] = bnf.decide
    rules.update({b: partial(fastmove.decide, sp) for b, sp in fastmove.SPECS.items()})
    rules["crudeoilm_band"] = band.decide
    return rules


RULES = _rules

# Roadmap order: GOLDM first, NG last; each book's guards follow its main hedge.
CUTOVER_ORDER = ["goldm", "goldm_fastmove", "silverm", "silverm_fastmove", "silverm_ladder",
                 "crudeoilm_fmove", "crudeoilm_band", "ng_fmove", "ng_band", "bnf_band"]


# ── Tallies: agreements are counted, not logged ──────────────────────────────
# A book evaluates ~840 ticks a session; one ledger row each would be the
# IV_SAMPLE disk problem again. Counts live here and are written as one
# GUARDIAN_TALLY row per book per 10 minutes, and re-seeded from the latest
# of those after a restart, so a deploy loses at most ten minutes of counting.

_tally: dict[tuple[str, str], dict] = {}
_written_bucket: dict[tuple[str, str], str] = {}
_tally_lock = threading.Lock()


def _seed(book: str, day: str) -> dict:
    from app import ledger
    blank = {"ticks": 0, "agree": 0, "differ": 0, "inconclusive": 0, "decisions": 0,
             "outcomes": {}}
    for ev in ledger.recent(200, ("GUARDIAN_TALLY",)):
        p = ev.get("payload") or {}
        if p.get("book") == book and p.get("date") == day:
            return {**blank, **p.get("counts", {})}
    return blank


def _count(book: str, now: datetime, verdict: str, outcome: str, new: Intent) -> None:
    from app import ledger
    day = now.date().isoformat()
    key = (book, day)
    with _tally_lock:
        t = _tally.get(key)
        if t is None:
            t = _tally[key] = _seed(book, day)
        t["ticks"] += 1
        t[verdict] += 1
        if new.action not in ("HOLD", "UNKNOWN"):
            t["decisions"] += 1
        t["outcomes"][outcome] = t["outcomes"].get(outcome, 0) + 1
        bucket = now.strftime("%H") + str(now.minute // 10)
        due = _written_bucket.get(key) != bucket
        if due:
            _written_bucket[key] = bucket
            snap = {k: (dict(v) if isinstance(v, dict) else v) for k, v in t.items()}
    if due:
        ledger.append("GUARDIAN_TALLY", source=f"guardian.{book}",
                      dedupe_key=f"GT:{book}:{day}:{bucket}",
                      payload={"book": book, "date": day, "counts": snap})


def _jsonable(trace: dict) -> dict:
    out = {}
    for k, v in trace.items():
        out[k] = v.isoformat() if isinstance(v, datetime) else v
    return out


def shadow(book: str, trace: dict, settings: Any = None) -> Intent | None:
    """Decide from the old engine's trace, compare, record. Never raises."""
    if trace.get("outcome") == "disabled":
        return None                      # engine off: nothing either side would do
    rule = RULES().get(book)
    if rule is None:
        return None
    try:
        new = rule(trace)
    except Exception as exc:
        log.exception("[guardian] %s rule raised", book)
        new = Intent("UNKNOWN", f"rule error: {exc}")
    outcome = str(trace.get("outcome"))
    verdict, why = compare(new, outcome)
    now = trace.get("now") or datetime.now(IST)
    try:
        _count(book, now, verdict, outcome, new)
        from app import ledger
        if verdict == "differ":
            log.warning("[guardian] %s DIFFERS from the live engine: %s", book, why)
            ledger.append("GUARDIAN_DIFF", source=f"guardian.{book}",
                          payload={"book": book, "why": why, "rule": asdict(new),
                                   "old": outcome, "trace": _jsonable(trace)})
        elif verdict == "agree" and new.action != "HOLD":
            ledger.append("GUARDIAN_AGREE", source=f"guardian.{book}",
                          payload={"book": book, "rule": asdict(new), "old": outcome})
    except Exception:
        log.exception("[guardian] %s shadow record failed", book)
    return new


def report(days: int = 10) -> dict:
    """Per book, per session: ticks, agreements, differences, decisions.

    A session is *clean* when it compared at least one tick and differed on
    none. `ready` is the roadmap's cutover bar: five clean sessions in a row,
    at least one of them with a real decision (an anchor, skip or hedge — a
    week of HOLDs proves only that both sides can count to the trigger).
    """
    from app import ledger
    since = (datetime.now(IST) - timedelta(days=days)).date().isoformat()
    tallies: dict[tuple[str, str], dict] = {}
    for ev in reversed(ledger.recent(5000, ("GUARDIAN_TALLY",))):
        p = ev.get("payload") or {}
        if p.get("date", "") >= since:
            tallies[(p["book"], p["date"])] = p.get("counts", {})
    with _tally_lock:
        for (book, day), t in _tally.items():
            if day >= since:
                tallies[(book, day)] = t
    diffs: dict[tuple[str, str], list] = {}
    for ev in ledger.recent(2000, ("GUARDIAN_DIFF",)):
        p = ev.get("payload") or {}
        day = ev["ts"][:10]
        if day >= since:
            diffs.setdefault((p.get("book"), day), []).append(
                {"ts": ev["ts"], "why": p.get("why"), "old": p.get("old")})
    books: dict[str, dict] = {}
    for (book, day) in sorted(tallies):
        t = tallies[(book, day)]
        d = diffs.get((book, day), [])
        b = books.setdefault(book, {"sessions": [], "clean_streak": 0})
        clean = t.get("ticks", 0) > 0 and not d and t.get("differ", 0) == 0
        b["sessions"].append({"date": day, **{k: t.get(k, 0) for k in
                              ("ticks", "agree", "differ", "inconclusive", "decisions")},
                              "clean": clean, "diffs": d[:20]})
        b["clean_streak"] = b["clean_streak"] + 1 if clean else 0
    for b in books.values():
        streak = b["sessions"][-b["clean_streak"]:] if b["clean_streak"] else []
        b["ready"] = b["clean_streak"] >= 5 and any(s["decisions"] for s in streak)
    return {"books": books,
            "cutover_order": CUTOVER_ORDER}


def begin(book: str, trace: dict):
    from app.guardian import authority
    return authority.begin(book, trace)


def end(token) -> None:
    from app.guardian import authority
    authority.end(token)


from app.guardian.authority import GuardianVeto  # noqa: E402  (re-export)
