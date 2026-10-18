"""Stale-feed detection — the 2026-09-14 holiday-session regression.

MCX ran the evening session only that day. Kite answered through the dead
morning with Friday's close, so CRUDEOILM anchored at 9525 against a real
17:00 open of 9866 and hedged on the phantom +341, and SILVERM's fast-move
window filled with one repeated sample and fired R1/R2/R3 on the unfreeze.
"""
from datetime import datetime, timedelta

import pytest

from app.config import IST, get_settings
from app import feed_health


@pytest.fixture
def settings():
    return get_settings()


def _quote(price, ltt):
    return {"last_price": price, "last_trade_time": ltt}


NOW = datetime(2026, 9, 14, 17, 0, 25, tzinfo=IST)


def test_stale_morning_quote_is_not_live(settings):
    """Friday's close served during Monday's dead morning."""
    state = {}
    st = feed_health.assess(
        settings, _quote(9525.0, datetime(2026, 9, 11, 23, 30, 0)),
        state, datetime(2026, 9, 14, 11, 0, 0, tzinfo=IST), "[test]",
    )
    assert st.live is False
    assert st.should_reanchor is False


def test_fresh_quote_is_live(settings):
    st = feed_health.assess(
        settings, _quote(9866.0, datetime(2026, 9, 14, 17, 0, 20)),
        {}, NOW, "[test]",
    )
    assert st.live is True
    assert st.F == 9866.0


def test_evening_open_reanchors_after_holiday_gap(settings):
    """The real 17:00 print must invalidate an anchor set on the dead feed."""
    state = {}
    # Dead morning: repeated stale sample, never live.
    for minute in range(0, 60, 10):
        st = feed_health.assess(
            settings, _quote(9525.0, datetime(2026, 9, 11, 23, 30, 0)), state,
            datetime(2026, 9, 14, 10, minute, tzinfo=IST), "[test]",
        )
        assert st.live is False
    assert state.get("feed_last_live_at") is None

    # Feed wakes up at the evening open.
    st = feed_health.assess(
        settings, _quote(9866.0, datetime(2026, 9, 14, 17, 0, 20)),
        state, NOW, "[test]",
    )
    assert st.live is True
    # No prior live tick today, so nothing to re-anchor *from* — the engine's
    # own "first tick" path anchors at 9866, which is the point.
    assert st.F == 9866.0


def test_long_gap_sets_reanchor(settings):
    state = {"feed_last_live_at": (NOW - timedelta(minutes=45)).isoformat()}
    st = feed_health.assess(
        settings, _quote(9866.0, datetime(2026, 9, 14, 17, 0, 20)),
        state, NOW, "[test]",
    )
    assert st.live is True
    assert st.should_reanchor is True


def test_short_quiet_patch_keeps_anchor(settings):
    """A thin few minutes must not wipe a genuine slow drift."""
    state = {"feed_last_live_at": (NOW - timedelta(minutes=3)).isoformat()}
    st = feed_health.assess(
        settings, _quote(9866.0, datetime(2026, 9, 14, 17, 0, 20)),
        state, NOW, "[test]",
    )
    assert st.live is True
    assert st.should_reanchor is False


def test_variation_fallback_when_no_timestamp(settings):
    """Without last_trade_time, a never-changing price is not a live feed."""
    state = {}
    first = feed_health.assess(settings, _quote(9525.0, None), state, NOW, "[test]")
    assert first.live is False

    same = feed_health.assess(settings, _quote(9525.0, None), state, NOW, "[test]")
    assert same.live is False

    moved = feed_health.assess(settings, _quote(9866.0, None), state, NOW, "[test]")
    assert moved.live is True
    assert moved.F == 9866.0


def test_zero_price_is_not_live(settings):
    st = feed_health.assess(settings, _quote(0, None), {}, NOW, "[test]")
    assert st.live is False


def test_missing_quote_is_not_live(settings):
    st = feed_health.assess(settings, {}, {}, NOW, "[test]")
    assert st.live is False
