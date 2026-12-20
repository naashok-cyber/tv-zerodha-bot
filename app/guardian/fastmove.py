"""Fast-move guards (GOLDM, SILVERM) as one rule with a spec per book.

Both guards keep a rolling window of front-month F and fire when F has moved
too far too fast:

  R1-R3  |F_now - F(t - m)| >= threshold_m for m in 5, 10, 15 minutes, using the
         last sample at or before t - m (none yet → that rule can't judge);
  R4     (GOLDM) max - min over the last L minutes >= threshold, once at
         least half of L is covered.

What a breach does differs:

  GOLDM    latches for the day (manual reset re-arms) and, in AUTO, squares
           off every short leg — outcome `triggered:auto|alert`.
  SILVERM  pre-open floor, daily fire cap and cooldown first; ALERT only tells,
           AUTO hedges book δ through roll → ladder unless δ is already
           inside the residual band.

The window here is written fresh (not imported) so the shadow tests it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta

from app.guardian import Intent


@dataclass(frozen=True)
class Spec:
    book: str
    latch: bool = False          # GOLDM: one fire per day, manual re-arm
    floor: bool = False          # SILVERM: nothing before the engine start time
    cap_cooldown: bool = False   # SILVERM: max fires/day + minutes between fires
    auto_hedges: bool = False    # SILVERM AUTO hedges δ (GOLDM AUTO squares off)


SPECS = {
    "goldm_fastmove": Spec("goldm_fastmove", latch=True),
    "silverm_fastmove": Spec("silverm_fastmove", floor=True, cap_cooldown=True,
                             auto_hedges=True),
}


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def breaches(prices: list[dict], F_now: float, now: datetime, thr: dict,
             hard: tuple | None) -> list[str]:
    fired = []
    for m in (5, 10, 15):
        t = thr.get(m, thr.get(str(m)))
        if t is None:
            continue
        cutoff = now - timedelta(minutes=m)
        past = [p for p in prices if _ts(p["ts"]) <= cutoff]
        if past and abs(F_now - float(past[-1]["F"])) >= float(t):
            fired.append(f"R{(m // 5)}")
    if hard:
        t, look = float(hard[0]), int(hard[1])
        start = now - timedelta(minutes=look)
        win = [p for p in prices if _ts(p["ts"]) >= start]
        vals = [float(p["F"]) for p in win] + [F_now]
        span = (now - min((_ts(p["ts"]) for p in win), default=now)).total_seconds()
        if span >= look * 30 and max(vals) - min(vals) >= t:
            fired.append("R4")
    return fired


def _before(clock: datetime, hhmm: str) -> bool:
    try:
        h, m = (int(x) for x in hhmm.split(":"))
    except ValueError:
        return False
    return clock.time() < dtime(h, m)


def decide(spec: Spec, obs: dict) -> Intent:
    if obs.get("mode") == "DISABLED":
        return Intent("HOLD", "disabled")
    if obs.get("estop"):
        return Intent("HOLD", "estop")
    if obs.get("session_invalid"):
        return Intent("HOLD", "session_invalid")
    if spec.floor and "clock" in obs and _before(obs["clock"], obs.get("start_time", "09:10")):
        return Intent("HOLD", "pre_open")
    if "feed_live" not in obs:
        return Intent("UNKNOWN", "no F read")
    if not obs["feed_live"]:
        return Intent("HOLD", "feed_dead")
    if spec.latch and obs.get("latched"):
        return Intent("HOLD", "latched")
    fired = breaches(obs["prices"], float(obs["F_now"]), obs["now"], obs["thr"], obs.get("hard"))
    if not fired:
        return Intent("HOLD", "below_trigger")
    if spec.cap_cooldown:
        if int(obs.get("fires_today", 0)) >= int(obs["max_fires"]):
            return Intent("HOLD", "daily_cap")
        last, cd = obs.get("last_fire_at"), int(obs.get("cooldown_min") or 0)
        if cd > 0 and last:
            try:
                if (obs["now"] - _ts(last)).total_seconds() / 60.0 < cd:
                    return Intent("HOLD", "cooldown")
            except (ValueError, TypeError):
                pass
    mode = str(obs.get("mode", "")).lower()
    if not (spec.auto_hedges and mode == "auto"):
        return Intent("TRIGGER", "", {"rules": fired, "tiers": [mode]})
    if "book_delta" not in obs or obs["book_delta"] is None:
        return Intent("UNKNOWN", "no book delta")
    if abs(float(obs["book_delta"])) <= float(obs["residual"]):
        return Intent("ADVANCE", "near_neutral", {"rules": fired})
    if not obs.get("opts"):
        return Intent("HOLD", "no_options")
    return Intent("HEDGE", "", {"rules": fired, "delta": -float(obs["book_delta"]),
                                "tiers": ["roll", "ladder"]})
