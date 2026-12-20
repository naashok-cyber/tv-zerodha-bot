"""BANKNIFTY δ hedge as a rule — a flat band on spot-priced book δ.

Holds: near expiry, freeze before the NSE close (unless |δ| > bypass x band),
daily cap, cooldown (same bypass idea), then |δ| inside the band. Outside it,
hedge one lot (SELL-first ladder in the engine).
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

from app.guardian import Intent


def decide(obs: dict) -> Intent:
    if obs.get("estop"):
        return Intent("HOLD", "estop")
    if obs.get("session_invalid"):
        return Intent("HOLD", "session_invalid")
    if "legs" in obs and not obs["legs"]:
        return Intent("HOLD", "no_legs")
    if "opts" in obs and not obs["opts"]:
        return Intent("HOLD", "no_options")
    if "T" not in obs:
        return Intent("UNKNOWN", "no expiry/spot")
    if obs["T"] <= obs["min_t"]:
        return Intent("HOLD", "near_expiry")
    if "total_delta" not in obs:
        return Intent("UNKNOWN", "no leg priced")
    tun, now = obs["tun"], obs["now"]
    d, b = abs(float(obs["total_delta"])), float(obs["band"])
    fm = int(tun["freeze_before_min"])
    if fm > 0:
        h, m = (int(x) for x in str(obs["close"]).split(":"))
        start = datetime.combine(now.date(), dtime(h, m), tzinfo=now.tzinfo) - timedelta(minutes=fm)
        if now >= start and d <= float(obs["freeze_bypass"]) * b:
            return Intent("HOLD", "freeze")
    if "hedges_today" not in obs:
        return Intent("UNKNOWN", "no state read")
    cap = int(tun["max_hedges_per_day"])
    if cap > 0 and int(obs["hedges_today"]) >= cap:
        return Intent("HOLD", "daily_cap")
    cd, last = int(tun["cooldown_min"]), obs.get("last_hedge_at")
    if cd > 0 and last:
        try:
            since = (now - datetime.fromisoformat(last)).total_seconds() / 60.0
        except (ValueError, TypeError):
            since = None
        if since is not None and since < cd and d <= float(obs["cooldown_bypass"]) * b:
            return Intent("HOLD", "cooldown")
    if d <= b:
        return Intent("HOLD", "inside_band")
    return Intent("HEDGE", "", {"delta": -float(obs["total_delta"]),
                                "side": "CE" if obs["total_delta"] > 0 else "PE"})
