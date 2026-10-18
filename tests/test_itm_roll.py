"""Deep-ITM roll planner (app/itm_roll.py) and the band widen-cap.

Numbers are the NG book at 2026-10-16 17:51 IST, just after the ₹6 drop:
F≈296, net δ +4019 mmBtu, 1 lot = 1250 mmBtu.
"""
from __future__ import annotations

import pytest

from app import hedge_tunables, itm_roll, state
from app.config import Settings
from app.itm_roll import RollLeg, plan, spread_ok

U = 1250


def _leg(sym, qty, d, bid=10.0, ask=10.2):
    return RollLeg(sym, object(), qty, d, bid, ask)


def _book():
    return [
        _leg("300CE", -5, 0.4537), _leg("305CE", -10, 0.3863), _leg("310CE", -4, 0.3295),
        _leg("305PE", -6, -0.6122), _leg("310PE", -5, -0.67), _leg("315PE", -5, -0.73),
    ]


ATM_PE = _leg("295PE", 0, -0.47)


@pytest.fixture
def cfg() -> Settings:
    return Settings(SECRET_KEY="x" * 32)


# ── planner ─────────────────────────────────────────────────────────────────

def test_fewest_lots_inside_tolerance_wins():
    """Band residual 0.4 x 2000 = ±800. Four 315PE lots alone land at +369."""
    p = plan(4019, _book(), U, 800, 0.65, 10, 5.0, ATM_PE)
    assert [(l.sym, n) for l, n in p.buybacks] == [("315PE", 4)]
    assert p.sell_lots == 0
    assert p.delta_after == pytest.approx(4019 - 4 * 0.73 * U)


def test_overshoot_is_pulled_back_by_delta_not_lot_count():
    """Tight tolerance forces both ITM strikes out: 10 lots bought back would
    leave −4731, and the sell is sized by δ (8 ATM lots), not 10-for-10."""
    p = plan(4019, _book(), U, 100, 0.65, 10, 5.0, ATM_PE)
    assert abs(p.delta_after) <= 100
    assert p.sell_lots <= p.buyback_lots
    ten_for_ten = 4019 - (5 * 0.73 + 5 * 0.67) * U + 10 * 0.47 * U
    assert ten_for_ten == pytest.approx(1144, abs=1)        # the naive roll is not neutral
    assert abs(p.delta_after) < abs(ten_for_ten)


def test_only_losing_side_shorts_are_bought_back():
    p = plan(4019, _book(), U, 800, 0.65, 10, 5.0, ATM_PE)
    assert all(l.sym.endswith("PE") for l, _ in p.buybacks)
    # Mirror: short δ book buys back ITM calls.
    calls = [_leg("280CE", -4, 0.80), _leg("300PE", -4, -0.30)]
    q = plan(-3500, calls, U, 800, 0.65, 10, 5.0, None)
    assert [(l.sym, n) for l, n in q.buybacks] == [("280CE", 3)]


def test_most_itm_first_and_threshold_respected():
    legs = [_leg("305PE", -6, -0.6122), _leg("310PE", -5, -0.67), _leg("315PE", -5, -0.73)]
    p = plan(4019, legs, U, 800, 0.65, 10, 5.0, None)
    assert p.buybacks[0][0].sym == "315PE"
    assert "305PE" not in {l.sym for l, _ in p.buybacks}     # 0.61 < 0.65


def test_buyback_cap():
    p = plan(9000, _book(), U, 100, 0.65, 3, 5.0, None)
    assert p.buyback_lots == 3


def test_no_sell_candidate_means_buyback_only():
    p = plan(4019, _book(), U, 100, 0.65, 10, 5.0, None)
    assert p.sell is None and p.sell_lots == 0


def test_wrong_direction_sell_is_ignored():
    """Selling a CE adds −δ; it can never pull a +δ overshoot back."""
    p = plan(4019, _book(), U, 100, 0.65, 10, 5.0, _leg("295CE", 0, 0.53))
    assert p.sell is None


def test_wide_spread_leg_skipped():
    legs = [_leg("315PE", -5, -0.73, bid=20.0, ask=25.0), _leg("310PE", -5, -0.67)]
    p = plan(4019, legs, U, 800, 0.65, 10, 5.0, None)
    assert {l.sym for l, _ in p.buybacks} == {"310PE"}


def test_nothing_deep_itm_returns_none():
    legs = [_leg("305PE", -6, -0.55), _leg("300CE", -5, 0.45)]
    assert plan(2000, legs, U, 800, 0.65, 10, 5.0, ATM_PE) is None


def test_never_worsens_delta():
    """A single deep lot bigger than 2x the breach would overshoot further than
    it started — no roll."""
    assert plan(400, [_leg("330PE", -1, -0.95)], U, 100, 0.65, 10, 5.0, None) is None


@pytest.mark.parametrize("bid,ask,ok", [
    (10.0, 10.2, True), (10.0, 11.0, False), (0, 10.0, False), (10.0, 0, False), (10.5, 10.0, False),
])
def test_spread_ok(bid, ask, ok):
    assert spread_ok(bid, ask, 5.0) is ok


# ── config / registry ───────────────────────────────────────────────────────

def test_roll_is_off_by_default(cfg):
    assert itm_roll.config(cfg) is None


def test_roll_switches_on_from_control(cfg):
    state.set_hedge_tunable("ng_roll", "enabled", 1)
    c = itm_roll.config(cfg)
    assert c is not None
    assert c.itm_delta == pytest.approx(0.65)
    assert c.sell_rolls_per_day == 2


def test_ng_spec_carries_roll_and_widen_cap(cfg):
    from app.ng_delta_hedge import build_spec

    s = build_spec(cfg)
    assert s.roll is None and s.widen_cap == 0.0
    state.set_hedge_tunable("ng_roll", "enabled", 1)
    state.set_hedge_tunable("ng", "widen_cap", 1.5)
    s = build_spec(cfg)
    assert s.roll is not None and s.widen_cap == pytest.approx(1.5)


# ── widen cap ───────────────────────────────────────────────────────────────

def test_widen_cap_scales_adx_times_escalation(cfg):
    """2026-10-16 17:51: base 319 (ADX x2 already folded in), 35 lots,
    EXPANDING, 7 hedges done (esc 2.05) → raw ~2117, clamped to 2000.
    Capping ADX x esc at 1.5 brings it to ~775."""
    from dataclasses import replace

    from app.hedge_core import _compute_band
    from app.ng_delta_hedge import build_spec

    spec = build_spec(cfg)
    base = 319.0 * 2.0
    off, parts_off = _compute_band(base, 35, "EXPANDING", 7, cfg, spec, adx_mult=2.0)
    on, parts_on = _compute_band(base, 35, "EXPANDING", 7, cfg, replace(spec, widen_cap=1.5),
                                 adx_mult=2.0)
    assert not parts_off["widen_capped"] and parts_on["widen_capped"]
    assert on == pytest.approx(parts_off["raw"] * 1.5 / (2.0 * parts_off["esc_mult"]))
    assert on < off


def test_widen_cap_inactive_below_cap(cfg):
    from dataclasses import replace

    from app.hedge_core import _compute_band
    from app.ng_delta_hedge import build_spec

    spec = replace(build_spec(cfg), widen_cap=3.0)
    _, parts = _compute_band(300.0, 15, "FLAT", 0, cfg, spec, adx_mult=1.43)
    assert not parts["widen_capped"]


def test_registry_has_roll_engine():
    eng = hedge_tunables.get_engine("ng_roll")
    assert {t.key for t in eng.tunables} == {
        "enabled", "itm_delta", "max_buyback_lots", "sell_rolls_per_day",
        "min_days_for_sell", "max_spread_pct",
    }


# ── executor ────────────────────────────────────────────────────────────────

class _Inst:
    def __init__(self, sym):
        self.tradingsymbol = sym
        self.lot_size = 1
        self.exchange = "MCX"


def _exec_env(monkeypatch, tmp_path, cfg, fail=(), episode=False, days=7.2):
    """Wire try_roll to fakes; returns (call log, kwargs for try_roll)."""
    import json
    from datetime import datetime
    from types import SimpleNamespace

    from app import greeks, hedge_core, hedge_ladder, orders
    from app.config import IST

    calls = []

    def fake_order(_k, inst, side, qty, _s):
        calls.append((side, inst.tradingsymbol, qty))
        if inst.tradingsymbol in fail:
            return None, "INSUFFICIENT_FUNDS"
        return f"oid{len(calls)}", "LIMIT"

    vpath = tmp_path / "vega.json"
    vpath.write_text(json.dumps({"naturalgas": {"episode": {"level": 3}} if episode else {}}))
    s = cfg.model_copy(update={
        "NG_ITM_ROLL_STATE_PATH": str(tmp_path / "roll.json"),
        "NG_VEGA_GUARD_STATE_PATH": str(vpath),
        "DRY_RUN": False,
    })
    monkeypatch.setattr(hedge_core, "_limit_then_market", fake_order)
    monkeypatch.setattr(hedge_core, "_telegram_notify", lambda *a, **k: None)
    monkeypatch.setattr(hedge_ladder, "_pick_atm", lambda *a, **k: _Inst("295PE"))
    monkeypatch.setattr(orders, "throttled_quote_call", lambda fn, syms: {
        syms[0]: {"last_price": 10.0, "depth": {"buy": [{"price": 9.95}], "sell": [{"price": 10.05}]}}})
    monkeypatch.setattr(greeks, "compute_delta", lambda *a, **k: SimpleNamespace(delta=-0.47))
    monkeypatch.setattr(itm_roll, "_mirror_position", lambda *a, **k: None)

    legs = [RollLeg(l.sym, _Inst(l.sym), l.qty, l.delta, l.bid, l.ask) for l in _book()]
    kw = dict(kite=SimpleNamespace(quote=None), session=None, settings=s,
              cfg=itm_roll.RollConfig(0.65, 10, 2, 3.0, 5.0),
              underlying="NATURALGAS", exchange="MCX", opt_expiry=None, F=296.0,
              T=days / 365.25, lot_units=U, total_delta=4019.0, tol=100.0, legs=legs,
              prefix="[t]", now=datetime(2026, 10, 16, 17, 51, tzinfo=IST))
    return calls, kw


def test_executor_buys_back_before_selling(monkeypatch, tmp_path, cfg):
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg)
    rr = itm_roll.try_roll(**kw)
    assert rr.ok and rr.sold
    sides = [c[0] for c in calls]
    assert sides[-1] == "SELL" and set(sides[:-1]) == {"BUY"}
    assert abs(rr.delta_after) <= 100


def test_executor_partial_buyback_resizes_sell(monkeypatch, tmp_path, cfg):
    """315PE fills, 310PE is rejected: the sell is re-solved against what
    filled and stays ≤ lots actually bought back."""
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg, fail={"310PE"})
    rr = itm_roll.try_roll(**kw)
    assert rr.ok
    bought = sum(q for s, sym, q in calls if s == "BUY" and sym != "310PE")
    sold = sum(q for s, _, q in calls if s == "SELL")
    assert sold <= bought
    # 5 x 315PE alone leaves −544; best pull-back is 1 ATM lot → ~+44.
    assert rr.delta_after == pytest.approx(4019 - 5 * 0.73 * U + 1 * 0.47 * U)


def test_executor_episode_blocks_sell(monkeypatch, tmp_path, cfg):
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg, episode=True)
    rr = itm_roll.try_roll(**kw)
    assert rr.ok and not rr.sold
    assert all(c[0] == "BUY" for c in calls)


def test_executor_near_expiry_blocks_sell(monkeypatch, tmp_path, cfg):
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg, days=2.0)
    rr = itm_roll.try_roll(**kw)
    assert rr.ok and all(c[0] == "BUY" for c in calls)


def test_executor_daily_sell_cap(monkeypatch, tmp_path, cfg):
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg)
    assert itm_roll.try_roll(**kw).sold
    assert itm_roll.try_roll(**kw).sold
    calls.clear()
    rr = itm_roll.try_roll(**kw)            # third roll today: buy-back only
    assert rr.ok and not rr.sold and all(c[0] == "BUY" for c in calls)


def test_executor_all_buybacks_fail_falls_through(monkeypatch, tmp_path, cfg):
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg, fail={"315PE", "310PE"})
    rr = itm_roll.try_roll(**kw)
    assert rr is not None and not rr.ok and not rr.dry_run
    assert all(c[0] == "BUY" for c in calls)


def test_executor_dry_run_places_nothing(monkeypatch, tmp_path, cfg):
    calls, kw = _exec_env(monkeypatch, tmp_path, cfg)
    kw["settings"] = kw["settings"].model_copy(update={"DRY_RUN": True})
    rr = itm_roll.try_roll(**kw)
    assert rr.dry_run and calls == []
