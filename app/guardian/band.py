"""Band rule — the δ-band hedge (NG and CRUDEOILM) as one pure decision.

The live engine is `hedge_core.process_underlying`. It computes book δ from
quotes and IV solves, sizes a no-trade band, and runs a gauntlet of holds
before it trades. This rule takes over the gauntlet and the band size; δ
itself, the δ trend/velocity read off history, the ADX multiplier and the
order-book imbalance stay *observations* (they need quotes or candles), and
so do vega-guard episodes, which are their own rule to port.

Band (written here, not imported, so the shadow catches a porting slip):

    band = clamp(base x adx x (lots/ref)^exp x dir x (1 + esc x hedges), lo, hi)

with adx x escalation capped at `widen_cap` together.

Order — the engine's, exactly:
  legs → feed → near expiry → freeze (unless |δ| > bypass x band) →
  vega episode (delegated) → cooldown (same bypass idea) → opt-in reversion →
  pre-hedge (60 % of band, or 50 % with both votes) → inside band → slot taken
  this tick (deferred) → episode long-only (delegated) → HEDGE.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta
from typing import Any

from app.guardian import Intent


def band(obs: dict) -> float:
    p = obs["p"]
    ref = max(1, int(p["ref_lots"]))
    size = (max(1, int(obs["n_lots"])) / ref) ** float(p["exponent"])
    trend = obs.get("trend")
    direction = (float(p["adverse"]) if trend == "EXPANDING"
                 else float(p["favourable"]) if trend == "CONTRACTING" else 1.0)
    esc = 1.0 + float(p["escalation"]) * max(0, int(obs.get("hedges_today", 0)))
    adx = float(obs["adx_mult"])
    raw = float(obs["raw_base"]) * adx * size * direction * esc
    cap = float(p.get("widen_cap") or 0)
    if cap > 0 and adx * esc > cap:
        raw *= cap / (adx * esc)
    return max(float(p["band_min"]), min(float(p["band_max"]), raw))


def _frozen(obs: dict, d: float, b: float) -> bool:
    p = obs["p"]
    mins = int(p.get("freeze_min") or 0)
    if mins <= 0 or not p.get("squareoff"):
        return False
    try:
        h, m = (int(x) for x in str(p["squareoff"]).split(":"))
    except ValueError:
        return False                       # the engine logs and skips the check
    now: datetime = obs["now"]
    start = datetime.combine(now.date(), dtime(h, m), tzinfo=now.tzinfo) - timedelta(minutes=mins)
    return now >= start and d <= float(p["freeze_bypass"]) * b


def _cooling(obs: dict, d: float, b: float) -> bool:
    p = obs["p"]
    mins = int(p.get("cooldown_min") or 0)
    last = obs.get("last_hedge_at")
    if mins <= 0 or not last:
        return False
    try:
        since = (obs["now"] - datetime.fromisoformat(last)).total_seconds() / 60.0
    except (ValueError, TypeError):
        return False
    return since < mins and d <= float(p["cooldown_bypass"]) * b


def decide(obs: dict) -> Intent:
    if not obs.get("legs"):
        return Intent("HOLD", "no_legs")
    if not obs.get("opts"):
        return Intent("HOLD", "no_options")
    if "feed_live" not in obs:
        return Intent("UNKNOWN", "no quote read")
    if not obs["feed_live"]:
        return Intent("HOLD", "feed_dead")
    if "T" not in obs:
        return Intent("UNKNOWN", "no expiry")
    if obs["T"] <= obs["min_t"]:
        return Intent("HOLD", "near_expiry")
    if "total_delta" not in obs:
        return Intent("UNKNOWN", "no leg priced")

    p: dict[str, Any] = obs["p"]
    delta = float(obs["total_delta"])
    d = abs(delta)
    b = band(obs)

    if _frozen(obs, d, b):
        return Intent("HOLD", "freeze", {"band": b})
    if obs.get("vega_result") in ("HEDGED", "DEFERRED"):
        return Intent("UNKNOWN", "delegated: vega guard acted")
    if _cooling(obs, d, b):
        return Intent("HOLD", "cooldown", {"band": b})
    if (p.get("reversion_skip") and obs.get("trend") == "CONTRACTING"
            and d <= float(p["reversion_override"]) * b):
        return Intent("HOLD", "reversion", {"band": b})

    eff = b
    if d > float(p["pre_pct"]) * b:
        if "imbalance" not in obs:
            return Intent("UNKNOWN", "pre-hedge zone but no imbalance read")
        imb = obs["imbalance"]
        th = float(p["imb_thresh"])
        votes = int(imb is not None and ((delta > 0 and imb > th) or (delta < 0 and imb < -th)))
        votes += int(bool(obs.get("velocity")))
        if votes:
            eff = float(p["both_pct"] if votes == 2 else p["pre_pct"]) * b
    if d <= eff:
        return Intent("HOLD", "inside_band", {"band": b, "eff": eff})
    if not obs.get("allow_orders", True):
        return Intent("HOLD", "deferred", {"band": b})
    if obs.get("episode_live"):
        return Intent("UNKNOWN", "delegated: vega episode rebalance")
    return Intent("HEDGE", "", {
        "delta": -delta, "side": "CE" if delta > 0 else "PE", "band": b, "eff": eff,
        "tiers": ["roll", "ladder"] if p.get("roll") else ["ladder"]})
