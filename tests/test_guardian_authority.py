"""Cutover: a book's Guardian rule gating its orders through the gateway."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app import gateway, guardian, ledger, state
from app.guardian import Intent, authority

PARAMS = dict(variety="regular", exchange="MCX", tradingsymbol="GOLDM26FEB75000PE",
              transaction_type="SELL", quantity=1, product="NRML", order_type="MARKET")


@pytest.fixture(autouse=True)
def _rules(monkeypatch):
    ledger.configure(None)
    verdict = {"intent": Intent("HOLD", "cooldown")}
    monkeypatch.setattr(guardian, "RULES", lambda: {"goldm": lambda trace: verdict["intent"]})
    monkeypatch.setattr("app.orders.backoff_call", lambda fn, **kw: fn(**kw))
    return verdict


def _submit(source="goldm_delta_hedge._run_traced"):
    kite = MagicMock()
    kite.place_order.return_value = "OID"
    return kite, gateway.submit(kite, dict(PARAMS), source=source)


def _in_tick(fn, book="goldm"):
    tok = guardian.begin(book, {"outcome": "x"})
    try:
        return fn()
    finally:
        guardian.end(tok)


def test_without_authority_nothing_changes():
    assert _in_tick(_submit)[1] == "OID"


def test_outside_a_hedge_tick_nothing_changes():
    state.set_guardian_authority("goldm", True)
    assert _submit()[1] == "OID"                       # entries, EOD squareoff, manual


def test_authority_vetoes_a_hold_and_sends_nothing(monkeypatch):
    state.set_guardian_authority("goldm", True)
    kite = MagicMock()
    with pytest.raises(authority.GuardianVeto, match="rule says HOLD:cooldown"):
        _in_tick(lambda: gateway.submit(kite, dict(PARAMS), source="goldm_delta_hedge.x"))
    kite.place_order.assert_not_called()


@pytest.mark.parametrize("intent", [Intent("HEDGE"), Intent("TRIGGER"), Intent("UNKNOWN", "?")])
def test_authority_lets_through_what_the_rule_allows_or_cannot_judge(_rules, intent):
    state.set_guardian_authority("goldm", True)
    _rules["intent"] = intent
    assert _in_tick(_submit)[1] == "OID"


def test_vega_orders_inside_a_band_tick_are_delegated():
    state.set_guardian_authority("goldm", True)
    assert _in_tick(lambda: _submit(source="vega_guard._place"))[1] == "OID"


def test_a_broken_rule_fails_open(monkeypatch):
    state.set_guardian_authority("goldm", True)
    monkeypatch.setattr(guardian, "RULES", lambda: {"goldm": lambda t: 1 / 0})
    assert _in_tick(_submit)[1] == "OID"


def test_rule_runs_once_per_tick(_rules, monkeypatch):
    state.set_guardian_authority("goldm", True)
    calls = []
    _rules["intent"] = Intent("HEDGE")
    monkeypatch.setattr(guardian, "RULES", lambda: {"goldm": lambda t: calls.append(1) or Intent("HEDGE")})
    _in_tick(lambda: (_submit(), _submit()))
    assert len(calls) == 1


def test_switching_on_needs_a_ready_book():
    with pytest.raises(ValueError, match="not ready"):
        authority.set_authority("goldm", True, report={"books": {}})
    with pytest.raises(ValueError, match="2 clean"):
        authority.set_authority("goldm", True,
                                report={"books": {"goldm": {"ready": False, "clean_streak": 2}}})
    authority.set_authority("goldm", True, report={"books": {"goldm": {"ready": True}}})
    assert authority.has_authority("goldm")
    authority.set_authority("goldm", False)            # rollback is never refused
    assert not authority.has_authority("goldm")
    with pytest.raises(ValueError, match="unknown"):
        authority.set_authority("nope", False)


def test_overrides_survive_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "_OVERRIDES_PATH", str(tmp_path / "o.json"))
    state.set_guardian_authority("goldm", True)
    state.set_silverm_fastmove_mode("ALERT")
    state.set_silverm_fastmove_enabled(False)
    state._GUARDIAN_AUTHORITY.clear()
    state._SILVERM_FASTMOVE_MODE_OVERRIDE = None
    state._SILVERM_FASTMOVE_ENABLED_OVERRIDE = None
    state.load_overrides_from_disk()
    assert state.get_guardian_authority() == {"goldm": True}
    assert state.get_silverm_fastmove_mode("AUTO") == "ALERT"
    assert state.is_silverm_fastmove_enabled(True) is False
    state.set_silverm_fastmove_mode(None)
    state.set_silverm_fastmove_enabled(None)


def test_every_tapped_engine_opens_a_tick():
    import inspect
    from app import (bnf_delta_hedge, crudeoilm_fmove_hedge, goldm_delta_hedge,
                     goldm_fastmove_guard, hedge_core, ng_fmove_hedge, silverm_delta_hedge,
                     silverm_expiry_ladder, silverm_fastmove_guard)
    for mod in (bnf_delta_hedge, crudeoilm_fmove_hedge, goldm_delta_hedge, goldm_fastmove_guard,
                ng_fmove_hedge, silverm_delta_hedge, silverm_expiry_ladder,
                silverm_fastmove_guard):
        src = inspect.getsource(mod._run_impl)
        assert "_tok = guardian.begin(" in src and "guardian.end(_tok)" in src, mod.__name__
        # begin must come before the try, or end() hits an unbound _tok and
        # the except around shadow() silently drops every comparison
        assert src.index("_tok = guardian.begin(") < src.index("try:"), mod.__name__
    assert "guardian.begin(" in inspect.getsource(hedge_core.process_underlying)


def test_a_veto_is_not_retried_as_a_failed_rung(monkeypatch):
    """_limit_then_market catches Exception per rung; a veto must pass through."""
    from types import SimpleNamespace

    from app import hedge_core
    state.set_guardian_authority("goldm", True)
    kite = MagicMock()
    kite.quote.return_value = {"MCX:GOLDM26FEB75000PE": {"depth": {
        "buy": [{"price": 100.0}], "sell": [{"price": 101.0}]}, "last_price": 100.5}}
    inst = SimpleNamespace(tradingsymbol="GOLDM26FEB75000PE", exchange="MCX", tick_size=0.5,
                           lot_size=1, instrument_token=5)
    with pytest.raises(authority.GuardianVeto):
        _in_tick(lambda: hedge_core._limit_then_market(kite, inst, "SELL", 1, MagicMock()))
    kite.place_order.assert_not_called()


def test_an_engine_wrapper_ends_a_vetoed_tick_quietly(monkeypatch):
    from app import goldm_delta_hedge
    seen = []
    monkeypatch.setattr(guardian, "shadow", lambda book, trace, s=None: seen.append(
        (book, trace["outcome"])))

    def _veto(settings, sf, trace):
        raise authority.GuardianVeto("goldm: rule says HOLD:cooldown")
    monkeypatch.setattr(goldm_delta_hedge, "_run_traced", _veto)
    goldm_delta_hedge._run_impl(MagicMock(), None)          # must not raise
    assert seen == [("goldm", "vetoed")]
    assert guardian.compare(Intent("HOLD", "cooldown"), "vetoed")[0] == "differ"
