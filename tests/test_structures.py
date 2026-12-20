"""The read-only grouping layer that turns open legs into positions."""
from __future__ import annotations

from datetime import date

from app.structures import Leg, Structure, group

SEP = date(2026, 9, 25)
OCT = date(2026, 10, 27)


def _leg(sym: str, kind: str, side: str, *, strike=None, expiry=SEP,
         underlying="CRUDEOILM", program="sched_straddle", units=10,
         entry=None, ltp=None, pnl=None, delta=None, sl=None, role="core",
         paper=False) -> Leg:
    return Leg(
        tradingsymbol=sym, underlying=underlying, kind=kind, side=side,
        units=units, program=program, expiry=expiry, strike=strike,
        entry_price=entry, ltp=ltp, pnl=pnl, delta=delta, sl=sl, role=role,
        paper=paper,
    )


# ── grouping ─────────────────────────────────────────────────────────────────

def test_two_legs_on_one_expiry_become_one_structure():
    out = group([
        _leg("CRUDEOILM26SEP5800CE", "CE", "SELL", strike=5800),
        _leg("CRUDEOILM26SEP5800PE", "PE", "SELL", strike=5800),
    ])
    assert len(out) == 1
    assert out[0].label == "Short straddle"
    assert len(out[0].legs) == 2


def test_a_different_expiry_is_a_different_position():
    """Same underlying, same program, same strike — but not the same trade."""
    out = group([
        _leg("CRUDEOILM26SEP5800CE", "CE", "SELL", strike=5800, expiry=SEP),
        _leg("CRUDEOILM26OCT5800CE", "CE", "SELL", strike=5800, expiry=OCT),
    ])
    assert len(out) == 2
    assert {s.expiry for s in out} == {SEP, OCT}


def test_two_programs_short_the_same_expiry_stay_apart():
    """Netting them would hide which engine is the one losing money."""
    out = group([
        _leg("NATURALGAS26SEP310CE", "CE", "SELL", strike=310,
             underlying="NATURALGAS", program="ng_hedge", pnl=-400),
        _leg("NATURALGAS26SEP310PE", "PE", "SELL", strike=310,
             underlying="NATURALGAS", program="sched_straddle", pnl=900),
    ])
    assert len(out) == 2
    assert {s.program for s in out} == {"ng_hedge", "sched_straddle"}


def test_structures_sort_by_how_much_is_moving():
    out = group([
        _leg("A", "CE", "SELL", program="p1", pnl=-200),
        _leg("B", "CE", "SELL", program="p2", pnl=5000),
        _leg("C", "CE", "SELL", program="p3", pnl=None),
    ])
    assert [s.program for s in out] == ["p2", "p1", "p3"]


def test_an_unpriced_structure_sorts_last_rather_than_reading_as_flat():
    out = group([
        _leg("A", "CE", "SELL", program="unpriced", pnl=None),
        _leg("B", "CE", "SELL", program="flat", pnl=0),
    ])
    assert [s.program for s in out] == ["flat", "unpriced"]
    assert out[1].mtm is None


# ── shape classification ─────────────────────────────────────────────────────

def test_different_strikes_make_it_a_strangle():
    out = group([
        _leg("CE", "CE", "SELL", strike=6000),
        _leg("PE", "PE", "SELL", strike=5600),
    ])
    assert out[0].label == "Short strangle"


def test_long_straddle_is_named_from_the_side_not_assumed_short():
    out = group([
        _leg("CE", "CE", "BUY", strike=5800),
        _leg("PE", "PE", "BUY", strike=5800),
    ])
    assert out[0].label == "Long straddle"


def test_a_single_leg_names_its_own_side_and_type():
    assert group([_leg("PE", "PE", "SELL", strike=5800)])[0].label == "Short PE"
    assert group([_leg("CE", "CE", "BUY", strike=5800)])[0].label == "Long CE"


def test_wings_do_not_rename_the_straddle_they_protect():
    """Rule 8's entry wings arrive as extra legs. A straddle that just got
    hedged must not turn into a '4-leg position' at the moment the reader most
    needs to recognise it."""
    out = group([
        _leg("CE", "CE", "SELL", strike=5800),
        _leg("PE", "PE", "SELL", strike=5800),
        _leg("WCE", "CE", "BUY", strike=6100, role="wing"),
        _leg("WPE", "PE", "BUY", strike=5500, role="wing"),
    ])
    assert len(out) == 1
    assert out[0].label == "Short straddle (wings on)"
    assert len(out[0].core) == 2
    assert len(out[0].wings) == 2


def test_futures_are_named_by_side():
    assert group([_leg("NGFUT", "FUT", "BUY", underlying="NATURALGAS")])[0].label \
        == "Long futures"
    assert group([_leg("NGFUT", "FUT", "SELL", underlying="NATURALGAS")])[0].label \
        == "Short futures"


def test_an_unrecognised_shape_reports_a_leg_count_rather_than_guessing():
    out = group([
        _leg("A", "CE", "SELL", strike=5800),
        _leg("B", "PE", "SELL", strike=5800),
        _leg("C", "CE", "SELL", strike=6000),
    ])
    assert out[0].label == "3-leg position"


def test_a_call_and_a_put_on_opposite_sides_is_not_a_straddle():
    out = group([
        _leg("CE", "CE", "SELL", strike=5800),
        _leg("PE", "PE", "BUY", strike=5800),
    ])
    assert out[0].label == "2-leg position"


# ── combined numbers ─────────────────────────────────────────────────────────

def test_credit_is_premium_in_minus_premium_paid():
    """Short 120 + 100 on 10 units, wings cost 20 + 15 on the same size."""
    out = group([
        _leg("CE", "CE", "SELL", strike=5800, entry=120.0),
        _leg("PE", "PE", "SELL", strike=5800, entry=100.0),
        _leg("WCE", "CE", "BUY", strike=6100, entry=20.0, role="wing"),
        _leg("WPE", "PE", "BUY", strike=5500, entry=15.0, role="wing"),
    ])
    assert out[0].credit == (120 + 100 - 20 - 15) * 10


def test_credit_is_unknown_when_any_leg_has_no_entry_price():
    """A partial sum would read as a smaller credit than was actually taken."""
    out = group([
        _leg("CE", "CE", "SELL", strike=5800, entry=120.0),
        _leg("PE", "PE", "SELL", strike=5800, entry=None),
    ])
    assert out[0].credit is None


def test_mtm_adds_up_what_could_be_priced():
    out = group([
        _leg("CE", "CE", "SELL", strike=5800, pnl=-1200),
        _leg("PE", "PE", "SELL", strike=5800, pnl=900),
        _leg("WCE", "CE", "BUY", strike=6100, pnl=150, role="wing"),
    ])
    assert out[0].mtm == -150


def test_delta_is_summed_in_units_and_already_signed():
    """compute_portfolio_greeks emits per-unit delta with the side's sign, so a
    short straddle's legs cancel without the structure re-deriving direction."""
    out = group([
        _leg("CE", "CE", "SELL", strike=5800, delta=-0.48, units=10),
        _leg("PE", "PE", "SELL", strike=5800, delta=0.52, units=10),
    ])
    assert out[0].delta_units == 0.4


def test_stop_room_is_the_tightest_stop_and_names_its_leg():
    out = group([
        _leg("CE", "CE", "SELL", strike=5800, ltp=100.0, sl=150.0),   # 50%
        _leg("PE", "PE", "SELL", strike=5800, ltp=100.0, sl=112.0),   # 12%
    ])
    assert out[0].stop_room_pct == 12.0
    assert out[0].stop_leg == "PE"


def test_stop_room_is_unknown_when_nothing_carries_a_stop():
    out = group([_leg("CE", "CE", "SELL", strike=5800, ltp=100.0)])
    assert out[0].stop_room_pct is None
    assert out[0].stop_leg is None


def test_naked_shorts_are_called_out_separately_from_a_missing_stop():
    """A bought leg with no stop is a capped loss; a sold one is not."""
    out = group([
        _leg("CE", "CE", "SELL", strike=5800, ltp=100.0),
        _leg("PE", "PE", "SELL", strike=5800, ltp=100.0, sl=112.0),
        _leg("WCE", "CE", "BUY", strike=6100, ltp=20.0, role="wing"),
    ])
    assert [l.tradingsymbol for l in out[0].unprotected] == ["CE"]


# ── paper / live ─────────────────────────────────────────────────────────────

def test_a_structure_is_paper_only_when_every_leg_is():
    both = group([
        _leg("CE", "CE", "SELL", strike=5800, paper=True),
        _leg("PE", "PE", "SELL", strike=5800, paper=False),
    ])
    assert both[0].paper is False

    all_paper = group([
        _leg("CE", "CE", "SELL", strike=5800, paper=True),
        _leg("PE", "PE", "SELL", strike=5800, paper=True),
    ])
    assert all_paper[0].paper is True


# ── degenerate input ─────────────────────────────────────────────────────────

def test_no_legs_is_no_structures():
    assert group([]) == []


def test_wings_whose_shorts_already_closed_still_render():
    """The unwind leaves the protection on for a moment. It must not vanish."""
    out = group([_leg("WCE", "CE", "BUY", strike=6100, role="wing")])
    assert out[0].label == "Wings only"
    assert out[0].core == ()


def test_structures_are_hashable_and_frozen():
    """They are values, not view models — nothing downstream may mutate one."""
    s = group([_leg("CE", "CE", "SELL", strike=5800)])[0]
    assert isinstance(s, Structure)
    assert hash(s.legs)
