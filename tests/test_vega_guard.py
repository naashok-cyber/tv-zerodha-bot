"""NG vega guard: the episode state machine, cover/δ planning, and the band
engine's behaviour around it (vega first, buy-only while an episode is open,
NATGASMINI counted in δ)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from py_vollib.black import black as b76
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import vega_guard as vg
from app.config import IST
from app.storage import Base, Instrument

# State-machine tests use a 1/2/3pp ladder so the arithmetic stays obvious;
# TestDefaultLadder covers the shipped 2/3/4pp → 40/60/75% ladder.
TUN = {"l1_pp": 1.0, "l1_cut": 25.0, "l2_pp": 2.0, "l2_cut": 50.0, "l3_pp": 3.0, "l3_cut": 75.0,
       "hold_min": 15, "smooth_min": 10, "open_skip_min": 5, "end_pp": 0.5, "trend_bias": 0.25,
       "max_opt_lots": 10, "max_mini_lots": 10}
DEFAULT_LADDER = dict(TUN, l1_pp=2.0, l1_cut=40.0, l2_pp=3.0, l2_cut=60.0, l3_pp=4.0, l3_cut=75.0)
T0 = datetime(2026, 9, 28, 20, 0, tzinfo=IST)


def _feed(st, series, start=T0, every=2):
    """series: list of IVs, one per `every` minutes. Returns [(minute, event), ...]."""
    out = []
    for i, iv in enumerate(series):
        now = start + timedelta(minutes=every * i)
        for e in vg.step(st, now, iv, iv, None, 308.0, TUN):
            out.append((every * i, e))
    return out


# ── state machine ────────────────────────────────────────────────────────────

class TestStep:
    def test_below_one_point_never_fires(self):
        st = {}
        assert _feed(st, [58.0] * 10 + [58.9] * 20) == []
        assert st.get("episode") is None

    def test_one_point_must_hold_fifteen_minutes(self):
        st = {}
        ev = _feed(st, [58.0] * 10 + [59.1] * 7)        # 12 min above — not enough
        assert ev == [] and st["pending"] is not None
        ev = _feed(st, [59.1] * 2, start=T0 + timedelta(minutes=34))
        assert [e["kind"] for _, e in ev] == ["START"]
        assert st["episode"]["level"] == 1 and st["episode"]["anchor"] == 58.0

    def test_dip_during_hold_resets(self):
        st = {}
        ev = _feed(st, [58.0] * 10 + [59.2] * 5 + [58.6] + [59.2] * 7)
        assert ev == []   # the 58.6 dip restarted the 15-min clock

    def test_big_jump_held_starts_at_that_level(self):
        st = {}
        ev = _feed(st, [58.0] * 10 + [60.4] * 9)
        assert ev[0][1]["kind"] == "START" and st["episode"]["level"] == 2

    def test_level_up_and_end(self):
        st = {}
        _feed(st, [58.0] * 10 + [59.2] * 9)
        assert st["episode"]["level"] == 1
        ev = _feed(st, [60.3] * 9, start=T0 + timedelta(minutes=38))
        assert [e["kind"] for _, e in ev] == ["LEVEL"] and st["episode"]["level"] == 2
        ev = _feed(st, [58.4], start=T0 + timedelta(minutes=60))
        assert [e["kind"] for _, e in ev] == ["END"] and st["episode"] is None

    def test_level_capped(self):
        st = {}
        _feed(st, [58.0] * 10 + [65.0] * 9)
        assert st["episode"]["level"] == 3

    def test_anchor_frozen_while_rolling_low_rises(self):
        st = {}
        # IV grinds up; once the episode starts the anchor stays at the old low.
        _feed(st, [58.0] * 10 + [59.1] * 9 + [59.6] * 40)
        assert st["episode"]["anchor"] == 58.0


class TestFreshDay:
    FRI = datetime(2026, 9, 25, 22, 30, tzinfo=IST)
    MON = datetime(2026, 9, 28, 9, 1, tzinfo=IST)
    W = {"active_from": 1800, "active_until": 2320, "all_day": 0}

    def test_gap_up_at_the_open_is_not_a_trigger(self):
        st = {}
        _feed(st, [60.5] * 30, start=self.FRI)
        assert _feed(st, [63.1] * 20, start=self.MON) == []     # weekend repricing is normal
        assert st["day_low"]["iv"] == pytest.approx(63.1)

    def test_yesterdays_episode_is_closed_at_the_new_session(self):
        st = {}
        _feed(st, [58.0] * 10 + [59.4] * 9, start=self.FRI - timedelta(hours=2))
        assert st["episode"] is not None
        ev = _feed(st, [61.0], start=self.MON)
        assert [e["kind"] for _, e in ev] == ["END"] and ev[0][1]["reason"] == "new session"
        assert st["episode"] is None and st["day"] == "2026-09-28"

    def test_slow_climb_all_day_is_caught_when_the_window_opens(self):
        # +0.5pp an hour from 09:00 — never 2pp inside any 60-min window.
        st = {}; ev = []
        t = self.MON
        while t.hour < 19:
            iv = 50.0 + 0.5 * (t - self.MON).total_seconds() / 3600
            ev += [(t, e) for e in vg.step(st, t, iv, iv, None, 308.0, DEFAULT_LADDER,
                                           vg.in_window(t, self.W))]
            t += timedelta(minutes=2)
        starts = [(t, e) for t, e in ev if e["kind"] == "START"]
        assert starts and starts[0][0].hour == 18 and starts[0][0].minute <= 17
        assert starts[0][1]["level"] == 3 and st["episode"]["anchor"] == pytest.approx(50.0, abs=0.1)

    def test_first_minutes_after_the_open_are_ignored(self):
        st = {}
        _feed(st, [40.0, 40.0] + [50.0] * 20 + [50.5] * 10, start=self.MON)
        assert st["day_low"]["iv"] == pytest.approx(50.0) and st.get("episode") is None

    def test_a_single_bad_print_cannot_set_the_day_low(self):
        st = {}
        _feed(st, [50.0] * 20 + [45.0] + [50.0] * 10 + [51.5] * 9, start=self.MON)
        assert st["day_low"]["iv"] == pytest.approx(50.0)
        assert st["episode"]["level"] == 1                        # +1.5pp, not +6.5pp


class TestActiveWindow:
    W = {"active_from": 1800, "active_until": 2320, "all_day": 0}

    def _at(self, hh, mm):
        return datetime(2026, 9, 28, hh, mm, tzinfo=IST)

    def test_default_window_is_evening(self):
        assert not vg.in_window(self._at(17, 59), self.W)
        assert vg.in_window(self._at(18, 0), self.W)
        assert vg.in_window(self._at(23, 20), self.W)
        assert not vg.in_window(self._at(23, 21), self.W)
        assert not vg.in_window(self._at(11, 0), self.W)

    def test_all_day_switch(self):
        w = dict(self.W, all_day=1)
        assert vg.in_window(self._at(9, 5), w) and vg.in_window(self._at(14, 0), w)
        assert not vg.in_window(self._at(23, 25), w)

    def _feed(self, st, series, start, act):
        ev = []
        for i, iv in enumerate(series):
            ev += vg.step(st, start + timedelta(minutes=2 * i), iv, iv, None, 308.0, TUN, act)
        return ev

    def test_outside_window_tracks_but_never_starts(self):
        st = {}
        ev = self._feed(st, [58.0] * 10 + [60.5] * 20, self._at(11, 0), act=False)
        assert ev == [] and st.get("episode") is None and st.get("pending") is None
        assert len(st["samples"]) > 0                        # the rolling low is still kept

    def test_hold_clock_starts_only_when_the_window_opens(self):
        st = {}
        self._feed(st, [58.0] * 10, self._at(17, 20), act=False)
        self._feed(st, [59.3] * 10, self._at(17, 40), act=False)   # risen, window shut
        ev = self._feed(st, [59.3] * 7, self._at(18, 0), act=True)  # 12 min inside
        assert ev == []
        ev = self._feed(st, [59.3] * 2, self._at(18, 14), act=True)
        assert [e["kind"] for e in ev] == ["START"]

    def test_open_episode_can_still_end_outside_the_window(self):
        st = {}
        self._feed(st, [58.0] * 10 + [59.4] * 9, self._at(22, 0), act=True)
        assert st["episode"] is not None
        ev = self._feed(st, [58.3], self._at(23, 25), act=False)
        assert [e["kind"] for e in ev] == ["END"]


# ── planning ─────────────────────────────────────────────────────────────────

def _leg(sym, qty, strike, delta, iv=60.0, vega=0.34):
    return vg.LegView(sym, None, qty, sym[-2:], strike, delta, iv, vega)


class TestPlanning:
    # NG book: 10×310CE + 1×305CE short; vega per unit ≈ 0.34, F 308.2.
    legs = [_leg("NATURALGAS26OCT310CE", -10, 310, 0.54, vega=0.34),
            _leg("NATURALGAS26OCT305CE", -1, 305, 0.58, vega=0.33)]
    atm = {"CE": (0.54, 0.34), "PE": (-0.45, 0.34)}

    def _vega(self, legs):
        return sum(l.qty * l.vega * 1250 for l in legs)

    def test_vega_targets_are_75_50_25_pct_of_start(self):
        assert vg.vega_target(-4800, 25) == pytest.approx(-3600)
        assert vg.vega_target(-4800, 75) == pytest.approx(-1200)
        assert vg.vega_target(-4800, 100) == 0.0

    def test_level1_lands_on_vega_target_with_delta_in_band(self):
        v0 = self._vega(self.legs)
        tgt = vg.vega_target(v0, 25)
        p = vg.plan_step(self.legs, "CE", 308.2, 0.0, v0, tgt, 0.0, 400, 1250, self.atm, 10)
        assert abs(p["vega_after"] - tgt) <= 0.5 * 0.34 * 1250          # within half a lot
        final = p["delta_after"] + vg.mini_lots(p["delta_after"], 0.0, 250, 10) * 250
        assert abs(final) <= 125                                           # mini trims the rest
        assert p["cover"] and p["cover"][0][0].sym.endswith("310CE")      # expanding side first

    def test_never_net_long_vega_even_at_max_level(self):
        v0 = self._vega(self.legs)
        for lvl in (1, 2, 3, 4):
            p = vg.plan_step(self.legs, "CE", 308.2, 0.0, v0, vg.vega_target(v0, 25 * lvl),
                             0.0, 400, 1250, self.atm, 10)
            assert p["vega_after"] <= 0

    def test_straddle_book_covers_both_sides_before_opening(self):
        legs = [_leg("C9050CE", -6, 9050, 0.52, vega=11.0), _leg("C9050PE", -5, 9050, -0.48, vega=11.0)]
        v0 = sum(l.qty * l.vega * 10 for l in legs)
        p = vg.plan_step(legs, "CE", 9060, 0.0, v0, vg.vega_target(v0, 50), 0.0, 16, 10,
                         {"CE": (0.52, 11.0), "PE": (-0.48, 11.0)}, 10)
        syms = {l.sym for l, _ in p["cover"]}
        assert p["open"] is None and syms == {"C9050CE", "C9050PE"}
        assert abs(p["delta_after"]) <= 16

    def test_band_breach_buys_options_only_while_vega_stays_short(self):
        # Book already only −₹900/pt short: at most 2 ATM PE (₹425 each) may be bought.
        fix = vg.plan_delta_fix(2100, 400, +1, TUN, 1250, 250, self.atm, vega=-900)
        assert fix["opt"] == ("PE", 2)
        assert abs(fix["after"] - fix["target"]) <= 125                  # mini took the rest
        assert fix["target"] == pytest.approx(100.0)                      # +bias: F trending up

    def test_band_breach_with_no_vega_room_uses_mini_only(self):
        fix = vg.plan_delta_fix(2100, 400, 0, TUN, 1250, 250, self.atm, vega=+50)
        assert fix["opt"] is None and fix["mini"] == -8

    def test_neutral_delta_is_left_to_mini(self):
        assert vg.mini_lots(-300, 0, 250, 10) == 1
        assert vg.mini_lots(90, 0, 250, 10) == 0

    def test_book_iv_is_vega_weighted_short_legs_only(self):
        legs = [_leg("A310CE", -10, 310, .5, iv=60, vega=.34),
                _leg("A330CE", -10, 330, .3, iv=66, vega=.17),
                _leg("A300PE", 5, 300, -.3, iv=90, vega=.3)]          # long: ignored
        iv, ce, pe = vg.book_iv(legs)
        assert iv == pytest.approx((60 * .34 + 66 * .17) / .51) and pe is None

    def test_side_follows_the_bigger_iv_rise(self):
        legs = [_leg("A310CE", -2, 310, .5), _leg("A300PE", -2, 300, -.4)]
        ep = {"anchor_ce": 60.0, "anchor_pe": 58.0}
        assert vg.pick_side(legs, ep, 61.0, 60.5) == "PE"
        assert vg.pick_side(legs, ep, 62.0, 59.0) == "CE"


# ── band engine integration ──────────────────────────────────────────────────

EXP = date(2026, 10, 23)
UNITS = 1250


class FakeKite:
    def __init__(self, F, iv, now):
        self.F, self.iv, self.now = F, iv, now

    def _opt_px(self, sym):
        K = float(sym[len("NATURALGAS26OCT"):-2])
        T = (datetime(2026, 10, 23, 23, 30, tzinfo=IST) - self.now).total_seconds() / 31_557_600
        return b76("c" if sym.endswith("CE") else "p", self.F, K, T, 0.065, self.iv / 100)

    def quote(self, keys):
        out = {}
        for k in keys:
            sym = k.split(":", 1)[1]
            px = self.F if sym.endswith("FUT") else round(self._opt_px(sym), 2)
            out[k] = {"last_price": px, "last_trade_time": self.now.replace(tzinfo=None),
                      "depth": {"buy": [{"price": px - 0.05, "quantity": 10}],
                                "sell": [{"price": px + 0.05, "quantity": 10}]},
                      "buy_quantity": 100, "sell_quantity": 100}
        return out

    def ltp(self, keys):
        return {k: {"last_price": v["last_price"]} for k, v in self.quote(keys).items()}

    def historical_data(self, *a, **k):
        raise RuntimeError("no candles in tests")


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    with sf() as s:
        tok = 1
        for sym, name, exp in (("NATURALGAS26OCTFUT", "NATURALGAS", date(2026, 10, 27)),
                               ("NATGASMINI26OCTFUT", "NATGASMINI", date(2026, 10, 27))):
            s.add(Instrument(instrument_token=tok, exchange_token=tok, tradingsymbol=sym, name=name,
                             expiry=exp, strike=None, tick_size=0.1, lot_size=1,
                             instrument_type="FUT", segment="MCX", exchange="MCX"))
            tok += 1
        for k in range(290, 335, 5):
            for t in ("CE", "PE"):
                s.add(Instrument(instrument_token=tok, exchange_token=tok,
                                 tradingsymbol=f"NATURALGAS26OCT{k}{t}", name="NATURALGAS",
                                 expiry=EXP, strike=float(k), tick_size=0.05, lot_size=1,
                                 instrument_type=t, segment="MCX-OPT", exchange="MCX"))
                tok += 1
        s.commit()

    orders: list[tuple[str, str, int]] = []

    def fake_ltm(kite, inst, side, qty, settings):
        orders.append((side, inst.tradingsymbol, qty))
        return (f"OID{len(orders)}", "LIMIT")

    import app.hedge_core as hc
    import app.orders as orders_mod
    monkeypatch.setattr(hc, "_limit_then_market", fake_ltm)
    monkeypatch.setattr(hc, "_telegram_notify", lambda *a, **k: None)
    monkeypatch.setattr(orders_mod, "throttled_quote_call", lambda fn, *a, **k: fn(*a, **k))

    from app.config import get_settings
    settings = get_settings().model_copy(update={
        "DRY_RUN": False, "NG_VEGA_GUARD_MODE": "LIVE",
        "NG_VEGA_GUARD_STATE_PATH": str(tmp_path / "vega.json"),
        "NG_HEDGE_STATE_PATH": str(tmp_path / "hedge.json"),
        "NG_HEDGE_MIN_T_YEARS": 0.0, "NG_HEDGE_COOLDOWN_MIN": 0,
        # Wide band: the fixture book is not exactly flat, and the quiet phase
        # must not hedge for reasons unrelated to vega.
        "NG_HEDGE_BAND_MIN": 1500.0, "NG_HEDGE_BAND_MAX": 5000.0,
        "STRADDLE_SQUAREOFF_TIME": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "",
    })
    return sf, settings, orders


def _book(fut=6, ce310=-10, ce305=-1, mini=0):
    p = [{"tradingsymbol": "NATURALGAS26OCTFUT", "exchange": "MCX", "quantity": fut},
         {"tradingsymbol": "NATURALGAS26OCT310CE", "exchange": "MCX", "quantity": ce310},
         {"tradingsymbol": "NATURALGAS26OCT305CE", "exchange": "MCX", "quantity": ce305}]
    if mini:
        p.append({"tradingsymbol": "NATGASMINI26OCTFUT", "exchange": "MCX", "quantity": mini})
    return p


def _tick(sf, settings, positions, F, iv, now):
    from app.hedge_core import _load_hedge_state, _save_hedge_state, process_underlying
    from app.ng_delta_hedge import build_spec
    all_state = _load_hedge_state(settings)
    res = process_underlying(build_spec(settings), settings, sf, FakeKite(F, iv, now),
                             positions, now, all_state)
    _save_hedge_state(settings, all_state)
    return res


def test_vega_first_covers_then_band_never_sells(env):
    sf, settings, orders = env
    book = _book()
    t = T0
    for _ in range(15):                    # 30 min quiet at 58%
        _tick(sf, settings, book, 308.2, 58.0, t); t += timedelta(minutes=2)
    assert orders == []
    for _ in range(9):                     # +2.4pp held 16 min → rung 1 (40%)
        _tick(sf, settings, book, 308.2, 60.4, t); t += timedelta(minutes=2)
    assert orders and orders[0][:2] == ("BUY", "NATURALGAS26OCT310CE")
    assert all(side == "BUY" or sym.startswith("NATGASMINI") for side, sym, _ in orders)
    assert vg.sells_blocked(settings)

    # Band breach while the episode is open: book now short 7×310CE and F
    # drops to 300 (δ ≈ +3,800) — the band must fix it without selling.
    n = len(orders)
    book = _book(ce310=-7)
    _tick(sf, settings, book, 300.0, 60.4, t); t += timedelta(minutes=2)
    new = orders[n:]
    assert new and new[0][0] == "BUY" and new[0][1].endswith("PE")
    assert not any(side == "SELL" and not sym.startswith("NATGASMINI") for side, sym, _ in new)

    # IV back near the anchor → episode ends, sells unblocked.
    _tick(sf, settings, book, 308.2, 58.3, t)
    assert not vg.sells_blocked(settings)


def test_mini_futures_count_in_book_delta(env):
    sf, settings, orders = env
    settings = settings.model_copy(update={"NG_VEGA_GUARD_MODE": "OFF"})
    # 12 long NG fut vs 10 short ~0.54δ CE ≈ +8,250; −33 mini (−8,250) flattens it.
    flat = [{"tradingsymbol": "NATURALGAS26OCTFUT", "exchange": "MCX", "quantity": 12},
            {"tradingsymbol": "NATURALGAS26OCT310CE", "exchange": "MCX", "quantity": -10},
            {"tradingsymbol": "NATGASMINI26OCTFUT", "exchange": "MCX", "quantity": -33}]
    _tick(sf, settings, flat, 310.0, 58.0, T0)
    assert orders == []            # without the mini leg this book reads ≈ +8,250 and hedges


def test_alert_mode_changes_nothing(env):
    sf, settings, orders = env
    settings = settings.model_copy(update={"NG_VEGA_GUARD_MODE": "ALERT"})
    book = _book()
    t = T0
    for iv in [58.0] * 15 + [60.4] * 9:
        _tick(sf, settings, book, 308.2, iv, t); t += timedelta(minutes=2)
    assert orders == [] and not vg.sells_blocked(settings)
    st = vg._load(settings)["naturalgas"]
    assert st["episode"]["level"] == 1 and st["episode"]["covered"] >= 1   # shadow
    assert st["episode"]["base_vega"] < 0


def test_daytime_rise_is_ignored_unless_all_day(env):
    sf, settings, orders = env
    settings = settings.model_copy(update={"NG_VEGA_GUARD_MODE": "ALERT"})
    book = _book()
    t = datetime(2026, 9, 28, 11, 0, tzinfo=IST)
    for iv in [58.0] * 15 + [60.4] * 9:
        _tick(sf, settings, book, 308.2, iv, t); t += timedelta(minutes=2)
    assert (vg._load(settings).get("naturalgas") or {}).get("episode") is None

    settings = settings.model_copy(update={"NG_VEGA_GUARD_ALL_DAY": 1,
                                           "NG_VEGA_GUARD_STATE_PATH": settings.NG_VEGA_GUARD_STATE_PATH + ".2"})
    t = datetime(2026, 9, 28, 11, 0, tzinfo=IST)
    for iv in [58.0] * 15 + [60.4] * 9:
        _tick(sf, settings, book, 308.2, iv, t); t += timedelta(minutes=2)
    assert vg._load(settings)["naturalgas"]["episode"]["level"] == 1



class TestDefaultLadder:
    def _feed(self, st, series, start):
        ev = []
        for i, iv in enumerate(series):
            ev += vg.step(st, start + timedelta(minutes=2 * i), iv, iv, None, 308.0, DEFAULT_LADDER)
        return ev

    def test_rungs_are_2_3_4pp_for_40_60_75pct(self):
        st = {}
        assert self._feed(st, [58.0] * 10 + [59.8] * 12, T0) == []           # +1.8pp: nothing
        ev = self._feed(st, [60.3] * 9, T0 + timedelta(minutes=44))
        assert [e["kind"] for e in ev] == ["START"] and st["episode"]["level"] == 1
        assert vg.level_cut(DEFAULT_LADDER, 1) == 40.0
        self._feed(st, [61.2] * 9, T0 + timedelta(minutes=62))
        assert st["episode"]["level"] == 2 and vg.level_cut(DEFAULT_LADDER, 2) == 60.0
        self._feed(st, [62.3] * 9, T0 + timedelta(minutes=80))
        assert st["episode"]["level"] == 3 and vg.level_cut(DEFAULT_LADDER, 3) == 75.0

    def test_a_jump_straight_to_rung_3_cuts_75pct(self):
        st = {}
        self._feed(st, [58.0] * 10 + [62.5] * 9, T0)
        assert st["episode"]["level"] == 3

    def test_ladder_validation(self):
        assert vg.ladder(DEFAULT_LADDER) == [(2.0, 40.0), (3.0, 60.0), (4.0, 75.0)]
        assert vg.ladder(dict(DEFAULT_LADDER, l2_pp=0)) == [(2.0, 40.0)]           # 0 ends it
        assert vg.ladder(dict(DEFAULT_LADDER, l2_cut=30)) == [(2.0, 40.0)]          # cut must rise
        assert vg.ladder(dict(DEFAULT_LADDER, l1_pp=0)) == []
        st = {}
        assert [e for e in [vg.step(st, T0 + timedelta(minutes=2 * i), iv, iv, None, 308.0,
                                    dict(DEFAULT_LADDER, l1_pp=0))
                            for i, iv in enumerate([58.0] * 10 + [70.0] * 20)] if e] == []


def test_enabled_switch_turns_the_guard_off(env):
    sf, settings, orders = env
    off = settings.model_copy(update={"NG_VEGA_GUARD_ENABLED": 0})
    t = T0
    for iv in [58.0] * 15 + [60.4] * 9:
        _tick(sf, off, _book(), 308.2, iv, t); t += timedelta(minutes=2)
    assert vg.mode(off) == "OFF" and not vg.sells_blocked(off)
    assert not (vg._load(off).get("naturalgas") or {}).get("episode")
    assert not any(side == "BUY" and "310CE" in sym for side, sym, _ in orders)


# ── deep-ITM roll rung (app/itm_roll.py) through the real band engine ───────

def _crash_book():
    """2026-10-16's NG book: short strangle ladder, puts tested after the drop."""
    return [{"tradingsymbol": f"NATURALGAS26OCT{s}", "exchange": "MCX", "quantity": q}
            for s, q in (("300CE", -5), ("305CE", -10), ("310CE", -4),
                         ("305PE", -6), ("310PE", -5), ("315PE", -5))]


def test_roll_buys_back_deep_itm_puts_before_any_sell(env, tmp_path):
    from app import state
    sf, settings, orders = env
    s = settings.model_copy(update={"NG_VEGA_GUARD_MODE": "OFF",
                                    "NG_ITM_ROLL_STATE_PATH": str(tmp_path / "roll.json")})
    state.set_hedge_tunable("ng_roll", "enabled", 1)
    t = datetime(2026, 10, 16, 17, 51, tzinfo=IST)
    assert _tick(sf, s, _crash_book(), 296.0, 66.0, t) == "HEDGED"
    assert orders, "roll should have traded"
    assert orders[0][:2] == ("BUY", "NATURALGAS26OCT315PE")
    # Nothing on the CE side: the old ladder's SELL CE never ran.
    assert not any(sym.endswith("CE") for _, sym, _ in orders)
    # Any sell is a same-type ATM pull-back, never more lots than bought back.
    bought = sum(q for side, _, q in orders if side == "BUY")
    sold = sum(q for side, _, q in orders if side == "SELL")
    assert sold <= bought


def test_roll_off_keeps_the_sell_first_ladder(env, tmp_path):
    sf, settings, orders = env
    s = settings.model_copy(update={"NG_VEGA_GUARD_MODE": "OFF",
                                    "NG_ITM_ROLL_STATE_PATH": str(tmp_path / "roll.json")})
    t = datetime(2026, 10, 16, 17, 51, tzinfo=IST)
    assert _tick(sf, s, _crash_book(), 296.0, 66.0, t) == "HEDGED"
    assert orders[0][0] == "SELL" and orders[0][1].endswith("CE")
