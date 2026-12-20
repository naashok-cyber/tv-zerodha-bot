"""The F-move hedge, written once, for every book that runs one.

GOLDM, SILVERM, CRUDEOILM and NATURALGAS each have an F-move engine, and they
are one algorithm with small differences: wait for the front future to move
`trigger_inr` from an anchor, measure book δ, and if it is worth it, sell it
back toward zero. A `Spec` names each book's differences; `decide` is the
algorithm, in the order every engine applies its gates:

  gates → legs → [feed live] → anchor (first tick / roll / feed gap)
        → freeze → daily cap → cooldown → trigger → [near expiry]
        → near-neutral skip → [δ still growing] → [vega episode] → HEDGE

Each bracketed step is a per-book switch on the Spec, and every threshold
comes from the trace — the values the engine itself resolved that tick.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Callable

from app.config import IST
from app.guardian import Intent


@dataclass(frozen=True)
class Spec:
    book: str
    anchor_key: str = "F_anchor"          # GOLDM calls it F_checkpoint
    # Which legs make the book hedgeable: "any" (GOLDM: options or futures),
    # "options" (CRUDEOILM/NG: options only), "options_split" (SILVERM: no
    # legs → no_legs, futures only → no_options).
    legs: str = "options"
    # "tun": minutes from the tunable freeze_before_min, before the MCX close
    # (GOLDM). "trace": minutes and clock time recorded by the engine (the
    # others freeze before STRADDLE_SQUAREOFF_TIME by NG_HEDGE_FREEZE_BEFORE_MIN).
    freeze: str = "trace"
    neutral_key: str = "min_delta_units"
    neutral_inclusive: bool = False        # SILVERM skips at |δ| ≤ residual
    feed_gate: bool = False                # CRUDEOILM, NG: feed_health
    near_expiry_gate: bool = True
    growing_gate: bool = False             # CRUDEOILM, NG
    vega_gate: bool = False                # NG
    tiers: Callable[[dict], list] | None = None


_YEAR_1D = 1.0 / 365


def _freeze(spec: Spec, obs: dict) -> tuple[str | None, int]:
    if spec.freeze == "tun":
        return str(obs.get("close") or ""), int(obs["tun"]["freeze_before_min"])
    return obs.get("freeze_at"), int(obs.get("freeze_min") or 0)


def decide(spec: Spec, obs: dict) -> Intent:
    if not obs.get("enabled"):
        return Intent("HOLD", "disabled")
    if obs.get("estop"):
        return Intent("HOLD", "estop")
    if obs.get("session_invalid"):
        return Intent("HOLD", "session_invalid")
    if "legs" not in obs:
        return Intent("UNKNOWN", "no positions read")
    if spec.legs == "any" and not obs["legs"]:
        return Intent("HOLD", "no_legs")
    if spec.legs == "options" and not obs.get("opts"):
        return Intent("HOLD", "no_legs")
    if spec.legs == "options_split":
        if not obs["legs"]:
            return Intent("HOLD", "no_legs")
        if not obs.get("opts"):
            return Intent("HOLD", "no_options")
    if "state" not in obs:
        return Intent("UNKNOWN", "no quotes")
    st, tun = obs["state"], obs["tun"]
    now: datetime = obs["now"]

    reanchor = False
    if spec.feed_gate:
        if not obs.get("feed_live"):
            return Intent("HOLD", "feed_dead")
        reanchor = bool(obs.get("feed_reanchor"))
    if obs.get("F_now") is None:
        return Intent("UNKNOWN", "no futures price")
    F_now = float(obs["F_now"])

    anchor = None if reanchor else st.get(spec.anchor_key)
    if st.get("fut_symbol") != obs.get("fut_symbol"):
        anchor = None                         # rolled future: its basis is not a move
    if anchor is None:
        return Intent("ANCHOR", details={"F": F_now})

    at, minutes = _freeze(spec, obs)
    if minutes > 0 and at:
        try:
            h, m = (int(x) for x in at.split(":"))
            if now >= datetime.combine(now.date(), dtime(h, m), tzinfo=IST) - timedelta(minutes=minutes):
                return Intent("HOLD", "freeze")
        except ValueError:
            if spec.freeze == "tun":
                raise                         # GOLDM's engine fails the tick on a bad close
            # the others log the bad clock and carry on, so does the rule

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
            pass

    move = F_now - float(anchor)
    if abs(move) < float(tun["trigger_inr"]):
        return Intent("HOLD", "below_trigger", {"move": round(move, 2)})

    if spec.near_expiry_gate:
        if "T" not in obs:
            return Intent("UNKNOWN", "no expiry")
        if obs["T"] is None or float(obs["T"]) <= _YEAR_1D:
            return Intent("HOLD", "near_expiry")

    if "total_delta" not in obs:
        return Intent("UNKNOWN", "book δ not computed")
    delta = float(obs["total_delta"])
    limit = float(tun[spec.neutral_key])
    if (abs(delta) <= limit) if spec.neutral_inclusive else (abs(delta) < limit):
        return Intent("ADVANCE", "near_neutral", {"delta": round(delta, 2), "F": F_now})

    if spec.growing_gate:
        prev = st.get("delta_anchor")
        prev = 0.0 if prev is None else float(prev)
        if not abs(delta) > abs(prev):
            return Intent("ADVANCE", "reverting", {"delta": round(delta, 2), "prev": prev})

    if spec.vega_gate:
        if "vega_blocked" not in obs:
            return Intent("UNKNOWN", "vega guard not read")
        if obs["vega_blocked"]:
            return Intent("HOLD", "vega_guard")

    details = {"delta": round(delta, 2), "move": round(move, 2)}
    if spec.tiers is not None:
        details["tiers"] = spec.tiers(obs)
    return Intent("HEDGE", details=details)


def _goldm_tiers(obs: dict) -> list:
    armed = obs.get("armed", {})
    return ["T1"] + [t for t in ("T2", "T3") if armed.get(t)]


SPECS: dict[str, Spec] = {
    "goldm": Spec("goldm", anchor_key="F_checkpoint", legs="any", freeze="tun",
                  near_expiry_gate=False, tiers=_goldm_tiers),
    "silverm": Spec("silverm", legs="options_split", neutral_key="max_residual_kg",
                    neutral_inclusive=True),
    "crudeoilm_fmove": Spec("crudeoilm_fmove", feed_gate=True, growing_gate=True),
    "ng_fmove": Spec("ng_fmove", feed_gate=True, growing_gate=True, vega_gate=True),
}
