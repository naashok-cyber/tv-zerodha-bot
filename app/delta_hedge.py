"""Delta-hedge dispatcher — ONE cron tick, many books.

This module is deliberately thin. The band engine lives in `app/hedge_core.py`
and each scrip owns its own spec module:

    app/ng_delta_hedge.py         NATURALGAS — spec, the NG-gated one-shots,
                                  and the BANKNIFTY stop-loss on its own gate
    app/crudeoilm_delta_hedge.py  CRUDEOILM  — spec (band-based hedger)

**Never split this into one cron per underlying.** APScheduler's `max_instances`
only excludes a job from *itself*, so two jobs would each call `kite.positions()`,
race for the 1 req/sec quote bucket, and — the expensive failure — both place
margin-consuming orders in the same second. `_limit_then_market` blocks for up to
`NG_DELTA_HEDGE_LIMIT_WAIT_SEC`, so that overlap window is real. Splitting the
*code* per scrip (done) buys independent thresholds, toggles and state without
any of that; splitting the *tick* would not.

Each tick:
  1. Shared guards — emergency stop, session validity.
  2. Build the enabled specs. Each resolves its live thresholds from
     `app/hedge_tunables.py`, so a /control edit lands on this rebalance.
  3. Cadence gate (`_is_due`) — NG every 2 min at odd minutes, CRUDEOILM every
     5 min at :02. A spec crowded out last tick carries over and is forced. The
     BANKNIFTY stop-loss keeps the odd minutes it inherited from NG's spec, but
     on its own gate, so it survives every band hedge being switched off.
  4. ONE `kite.positions()` call, shared by everything below.
  5. The BANKNIFTY stop-loss, then NG's one-shots (half-exit / straddle ladder).
  6. `hedge_core.process_underlying` per due spec, with **at most one placing
     orders per tick** — bounds tick duration and stops two books competing for
     the same margin.

Historically this file also held the engine, the one-shots and both specs. The
names below are re-exported so the F-move hedgers (GOLDM, SILVERM, CRUDEOILM)
and the test suite keep importing from `app.delta_hedge` unchanged — the
definitions moved, the import paths did not.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any

from app.hedge_core import (  # noqa: F401  (re-exported for back-compat)
    _ADX_CACHE,
    _ADX_CACHE_TTL_SEC,
    _ADX_MULT_CHOPPY,
    _ADX_MULT_MILD,
    _ADX_MULT_TREND,
    _ATM_CORRIDOR_PTS,
    _MIN_HEDGE_DELTA,
    _PRE_HEDGE_BOTH_PCT,
    _PRE_HEDGE_DELTA_PCT,
    _PRE_HEDGE_IMBALANCE_THRESH,
    HedgeSpec,
    _adx_regime_mult,
    _blank_state,
    _compute_band,
    _delta_trend,
    _delta_velocity_confirms,
    _get_futures_imbalance,
    _is_due,
    _is_insufficient_funds,
    _limit_then_market,
    _load_hedge_state,
    _lots_for,
    _matches_underlying,
    _notional_band_base,
    _pick_atm_strike,
    _pick_itm_strike,
    _process_underlying,
    _save_hedge_state,
    _spec_state,
    _telegram_notify,
    process_underlying,
)

log = logging.getLogger(__name__)

_LOG_PREFIX = "[hedge_dispatch]"

# One-off off-cadence runs requested by app/tick_trigger.py (live-price wake).
# In-memory on purpose: a wake is only meaningful within this process, now.
_RUN_REQUESTS: set[str] = set()
_RUN_LOCK = threading.Lock()


def request_run(name: str) -> None:
    """Make `name`'s spec due on the next dispatcher run regardless of cadence."""
    with _RUN_LOCK:
        _RUN_REQUESTS.add(name)


def _take_run_requests() -> set[str]:
    with _RUN_LOCK:
        out = set(_RUN_REQUESTS)
        _RUN_REQUESTS.clear()
    return out


def _build_specs(settings: Any) -> list[HedgeSpec]:
    """Enabled hedge specs, most-volatile-first (NG leads CRUDEOILM).

    Built fresh every tick, and each scrip module resolves its own thresholds
    while constructing its spec — that is what makes a /control change apply
    from the next rebalance with no rebuild and no restart.
    """
    from app import crudeoilm_delta_hedge, ng_delta_hedge, state

    specs: list[HedgeSpec] = []
    if state.is_ng_hedge_enabled(settings.NG_DELTA_HEDGE_ENABLED):
        specs.append(ng_delta_hedge.build_spec(settings))
    if state.is_crude_hedge_enabled(settings.CRUDEOILM_HEDGE_ENABLED):
        specs.append(crudeoilm_delta_hedge.build_spec(settings))
    return specs


def run_delta_hedge_job(settings: Any, session_factory: Any) -> None:
    """One wake-up of the delta-hedge loop. Registered on the 1-min cron."""
    from app import ng_delta_hedge, state
    from app.config import IST
    from app.kite_session import get_session_manager

    if state.is_emergency_stop():
        log.info("%s emergency stop — skipping", _LOG_PREFIX)
        return
    if state.get_session_invalid():
        log.info("%s session invalid — skipping", _LOG_PREFIX)
        return

    specs = _build_specs(settings)
    # The BANKNIFTY stop-loss is not a band hedge. It rides this tick only
    # because the tick already holds a positions() payload, and it used to sit
    # behind the NG toggle for the same accident of history — which meant
    # switching the gas hedge off silently disarmed a stop-loss on the index
    # book. It has its own switch now, and the job stays awake for it even when
    # every band hedge is off. Resolved here and nowhere else: the gate is a
    # single read per tick, so a flip mid-tick cannot half-apply.
    bnf_armed = state.is_bnf_stop_loss_enabled(settings.BNF_STOP_LOSS_ENABLED)
    if not specs and not bnf_armed:
        log.debug("%s no underlyings enabled — skipping", _LOG_PREFIX)
        return

    now = datetime.now(IST)
    all_state = _load_hedge_state(settings)
    requested = _take_run_requests()
    due = [
        s for s in specs
        if s.name in requested
        or _is_due(s, now, carryover=bool(_spec_state(all_state, s).get("carryover")))
    ]
    if requested:
        log.info("%s live-price wake for %s", _LOG_PREFIX, sorted(requested))
    # Odd minutes: the cadence the stop-loss has always run on, inherited from
    # NG's interval-2 phase-1 spec. Keeping it means the positions() fetch
    # pattern is unchanged while NG is enabled, and predictable when it is not.
    bnf_due = bnf_armed and now.minute % 2 == 1
    if not due and not bnf_due:
        log.debug("%s nothing due at :%02d — specs=%s", _LOG_PREFIX, now.minute,
                  [f"{s.name}/{s.interval_min}m+{s.phase_min}" for s in specs])
        return

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.warning("%s kite client unavailable: %s", _LOG_PREFIX, exc)
        return

    try:
        positions = kite.positions().get("net", []) or []
    except Exception as exc:
        log.warning("%s kite.positions() failed: %s", _LOG_PREFIX, exc)
        return

    # The stop-loss goes first and on its own gate: it is the only control here
    # that exists to stop a loss, so nothing else on the tick gets to skip it.
    if bnf_due:
        with session_factory() as session:
            ng_delta_hedge.maybe_bnf_stop_loss(settings, session, kite, positions)

    # One-shots run once per tick, not once per due spec — they scan this same
    # positions payload and would otherwise fire N times.
    if state.is_ng_hedge_enabled(settings.NG_DELTA_HEDGE_ENABLED):
        with session_factory() as session:
            if ng_delta_hedge.run_one_shots(settings, session, kite, positions):
                # Half-exit just restructured the book; any band computed from
                # the pre-exit payload is stale. Persist and wait for next tick.
                _save_hedge_state(settings, all_state)
                return

    hedged = False
    for spec in due:
        try:
            result = process_underlying(
                spec, settings, session_factory, kite, positions, now,
                all_state, allow_orders=not hedged,
            )
        except Exception:
            log.exception("%s tick failed", spec.prefix)
            continue
        if result == "HEDGED":
            hedged = True

    _save_hedge_state(settings, all_state)
