"""GOLDM F-move hedge as a Guardian rule.

Mirrors `app/goldm_delta_hedge._run_traced` decision for decision, in the
same order, from the trace that engine records. Thresholds are the ones the
engine resolved that tick (`trace["tun"]`, from app/hedge_tunables.py), so a
retune on /control moves both sides at once.

The ladder itself — which strike, LIMIT or MARKET, what to do when margin
refuses Tier 1 — is execution, not policy, and stays with the engine. The
rule decides *whether* to hedge, how much δ to cancel and which tiers it may
use: T1 SELL option always; T2 BUY option and T3 FUT only when armed.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

from app.config import IST
from app.guardian import Intent


def decide(obs: dict) -> Intent:
    if not obs.get("enabled"):
        return Intent("HOLD", "disabled")
    if obs.get("estop"):
        return Intent("HOLD", "estop")
    if obs.get("session_invalid"):
        return Intent("HOLD", "session_invalid")
    if "legs" not in obs:
        return Intent("UNKNOWN", "no positions read")
    if not obs["legs"]:
        return Intent("HOLD", "no_legs")
    if "F_now" not in obs or "state" not in obs:
        return Intent("UNKNOWN", "no futures price")

    F_now = float(obs["F_now"])
    st = obs["state"]
    tun = obs["tun"]
    now: datetime = obs["now"]

    checkpoint = st.get("F_checkpoint")
    # A checkpoint is a price on one contract; a rolled future re-anchors.
    if st.get("fut_symbol") != obs.get("fut_symbol"):
        checkpoint = None
    if checkpoint is None:
        return Intent("ANCHOR", details={"F": F_now})

    freeze_min = int(tun["freeze_before_min"])
    if freeze_min > 0:
        close_h, close_m = (int(x) for x in str(obs["close"]).split(":"))
        freeze_from = (datetime.combine(now.date(), dtime(close_h, close_m), tzinfo=IST)
                       - timedelta(minutes=freeze_min))
        if now >= freeze_from:
            return Intent("HOLD", "freeze")

    cap = int(tun["max_hedges_per_day"])
    if cap > 0 and int(st.get("hedges_today", 0)) >= cap:
        return Intent("HOLD", "daily_cap")

    cooldown = int(tun.get("cooldown_min", 2))
    last = st.get("last_hedge_at")
    if cooldown > 0 and last:
        try:
            since = (now - datetime.fromisoformat(last)).total_seconds() / 60.0
            if since < cooldown:
                return Intent("HOLD", "cooldown", {"since_min": round(since, 2)})
        except (ValueError, TypeError):
            pass                                  # the engine logs and carries on

    move = F_now - float(checkpoint)
    if abs(move) < float(tun["trigger_inr"]):
        return Intent("HOLD", "below_trigger", {"move": round(move, 2)})

    if "total_delta" not in obs:
        return Intent("UNKNOWN", "book δ not computed")
    delta = float(obs["total_delta"])
    if abs(delta) < float(tun["min_delta_units"]):
        return Intent("ADVANCE", "near_neutral", {"delta": round(delta, 2), "F": F_now})

    armed = obs.get("armed", {})
    tiers = ["T1"] + [t for t in ("T2", "T3") if armed.get(t)]
    return Intent("HEDGE", details={"delta": round(delta, 2), "move": round(move, 2),
                                    "tiers": tiers})
