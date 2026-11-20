"""Band engine ladder: futures rung after a margin-blocked SELL, whatever stopped
the BUY-opposite rung (2026-11-20: BUY refused as a fresh position in an
expiring MCX contract → mode FAILED → futures never tried → δ unhedged ~47 min)."""
from __future__ import annotations

from datetime import datetime

import pytest

from app.config import IST
from tests.test_vega_guard import env, _tick  # noqa: F401  (env is a fixture)


def _book():
    # short calls well in the money → large negative δ, beyond even the fixture's wide band
    return [{"tradingsymbol": "NATURALGAS26OCT300CE", "exchange": "MCX", "quantity": -10},
            {"tradingsymbol": "NATURALGAS26OCT305CE", "exchange": "MCX", "quantity": -4},
            {"tradingsymbol": "NATURALGAS26OCT310PE", "exchange": "MCX", "quantity": -1}]   # the engine adds to existing PE legs


def _ladder(monkeypatch, buy_mode):
    calls = []

    def ltm(kite, inst, side, qty, settings):
        calls.append((side, inst.tradingsymbol, qty))
        if inst.tradingsymbol.endswith("FUT"):
            return ("OIDF", "LIMIT")
        if side == "SELL":
            return (None, "INSUFFICIENT_FUNDS")
        return (None, buy_mode)

    import app.hedge_core as hc
    monkeypatch.setattr(hc, "_limit_then_market", ltm)
    return calls


@pytest.mark.parametrize("buy_mode", ["FAILED", "INSUFFICIENT_FUNDS"])
def test_futures_rung_runs_whatever_blocked_the_buy(env, monkeypatch, buy_mode):
    sf, settings, _ = env
    calls = _ladder(monkeypatch, buy_mode)
    _tick(sf, settings, _book(), 316.0, 58.0, datetime(2026, 10, 20, 15, 0, tzinfo=IST))
    sides = [(s, sym[-3:] if sym.endswith("FUT") else sym[-2:]) for s, sym, _ in calls]
    assert ("BUY", "FUT") in sides                         # δ < 0 → BUY futures
    assert any(s == "BUY" and t in ("CE", "PE") for s, t in sides)   # BUY-opposite was tried first


def test_expiry_day_skips_buy_opposite_and_goes_to_futures(env, monkeypatch):
    sf, settings, _ = env
    calls = _ladder(monkeypatch, "FAILED")
    _tick(sf, settings, _book(), 316.0, 58.0, datetime(2026, 10, 23, 13, 0, tzinfo=IST))   # EXP day
    kinds = [(s, sym) for s, sym, _ in calls]
    assert not any(s == "BUY" and not sym.endswith("FUT") for s, sym in kinds)
    assert any(sym.endswith("FUT") for _, sym in kinds)
