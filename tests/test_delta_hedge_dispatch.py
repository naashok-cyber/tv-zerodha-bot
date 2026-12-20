"""What the shared hedge tick decides to run, and on whose switch.

`run_delta_hedge_job` is the only cron allowed to hold a `kite.positions()`
payload for the band engines, so several unrelated controls ride it. These
tests pin which of them answers to which switch — in particular that the
BANKNIFTY stop-loss no longer disappears when the gas hedge is turned off,
which is how it behaved for its whole life before this.

Everything below the gating is mocked out: the point is the routing, not the
band maths, which `test_delta_hedge_band.py` covers.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from app import delta_hedge, state
from app.config import IST, Settings


@pytest.fixture
def cfg() -> Settings:
    """Nothing enabled but the stop-loss, which defaults on."""
    return Settings(
        SECRET_KEY="x" * 32,
        KITE_API_KEY="k",
        KITE_API_SECRET="s",
        VOICE_AUTH_TOKEN="v",
        NG_DELTA_HEDGE_ENABLED=False,
        CRUDEOILM_HEDGE_ENABLED=False,
        BNF_STOP_LOSS_ENABLED=True,
    )


@contextmanager
def _session():
    yield MagicMock()


class _Tick:
    """One wake-up, with every collaborator replaced and recorded."""

    def __init__(self, minute: int):
        self.minute = minute
        self.kite = MagicMock()
        self.kite.positions.return_value = {"net": [{"tradingsymbol": "BANKNIFTY26SEP52000CE"}]}
        self.bnf_sl = MagicMock(return_value=False)
        self.one_shots = MagicMock(return_value=False)
        self.process = MagicMock(return_value="NO_ACTION")

    def run(self, settings) -> None:
        mgr = MagicMock()
        mgr.get_kite.return_value = self.kite
        clock = MagicMock()
        clock.now.return_value = datetime(2026, 9, 7, 22, self.minute, tzinfo=IST)
        with patch("app.kite_session.get_session_manager", lambda: mgr), \
                patch("app.delta_hedge.datetime", clock), \
                patch("app.delta_hedge._load_hedge_state", lambda s: {}), \
                patch("app.delta_hedge._save_hedge_state", lambda s, st: None), \
                patch("app.delta_hedge.process_underlying", self.process), \
                patch("app.ng_delta_hedge.maybe_bnf_stop_loss", self.bnf_sl), \
                patch("app.ng_delta_hedge.run_one_shots", self.one_shots):
            delta_hedge.run_delta_hedge_job(settings, _session)


# ── The stop-loss owns its own gate ─────────────────────────────────────────

def test_stop_loss_runs_with_every_band_hedge_off(cfg):
    """The regression this split exists to prevent.

    Switching the gas hedge off used to take the BANKNIFTY stop-loss down with
    it, because the tick returned early once `_build_specs` came back empty.
    """
    tick = _Tick(minute=21)
    tick.run(cfg)

    assert tick.bnf_sl.called
    assert not tick.one_shots.called      # NG-gated, and NG is off
    assert not tick.process.called        # no band specs to run


def test_stop_loss_skipped_when_its_own_switch_is_off(cfg):
    """Off means off — and cheaply: no positions() call is spent on the tick."""
    tick = _Tick(minute=21)
    tick.run(cfg.model_copy(update={"BNF_STOP_LOSS_ENABLED": False}))

    assert not tick.bnf_sl.called
    assert not tick.kite.positions.called


def test_control_override_beats_the_env_default(cfg):
    """`.env` says armed; the switch on /control says no. The switch wins."""
    state._BNF_STOP_LOSS_ENABLED_OVERRIDE = False
    tick = _Tick(minute=21)
    tick.run(cfg)

    assert not tick.bnf_sl.called


def test_stop_loss_keeps_its_odd_minute_cadence(cfg):
    """Inherited from NG's interval-2 phase-1 spec; unchanged by the split."""
    even = _Tick(minute=20)
    even.run(cfg)
    assert not even.bnf_sl.called

    odd = _Tick(minute=21)
    odd.run(cfg)
    assert odd.bnf_sl.called


# ── Ordering within the tick ────────────────────────────────────────────────

def test_stop_loss_runs_before_a_half_exit_can_end_the_tick(cfg):
    """A firing half-exit returns early. The stop-loss must already have run.

    They touch different books — the half-exit only closes gas legs — so the
    BANKNIFTY rows are equally fresh either way, but only one ordering survives
    the early return.
    """
    tick = _Tick(minute=21)
    tick.one_shots.return_value = True     # half-exit fired
    tick.run(cfg.model_copy(update={"NG_DELTA_HEDGE_ENABLED": True}))

    assert tick.bnf_sl.called
    assert tick.one_shots.called
    assert not tick.process.called         # early return before the band engine


def test_nothing_runs_under_emergency_stop(cfg):
    """The stop-loss places orders, so the panic switch outranks it."""
    state.set_emergency_stop(True)
    try:
        tick = _Tick(minute=21)
        tick.run(cfg)
    finally:
        state.set_emergency_stop(False)

    assert not tick.bnf_sl.called
    assert not tick.kite.positions.called
