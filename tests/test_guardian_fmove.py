"""Guardian shadow over the SILVERM and CRUDEOILM F-move engines, end to end.

Neither engine had a test that ran a whole tick. These drive the real
`_run_impl` through its decisions with Kite mocked, and assert that the
shared F-move rule (app/guardian/fmove.py), deciding from the engine's own
trace, agrees with what the engine did on every tick. NG F-move shares the
CRUDEOILM body; its own test file already runs 21 full ticks through the
shadow.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crudeoilm_fmove_hedge as ch
from app import guardian, ledger, state
from app import silverm_delta_hedge as sh
from app.config import IST, Settings
from app.guardian import compare
from app.guardian.fmove import SPECS, decide
from app.storage import Base, Instrument


def _factory(symbols):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, expire_on_commit=False)
    with f() as s:
        for i, (sym, und, typ, strike) in enumerate(symbols, start=1):
            s.add(Instrument(instrument_token=i, exchange_token=i, tradingsymbol=sym, name=und,
                             exchange="MCX", tick_size=0.1, lot_size=1, instrument_type=typ,
                             segment="MCX-OPT", strike=strike,
                             expiry=date.today() + timedelta(days=20)))
        s.commit()
    return f


def _spy(monkeypatch):
    seen = []
    real = guardian.shadow
    monkeypatch.setattr(guardian, "shadow",
                        lambda book, trace, s=None: seen.append((dict(trace), real(book, trace, s))))
    return seen


def _verdicts(seen):
    return [(compare(intent, trace["outcome"])[0], trace["outcome"]) for trace, intent in seen]


def _common(monkeypatch, kite, fut):
    monkeypatch.setattr("app.kite_session.get_session_manager",
                        lambda: SimpleNamespace(get_kite=lambda: kite))
    monkeypatch.setattr("app.expiry_resolver.resolve_future_for_legs",
                        lambda *a, **k: SimpleNamespace(tradingsymbol=fut, instrument_token=99))
    monkeypatch.setattr("app.tick_trigger.watch", lambda *a, **k: None)
    monkeypatch.setattr("app.orders.throttled_quote_call", lambda fn, arg: fn(arg))
    ledger.configure(None)
    guardian._tally.clear()
    guardian._written_bucket.clear()


def _ladder_ok(added):
    return SimpleNamespace(ok=True, order_id="L1", mode="LIMIT", instrument=SimpleNamespace(
        tradingsymbol="X"), side="SELL", qty=1, added_delta=added, action_desc="SELL 1",
        rung="SELL")


# ── CRUDEOILM F-move ─────────────────────────────────────────────────────────

@pytest.fixture()
def crude(tmp_path, monkeypatch):
    cfg = Settings(SECRET_KEY="x" * 32, CRUDEOILM_FMOVE_HEDGE_ENABLED=True, DRY_RUN=False,
                   CRUDEOILM_FMOVE_HEDGE_STATE_PATH=str(tmp_path / "c.json"),
                   NG_HEDGE_FREEZE_BEFORE_MIN=0)
    sym = "CRUDEOILM26JAN6000CE"
    factory = _factory([(sym, "CRUDEOILM", "CE", 6000.0)])
    px = {"F": 6000.0, "live": True, "gap": False}
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"exchange": "MCX", "tradingsymbol": sym,
                                            "quantity": -10}]}
    kite.quote.side_effect = lambda keys: {k: {"last_price": 100.0} for k in keys}
    _common(monkeypatch, kite, "CRUDEOILM26JANFUT")
    monkeypatch.setattr("app.feed_health.assess", lambda *a, **k: SimpleNamespace(
        live=px["live"], F=px["F"], should_reanchor=px["gap"], reason="", gap_sec=0.0,
        resumed_after_gap=px["gap"]))
    delta = {"d": 0.5}
    monkeypatch.setattr("app.greeks.compute_delta",
                        lambda *a, **k: SimpleNamespace(delta=delta["d"], rejection_reason=None))
    ladder = MagicMock(return_value=_ladder_ok(-40.0))
    monkeypatch.setattr("app.hedge_ladder.execute", ladder)
    monkeypatch.setattr(ch, "_telegram", lambda *a, **k: None)
    state.set_hedge_tunable("crudeoilm_fmove", "trigger_inr", 50)
    state.set_hedge_tunable("crudeoilm_fmove", "min_delta_units", 10)
    seen = _spy(monkeypatch)
    return SimpleNamespace(cfg=cfg, f=factory, px=px, delta=delta, ladder=ladder, seen=seen)


def _crude_tick(c):
    ch.run_crudeoilm_fmove_hedge_job(c.cfg, c.f)


def test_crude_agrees_through_anchor_hold_hedge_and_cooldown(crude):
    _crude_tick(crude)                               # anchor
    _crude_tick(crude)                               # no move
    crude.px["F"] = 6000.0 + 60                      # past the default trigger
    _crude_tick(crude)                               # δ = -10·0.5·10 = -50 → ladder
    _crude_tick(crude)                               # cooldown
    assert _verdicts(crude.seen) == [("agree", "anchor"), ("agree", "below_trigger"),
                                     ("agree", "hedged:ladder"), ("agree", "cooldown")]
    crude.ladder.assert_called_once()


def test_crude_agrees_on_a_dead_feed_and_a_gap_reanchor(crude):
    _crude_tick(crude)                               # anchor
    crude.px["live"] = False
    _crude_tick(crude)                               # holiday morning: feed dead
    crude.px.update(live=True, gap=True, F=6200.0)
    _crude_tick(crude)                               # resumed after gap: re-anchor
    assert _verdicts(crude.seen) == [("agree", "anchor"), ("agree", "feed_dead"),
                                     ("agree", "anchor")]
    crude.ladder.assert_not_called()


def test_crude_agrees_on_near_neutral_and_reverting(crude):
    _crude_tick(crude)                               # anchor
    crude.delta["d"] = 0.01                          # |δ| = 1 < min → advance
    crude.px["F"] = 6060.0
    _crude_tick(crude)
    crude.delta["d"] = 0.005                         # smaller than δ_anchor → reverting
    crude.px["F"] = 6120.0
    _crude_tick(crude)
    got = _verdicts(crude.seen)
    assert got[0] == ("agree", "anchor")
    assert got[1] == ("agree", "near_neutral")
    assert got[2][0] == "agree"


def test_crude_paper_mode_counts_as_the_same_decision(crude):
    crude.cfg.DRY_RUN = True
    _crude_tick(crude)
    crude.px["F"] = 6060.0
    _crude_tick(crude)
    assert _verdicts(crude.seen)[-1] == ("agree", "dry_run")
    crude.ladder.assert_not_called()


# ── SILVERM F-move ───────────────────────────────────────────────────────────

@pytest.fixture()
def silver(tmp_path, monkeypatch):
    cfg = Settings(SECRET_KEY="x" * 32, SILVERM_HEDGE_ENABLED=True, DRY_RUN=False,
                   SILVERM_HEDGE_STATE_PATH=str(tmp_path / "s.json"),
                   SILVERM_HEDGE_FREEZE_BEFORE_MIN=0)    # its own key since Dec 2026
    sym = "SILVERM26FEB90000CE"
    factory = _factory([(sym, "SILVERM", "CE", 90000.0)])
    px = {"F": 90_000.0}
    legs = [{"exchange": "MCX", "tradingsymbol": sym, "quantity": -4}]
    kite = MagicMock()
    kite.positions.side_effect = lambda: {"net": list(legs)}
    kite.ltp.side_effect = lambda keys: {
        k: {"last_price": px["F"] if k.endswith("FUT") else 1500.0} for k in keys}
    _common(monkeypatch, kite, "SILVERM26FEBFUT")
    bd = {"total_kg": -6.0, "T": 0.05}
    monkeypatch.setattr(sh, "book_delta", lambda *a, **k: SimpleNamespace(
        total_kg=bd["total_kg"], per_leg=[], hedge_expiry=date.today() + timedelta(days=20),
        hedge_F=px["F"], hedge_T=bd["T"], priced=True))
    monkeypatch.setattr(sh, "try_roll", lambda *a, **k: None)
    ladder = MagicMock(return_value=_ladder_ok(5.0))
    monkeypatch.setattr("app.hedge_ladder.execute", ladder)
    monkeypatch.setattr(sh, "_telegram", lambda *a, **k: None)
    seen = _spy(monkeypatch)
    return SimpleNamespace(cfg=cfg, f=factory, px=px, bd=bd, legs=legs, ladder=ladder, seen=seen)


def _silver_tick(s):
    sh.run_silverm_hedge_job(s.cfg, s.f)


def test_silver_agrees_through_anchor_hedge_and_near_neutral(silver):
    _silver_tick(silver)                             # anchor
    silver.px["F"] = 92_000.0                        # past the default ₹1500 trigger
    _silver_tick(silver)                             # |δ| 6 kg > residual → ladder
    silver.cfg.SILVERM_HEDGE_COOLDOWN_MIN = 0
    state.set_hedge_tunable("silverm", "cooldown_min", 0)
    silver.bd["total_kg"] = -1.0                     # inside the residual band
    silver.px["F"] = 94_000.0
    _silver_tick(silver)
    assert _verdicts(silver.seen) == [("agree", "anchor"), ("agree", "hedged:ladder"),
                                      ("agree", "near_neutral")]


def test_silver_agrees_on_futures_only_and_near_expiry(silver):
    silver.legs[0] = {"exchange": "MCX", "tradingsymbol": "SILVERM26FEBFUT", "quantity": 1}
    _silver_tick(silver)                             # only FUT legs → nothing to hedge into
    silver.legs[0] = {"exchange": "MCX", "tradingsymbol": "SILVERM26FEB90000CE", "quantity": -4}
    _silver_tick(silver)                             # anchor
    silver.bd["T"] = 0.5 / 365                       # front month inside its last day
    silver.px["F"] = 92_000.0
    _silver_tick(silver)
    assert _verdicts(silver.seen) == [("agree", "no_options"), ("agree", "anchor"),
                                      ("agree", "near_expiry")]
    silver.ladder.assert_not_called()


# ── The spec table itself ────────────────────────────────────────────────────

def test_every_fmove_engine_has_a_spec_and_a_tap():
    import inspect
    from app import goldm_delta_hedge, ng_fmove_hedge
    taps = {"goldm": goldm_delta_hedge, "silverm": sh, "crudeoilm_fmove": ch,
            "ng_fmove": ng_fmove_hedge}
    assert set(SPECS) == set(taps)
    for book, mod in taps.items():
        assert f'guardian.shadow("{book}"' in inspect.getsource(mod._run_impl), book


def test_ng_vega_episode_holds_after_the_growing_gate():
    obs = dict(enabled=True, estop=False, session_invalid=False, legs=2, opts=2,
               now=datetime(2026, 12, 21, 14, 0, tzinfo=IST), feed_live=True,
               feed_reanchor=False, F_now=300.0, fut_symbol="NG", freeze_at="23:20",
               freeze_min=20, T=0.05, total_delta=-2000.0, vega_blocked=True,
               tun={"trigger_inr": 3.0, "min_delta_units": 625.0, "max_hedges_per_day": 20,
                    "cooldown_min": 5},
               state={"F_anchor": 290.0, "fut_symbol": "NG", "delta_anchor": -800.0})
    assert decide(SPECS["ng_fmove"], obs).reason == "vega_guard"
    obs["total_delta"] = -700.0                     # shrinking: reverting wins first
    assert decide(SPECS["ng_fmove"], obs).reason == "reverting"
