"""SILVERM expiry-day ladder as a rule.

On the one date it is armed for (SILVERM_LADDER_ACTIVE_DATE), every
±trigger move of F from the anchor SELLs one lot of the new-ATM option on the
winning side (F up → PE, F down → CE). Holds: freeze before the squareoff (no
bypass), daily cap, cooldown, and a book-skew stop — past the |δ| cap it only
alerts and leaves the trigger armed. A premium below the dust floor advances
the anchor without an order.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

from app.guardian import Intent


def decide(obs: dict) -> Intent:
    if obs.get("estop"):
        return Intent("HOLD", "estop")
    if obs.get("session_invalid"):
        return Intent("HOLD", "session_invalid")
    if "opts" in obs and not obs["opts"]:
        return Intent("HOLD", "no_options")
    if "F_now" not in obs:
        return Intent("UNKNOWN", "no F read")
    st, p, now = obs["state"], obs["p"], obs["now"]
    F = float(obs["F_now"])
    if st.get("F_anchor") is None or st.get("fut_symbol") != obs["fut_symbol"]:
        return Intent("ANCHOR")
    mins = int(p.get("freeze_min") or 0)
    if mins > 0 and p.get("squareoff"):
        try:
            h, m = (int(x) for x in str(p["squareoff"]).split(":"))
            if now >= datetime.combine(now.date(), dtime(h, m), tzinfo=now.tzinfo) - timedelta(minutes=mins):
                return Intent("HOLD", "freeze")
        except ValueError:
            pass
    cap = int(p["cap"])
    if cap > 0 and int(st.get("hedges_today", 0)) >= cap:
        return Intent("HOLD", "daily_cap")
    cd, last = int(p["cooldown_min"]), st.get("last_hedge_at")
    if cd > 0 and last:
        try:
            if (now - datetime.fromisoformat(last)).total_seconds() / 60.0 < cd:
                return Intent("HOLD", "cooldown")
        except (ValueError, TypeError):
            pass
    move = F - float(st["F_anchor"])
    if abs(move) < float(p["trigger"]):
        return Intent("HOLD", "below_trigger")
    if not obs.get("month"):
        return Intent("UNKNOWN", "no option month priced")
    if abs(float(obs["book_delta"])) > float(p["skew_cap"]):
        return Intent("HOLD", "skew_cap")
    if "premium" in obs and float(obs["premium"]) < float(p["min_prem"]):
        return Intent("ADVANCE", "dust")
    return Intent("HEDGE", "", {"side": "PE" if move > 0 else "CE", "move": move,
                                "tiers": ["sell"]})
