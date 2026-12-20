"""GOLDM F-move hedge as a Guardian rule — the shared F-move algorithm
(app/guardian/fmove.py) with GOLDM's spec: anchor named F_checkpoint, any leg
makes the book hedgeable, freeze from the tunable before the MCX close, no
near-expiry stand-down, and the T1/T2/T3 tiers it may use.

The ladder itself — which strike, LIMIT or MARKET, what to do when margin
refuses Tier 1 — is execution, not policy, and stays with the engine.
"""
from __future__ import annotations

from app.guardian import Intent
from app.guardian.fmove import SPECS, decide as _decide


def decide(obs: dict) -> Intent:
    return _decide(SPECS["goldm"], obs)
