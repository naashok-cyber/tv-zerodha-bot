"""Guardian band rule — the NG / CRUDEOILM δ-band hedge, decided purely.

The rule writes its own band formula; these pin it to hedge_core's across a
grid, walk the engine's gate order branch by branch, and check that both live
band specs have a rule under the book name the engine reports.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import hedge_core
from app.config import IST, Settings
from app.guardian import RULES, compare
from app.guardian.band import band, decide

NOW = datetime(2026, 12, 21, 14, 0, tzinfo=IST)


def _obs(**kw):
    p = {"ref_lots": 2, "band_min": 10.0, "band_max": 400.0, "widen_cap": 2.0,
         "cooldown_min": 10, "exponent": 0.667, "adverse": 0.7, "favourable": 1.5,
         "escalation": 0.15, "freeze_min": 20, "squareoff": "23:20", "freeze_bypass": 3.0,
         "cooldown_bypass": 2.0, "reversion_skip": False, "reversion_override": 1.8,
         "pre_pct": 0.6, "both_pct": 0.5, "imb_thresh": 0.5, "roll": False}
    p.update(kw.pop("p", {}))
    o = dict(now=NOW, allow_orders=True, legs=2, opts=2, feed_live=True, T=0.05,
             min_t=1 / 365, total_delta=0.0, n_lots=2, trend="FLAT", velocity=False,
             raw_base=100.0, adx_mult=1.0, hedges_today=0, last_hedge_at=None, p=p)
    o.update(kw)
    return o


@pytest.mark.parametrize("lots", [1, 2, 5, 12])
@pytest.mark.parametrize("trend", ["EXPANDING", "CONTRACTING", "FLAT"])
@pytest.mark.parametrize("hedges", [0, 3, 9])
@pytest.mark.parametrize("adx", [0.8, 1.0, 1.6])
def test_band_matches_hedge_core(lots, trend, hedges, adx):
    cfg = Settings(SECRET_KEY="x" * 32)
    spec = SimpleNamespace(ref_lots=2, band_min=10.0, band_max=400.0, widen_cap=2.0)
    want, _ = hedge_core._compute_band(100.0 * adx, lots, trend, hedges, cfg, spec, adx_mult=adx)
    o = _obs(n_lots=lots, trend=trend, hedges_today=hedges, adx_mult=adx,
             p={"exponent": cfg.NG_HEDGE_BAND_EXPONENT, "adverse": cfg.NG_HEDGE_ADVERSE_MULT,
                "favourable": cfg.NG_HEDGE_FAVOURABLE_MULT,
                "escalation": cfg.NG_HEDGE_ESCALATION_PCT})
    assert band(o) == pytest.approx(want)


def test_gate_order_holds():
    assert decide(_obs(legs=0)).reason == "no_legs"
    assert decide(_obs(opts=0)).reason == "no_options"
    assert decide(_obs(feed_live=False)).reason == "feed_dead"
    assert decide(_obs(T=0.5 / 365)).reason == "near_expiry"
    assert decide(_obs(total_delta=50.0)).reason == "inside_band"     # band = 100


def test_missing_reads_are_unknown_not_a_guess():
    o = _obs(); del o["feed_live"]
    assert decide(o).action == "UNKNOWN"
    o = _obs(); del o["total_delta"]
    assert decide(o).action == "UNKNOWN"
    assert decide(_obs(total_delta=80.0)).action == "UNKNOWN"         # pre-hedge zone, no imbalance read


def test_freeze_holds_unless_far_outside_the_band():
    late = NOW.replace(hour=23, minute=5)
    assert decide(_obs(now=late, total_delta=250.0)).reason == "freeze"
    assert decide(_obs(now=late, total_delta=350.0, imbalance=None)).action == "HEDGE"
    assert decide(_obs(now=late, total_delta=250.0, p={"squareoff": "bad"}, imbalance=None)
                  ).action == "HEDGE"


def test_cooldown_and_its_bypass():
    recent = (NOW - timedelta(minutes=4)).isoformat()
    assert decide(_obs(last_hedge_at=recent, total_delta=150.0)).reason == "cooldown"
    assert decide(_obs(last_hedge_at=recent, total_delta=250.0, imbalance=None)
                  ).action == "HEDGE"
    assert decide(_obs(last_hedge_at="garbage", total_delta=150.0, imbalance=None)
                  ).action == "HEDGE"


def test_reversion_only_when_switched_on():
    o = dict(trend="CONTRACTING", total_delta=170.0, imbalance=None)   # band 150
    assert decide(_obs(**o)).action == "HEDGE"
    assert decide(_obs(**o, p={"reversion_skip": True})).reason == "reversion"


def test_pre_hedge_votes_lower_the_trigger():
    assert decide(_obs(total_delta=70.0, imbalance=0.1)).reason == "inside_band"
    assert decide(_obs(total_delta=70.0, imbalance=0.9)).action == "HEDGE"      # one vote → 60
    assert decide(_obs(total_delta=-70.0, imbalance=0.9)).reason == "inside_band"  # wrong way
    assert decide(_obs(total_delta=55.0, imbalance=0.9, velocity=True)).reason == "inside_band"  # 55 < 60: no fetch zone
    # velocity alone is a vote; δ>0 against ask pressure is not
    assert decide(_obs(total_delta=65.0, imbalance=-0.9, velocity=True)).action == "HEDGE"
    # The 50 % both-votes level can never bite: the vote is only taken above
    # 60 %, so one vote already trades. Mirrored as-is (hedge_core does the same).
    assert decide(_obs(total_delta=61.0, imbalance=0.9, velocity=True)).details["eff"] == 50.0


def test_deferred_and_delegated():
    assert decide(_obs(total_delta=150.0, imbalance=None, allow_orders=False)).reason == "deferred"
    assert decide(_obs(total_delta=150.0, imbalance=None, episode_live=True)).action == "UNKNOWN"
    assert decide(_obs(vega_result="HEDGED")).action == "UNKNOWN"


def test_hedge_side_and_tiers():
    h = decide(_obs(total_delta=-150.0, imbalance=None, p={"roll": True}))
    assert h.details["side"] == "PE" and h.details["tiers"] == ["roll", "ladder"]
    assert compare(h, "hedged:roll")[0] == "agree"
    assert compare(decide(_obs(total_delta=150.0, imbalance=None)), "hedged:roll")[0] == "differ"
    assert compare(h, "no_side_legs")[0] == "agree"
    assert compare(h, "vega_rebalance")[0] == "inconclusive"


def test_both_live_band_specs_have_a_rule():
    from app import crudeoilm_delta_hedge, ng_delta_hedge
    cfg = Settings(SECRET_KEY="x" * 32)
    for mod in (ng_delta_hedge, crudeoilm_delta_hedge):
        spec = mod.build_spec(cfg)
        assert hedge_core.band_book(spec) in RULES(), spec.slug
