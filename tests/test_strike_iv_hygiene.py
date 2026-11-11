"""ATM IV sampling must not pick a stale-priced deep-ITM strike as "ATM"
(2026-11-11: NIFTY 26650PE last print ₹3,776.8 with spot ~25,300 → IV 230%
→ delta ≈ −0.5 → ATM IV sample 124%)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from py_vollib.black_scholes_merton import black_scholes_merton as bsm
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.commodity_agents import strikes
from app.commodity_agents.models import expiry_close_time
from app.config import IST, get_settings
from app.storage import Base, Instrument

NOW = datetime(2026, 11, 11, 13, 15, tzinfo=IST)
EXP = date(2026, 11, 17)
S = 25_300.0


def _session():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng)
    s = sf()
    tok = 1
    for K in range(23_000, 27_501, 50):
        for t in ("CE", "PE"):
            s.add(Instrument(instrument_token=tok, exchange_token=tok, tradingsymbol=f"NIFTY26N17{K}{t}",
                             name="NIFTY", expiry=EXP, strike=float(K), tick_size=0.05, lot_size=65,
                             instrument_type=t, segment="NFO-OPT", exchange="NFO"))
            tok += 1
    s.commit()
    return s


def _quotes(stale: dict[str, float]):
    st = get_settings()
    q_div = st.DIVIDEND_YIELD_OVERRIDES.get("NIFTY", st.DIVIDEND_YIELD_DEFAULT)
    hh, mm = expiry_close_time("NFO", "NIFTY")
    t = (datetime(EXP.year, EXP.month, EXP.day, hh, mm, tzinfo=IST) - NOW).total_seconds() / 31_557_600

    def fn(keys):
        out = {}
        for key in keys:
            sym = key.split(":", 1)[1]
            K, typ = float(sym[10:-2]), sym[-2:]
            if sym in stale:      # rarely traded deep ITM: days-old print, empty book
                out[key] = {"last_price": stale[sym], "last_trade_time": (NOW - timedelta(days=3)).replace(tzinfo=None),
                            "depth": {"buy": [{"price": 0}], "sell": [{"price": 0}]}}
                continue
            px = bsm("c" if typ == "CE" else "p", S, K, t, st.RISK_FREE_RATE, 0.18, q_div)
            out[key] = {"last_price": round(px, 2), "last_trade_time": NOW.replace(tzinfo=None),
                        "depth": {"buy": [{"price": round(px * 0.995, 2)}], "sell": [{"price": round(px * 1.005, 2)}]}}
        return out
    return fn


def test_stale_deep_itm_print_cannot_pose_as_atm() -> None:
    s = _session()
    cands, _ = strikes.build_chain_snapshot(
        s, _quotes({"NIFTY26N1726650PE": 3776.8, "NIFTY26N1727000PE": 4200.0}), "NIFTY", S, NOW)
    atm = [c for c in cands if c.target_delta == 0.50]
    assert {c.strike for c in atm} == {25_300.0}
    assert strikes.atm_iv_from_candidates(cands) == pytest.approx(0.18, abs=0.01)
    assert all(c.iv < 0.5 for c in cands)


def test_option_price_prefers_mid_and_rejects_stale_prints() -> None:
    fresh = {"last_price": 100, "depth": {"buy": [{"price": 98}], "sell": [{"price": 102}]}}
    assert strikes.option_price(fresh, NOW) == 100.0
    wide = {"last_price": 90, "last_trade_time": NOW.replace(tzinfo=None),
            "depth": {"buy": [{"price": 50}], "sell": [{"price": 150}]}}
    assert strikes.option_price(wide, NOW) == 90.0                       # wide book → recent print
    stale = {"last_price": 3776.8, "last_trade_time": (NOW - timedelta(hours=2)).replace(tzinfo=None)}
    assert strikes.option_price(stale, NOW) is None
    assert strikes.option_price({"last_price": 55.0}, NOW) == 55.0         # age unknown → kept
