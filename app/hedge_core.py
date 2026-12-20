"""Shared machinery for the band-based delta hedges (NATURALGAS, CRUDEOILM).

Everything here is underlying-agnostic: it is parameterised by a `HedgeSpec` and
knows nothing about which book it is hedging. The per-scrip modules
(`app/ng_delta_hedge.py`, `app/crudeoilm_delta_hedge.py`) each own their spec and
their own one-shot helpers; `app/delta_hedge.py` remains the single dispatcher
that calls into this engine.

Why the engine is shared rather than copied per scrip: the band formula, the
ITM/ATM corridor logic, the margin fallback ladder (roll -> opposite BUY ->
futures) and the LIMIT->MARKET escalation are the same trade in every book. Two
copies would drift, and the drift would only show up as a bad fill.

`_limit_then_market` is also imported by the F-move hedgers (GOLDM, SILVERM,
CRUDEOILM) — it is the common order-placement path for every hedge in the system.
"""
from __future__ import annotations

import json
import logging
import os
import time as _time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

_LOG_PREFIX = "[hedge_core]"

_PRE_HEDGE_DELTA_PCT         = 0.60   # 60% of band → look for confirmation
_PRE_HEDGE_BOTH_PCT          = 0.50   # both votes agree → act even earlier
_PRE_HEDGE_IMBALANCE_THRESH  = 0.50   # |imbalance| > 0.50 → directional vote

# ATM corridor: when the nearest existing hedge leg is >N pts from current
# futures price, open a fresh ATM position instead of adding to the OTM leg.
# OTM legs at delta~0.15 need 3× more lots to move the same delta as ATM~0.50.
_ATM_CORRIDOR_PTS = 10.0

# Delta efficiency: even within the corridor, if the nearest existing leg has
# |δ| < this threshold, open a fresh ATM position instead. At δ<0.40 the option
# is too OTM — ATM (~0.50) achieves the same hedge in fewer lots with more theta.
_MIN_HEDGE_DELTA = 0.40

# ADX-based regime multiplier on the base band.
# In a range-bound session (ADX < 20) the delta oscillates naturally and hedging
# on every small breach whipsaws the book. Widen the band to let theta do the work.
# Multipliers reproduce the previous absolute 700/500/350 bands at BAND_BASE=350.
_ADX_PERIOD          = 14
_ADX_CANDLE_INTERVAL = "10minute"
_ADX_CHOPPY_MAX      = 20.0    # ADX < 20  → choppy/range-bound → wide band
_ADX_TREND_MIN       = 25.0    # ADX > 25  → trending            → tight band
_ADX_MULT_CHOPPY     = 2.00    # 350 → 700 mmBtu
_ADX_MULT_MILD       = 1.43    # 350 → 500 mmBtu
_ADX_MULT_TREND      = 1.00    # 350 → 350 mmBtu



def _notional_band_base(spec: HedgeSpec, F: float, settings: Any) -> tuple[float, str]:
    """Band base in the spec's contract units, derived from LIVE futures price.

        band_units = HEDGE_BAND_NOTIONAL_INR / F x vol_factor

    Holding the band at a constant *rupee* exposure is the point: a constant
    denominated in mmBtu or barrels quietly means something different every
    time the underlying re-rates, and nothing in the system would flag it.
    F is already fetched each tick for the delta model, so this costs nothing.

    Falls back to the static spec.band_base if F is unusable. Returns
    (base_units, source) where source is "LIVE" or "STATIC".
    """
    # Per-spec, not the global setting: NG and CRUDEOILM each carry their own
    # (live-retunable) notional, so widening one book's band leaves the other's
    # exactly where it was.
    notional = float(getattr(spec, "band_notional_inr", 0.0) or 0.0)
    if notional <= 0 or F <= 0:
        log.warning(
            "%s band base: notional=%.0f F=%.2f unusable — falling back to static %.1f",
            spec.prefix, notional, F, spec.band_base,
        )
        return spec.band_base, "STATIC"

    base = (notional / F) * spec.vol_factor
    log.debug(
        "%s band base: ₹%.0f / F=%.2f x vol_factor=%.2f = %.1f units (static ref %.1f)",
        spec.prefix, notional, F, spec.vol_factor, base, spec.band_base,
    )
    return base, "LIVE"


def _adx_regime_mult(
    kite: Any, futures_inst: Any, spec: HedgeSpec
) -> tuple[float, float | None, str]:
    """ADX regime multiplier applied to the band base, plus (adx, regime).

    ADX < 20  → CHOPPY   → 2.00x (fewer trades in range-bound market)
    ADX 20–25 → MILD     → 1.43x
    ADX > 25  → TRENDING → 1.00x (hedge promptly in strong moves)

    Cached per underlying for the candle duration — the inputs are 10-minute
    candles, so recomputing every tick burns the 3 req/sec historical bucket
    for an identical answer. Only the *multiplier* is cached; the price-derived
    base is recomputed live each tick, so a moving F is reflected immediately.

    Returns (1.0, None, "FALLBACK") on any API or compute error.
    """
    from app.adx import compute_adx
    from app.config import IST as _IST

    cached = _ADX_CACHE.get(spec.name)
    if cached and (_time.monotonic() - cached[0]) < _ADX_CACHE_TTL_SEC:
        _, mult, adx, regime = cached
        log.debug("%s ADX: cache hit → x%.2f (%s)", spec.prefix, mult, regime)
        return mult, adx, regime

    n_candles = _ADX_PERIOD * 3 + 5
    now = datetime.now(_IST)
    from_dt = now - timedelta(minutes=n_candles * 10 + 60)
    try:
        raw = kite.historical_data(
            futures_inst.instrument_token, from_dt, now, _ADX_CANDLE_INTERVAL
        )
    except Exception as exc:
        log.warning("%s ADX: historical_data failed: %s — regime multiplier 1.0",
                    spec.prefix, exc)
        return 1.0, None, "FALLBACK"

    adx = compute_adx(raw, period=_ADX_PERIOD)
    if adx is None:
        log.warning("%s ADX: insufficient candles (got %d) — regime multiplier 1.0",
                    spec.prefix, len(raw) if raw else 0)
        return 1.0, None, "FALLBACK"

    if adx < _ADX_CHOPPY_MAX:
        mult, regime = _ADX_MULT_CHOPPY, "CHOPPY"
    elif adx < _ADX_TREND_MIN:
        mult, regime = _ADX_MULT_MILD, "MILD"
    else:
        mult, regime = _ADX_MULT_TREND, "TRENDING"

    log.info("%s ADX(14, 10min)=%.1f → %s → regime multiplier x%.2f",
             spec.prefix, adx, regime, mult)
    _ADX_CACHE[spec.name] = (_time.monotonic(), mult, adx, regime)
    return mult, adx, regime


# ── Hedge state: cooldown, daily hedge count, δ history (resets each day) ─────

_DELTA_HISTORY_MAX = 15          # scheduled samples' worth; wake runs add more…
_DELTA_HISTORY_KEEP = timedelta(minutes=45)   # …so history is also kept by time
_SPACING_FRACTION = 0.8          # a sample counts once it is ≥ 0.8 x the cadence after the next


def _blank_state(today: str) -> dict:
    return {
        "date": today, "hedges_today": 0, "last_hedge_at": None,
        "delta_history": [], "carryover": False,
    }


def _load_hedge_state(settings: Any) -> dict:
    """Whole state file: {underlying_key: {...}}. Resets on date rollover.

    Keyed per underlying so NG's cooldown and escalation ladder never gate
    CRUDEOILM (and vice versa) — they are independent books.
    """
    from app.config import IST as _IST

    today = datetime.now(_IST).date().isoformat()
    path = getattr(settings, "NG_HEDGE_STATE_PATH", "")
    if not path or not os.path.exists(path):
        return {"date": today}
    try:
        with open(path) as f:
            state = json.load(f)
    except Exception as exc:
        log.warning("%s hedge state unreadable (%s) — starting fresh", _LOG_PREFIX, exc)
        return {"date": today}

    if state.get("date") != today:
        log.info("%s hedge state is from %s — resetting for %s",
                 _LOG_PREFIX, state.get("date"), today)
        return {"date": today}
    return state


def _spec_state(all_state: dict, spec: HedgeSpec) -> dict:
    """Per-underlying slice of the state file, blank-filled."""
    today = all_state.get("date", "")
    return {**_blank_state(today), **(all_state.get(spec.state_key) or {})}


def _save_hedge_state(settings: Any, all_state: dict) -> None:
    path = getattr(settings, "NG_HEDGE_STATE_PATH", "")
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            json.dump(all_state, f, indent=2)
    except Exception as exc:
        log.error("%s failed to save hedge state %s: %s", _LOG_PREFIX, path, exc)


def _spaced(history: list, samples: int, spacing_s: float, now: datetime | None) -> list[dict]:
    """The last `samples` history entries at least `spacing_s` apart (and from
    `now`), oldest first.

    The trend / velocity reads assume one sample per scheduled check. A
    live-price wake (app/tick_trigger.py) adds runs seconds apart, and three
    raw samples could then span 30 s instead of 6 min — a wobble would read as
    EXPANDING and tighten the band. Thinning by time keeps the window the
    cadence it was tuned for. spacing_s = 0 (or untimed entries) keeps every
    sample, the original behaviour.
    """
    if spacing_s <= 0:
        return history[-samples:]
    out: list[dict] = []
    edge = now
    for h in reversed(history):
        try:
            at = datetime.fromisoformat(h["at"])
            gap = (edge - at).total_seconds() if edge is not None else None
        except (KeyError, TypeError, ValueError):   # untimed / tz-naive legacy entry
            return history[-samples:]
        if gap is not None and gap < spacing_s:
            continue
        out.append(h)
        edge = at
        if len(out) == samples:
            break
    return list(reversed(out))


def _delta_trend(history: list, delta_now: float, samples: int,
                 spacing_s: float = 0.0, now: datetime | None = None) -> str:
    """Classify δ drift from recent history.

    "EXPANDING"   — |δ| is growing: the move is going against the book, hedge sooner.
    "CONTRACTING" — |δ| is shrinking on its own: hold off, the book is self-correcting.
    "UNKNOWN"     — not enough history yet (first minutes after a restart).

    Also reports whether the last `samples` steps all moved the same direction,
    which is the fast trend confirmation that ADX(10-min) is too slow to give.
    """
    deltas = [float(h.get("delta", 0.0)) for h in _spaced(history, samples, spacing_s, now)]
    if len(deltas) < 1:
        return "UNKNOWN"
    return "EXPANDING" if abs(delta_now) > abs(deltas[0]) else "CONTRACTING"


def _delta_velocity_confirms(history: list, delta_now: float, samples: int,
                             spacing_s: float = 0.0, now: datetime | None = None) -> bool:
    """True when the last `samples` δ samples all stepped the same direction and
    that direction is pushing |δ| further from zero. Faster than the 10-min ADX,
    so a trend leg gets hedged early instead of after the move is done."""
    series = [float(h.get("delta", 0.0))
              for h in _spaced(history, samples, spacing_s, now)] + [delta_now]
    if len(series) < samples + 1:
        return False
    steps = [b - a for a, b in zip(series, series[1:])]
    if not all(s > 0 for s in steps) and not all(s < 0 for s in steps):
        return False
    # Steps must push away from zero, not back toward it.
    return (steps[0] > 0) == (delta_now > 0)


def _compute_band(
    base_band: float, n_lots: int, trend: str, hedges_today: int,
    settings: Any, spec: HedgeSpec | None = None, adx_mult: float = 1.0,
) -> tuple[float, dict]:
    """Full no-trade band, plus a breakdown for logging.

    band = base x (n_lots/ref)^exp x direction_mult x (1 + escalation x hedges_today)

    The size term is the important one: hedge frequency scales as gamma²/band²
    and gamma scales linearly with lots, so a flat band makes a 3x bigger book
    trade ~9x as often. The 2/3 exponent holds that to ~2x.
    """
    ref = max(1, spec.ref_lots if spec else int(settings.NG_HEDGE_BAND_REF_LOTS))
    size_mult = (max(1, n_lots) / ref) ** float(settings.NG_HEDGE_BAND_EXPONENT)

    if trend == "EXPANDING":
        dir_mult = float(settings.NG_HEDGE_ADVERSE_MULT)
    elif trend == "CONTRACTING":
        dir_mult = float(settings.NG_HEDGE_FAVOURABLE_MULT)
    else:
        dir_mult = 1.0

    esc_mult = 1.0 + float(settings.NG_HEDGE_ESCALATION_PCT) * max(0, hedges_today)

    raw = base_band * size_mult * dir_mult * esc_mult
    # `base_band` already carries the ADX multiplier; scale the pair down to the cap.
    cap = float(getattr(spec, "widen_cap", 0) or 0)
    widen = adx_mult * esc_mult
    widen_capped = cap > 0 and widen > cap
    if widen_capped:
        raw *= cap / widen
    lo = float(spec.band_min) if spec else float(settings.NG_HEDGE_BAND_MIN)
    hi = float(spec.band_max) if spec else float(settings.NG_HEDGE_BAND_MAX)
    band = max(lo, min(hi, raw))
    return band, {
        "base": base_band, "size_mult": size_mult, "dir_mult": dir_mult,
        "esc_mult": esc_mult, "raw": raw, "clamped": band != raw,
        "widen_capped": widen_capped,
    }


def _lots_for(excess: float, delta_per_unit: float, lot_mult: int, cap: int) -> int:
    """Lots needed to absorb `excess` mmBtu of delta with this instrument.

    Replaces the old fixed 1-or-2: on a 15-lot book a single ATM lot only moves
    ~625 mmBtu, so a 2000 mmBtu breach used to take three consecutive ticks (and
    three orders) to clear while the book sat under-hedged in between.
    """
    from math import ceil

    per_lot = abs(delta_per_unit) * lot_mult
    if per_lot <= 0 or excess <= 0:
        return 1
    return max(1, min(int(cap), ceil(excess / per_lot)))



# ── Per-underlying specs ─────────────────────────────────────────────────────
# Dimensional knobs live here — band bounds are in contract units (mmBtu for NG,
# barrels for crude), so they cannot be shared. The genuinely dimensionless
# ratios (exponent, residual, escalation, direction multipliers) stay global in
# Settings because they mean the same thing on any underlying.
#
# The thresholds a user retunes — band notional, vol factor, band floor/ceiling,
# cooldown, max lots — are carried on the spec rather than read from `settings`
# inside the engine. Each scrip module resolves them through
# `app.hedge_tunables` at the top of the tick, so one hedge decision can never
# be computed from two generations of the config, and NG and CRUDEOILM can hold
# different values for the same knob.


@dataclass(frozen=True)
class HedgeSpec:
    name: str               # exact Instrument.name — never a substring match
    slug: str               # app/hedge_tunables.py registry key
    exchange: str
    lot_units: int          # underlying units per lot (MCX_LOT_UNITS)
    band_base: float        # contract-unit fallback if live F is unusable
    band_notional_inr: float  # ₹ of delta-notional the book may be wrong by
    vol_factor: float       # 1.0 = notional parity with the calibration ref
    band_min: float
    band_max: float
    cooldown_min: int       # min gap between hedges (0 disables)
    max_lots_per_tick: int  # hard cap on a single rebalance
    ref_lots: int
    interval_min: int       # fire every N minutes
    phase_min: int          # ...offset by this many
    velocity_samples: int   # δ samples for the trend confirm
    adx_fallback: float     # band base when the ADX call fails
    # Mini futures on the same underlying (NG → NATGASMINI). Counted in the
    # book's δ so a mini hedge is visible to the band; `_matches_underlying`
    # alone would miss them ("NATGASMINI" does not start with "NATURALGAS").
    mini_name: str | None = None
    mini_units: int = 0
    vega_guard: bool = False  # run app/vega_guard.py on this spec's tick
    # Cap on ADX-regime x escalation (0 = no cap). Both widen the band: ADX lags
    # a trend leg by ~30 min and escalation grows with every hedge, so in a
    # trend they stacked to x4 exactly when the band should be tightest.
    widen_cap: float = 0.0
    roll: Any = None          # app.itm_roll.RollConfig while the ITM-roll rung is on

    @property
    def prefix(self) -> str:
        return f"[{self.name.lower()}_hedge]"

    @property
    def state_key(self) -> str:
        return self.name.lower()


def _is_due(spec: HedgeSpec, now: datetime, carryover: bool = False) -> bool:
    """Cadence gate. The job wakes every minute; each spec picks its own rhythm.

    NG      interval=2 phase=1 → :01 :03 :05 … :59   (odd minutes avoid :00,
                                                      the most contended slot)
    CRUDEOILM interval=5 phase=2 → :02 :07 :12 … :57

    `carryover` force-runs a spec that was evaluated but skipped last tick
    because another underlying won the single-hedge-per-tick slot.
    """
    if carryover:
        return True
    if spec.interval_min <= 1:
        return True
    return (now.minute % spec.interval_min) == (spec.phase_min % spec.interval_min)


# ADX is computed on 10-minute candles, so recomputing every tick is pure waste
# against a 3 req/sec bucket. Cache per underlying for the candle duration.
_ADX_CACHE: dict[str, tuple[float, float, float | None, str]] = {}  # name → (ts, band, adx, regime)
_ADX_CACHE_TTL_SEC = 600.0



# ── δ for legs whose IV won't solve ─────────────────────────────────────────
#
# A leg whose own price can't be inverted (a stale print below intrinsic on a
# deep-ITM strike right after a gap, a one-sided book) used to be dropped from
# the δ sum. On 2026-11-10 that hid a short CRUDEOILM 9200PE ×6 (≈ +57 bbl)
# at the 17:00 reopen after a 174-pt gap: the engine read δ −2.5 and held.
# Instead, borrow IV from the nearest strikes that *did* solve and price the
# leg's δ with Black-76 at the live F.

_FALLBACK_TG_SENT: dict[str, str] = {}      # sym -> date, one Telegram per leg per day


def _interp_iv(K: float, F: float, solved: list[tuple[float, float]]) -> float | None:
    """IV at strike K from (strike, iv) points: linear in log-moneyness between
    the nearest solved strike below and above; flat beyond the outermost one."""
    import math
    pts = sorted((math.log(k / F), iv) for k, iv in solved if k > 0 and iv and iv > 0)
    if not pts or F <= 0 or K <= 0:
        return None
    k0 = math.log(K / F)
    below = [p for p in pts if p[0] <= k0]
    above = [p for p in pts if p[0] >= k0]
    if below and above:
        (x1, y1), (x2, y2) = below[-1], above[0]
        return y1 if x2 == x1 else y1 + (y2 - y1) * (k0 - x1) / (x2 - x1)
    return (below[-1] if below else above[0])[1]


def _nearby_chain_ivs(session: Any, kite: Any, spec: Any, expiry: Any, K: float, F: float,
                      T: float, r: float, exclude: set[str], n: int = 3) -> list[tuple[float, float]]:
    """IVs of the `n` strikes nearest K on the same expiry (OTM side — the better-
    quoted one), from one throttled quote. Used only when no book leg solved."""
    from app.greeks import implied_volatility_b76
    from app.orders import throttled_quote_call
    from app.storage import Instrument
    rows = (
        session.query(Instrument)
        .filter(Instrument.name == spec.name, Instrument.exchange == spec.exchange,
                Instrument.expiry == expiry, Instrument.instrument_type.in_(["CE", "PE"]))
        .all()
    )
    pick: dict[float, Any] = {}
    for inst in rows:
        k = float(inst.strike or 0)
        if k <= 0 or inst.tradingsymbol in exclude:
            continue
        want = "CE" if k >= F else "PE"
        if inst.instrument_type == want:
            pick[k] = inst
    near = sorted(pick, key=lambda k: abs(k - K))[:n]
    if not near:
        return []
    keys = [f"{spec.exchange}:{pick[k].tradingsymbol}" for k in near]
    try:
        q = throttled_quote_call(kite.quote, keys) or {}
    except Exception as exc:
        log.warning("%s nearby-strike quote failed: %s", spec.prefix, exc)
        return []
    out = []
    for k, key in zip(near, keys):
        d = q.get(key) or {}
        depth = d.get("depth") or {}
        b = (depth.get("buy") or [{}])[0].get("price") or 0
        a = (depth.get("sell") or [{}])[0].get("price") or 0
        px = (b + a) / 2 if b and a and a >= b else float(d.get("last_price") or 0)
        if px <= 0:
            continue
        flag = "c" if pick[k].instrument_type == "CE" else "p"
        iv = implied_volatility_b76(px, F, k, r, T, flag)
        if iv and 0.01 <= iv <= 3.0:
            out.append((k, float(iv)))
    return out


def _telegram_notify(settings: Any, text: str) -> None:
    """Best-effort Telegram send. No-op if creds missing; a refused send is
    logged once and shown on the status strip (app/commodity_agents/notify.py)."""
    from app.commodity_agents.notify import send_telegram
    try:
        send_telegram(settings, text, html=False)
    except Exception as exc:  # pragma: no cover - network best-effort
        log.warning("%s telegram notify failed: %s", _LOG_PREFIX, exc)


_IMBALANCE_TOP5_WEIGHT  = 0.60   # weight for top-5 depth imbalance (immediate pressure)
_IMBALANCE_FULL_WEIGHT  = 0.40   # weight for full order-book imbalance (structural sentiment)


def _get_futures_imbalance(kite: Any, fut_full: str) -> float | None:
    """Combined bid-ask imbalance: 60% top-5 depth + 40% full order book.
    Top-5 captures immediate price pressure; full book captures structural sentiment.
    Returns None on API error or zero total quantity."""
    try:
        q = kite.quote([fut_full]).get(fut_full, {})

        # Top-5 depth imbalance
        depth   = q.get("depth") or {}
        buys    = depth.get("buy")  or []
        sells   = depth.get("sell") or []
        t5_bid  = sum(b.get("quantity", 0) for b in buys)
        t5_ask  = sum(s.get("quantity", 0) for s in sells)
        t5_total = t5_bid + t5_ask
        t5_imb   = (t5_bid - t5_ask) / t5_total if t5_total > 0 else 0.0

        # Full order-book imbalance (buy_quantity / sell_quantity from Kite)
        fb_bid   = int(q.get("buy_quantity")  or 0)
        fb_ask   = int(q.get("sell_quantity") or 0)
        fb_total = fb_bid + fb_ask
        fb_imb   = (fb_bid - fb_ask) / fb_total if fb_total > 0 else 0.0

        if t5_total == 0 and fb_total == 0:
            return None

        combined = _IMBALANCE_TOP5_WEIGHT * t5_imb + _IMBALANCE_FULL_WEIGHT * fb_imb
        log.info(
            "%s imbalance: top5=%+.3f (bid=%d ask=%d) "
            "full=%+.3f (bid=%d ask=%d) → combined=%+.3f",
            _LOG_PREFIX, t5_imb, t5_bid, t5_ask, fb_imb, fb_bid, fb_ask, combined,
        )
        return combined
    except Exception as exc:
        log.warning("%s imbalance fetch failed: %s", _LOG_PREFIX, exc)
        return None



def _is_insufficient_funds(exc: BaseException) -> bool:
    return "Insufficient funds" in str(exc)


def _limit_then_market(
    kite: Any,
    instrument: Any,
    side: str,                  # "BUY" or "SELL"
    qty: int,
    settings: Any,
) -> tuple[str | None, str]:
    """LIMIT at top-of-book for `side` (best bid for SELL, best ask for BUY);
    cancel + MARKET if unfilled within NG_DELTA_HEDGE_LIMIT_WAIT_SEC.

    Returns (kite_order_id, mode):
      mode ∈ {"LIMIT", "MARKET", "INSUFFICIENT_FUNDS", "FAILED"}.
    The INSUFFICIENT_FUNDS mode lets the caller try a margin-cheaper fallback.
    """
    from app.orders import backoff_call, hedge_tag, place_entry

    tag = hedge_tag(settings)   # keeps the watcher from booking the fill as a GTT exit
    sym = instrument.tradingsymbol
    full = f"{instrument.exchange}:{sym}"
    book_side = "buy" if side == "SELL" else "sell"  # we hit the opposite book

    price: float | None = None
    try:
        q = kite.quote([full])[full]
        levels = q.get("depth", {}).get(book_side, []) or []
        if levels:
            price = float(levels[0].get("price") or 0) or None
        if price is None or price <= 0:
            price = float(q.get("last_price") or 0) or None
    except Exception as exc:
        log.warning("%s quote failed for %s: %s", _LOG_PREFIX, sym, exc)

    if price is None or price <= 0:
        log.info("%s no %s book for %s — placing MARKET", _LOG_PREFIX, book_side, sym)
        try:
            oid = place_entry(kite, instrument, side, qty, "MARKET", "NRML", tag=tag)
            return (oid, "MARKET") if oid else (None, "FAILED")
        except Exception as exc:
            log.error("%s %s MARKET failed for %s: %s", _LOG_PREFIX, side, sym, exc)
            if _is_insufficient_funds(exc):
                return (None, "INSUFFICIENT_FUNDS")
            return (None, "FAILED")

    try:
        oid = place_entry(
            kite, instrument, side, qty, "LIMIT", "NRML",
            price=Decimal(str(price)), tag=tag,
        )
    except Exception as exc:
        log.error("%s %s LIMIT failed for %s: %s", _LOG_PREFIX, side, sym, exc)
        if _is_insufficient_funds(exc):
            return (None, "INSUFFICIENT_FUNDS")
        return (None, "FAILED")
    if oid is None:
        return (None, "FAILED")

    deadline = _time.monotonic() + settings.NG_DELTA_HEDGE_LIMIT_WAIT_SEC
    while _time.monotonic() < deadline:
        _time.sleep(2)
        try:
            history = backoff_call(kite.order_history, oid)
        except Exception:
            continue
        if not history:
            continue
        latest = history[-1]
        status = (latest.get("status") or "").upper()
        if status == "COMPLETE":
            log.info("%s %s LIMIT %s filled @ %s", _LOG_PREFIX, side, oid, latest.get("average_price"))
            return (oid, "LIMIT")
        if status in ("CANCELLED", "REJECTED"):
            log.warning("%s %s LIMIT %s ended %s — escalating", _LOG_PREFIX, side, oid, status)
            break

    try:
        backoff_call(kite.cancel_order, variety="regular", order_id=oid)
        log.info("%s cancelled stuck LIMIT %s", _LOG_PREFIX, oid)
    except Exception as exc:
        log.warning("%s cancel %s failed (proceeding to MARKET anyway): %s", _LOG_PREFIX, oid, exc)

    try:
        m_oid = place_entry(kite, instrument, side, qty, "MARKET", "NRML", tag=tag)
        if m_oid:
            log.info("%s %s MARKET escalation %s for %s", _LOG_PREFIX, side, m_oid, sym)
            return (m_oid, "MARKET")
    except Exception as exc:
        log.error("%s %s MARKET escalation failed for %s: %s", _LOG_PREFIX, side, sym, exc)
        if _is_insufficient_funds(exc):
            return (None, "INSUFFICIENT_FUNDS")

    return (None, "FAILED")


def _pick_atm_strike(session: Any, expiry: Any, opt_type: str, F: float,
                     spec: HedgeSpec) -> Any:
    """Return Instrument for the strike nearest to F on the given side (CE/PE),
    same expiry as the open book. None if no candidate found."""
    from app.storage import Instrument
    candidates = (
        session.query(Instrument)
        .filter(
            Instrument.name == spec.name,
            Instrument.instrument_type == opt_type,
            Instrument.exchange == spec.exchange,
            Instrument.expiry == expiry,
        )
        .all()
    )
    if not candidates:
        return None
    return min(candidates, key=lambda inst: abs(float(inst.strike or 0) - F))


def _pick_itm_strike(session: Any, expiry: Any, opt_type: str, F: float,
                     spec: HedgeSpec) -> Any:
    """Return Instrument for the nearest ITM strike for opt_type at futures price F.
    ITM CE: nearest strike strictly below F (CE goes ITM when F > strike).
    ITM PE: nearest strike strictly above F (PE goes ITM when F < strike).
    Returns None if no ITM candidate found in the instruments table."""
    from app.storage import Instrument
    candidates = (
        session.query(Instrument)
        .filter(
            Instrument.name == spec.name,
            Instrument.instrument_type == opt_type,
            Instrument.exchange == spec.exchange,
            Instrument.expiry == expiry,
        )
        .all()
    )
    if not candidates:
        return None
    if opt_type == "CE":
        itm = [c for c in candidates if float(c.strike or 0) < F]
    else:
        itm = [c for c in candidates if float(c.strike or 0) > F]
    if not itm:
        return None
    return min(itm, key=lambda c: abs(float(c.strike or 0) - F))



def _matches_underlying(tradingsymbol: str, name: str) -> bool:
    """Exact-underlying test for a Kite tradingsymbol.

    A plain substring/prefix test is a landmine here: "CRUDEOIL" is a prefix of
    "CRUDEOILM25JUL5900CE", so a CRUDEOIL spec would silently swallow every
    CRUDEOILM leg and hedge the wrong book. The expiry digits always follow the
    underlying name, so requiring a digit next disambiguates the pair.
    """
    if not tradingsymbol.startswith(name):
        return False
    rest = tradingsymbol[len(name):]
    return bool(rest) and rest[0].isdigit()



def process_underlying(
    spec: HedgeSpec,
    settings: Any,
    session_factory: Any,
    kite: Any,
    positions: list,
    now: datetime,
    all_state: dict,
    allow_orders: bool = True,
) -> str:
    """Evaluate (and possibly hedge) one underlying.

    Returns "HEDGED", "DEFERRED" (wanted to hedge but another underlying had
    the slot) or "IDLE". Every tick's inputs and outcome go to the Guardian
    shadow (app/guardian/band.py) as `<slug>_band`.
    """
    from app import guardian
    trace: dict = {"outcome": "exception"}
    _tok = guardian.begin(band_book(spec), trace)
    try:
        return _process_traced(spec, settings, session_factory, kite, positions, now,
                               all_state, allow_orders, trace)
    except guardian.GuardianVeto:
        trace["outcome"] = "vetoed"
        return "IDLE"
    finally:
        guardian.end(_tok)
        guardian.shadow(band_book(spec), trace, settings)


def band_book(spec: HedgeSpec) -> str:
    """Guardian book name: `ng_band`, `crudeoilm_band` (that slug already ends in it)."""
    return spec.slug if spec.slug.endswith("_band") else f"{spec.slug}_band"


def _process_traced(spec: HedgeSpec, settings: Any, session_factory: Any, kite: Any,
                    positions: list, now: datetime, all_state: dict, allow_orders: bool,
                    trace: dict) -> str:
    from app import feed_health
    from app.config import IST
    from app.expiry_resolver import resolve_underlying_future
    from app.greeks import compute_delta
    from app.orders import throttled_quote_call
    from app.storage import ClosedTrade, Instrument, Order, Position

    hedge_state = _spec_state(all_state, spec)
    hedge_state["carryover"] = False   # consumed by being run
    all_state[spec.state_key] = hedge_state
    trace.update(now=now, allow_orders=allow_orders)

    ng_legs = [
        p for p in positions
        if p.get("exchange") == spec.exchange
        and p.get("quantity", 0) != 0
        and _matches_underlying(p.get("tradingsymbol") or "", spec.name)
        and ((p["tradingsymbol"]).endswith("CE") or (p["tradingsymbol"]).endswith("PE"))
    ]
    # Futures legs are included in delta sum (δ=+1 per unit) but never hedged into.
    ng_futures = [
        p for p in positions
        if p.get("exchange") == spec.exchange
        and p.get("quantity", 0) != 0
        and _matches_underlying(p.get("tradingsymbol") or "", spec.name)
        and (p["tradingsymbol"]).endswith("FUT")
    ]
    trace.update(legs=len(ng_legs) + len(ng_futures), opts=len(ng_legs))
    if not ng_legs and not ng_futures:
        log.debug("%s no open legs — nothing to hedge", spec.prefix)
        trace["outcome"] = "no_legs"
        return "IDLE"

    with session_factory() as session:
        # Resolve options expiry from any leg's instrument row.
        # If only futures are open (no options), there's no delta drift to chase.
        if not ng_legs:
            log.debug("%s only futures positions (no options) — nothing to rebalance", spec.prefix)
            trace["outcome"] = "no_options"
            return "IDLE"
        sample = session.query(Instrument).filter_by(
            tradingsymbol=ng_legs[0]["tradingsymbol"]
        ).first()
        if sample is None or sample.expiry is None:
            log.warning("%s no instrument row for %s — skipping", spec.prefix, ng_legs[0]["tradingsymbol"])
            trace["outcome"] = "no_instrument"
            return "IDLE"
        opt_expiry = sample.expiry

        # F must come from the future these options settle into, not the
        # nearest one — see resolve_underlying_future.
        futures = resolve_underlying_future(
            session, spec.name, spec.exchange, opt_expiry
        )
        if futures is None:
            log.warning("%s no futures instrument — skipping", spec.prefix)
            trace["outcome"] = "no_future"
            return "IDLE"
        fut_full = f"{spec.exchange}:{futures.tradingsymbol}"
        from app import tick_trigger
        tick_trigger.watch(spec.name, getattr(futures, "instrument_token", None),
                           futures.tradingsymbol)

        # Batch-fetch LTPs (1 call: futures + all option legs)
        leg_fulls = [f"{spec.exchange}:{p['tradingsymbol']}" for p in ng_legs]
        try:
            ltp_resp = throttled_quote_call(kite.quote, [fut_full] + leg_fulls)
        except Exception as exc:
            log.warning("%s kite.quote() failed: %s", spec.prefix, exc)
            trace["outcome"] = "quote_failed"
            return "IDLE"

        # δ computed off a stale F is δ at a price that no longer exists, and
        # the ladder would trade against it.
        feed = feed_health.assess(
            settings, ltp_resp.get(fut_full) or {}, hedge_state, now, spec.prefix
        )
        trace["feed_live"] = feed.live
        if not feed.live:
            trace["outcome"] = "feed_dead"
            return "IDLE"
        F = feed.F

        # Time to expiry: MCX session closes at SESSION_CLOSE_MCX IST
        exp_h, exp_m = (int(x) for x in settings.SESSION_CLOSE_MCX.split(":"))
        expiry_dt = datetime.combine(opt_expiry, dtime(exp_h, exp_m), tzinfo=IST)
        T = (expiry_dt - now).total_seconds() / 31_557_600.0
        min_t = float(getattr(settings, "NG_HEDGE_MIN_T_YEARS", 1.0 / 365))
        trace.update(T=T, min_t=min_t)
        if T <= min_t:
            log.info(
                "%s T=%.4fy (<%.4fy min) — skipping hedge near expiry",
                spec.prefix, T, min_t,
            )
            trace["outcome"] = "near_expiry"
            return "IDLE"

        lot_mult = spec.lot_units
        per_leg: list[tuple[str, Any, int, float, float]] = []  # (sym, inst, qty, delta_per_unit, pos_delta)
        total_delta = 0.0

        # Add futures legs first (δ=+1 per unit). Never hedged into, only counted.
        futures_delta = 0.0
        for fp in ng_futures:
            f_delta = fp["quantity"] * 1.0 * lot_mult
            futures_delta += f_delta
            log.info(
                "%s futures leg: %s qty=%+d → δ=%+.1f",
                spec.prefix, fp["tradingsymbol"], fp["quantity"], f_delta,
            )
        total_delta += futures_delta

        if spec.mini_name and spec.mini_units:
            for fp in positions:
                sym_ = fp.get("tradingsymbol") or ""
                if (fp.get("exchange") == spec.exchange and fp.get("quantity", 0) != 0
                        and _matches_underlying(sym_, spec.mini_name) and sym_.endswith("FUT")):
                    m_delta = fp["quantity"] * 1.0 * spec.mini_units
                    total_delta += m_delta
                    log.info("%s mini futures leg: %s qty=%+d → δ=%+.1f",
                             spec.prefix, sym_, fp["quantity"], m_delta)

        solved_ivs: list[tuple[float, float]] = []      # (strike, iv) of legs that solved
        unsolved: list[tuple[dict, Any, str]] = []        # (position, instrument, reason)
        for p in ng_legs:
            sym = p["tradingsymbol"]
            inst = session.query(Instrument).filter_by(tradingsymbol=sym).first()
            if inst is None:
                log.warning("%s no instrument for %s — skip leg", spec.prefix, sym)
                continue
            opt_ltp = ltp_resp.get(f"{spec.exchange}:{sym}", {}).get("last_price")
            if not opt_ltp or opt_ltp <= 0:
                log.warning("%s LTP missing for %s — skip leg", spec.prefix, sym)
                continue
            res = compute_delta(inst, float(opt_ltp), F, T)
            if res.delta is None:
                unsolved.append((p, inst, res.rejection_reason or "no delta"))
                continue
            if res.iv:
                solved_ivs.append((float(inst.strike or 0), float(res.iv)))
            pos_delta = p["quantity"] * res.delta * lot_mult
            total_delta += pos_delta
            per_leg.append((sym, inst, p["quantity"], res.delta, pos_delta))

        # Legs whose own IV didn't solve: never drop them — borrow IV from the
        # nearest solved strikes (book legs first, else a nearby-strike quote).
        if unsolved:
            from app.greeks import delta_b76
            r_ = float(settings.RISK_FREE_RATE)
            chain_ivs: list[tuple[float, float]] | None = None
            for p, inst, reason in unsolved:
                sym = p["tradingsymbol"]
                K = float(inst.strike or 0)
                flag = "c" if inst.instrument_type == "CE" else "p"
                iv = _interp_iv(K, F, solved_ivs)
                src = "book legs"
                if iv is None:
                    if chain_ivs is None:
                        chain_ivs = _nearby_chain_ivs(session, kite, spec, opt_expiry, K, F, T, r_,
                                                      exclude={x[0]["tradingsymbol"] for x in unsolved})
                    iv = _interp_iv(K, F, chain_ivs)
                    src = "nearby strikes"
                d_unit = delta_b76(F, K, T, r_, iv, flag) if iv else None
                if d_unit is None:
                    itm = (flag == "c" and F > K) or (flag == "p" and F < K)
                    d_unit = (0.95 if flag == "c" else -0.95) if itm else 0.0
                    src, iv = "moneyness only", None
                pos_delta = p["quantity"] * d_unit * lot_mult
                total_delta += pos_delta
                per_leg.append((sym, inst, p["quantity"], d_unit, pos_delta))
                log.warning(
                    "%s [δ-FALLBACK] %s IV unsolvable (%s) — δ from %s%s: δ_unit=%+.3f → %+.1f",
                    spec.prefix, sym, reason, src, f" IV {iv:.1%}" if iv else "", d_unit, pos_delta,
                )
                today_s = now.date().isoformat()
                if _FALLBACK_TG_SENT.get(sym) != today_s and abs(pos_delta) >= 5:
                    _FALLBACK_TG_SENT[sym] = today_s
                    _telegram_notify(settings, (
                        f"{spec.prefix} δ estimated for {sym}: its own price wouldn't give an IV "
                        f"({reason}), so δ was taken from {src}{f' (IV {iv:.1%})' if iv else ''}: "
                        f"{pos_delta:+.1f} units in the net δ."))

        if not per_leg:
            log.warning("%s no leg deltas computed — skipping", spec.prefix)
            trace["outcome"] = "no_priced_legs"
            return "IDLE"

        # ── Band: base (ADX regime) x book size x δ direction x escalation ───
        n_lots = sum(abs(int(p["quantity"])) for p in ng_legs)
        history = hedge_state.get("delta_history", [])
        vel_samples = spec.velocity_samples

        # Classify against history *before* appending this tick's sample, read
        # at the scheduled cadence so wake runs can't shrink the window.
        spacing_s = _SPACING_FRACTION * spec.interval_min * 60.0
        trend = _delta_trend(history, total_delta, vel_samples, spacing_s, now)
        velocity_confirms = _delta_velocity_confirms(
            history, total_delta, vel_samples, spacing_s, now)

        history.append({"at": now.isoformat(), "delta": round(total_delta, 1)})
        cutoff = now - _DELTA_HISTORY_KEEP
        kept = []
        for h in history:
            try:
                if datetime.fromisoformat(h["at"]) >= cutoff:
                    kept.append(h)
            except (KeyError, TypeError, ValueError):
                pass
        hedge_state["delta_history"] = kept[-max(_DELTA_HISTORY_MAX, 120):]

        _raw_base, _base_src = _notional_band_base(spec, F, settings)
        _adx_mult, _adx_val, _adx_regime = _adx_regime_mult(kite, futures, spec)
        base_band = _raw_base * _adx_mult
        threshold, _band_parts = _compute_band(
            base_band, n_lots, trend, int(hedge_state.get("hedges_today", 0)), settings, spec,
            adx_mult=_adx_mult,
        )
        log.info(
            "%s F=%.2f T=%.4fy net δ=%+.1f | band=±%.1f "
            "(base=%.1f[%s ₹%.0f/F x%.2f] x adx=%.2f x size=%.2f[%d lots] "
            "x dir=%.2f[%s] x esc=%.2f[%d done]%s) ADX=%s regime=%s velocity=%s",
            spec.prefix, F, T, total_delta, threshold,
            _raw_base, _base_src, spec.band_notional_inr,
            spec.vol_factor, _adx_mult, _band_parts["size_mult"], n_lots,
            _band_parts["dir_mult"], trend, _band_parts["esc_mult"],
            int(hedge_state.get("hedges_today", 0)),
            (f" WIDEN-CAP x{spec.widen_cap:g}" if _band_parts["widen_capped"] else "")
            + (" CLAMPED" if _band_parts["clamped"] else ""),
            f"{_adx_val:.1f}" if _adx_val is not None else "n/a", _adx_regime,
            "trending" if velocity_confirms else "no",
        )
        # Display-only (/payoff marks where |δ| would breach it); nothing reads it back.
        hedge_state["last_band"] = {
            "units": round(float(threshold), 2), "delta": round(float(total_delta), 2),
            "F": F, "fut": futures.tradingsymbol, "at": now.isoformat(timespec="seconds"),
        }

        trace.update(
            total_delta=total_delta, band=threshold, n_lots=n_lots, trend=trend,
            velocity=velocity_confirms, raw_base=_raw_base, adx_mult=_adx_mult,
            hedges_today=int(hedge_state.get("hedges_today", 0)),
            last_hedge_at=hedge_state.get("last_hedge_at"),
            p={
                "ref_lots": spec.ref_lots, "band_min": spec.band_min, "band_max": spec.band_max,
                "widen_cap": spec.widen_cap, "cooldown_min": int(spec.cooldown_min),
                "exponent": getattr(settings, "NG_HEDGE_BAND_EXPONENT", None),
                "adverse": getattr(settings, "NG_HEDGE_ADVERSE_MULT", None),
                "favourable": getattr(settings, "NG_HEDGE_FAVOURABLE_MULT", None),
                "escalation": getattr(settings, "NG_HEDGE_ESCALATION_PCT", None),
                "freeze_min": getattr(settings, "NG_HEDGE_FREEZE_BEFORE_MIN", 0),
                "squareoff": getattr(settings, "STRADDLE_SQUAREOFF_TIME", None),
                "freeze_bypass": getattr(settings, "NG_HEDGE_FREEZE_BYPASS_MULT", None),
                "cooldown_bypass": getattr(settings, "NG_HEDGE_COOLDOWN_BYPASS_MULT", None),
                "reversion_skip": bool(getattr(settings, "NG_HEDGE_REVERSION_SKIP", False)),
                "reversion_override": getattr(settings, "NG_HEDGE_REVERSION_OVERRIDE_MULT", None),
                "pre_pct": _PRE_HEDGE_DELTA_PCT, "both_pct": _PRE_HEDGE_BOTH_PCT,
                "imb_thresh": _PRE_HEDGE_IMBALANCE_THRESH, "roll": spec.roll is not None,
            },
        )

        # ── Circuit breakers ─────────────────────────────────────────────────
        # Freeze near the squareoff: paying a round-trip spread on delta that
        # gets flattened in a few minutes is pure cost.
        freeze_min = int(settings.NG_HEDGE_FREEZE_BEFORE_MIN)
        if freeze_min > 0 and settings.STRADDLE_SQUAREOFF_TIME:
            try:
                sq_h, sq_m = (int(x) for x in settings.STRADDLE_SQUAREOFF_TIME.split(":"))
                freeze_from = (
                    datetime.combine(now.date(), dtime(sq_h, sq_m), tzinfo=IST)
                    - timedelta(minutes=freeze_min)
                )
                if now >= freeze_from and abs(total_delta) <= (
                    float(settings.NG_HEDGE_FREEZE_BYPASS_MULT) * threshold
                ):
                    log.info(
                        "%s [FREEZE] within %d min of squareoff %s — holding (δ=%+.0f, band=±%.0f)",
                        spec.prefix, freeze_min, settings.STRADDLE_SQUAREOFF_TIME,
                        total_delta, threshold,
                    )
                    trace["outcome"] = "freeze"
                    return "IDLE"
            except ValueError:
                log.warning("%s [FREEZE] bad STRADDLE_SQUAREOFF_TIME=%r — skipping freeze check",
                            spec.prefix, settings.STRADDLE_SQUAREOFF_TIME)

        # Vega first: an IV episode buys back shorts before δ is looked at, and
        # while one is open the band below must not SELL options.
        episode_live = False
        if spec.vega_guard:
            from app import vega_guard
            vg_result, episode_live = vega_guard.on_tick(
                spec=spec, settings=settings, session=session, kite=kite,
                quotes=ltp_resp, per_leg=per_leg, F=F, T=T, opt_expiry=opt_expiry,
                total_delta=total_delta, band=threshold, now=now,
                allow_orders=allow_orders,
            )
            trace.update(vega_result=vg_result, episode_live=episode_live)
            if vg_result == "HEDGED":
                hedge_state["last_hedge_at"] = now.isoformat()
                _save_hedge_state(settings, all_state)
                trace["outcome"] = "vega_hedged"
                return "HEDGED"
            if vg_result == "DEFERRED":
                hedge_state["carryover"] = True
                trace["outcome"] = "vega_deferred"
                return "DEFERRED"

        # Cooldown: one rebalance, then let the move develop before reassessing.
        cooldown_min = int(spec.cooldown_min)
        last_hedge_at = hedge_state.get("last_hedge_at")
        if cooldown_min > 0 and last_hedge_at:
            try:
                since = (now - datetime.fromisoformat(last_hedge_at)).total_seconds() / 60.0
            except (ValueError, TypeError):
                log.warning("%s [COOLDOWN] unparseable last_hedge_at=%r — ignoring",
                            spec.prefix, last_hedge_at)
                since = None
            if since is not None and since < cooldown_min and abs(total_delta) <= (
                float(settings.NG_HEDGE_COOLDOWN_BYPASS_MULT) * threshold
            ):
                log.info(
                    "%s [COOLDOWN] last hedge %.1f min ago (< %d) — holding (δ=%+.0f, band=±%.0f)",
                    spec.prefix, since, cooldown_min, total_delta, threshold,
                )
                trace["outcome"] = "cooldown"
                return "IDLE"

        # Opt-in reversion skip: don't trade into a move that is already fading.
        # Off by default — NG_HEDGE_FAVOURABLE_MULT already widens the band on
        # the reverting side, which handles most of these without a hard skip.
        if (
            getattr(settings, "NG_HEDGE_REVERSION_SKIP", False)
            and trend == "CONTRACTING"
            and abs(total_delta) <= float(settings.NG_HEDGE_REVERSION_OVERRIDE_MULT) * threshold
        ):
            log.info(
                "%s [REVERSION] |δ| shrinking on its own — holding (δ=%+.0f, band=±%.0f)",
                spec.prefix, total_delta, threshold,
            )
            trace["outcome"] = "reversion"
            return "IDLE"

        # Pre-hedge: act before a full breach when the drift is confirmed as
        # directional. Two votes — order-book imbalance and δ velocity. Velocity
        # is the faster of the two; ADX on 10-min candles lags a trend leg by
        # ~30 min, which is most of the move on a clean run.
        effective_threshold = threshold
        if abs(total_delta) > _PRE_HEDGE_DELTA_PCT * threshold:
            imbalance = _get_futures_imbalance(kite, fut_full)
            trace["imbalance"] = imbalance
            # Long δ → need to sell CE: bad if bids dominating (price rising)
            # Short δ → need to sell PE: bad if asks dominating (price falling)
            imbalance_confirms = imbalance is not None and (
                (total_delta > 0 and imbalance > _PRE_HEDGE_IMBALANCE_THRESH) or
                (total_delta < 0 and imbalance < -_PRE_HEDGE_IMBALANCE_THRESH)
            )
            votes = [
                name for name, ok in
                (("imbalance", imbalance_confirms), ("velocity", velocity_confirms))
                if ok
            ]
            if votes:
                pct = _PRE_HEDGE_BOTH_PCT if len(votes) == 2 else _PRE_HEDGE_DELTA_PCT
                effective_threshold = pct * threshold
                log.info(
                    "%s [PRE-HEDGE] %s confirm continued drift — "
                    "eff.band %.0f→%.0f mmBtu (δ=%+.0f)",
                    spec.prefix, "+".join(votes), threshold, effective_threshold, total_delta,
                )
                _imb_str = f"{imbalance:+.3f}" if imbalance is not None else "n/a"
                _telegram_notify(
                    settings,
                    f"{spec.name} δ pre-hedge triggered ({'+'.join(votes)})\n"
                    f"  imbalance: {_imb_str}\n"
                    f"  net δ: {total_delta:+.0f} mmBtu "
                    f"({abs(total_delta) / threshold * 100:.0f}% of band)\n"
                    f"  acting early at eff.band={effective_threshold:.0f}",
                )
            else:
                log.info(
                    "%s [PRE-HEDGE] imbalance=%s velocity=no — no directional bias, holding (δ=%+.0f)",
                    spec.prefix,
                    f"{imbalance:+.3f}" if imbalance is not None else "n/a",
                    total_delta,
                )

        if abs(total_delta) <= effective_threshold:
            trace["outcome"] = "inside_band"
            return "IDLE"

        # Single-hedge-per-tick arbitration: another underlying already placed
        # orders this wake-up. Flag for a forced run next minute rather than
        # waiting out this spec's full cadence.
        if not allow_orders:
            hedge_state["carryover"] = True
            log.info(
                "%s [DEFERRED] breach (δ=%+.0f, band=±%.0f) but another underlying "
                "took this tick's hedge slot — will re-run next minute",
                spec.prefix, total_delta, threshold,
            )
            trace["outcome"] = "deferred"
            return "DEFERRED"

        if episode_live:
            from app import vega_guard
            res = vega_guard.long_only_rebalance(
                spec=spec, settings=settings, session=session, kite=kite,
                quotes=ltp_resp, per_leg=per_leg, F=F, T=T, opt_expiry=opt_expiry,
                total_delta=total_delta, band=threshold, now=now,
            )
            if res == "HEDGED":
                hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
                hedge_state["last_hedge_at"] = now.isoformat()
                _save_hedge_state(settings, all_state)
            trace["outcome"] = "vega_rebalance"
            return res

        # First rung: roll deep-ITM losing shorts instead of adding new ones.
        if spec.roll is not None:
            from app import itm_roll
            rr = itm_roll.try_roll(
                kite=kite, session=session, settings=settings, cfg=spec.roll,
                underlying=spec.name, exchange=spec.exchange, opt_expiry=opt_expiry,
                F=F, T=T, lot_units=lot_mult, total_delta=total_delta,
                tol=float(settings.NG_HEDGE_RESIDUAL_RATIO) * threshold,
                legs=itm_roll.legs_from(per_leg, ltp_resp, spec.exchange),
                prefix=spec.prefix, now=now,
            )
            if rr is not None and rr.dry_run:
                trace["outcome"] = "roll_dry_run"
                return "IDLE"
            if rr is not None and rr.ok:
                hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
                hedge_state["last_hedge_at"] = now.isoformat()
                _save_hedge_state(settings, all_state)
                trace["outcome"] = "hedged:roll"
                return "HEDGED"
            # None (nothing deep ITM) or every buy-back failed → normal ladder.

        # Pick deficit side: positive δ → sell CE; negative δ → sell PE
        side = "CE" if total_delta > 0 else "PE"
        candidates = [x for x in per_leg if x[0].endswith(side)]
        if not candidates:
            log.warning("%s no existing %s legs to add to — skipping (|δ|=%.0f)",
                        spec.prefix, side, abs(total_delta))
            trace["outcome"] = "no_side_legs"
            return "IDLE"
        # Nearest-ATM existing leg (smallest |strike − F|)
        candidates.sort(key=lambda x: abs(float(x[1].strike) - F))
        chosen_sym, chosen_inst, _, chosen_delta_unit, _ = candidates[0]
        chosen_strike_dist = abs(float(chosen_inst.strike) - F)

        # ITM tilt: prefer an ITM strike to leave residual delta aligned with trend.
        # PE hedge fires when NG is rising (delta too negative) → ITM PE (strike > F)
        #   → higher δ per lot → 1 lot sell overshoots neutral → residual positive Δ ✓
        # CE hedge fires when NG is falling (delta too positive) → ITM CE (strike < F)
        #   → higher δ per lot → 1 lot sell overshoots neutral → residual negative Δ ✓
        # Only applies when nearest existing leg is OTM; skip if already ITM.
        _hedge_switch_note = ""
        existing_is_itm = (
            (side == "PE" and float(chosen_inst.strike or 0) > F) or
            (side == "CE" and float(chosen_inst.strike or 0) < F)
        )
        _corridor_switched = existing_is_itm  # treat existing ITM as already optimal

        if not existing_is_itm:
            itm_inst = _pick_itm_strike(session, opt_expiry, side, F, spec)
            if itm_inst is not None:
                try:
                    itm_ltp = float(
                        kite.ltp([f"{spec.exchange}:{itm_inst.tradingsymbol}"])
                        .get(f"{spec.exchange}:{itm_inst.tradingsymbol}", {})
                        .get("last_price") or 0
                    )
                except Exception as exc:
                    log.warning("%s [ITM-TILT] LTP fetch for %s failed: %s",
                                spec.prefix, itm_inst.tradingsymbol, exc)
                    itm_ltp = 0.0
                if itm_ltp > 0:
                    itm_res = compute_delta(itm_inst, itm_ltp, F, T)
                    if itm_res.delta is not None:
                        itm_dist = abs(float(itm_inst.strike or 0) - F)
                        log.info(
                            "%s [ITM-TILT] existing %s is OTM → switching to ITM %s "
                            "(strike=%.0f, %.1f pts %s F, δ_unit=%+.4f)",
                            spec.prefix, chosen_sym, itm_inst.tradingsymbol,
                            float(itm_inst.strike or 0), itm_dist,
                            "above" if side == "PE" else "below", itm_res.delta,
                        )
                        chosen_sym = itm_inst.tradingsymbol
                        chosen_inst = itm_inst
                        chosen_delta_unit = itm_res.delta
                        chosen_strike_dist = itm_dist
                        _corridor_switched = True
                        _hedge_switch_note = (
                            f"\n  [ITM-tilt] {chosen_sym} "
                            f"({'above' if side=='PE' else 'below'} F by {itm_dist:.1f}pts)"
                        )
                    else:
                        log.warning("%s [ITM-TILT] delta failed for %s — using existing %s",
                                    spec.prefix, itm_inst.tradingsymbol, chosen_sym)
                else:
                    log.warning("%s [ITM-TILT] no LTP for %s — using existing %s",
                                spec.prefix, itm_inst.tradingsymbol, chosen_sym)
            else:
                log.debug("%s [ITM-TILT] no ITM %s instrument found — using existing %s",
                          spec.prefix, side, chosen_sym)

        # ATM corridor check: if the nearest existing leg is >_ATM_CORRIDOR_PTS
        # from F, open a fresh ATM position instead of piling onto the OTM leg.
        if not _corridor_switched and chosen_strike_dist > _ATM_CORRIDOR_PTS:
            atm_inst = _pick_atm_strike(session, opt_expiry, side, F, spec)
            if atm_inst is not None and atm_inst.tradingsymbol != chosen_sym:
                atm_dist = abs(float(atm_inst.strike) - F)
                try:
                    atm_ltp_resp = kite.ltp([f"{spec.exchange}:{atm_inst.tradingsymbol}"])
                    atm_ltp = float(
                        atm_ltp_resp.get(f"{spec.exchange}:{atm_inst.tradingsymbol}", {}).get("last_price") or 0
                    )
                except Exception as exc:
                    atm_ltp = 0.0
                    log.warning("%s [CORRIDOR] LTP fetch for %s failed: %s",
                                spec.prefix, atm_inst.tradingsymbol, exc)
                if atm_ltp > 0:
                    atm_res = compute_delta(atm_inst, atm_ltp, F, T)
                    if atm_res.delta is not None:
                        log.info(
                            "%s [CORRIDOR] nearest existing %s is %.1f pts from F=%.2f "
                            "(>%.0f corridor) → switching to fresh ATM %s (%.1f pts away, δ_unit=%+.4f)",
                            spec.prefix, chosen_sym, chosen_strike_dist, F,
                            _ATM_CORRIDOR_PTS, atm_inst.tradingsymbol, atm_dist, atm_res.delta,
                        )
                        chosen_sym = atm_inst.tradingsymbol
                        chosen_inst = atm_inst
                        chosen_delta_unit = atm_res.delta
                        _corridor_switched = True
                    else:
                        log.warning("%s [CORRIDOR] delta failed for ATM %s — using existing %s",
                                    spec.prefix, atm_inst.tradingsymbol, chosen_sym)
                else:
                    log.warning("%s [CORRIDOR] no LTP for ATM %s — using existing %s",
                                spec.prefix, atm_inst.tradingsymbol, chosen_sym)
            else:
                log.debug("%s [CORRIDOR] ATM query returned same strike or None — using %s",
                          spec.prefix, chosen_sym)
        else:
            log.debug("%s [CORRIDOR] nearest existing %s is %.1f pts from F — within corridor",
                      spec.prefix, chosen_sym, chosen_strike_dist)

        # Delta-efficiency check: even within the corridor, if the chosen leg's
        # |δ| < _MIN_HEDGE_DELTA it's too OTM — switch to fresh ATM for better
        # delta-per-lot and theta. Skipped if corridor already switched target.
        if not _corridor_switched and abs(chosen_delta_unit) < _MIN_HEDGE_DELTA:
            atm_inst = _pick_atm_strike(session, opt_expiry, side, F, spec)
            if atm_inst is not None and atm_inst.tradingsymbol != chosen_sym:
                try:
                    atm_ltp_resp = kite.ltp([f"{spec.exchange}:{atm_inst.tradingsymbol}"])
                    atm_ltp = float(
                        atm_ltp_resp.get(f"{spec.exchange}:{atm_inst.tradingsymbol}", {}).get("last_price") or 0
                    )
                except Exception as exc:
                    atm_ltp = 0.0
                    log.warning("%s [DELTA-EFF] LTP fetch for %s failed: %s",
                                spec.prefix, atm_inst.tradingsymbol, exc)
                if atm_ltp > 0:
                    atm_res = compute_delta(atm_inst, atm_ltp, F, T)
                    if atm_res.delta is not None:
                        log.info(
                            "%s [DELTA-EFF] existing %s δ=%+.4f < %.2f threshold "
                            "→ switching to fresh ATM %s (δ=%+.4f)",
                            spec.prefix, chosen_sym, chosen_delta_unit, _MIN_HEDGE_DELTA,
                            atm_inst.tradingsymbol, atm_res.delta,
                        )
                        chosen_sym = atm_inst.tradingsymbol
                        chosen_inst = atm_inst
                        chosen_delta_unit = atm_res.delta
                        _corridor_switched = True  # reuse flag for telegram note
                    else:
                        log.warning("%s [DELTA-EFF] delta failed for ATM %s — using existing %s",
                                    spec.prefix, atm_inst.tradingsymbol, chosen_sym)
                else:
                    log.warning("%s [DELTA-EFF] no LTP for ATM %s — using existing %s",
                                spec.prefix, atm_inst.tradingsymbol, chosen_sym)
            else:
                log.debug("%s [DELTA-EFF] ATM same as existing or None — keeping %s",
                          spec.prefix, chosen_sym)

        # Lot sizing: solve for the lots that land |δ| back inside the band in a
        # single order. A fixed 1-2 lots under-hedges a large book, which then
        # re-breaches on the very next tick — one rebalance billed as 3-4 orders.
        residual_target = float(settings.NG_HEDGE_RESIDUAL_RATIO) * threshold
        excess = abs(total_delta) - residual_target
        lots = _lots_for(
            excess, chosen_delta_unit, lot_mult, spec.max_lots_per_tick
        )
        qty = lots * chosen_inst.lot_size  # MCX option lot_size=1 → qty=lots
        log.info(
            "%s sizing: |δ|=%.0f → target residual %.0f (%.2f x band) → excess %.0f "
            "→ %d lot(s) @ δ_unit=%+.4f (cap=%d)",
            spec.prefix, abs(total_delta), residual_target,
            float(settings.NG_HEDGE_RESIDUAL_RATIO), excess, lots, chosen_delta_unit,
            spec.max_lots_per_tick,
        )

        # Projected delta after hedge (SELL adds −1×qty×δ_per_unit×mult)
        added_delta = -qty * chosen_delta_unit * lot_mult
        projected_delta = total_delta + added_delta

        log.info(
            "%s HEDGE: SELL %d lot %s (δ_unit=%+.4f, added=%+.0f) → projected δ=%+.0f",
            spec.prefix, lots, chosen_sym, chosen_delta_unit, added_delta, projected_delta,
        )

        # Place order
        if settings.DRY_RUN:
            log.info("%s DRY_RUN — skipping order; would SELL %d %s", spec.prefix, qty, chosen_sym)
            _telegram_notify(
                settings,
                f"{spec.name} δ-hedge DRY: would SELL {lots} lot {chosen_sym}\n"
                f"  net δ before: {total_delta:+.0f} mmBtu\n"
                f"  net δ after (est): {projected_delta:+.0f} mmBtu",
            )
            trace["outcome"] = "dry_run"
            return "IDLE"

        # Primary attempt: SELL the deficit-side option (earns premium).
        action_desc = f"SELL {lots} lot {chosen_sym}"
        oid, mode = _limit_then_market(kite, chosen_inst, "SELL", qty, settings)
        # Remember *why* the SELL failed: the futures rung must run whenever the
        # SELL was margin-blocked and no later rung hedged, whatever made those
        # rungs fail (2026-11-20: the BUY fallback was refused as a fresh
        # position in an expiring contract, mode became FAILED, and the futures
        # rung — gated on INSUFFICIENT_FUNDS — never ran; δ sat at +2.4k–4.5k
        # against a ±1.9k band for ~47 min).
        sell_margin_blocked = (oid is None and mode == "INSUFFICIENT_FUNDS")
        # MCX blocks BUY-to-open on an option's expiry day ("contract will be
        # devolved into a futures contract"), so that rung can't fill then.
        expiry_day = opt_expiry == now.date()
        final_inst = chosen_inst
        final_side = "SELL"
        final_qty = qty
        final_added = added_delta

        # Fallback 1a: roll deep-OTM same-type leg → fresh ATM sell.
        # Close 1 lot of the deepest OTM leg (|δ| < 0.25) to free margin,
        # then SELL ATM same-type for credit + better delta efficiency.
        # If ATM sell fails after the close, fall through to Fallback 1b.
        # Skip within 7 days of expiry — ATM theta too low to justify the roll.
        if mode == "INSUFFICIENT_FUNDS" and T > 7.0 / 365:
            deep_otm = sorted(
                [x for x in per_leg if x[0].endswith(side) and abs(x[3]) < 0.25 and x[2] < 0],
                key=lambda x: abs(x[3]),  # furthest OTM first (lowest |delta|)
            )
            if deep_otm:
                otm_sym, otm_inst, _, otm_delta_unit, _ = deep_otm[0]
                log.info(
                    "%s [ROLL] margin blocked; closing deep OTM %s "
                    "(δ_unit=%+.4f, dist=%.1f pts) to free margin",
                    spec.prefix, otm_sym, otm_delta_unit, abs(float(otm_inst.strike) - F),
                )
                close_oid, close_mode = _limit_then_market(
                    kite, otm_inst, "BUY", otm_inst.lot_size, settings
                )
                if close_oid is not None:
                    # Update Position row for the closed OTM leg
                    otm_pos = (
                        session.query(Position)
                        .join(Order, Position.order_id == Order.id)
                        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
                        .filter(
                            Position.tradingsymbol == otm_sym,
                            Position.exchange == spec.exchange,
                            ClosedTrade.id == None,  # noqa: E711
                            Order.dry_run == False,  # noqa: E712 — real hedge must not mutate paper rows
                        )
                        .first()
                    )
                    if otm_pos is not None:
                        otm_pos.quantity = otm_pos.quantity + otm_inst.lot_size
                        otm_pos.last_updated_at = now
                        session.commit()
                        log.info("%s [ROLL] OTM Position.id=%d qty→%d",
                                 spec.prefix, otm_pos.id, otm_pos.quantity)
                    # Now sell ATM same-type
                    atm_inst = _pick_atm_strike(session, opt_expiry, side, F, spec)
                    if atm_inst is not None:
                        try:
                            atm_ltp_val = float(
                                kite.ltp([f"{spec.exchange}:{atm_inst.tradingsymbol}"])
                                .get(f"{spec.exchange}:{atm_inst.tradingsymbol}", {})
                                .get("last_price") or 0
                            )
                        except Exception as exc:
                            log.warning("%s [ROLL] LTP for %s failed: %s",
                                        spec.prefix, atm_inst.tradingsymbol, exc)
                            atm_ltp_val = 0.0
                        atm_delta_unit = None
                        if atm_ltp_val > 0:
                            atm_res = compute_delta(atm_inst, atm_ltp_val, F, T)
                            atm_delta_unit = atm_res.delta
                        # Re-solve lots: the ATM leg carries more delta per lot
                        # than the OTM leg the original size was computed on.
                        roll_lots = _lots_for(
                            excess, atm_delta_unit or chosen_delta_unit, lot_mult,
                            spec.max_lots_per_tick,
                        )
                        roll_qty = roll_lots * atm_inst.lot_size
                        roll_oid, roll_mode = _limit_then_market(
                            kite, atm_inst, "SELL", roll_qty, settings
                        )
                        if roll_oid is not None:
                            roll_added = -roll_qty * (atm_delta_unit or chosen_delta_unit) * lot_mult
                            roll_projected = total_delta + roll_added
                            log.info(
                                "%s [ROLL] success: closed %s + sold %s "
                                "(δ_unit=%+.4f, added=%+.0f, proj δ=%+.0f)",
                                spec.prefix, otm_sym, atm_inst.tradingsymbol,
                                atm_delta_unit or chosen_delta_unit, roll_added, roll_projected,
                            )
                            oid = roll_oid
                            mode = roll_mode
                            action_desc = f"ROLL {otm_sym}→SELL {roll_lots}lot {atm_inst.tradingsymbol}"
                            final_inst = atm_inst
                            final_side = "SELL"
                            final_qty = roll_qty
                            final_added = roll_added
                            projected_delta = roll_projected
                        else:
                            log.warning(
                                "%s [ROLL] ATM sell %s failed (%s) — falling through to BUY opposite",
                                spec.prefix, atm_inst.tradingsymbol, roll_mode,
                            )
                    else:
                        log.warning("%s [ROLL] no ATM instrument — falling through to BUY opposite",
                                    spec.prefix)
                else:
                    log.warning("%s [ROLL] OTM close %s failed (%s) — falling through to BUY opposite",
                                spec.prefix, otm_sym, close_mode)

        # Fallback 1b: BUY opposite-type option (cheap — only premium, no margin lock).
        # Fires when: no deep-OTM leg exists, roll close failed, or ATM sell failed.
        # Positive δ over threshold → need negative δ → BUY PE.
        # Negative δ over threshold → need positive δ → BUY CE.
        if mode == "INSUFFICIENT_FUNDS" and expiry_day and spec.exchange == "MCX":
            log.info("%s expiry day — skipping BUY-opposite (Kite blocks fresh option buys in "
                     "a devolving contract); going straight to futures", spec.prefix)
        elif mode == "INSUFFICIENT_FUNDS":
            opp_type = "PE" if total_delta > 0 else "CE"
            opp_inst = _pick_atm_strike(session, opt_expiry, opp_type, F, spec)
            if opp_inst is not None:
                opp_ltp = ltp_resp.get(f"{spec.exchange}:{opp_inst.tradingsymbol}", {}).get("last_price")
                if not opp_ltp:
                    try:
                        opp_ltp = float(
                            kite.ltp([f"{spec.exchange}:{opp_inst.tradingsymbol}"])
                            [f"{spec.exchange}:{opp_inst.tradingsymbol}"]["last_price"]
                        )
                    except Exception:
                        opp_ltp = None
                opp_delta = None
                if opp_ltp and opp_ltp > 0:
                    opp_res = compute_delta(opp_inst, float(opp_ltp), F, T)
                    opp_delta = opp_res.delta
                if opp_delta is None:
                    log.warning(
                        "%s fallback BUY %s: delta unsolvable — trying futures",
                        spec.prefix, opp_inst.tradingsymbol,
                    )
                else:
                    # BUY adds +qty × δ_per_unit × mult. δ_PE is negative → reduces +total;
                    # δ_CE is positive → reduces (less-negative) total.
                    opp_lots = _lots_for(
                        excess, opp_delta, lot_mult, spec.max_lots_per_tick
                    )
                    opp_qty = opp_lots * opp_inst.lot_size
                    opp_added = opp_qty * opp_delta * lot_mult
                    opp_projected = total_delta + opp_added
                    log.info(
                        "%s margin-blocked SELL → fallback: BUY %d lot %s (δ_unit=%+.4f, added=%+.0f) → projected δ=%+.0f",
                        spec.prefix, opp_lots, opp_inst.tradingsymbol, opp_delta, opp_added, opp_projected,
                    )
                    oid, mode = _limit_then_market(kite, opp_inst, "BUY", opp_qty, settings)
                    if oid is not None:
                        action_desc = f"BUY {opp_lots} lot {opp_inst.tradingsymbol}"
                        final_inst = opp_inst
                        final_side = "BUY"
                        final_qty = opp_qty
                        final_added = opp_added
                        projected_delta = opp_projected

        # Fallback 2: hedge with the futures contract the options settle into
        # (still needs margin but a single lot may fit if the SELL-option call
        # was blocked due to the 2-lot size, or you've just freed margin
        # elsewhere). Using a different month would leave the basis unhedged.
        if oid is None and sell_margin_blocked:
            fut_inst = resolve_underlying_future(
                session, spec.name, spec.exchange, opt_expiry
            )
            if fut_inst is not None:
                # δ > 0 → SELL FUT (adds -lot_mult per lot); δ < 0 → BUY FUT
                fut_side = "SELL" if total_delta > 0 else "BUY"
                # Futures carry δ=1.0/unit — far more per lot than an option, so
                # size them off the excess directly rather than reusing `lots`.
                fut_lots = _lots_for(
                    excess, 1.0, lot_mult, spec.max_lots_per_tick
                )
                fut_qty = fut_lots * fut_inst.lot_size  # NG futures lot_size=1
                fut_added = (-1 if fut_side == "SELL" else 1) * fut_qty * lot_mult
                fut_projected = total_delta + fut_added
                log.info(
                    "%s margin-blocked options → fallback: %s %d lot %s (added=%+.0f) → projected δ=%+.0f",
                    spec.prefix, fut_side, fut_lots, fut_inst.tradingsymbol, fut_added, fut_projected,
                )
                oid, mode = _limit_then_market(kite, fut_inst, fut_side, fut_qty, settings)
                if oid is not None:
                    action_desc = f"{fut_side} {fut_lots} lot {fut_inst.tradingsymbol}"
                    final_inst = fut_inst
                    final_side = fut_side
                    final_qty = fut_qty
                    final_added = fut_added
                    projected_delta = fut_projected
                    if expiry_day:
                        _telegram_notify(settings, (
                            f"{spec.name} hedged with {fut_side} {fut_lots} lot {fut_inst.tradingsymbol} "
                            f"on option-expiry day (option SELL margin-blocked, BUY-to-open not allowed). "
                            f"The options expire tonight but this future does not — it stays open as a "
                            f"directional position; close it after expiry."))

        if oid is None:
            log.error(
                "%s all hedge attempts failed (mode=%s, net δ=%+.0f) — no hedge applied",
                spec.prefix, mode, total_delta,
            )
            _telegram_notify(
                settings,
                f"{spec.name} δ-hedge FAILED on all paths (net δ={total_delta:+.0f} mmBtu)\n"
                f"Tried: SELL → BUY opp → futures. All blocked or rejected. "
                f"Please add margin or hedge manually.",
            )
            trace["outcome"] = "all_failed"
            return "IDLE"

        # Record the hedge: arms the cooldown and widens the band for the rest
        # of the day (each hedge makes the next one a little harder to trigger).
        hedge_state["hedges_today"] = int(hedge_state.get("hedges_today", 0)) + 1
        hedge_state["last_hedge_at"] = now.isoformat()
        _save_hedge_state(settings, all_state)

        # Update existing Position row so 23:20 squareoff closes full broker qty.
        pos = (
            session.query(Position)
            .join(Order, Position.order_id == Order.id)
            .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
            .filter(
                Position.tradingsymbol == final_inst.tradingsymbol,
                Position.exchange == spec.exchange,
                ClosedTrade.id == None,  # noqa: E711
                Order.dry_run == False,  # noqa: E712 — real hedge must not mutate paper rows
            )
            .first()
        )
        if pos is not None:
            old_qty = pos.quantity
            signed_qty = final_qty if final_side == "BUY" else -final_qty
            pos.quantity = old_qty + signed_qty
            pos.last_updated_at = now
            session.commit()
            log.info(
                "%s Position.id=%d qty %d → %d (hedge %s %d)",
                spec.prefix, pos.id, old_qty, pos.quantity, final_side, final_qty,
            )
        else:
            log.warning(
                "%s no open Position row for %s — squareoff may leave %d %s units uncovered",
                spec.prefix, final_inst.tradingsymbol, final_qty, final_side,
            )

        _adx_str = f"ADX={_adx_val:.1f} ({_adx_regime})" if _adx_val is not None else f"regime={_adx_regime}"
        _telegram_notify(
            settings,
            f"{spec.name} δ-hedge: {action_desc} ({mode}){_hedge_switch_note}\n"
            f"  net δ before: {total_delta:+.0f} mmBtu\n"
            f"  net δ after (est): {projected_delta:+.0f} mmBtu\n"
            f"  band: ±{threshold:.0f} mmBtu [{_adx_str}, {n_lots} lots, δ {trend.lower()}]\n"
            f"  hedge #{hedge_state['hedges_today']} today\n"
            f"  order_id: {oid}",
        )
        trace["outcome"] = "hedged:ladder"
        return "HEDGED"



# Historical name — still imported by tests and by app/delta_hedge.py.
_process_underlying = process_underlying
