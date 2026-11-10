"""Band engine: a leg whose own IV won't solve is priced at its neighbours' IV,
not dropped from the δ sum (2026-11-10: a short CRUDEOILM 9200PE ×6 went
missing at the 17:00 reopen after a 174-pt gap — engine read δ −2.5, real ≈ +55)."""
from __future__ import annotations

import json
import math
from datetime import datetime

import pytest

from app.config import IST
from app.greeks import delta_b76
from app.hedge_core import _interp_iv
from tests.test_vega_guard import EXP, FakeKite, env, _tick  # noqa: F401  (env is a fixture)


def test_interp_iv_between_and_beyond_solved_strikes() -> None:
    F = 300.0
    solved = [(290.0, 0.60), (310.0, 0.70)]
    mid = _interp_iv(300.0, F, solved)
    k1, k2, k0 = math.log(290 / F), math.log(310 / F), 0.0
    assert mid == pytest.approx(0.60 + 0.10 * (k0 - k1) / (k2 - k1))
    assert _interp_iv(340.0, F, solved) == 0.70          # beyond: nearest (flat)
    assert _interp_iv(250.0, F, solved) == 0.60
    assert _interp_iv(300.0, F, []) is None


class StalePutKite(FakeKite):
    """330PE trades at a stale print below intrinsic, with no book — IV can't solve."""
    STALE = "NATURALGAS26OCT330PE"

    def quote(self, keys):
        out = super().quote(keys)
        for k in keys:
            if k.endswith(self.STALE):
                intrinsic = 330 - self.F
                out[k] = {"last_price": round(intrinsic - 4, 2), "last_trade_time": self.now.replace(tzinfo=None),
                          "depth": {"buy": [], "sell": []}, "buy_quantity": 0, "sell_quantity": 0}
        return out


def test_unsolvable_leg_is_counted_at_neighbour_iv(env, monkeypatch) -> None:
    sf, settings, _orders = env
    import tests.test_vega_guard as tvg
    monkeypatch.setattr(tvg, "FakeKite", StalePutKite)
    F, iv_pct = 300.0, 60.0
    now = datetime(2026, 10, 20, 17, 0, tzinfo=IST)
    book = [{"tradingsymbol": "NATURALGAS26OCTFUT", "exchange": "MCX", "quantity": 0},
            {"tradingsymbol": "NATURALGAS26OCT310CE", "exchange": "MCX", "quantity": -10},
            {"tradingsymbol": "NATURALGAS26OCT305CE", "exchange": "MCX", "quantity": -1},
            {"tradingsymbol": "NATURALGAS26OCT330PE", "exchange": "MCX", "quantity": -6}]
    _tick(sf, settings, book, F, iv_pct, now)
    st = json.load(open(settings.NG_HEDGE_STATE_PATH))
    delta = st["naturalgas"]["last_band"]["delta"]

    T = (datetime(2026, 10, 23, 23, 30, tzinfo=IST) - now).total_seconds() / 31_557_600
    r, iv = 0.065, iv_pct / 100
    calls = (-10 * delta_b76(F, 310, T, r, iv, "c") - 1 * delta_b76(F, 305, T, r, iv, "c")) * 1250
    put = -6 * delta_b76(F, 330, T, r, iv, "p") * 1250          # neighbours solve at the same 60 % IV
    assert put > 6000                                             # the leg that used to vanish
    assert delta == pytest.approx(calls + put, rel=0.02)
    assert abs(delta - calls) > 6000                              # i.e. it is NOT the old calls-only sum
