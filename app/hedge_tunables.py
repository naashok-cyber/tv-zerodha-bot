"""Live-editable rebalance thresholds for every delta-hedge engine.

The problem this solves: retuning a hedge trigger used to mean editing `.env`,
rebuilding the image and restarting the container. Every engine already re-reads
its knobs *inside* the tick (`_build_specs` runs per wake-up; the F-move jobs
read `settings.X` inline), so the only missing piece was somewhere to put a
runtime value. That is `data/state_overrides.json`, which lives on the `./data`
volume and therefore survives a rebuild.

Layout: a registry of `Engine`s, each owning a tuple of `Tunable`s. Everything
downstream is generated from it — the `/control` cards, the POST route, the
reset action. Adding an underlying is one `Engine` entry, not new UI code.

Resolution order for any knob:

    state override (data/state_overrides.json)  →  Settings attr (.env)  →  literal

and the result is **clamped to the registry's [lo, hi]** on the way out. The
clamp is the safety rail: a band of 0 would breach on every tick and drain both
the quote bucket and the margin pool, and a hand-edited overrides file is not a
trusted input.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "Tunable", "Engine", "ENGINES", "get_engine", "engine_slugs",
    "effective", "all_effective", "coerce",
]


@dataclass(frozen=True)
class Tunable:
    """One editable number on one engine.

    `env_attr` is the `Settings` field holding the default. Two engines may
    point at the same one (NG and CRUDEOILM both default their band notional to
    `HEDGE_BAND_NOTIONAL_INR`) — they still get independent override slots, so
    retuning NG no longer drags crude along with it.
    """
    key: str
    label: str
    unit: str            # rendered as the row suffix — units differ per engine
    env_attr: str
    kind: str = "float"  # "float" | "int"
    lo: float = 0.0
    hi: float = 1e9
    step: float = 1.0
    note: str = ""       # optional one-liner under the label

    def coerce(self, raw: Any) -> float | int:
        """Parse + clamp a value into this tunable's domain."""
        val = max(float(self.lo), min(float(self.hi), float(raw)))
        return int(round(val)) if self.kind == "int" else float(val)


@dataclass(frozen=True)
class Engine:
    """One hedge engine's editable surface.

    `slug` namespaces the override keys and forms the POST path, so it must be
    stable — renaming one orphans any saved override. CRUDEOILM deliberately
    appears twice: the band engine and the F-move engine are separate hedgers
    on the same book and are tuned independently.
    """
    slug: str
    title: str
    subtitle: str
    tunables: tuple[Tunable, ...]

    def tunable(self, key: str) -> Tunable | None:
        return next((t for t in self.tunables if t.key == key), None)


# ── The registry ─────────────────────────────────────────────────────────────
# Units are NOT interchangeable across engines: NG is mmBtu, CRUDEOILM barrels,
# SILVERM kg, BANKNIFTY index units, and the F-move triggers are rupees. Every
# row carries its unit so a crude ₹ trigger cannot be typed into an NG band.
#
# The band notional floors at 0 rather than at some sane minimum on purpose: 0 is
# the documented sentinel for "ignore the formula, use the static band base", and
# anything small-but-nonzero is caught downstream by the band floor anyway, so a
# floor here would only break the sentinel.

_BAND_NOTIONAL = Tunable(
    key="band_notional_inr", label="Band notional", unit="&#8377;",
    env_attr="HEDGE_BAND_NOTIONAL_INR", kind="float",
    lo=0, hi=2_000_000, step=1_000,
    note="&#8377; of delta-notional the book may be wrong by; band = this / F &times; vol. 0 = fall back to the static band base",
)

ENGINES: tuple[Engine, ...] = (
    Engine(
        slug="ng",
        title="NATURALGAS &middot; &delta; band",
        subtitle="1-min dispatcher &middot; band = &#8377;notional / F &times; vol &times; ADX &times; size &times; direction",
        tunables=(
            _BAND_NOTIONAL,
            Tunable("vol_factor", "Vol factor", "&times;", "NG_HEDGE_VOL_FACTOR",
                    "float", 0.1, 10.0, 0.01,
                    note="1.0 = the calibration reference"),
            Tunable("band_min", "Band floor", "mmBtu", "NG_HEDGE_BAND_MIN",
                    "float", 10, 100_000, 10,
                    note="keep &le; notional band &times; adverse mult, or the clamp clips it"),
            Tunable("band_max", "Band ceiling", "mmBtu", "NG_HEDGE_BAND_MAX",
                    "float", 10, 1_000_000, 50),
            Tunable("cooldown_min", "Cooldown", "min", "NG_HEDGE_COOLDOWN_MIN",
                    "int", 0, 240, 1),
            Tunable("max_lots_per_tick", "Max lots / hedge", "lots",
                    "NG_HEDGE_MAX_LOTS_PER_TICK", "int", 1, 50, 1),
            Tunable("widen_cap", "Max widening", "&times;", "NG_HEDGE_WIDEN_CAP",
                    "float", 0, 10, 0.05,
                    note="cap on ADX-regime &times; escalation (ADX lags and escalation grows with every hedge, so in a trend the band widened when it should tighten). 0 = no cap"),
        ),
    ),
    Engine(
        slug="ng_roll",
        title="NATURALGAS &middot; deep-ITM roll",
        subtitle="first rung of the band + F-move hedges &middot; buys back losing shorts at |&delta;| &ge; threshold, then SELLs only as many ATM lots as &delta; needs",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "NG_ITM_ROLL_ENABLED",
                    "int", 0, 1, 1,
                    note="0 = off: hedges go straight to SELL &rarr; BUY opposite &rarr; futures"),
            Tunable("itm_delta", "Deep-ITM at |&delta;| &ge;", "", "NG_ITM_ROLL_DELTA",
                    "float", 0.5, 0.95, 0.01),
            Tunable("max_buyback_lots", "Max buy-back / roll", "lots",
                    "NG_ITM_ROLL_MAX_BUYBACK_LOTS", "int", 1, 50, 1),
            Tunable("sell_rolls_per_day", "Rolls/day that may SELL", "rolls",
                    "NG_ITM_ROLL_SELL_ROLLS_PER_DAY", "int", 0, 50, 1,
                    note="after this many, buy-back only; 0 = never sell (pure buy-back)"),
            Tunable("min_days_for_sell", "No SELL inside", "days",
                    "NG_ITM_ROLL_MIN_DAYS_FOR_SELL", "float", 0, 30, 0.5,
                    note="days to expiry; ATM gamma is too large this close"),
            Tunable("max_spread_pct", "Max spread", "% of mid",
                    "NG_ITM_ROLL_MAX_SPREAD_PCT", "float", 0.5, 50, 0.5,
                    note="legs with a wider bid-ask are skipped"),
        ),
    ),
    Engine(
        slug="ng_tick",
        title="NATURALGAS &middot; live-price wake",
        subtitle="watches the NG future&rsquo;s live ticks (no API quota) and runs the band hedge immediately on a fast move (F-move hedge 25 s later), instead of waiting for their next 1&ndash;2 min check",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "NG_TICK_TRIGGER_ENABLED",
                    "int", 0, 1, 1,
                    note="0 = hedges run only on their schedule (band every 2 min, F-move every 1 min)"),
            Tunable("wake_move_inr", "Wake on F move", "&#8377;/mmBtu",
                    "NG_TICK_TRIGGER_WAKE_MOVE_INR", "float", 0.25, 10, 0.25,
                    note="also wakes the instant F crosses the F-move trigger"),
            Tunable("min_gap_sec", "Min gap between wakes", "sec",
                    "NG_TICK_TRIGGER_MIN_GAP_SEC", "int", 5, 120, 1,
                    note="each wake costs ~3 Kite calls; keeps the 1 req/s quote budget safe"),
        ),
    ),
    Engine(
        slug="crudeoilm_tick",
        title="CRUDEOILM &middot; live-price wake",
        subtitle="watches the CRUDEOILM future&rsquo;s live ticks (no API quota) and runs the band hedge, then the F-move hedge 25 s later immediately on a fast move",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "CRUDEOILM_TICK_TRIGGER_ENABLED", "int", 0, 1, 1),
            Tunable("wake_move_inr", "Wake on F move", "&#8377;/bbl",
                    "CRUDEOILM_TICK_TRIGGER_WAKE_MOVE_INR", "float", 5, 500, 5,
                    note="also wakes the instant F crosses the price trigger"),
            Tunable("min_gap_sec", "Min gap between wakes", "sec",
                    "CRUDEOILM_TICK_TRIGGER_MIN_GAP_SEC", "int", 5, 120, 1),
        ),
    ),
    Engine(
        slug="goldm_tick",
        title="GOLDM &middot; live-price wake",
        subtitle="watches the GOLDM future&rsquo;s live ticks (no API quota) and runs the GOLDM hedge immediately on a fast move",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "GOLDM_TICK_TRIGGER_ENABLED", "int", 0, 1, 1),
            Tunable("wake_move_inr", "Wake on F move", "&#8377;/10g",
                    "GOLDM_TICK_TRIGGER_WAKE_MOVE_INR", "float", 25, 2000, 25,
                    note="also wakes the instant F crosses the price trigger"),
            Tunable("min_gap_sec", "Min gap between wakes", "sec",
                    "GOLDM_TICK_TRIGGER_MIN_GAP_SEC", "int", 5, 120, 1),
        ),
    ),
    Engine(
        slug="silverm_tick",
        title="SILVERM &middot; live-price wake",
        subtitle="watches the SILVERM future&rsquo;s live ticks (no API quota) and runs the SILVERM hedge immediately on a fast move",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "SILVERM_TICK_TRIGGER_ENABLED", "int", 0, 1, 1),
            Tunable("wake_move_inr", "Wake on F move", "&#8377;/kg",
                    "SILVERM_TICK_TRIGGER_WAKE_MOVE_INR", "float", 50, 5000, 50,
                    note="also wakes the instant F crosses the price trigger"),
            Tunable("min_gap_sec", "Min gap between wakes", "sec",
                    "SILVERM_TICK_TRIGGER_MIN_GAP_SEC", "int", 5, 120, 1),
        ),
    ),
    Engine(
        slug="ng_fmove",
        title="NATURALGAS &middot; F-move",
        subtitle="1-min &middot; SELLs ATM when F moves from anchor AND |&delta;| is growing",
        tunables=(
            Tunable("trigger_inr", "F-move trigger", "&#8377;/mmBtu",
                    "NG_FMOVE_HEDGE_TRIGGER_INR", "float", 0.5, 200, 0.5),
            Tunable("min_delta_units", "Min |&delta;| to act", "mmBtu",
                    "NG_FMOVE_HEDGE_MIN_DELTA_UNITS", "float", 0, 50_000, 25,
                    note="625 = one ATM lot; below that a single lot overshoots"),
            Tunable("max_lots_per_tick", "Max lots / hedge", "lots",
                    "NG_FMOVE_HEDGE_MAX_LOTS_PER_TICK", "int", 1, 20, 1),
            Tunable("cooldown_min", "Cooldown", "min",
                    "NG_FMOVE_HEDGE_COOLDOWN_MIN", "int", 0, 240, 1),
            Tunable("max_hedges_per_day", "Daily cap", "hedges",
                    "NG_FMOVE_HEDGE_MAX_HEDGES_PER_DAY", "int", 0, 200, 1,
                    note="0 disables the cap"),
        ),
    ),
    Engine(
        slug="ng_vega",
        title="NATURALGAS &middot; vega guard",
        subtitle="rides the NG band tick &middot; cuts short vega in rungs as IV rises above the day&rsquo;s low (fresh every day); never net long vega; ALERT vs LIVE is set in .env",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "NG_VEGA_GUARD_ENABLED",
                    "int", 0, 1, 1,
                    note="0 = off now. 1 = on, in the .env mode (NG_VEGA_GUARD_MODE: ALERT or LIVE)"),
            Tunable("l1_pp", "Rung 1: IV rise", "vol pts", "NG_VEGA_GUARD_L1_PP",
                    "float", 0, 20, 0.25,
                    note="above the day&rsquo;s low, held for the hold time"),
            Tunable("l1_cut", "Rung 1: cut short vega", "%", "NG_VEGA_GUARD_L1_CUT",
                    "float", 0, 100, 5),
            Tunable("l2_pp", "Rung 2: IV rise", "vol pts", "NG_VEGA_GUARD_L2_PP",
                    "float", 0, 20, 0.25, note="0 = no rung 2 (or 3)"),
            Tunable("l2_cut", "Rung 2: cut short vega", "%", "NG_VEGA_GUARD_L2_CUT",
                    "float", 0, 100, 5),
            Tunable("l3_pp", "Rung 3: IV rise", "vol pts", "NG_VEGA_GUARD_L3_PP",
                    "float", 0, 20, 0.25, note="0 = no rung 3"),
            Tunable("l3_cut", "Rung 3: cut short vega", "%", "NG_VEGA_GUARD_L3_CUT",
                    "float", 0, 100, 5),
            Tunable("active_from", "Active from", "HHMM", "NG_VEGA_GUARD_ACTIVE_FROM",
                    "int", 0, 2359, 5,
                    note="IST; episodes start / step up only inside the window"),
            Tunable("active_until", "Active until", "HHMM", "NG_VEGA_GUARD_ACTIVE_UNTIL",
                    "int", 0, 2359, 5),
            Tunable("all_day", "Also during the day", "0/1", "NG_VEGA_GUARD_ALL_DAY",
                    "int", 0, 1, 1,
                    note="1 = active from the session open up to &lsquo;Active until&rsquo;"),
            Tunable("hold_min", "Hold before acting", "min", "NG_VEGA_GUARD_HOLD_MIN",
                    "int", 0, 120, 1,
                    note="a rung must hold this long; filters 5-min IV noise"),
            Tunable("smooth_min", "Day-low smoothing", "min", "NG_VEGA_GUARD_SMOOTH_MIN",
                    "int", 2, 60, 2,
                    note="the day&rsquo;s low is the lowest median over this many minutes, so one bad print can&rsquo;t set it"),
            Tunable("open_skip_min", "Ignore after open", "min", "NG_VEGA_GUARD_OPEN_SKIP_MIN",
                    "int", 0, 60, 1,
                    note="IV from the first minutes of the session is not used for the day&rsquo;s low"),
            Tunable("end_pp", "Episode end", "vol pts", "NG_VEGA_GUARD_END_PP",
                    "float", 0, 5, 0.1,
                    note="episode closes when IV is back within this of its anchor"),
            Tunable("trend_bias", "Trend bias", "&times; band", "NG_VEGA_GUARD_TREND_BIAS",
                    "float", 0, 0.9, 0.05,
                    note="post-hedge &delta; target, toward the F trend"),
            Tunable("max_opt_lots", "Max option lots / step", "lots",
                    "NG_VEGA_GUARD_MAX_OPT_LOTS", "int", 1, 50, 1),
            Tunable("max_mini_lots", "Max mini lots / step", "lots",
                    "NG_VEGA_GUARD_MAX_MINI_LOTS", "int", 0, 50, 1),
        ),
    ),
    Engine(
        slug="crudeoilm_band",
        title="CRUDEOILM &middot; &delta; band",
        subtitle="1-min dispatcher &middot; same formula as NG, independent knobs",
        tunables=(
            _BAND_NOTIONAL,
            Tunable("vol_factor", "Vol factor", "&times;", "CRUDEOILM_HEDGE_VOL_FACTOR",
                    "float", 0.1, 10.0, 0.01,
                    note="1.0 = notional parity, 1.75 = vol parity with NG"),
            Tunable("band_min", "Band floor", "bbl", "CRUDEOILM_HEDGE_BAND_MIN",
                    "float", 1, 10_000, 1),
            Tunable("band_max", "Band ceiling", "bbl", "CRUDEOILM_HEDGE_BAND_MAX",
                    "float", 1, 100_000, 5),
            Tunable("cooldown_min", "Cooldown", "min", "NG_HEDGE_COOLDOWN_MIN",
                    "int", 0, 240, 1),
            Tunable("max_lots_per_tick", "Max lots / hedge", "lots",
                    "NG_HEDGE_MAX_LOTS_PER_TICK", "int", 1, 50, 1),
        ),
    ),
    Engine(
        slug="crudeoilm_fmove",
        title="CRUDEOILM &middot; F-move",
        subtitle="1-min &middot; SELLs ATM when F moves from anchor AND |&delta;| is growing",
        tunables=(
            Tunable("trigger_inr", "F-move trigger", "&#8377;/bbl",
                    "CRUDEOILM_FMOVE_HEDGE_TRIGGER_INR", "float", 5, 5_000, 5),
            Tunable("min_delta_units", "Min |&delta;| to act", "bbl",
                    "CRUDEOILM_FMOVE_HEDGE_MIN_DELTA_UNITS", "float", 0, 1_000, 1,
                    note="below this the anchor advances with no order"),
            Tunable("max_lots_per_tick", "Max lots / hedge", "lots",
                    "CRUDEOILM_FMOVE_HEDGE_MAX_LOTS_PER_TICK", "int", 1, 20, 1),
            Tunable("cooldown_min", "Cooldown", "min",
                    "CRUDEOILM_FMOVE_HEDGE_COOLDOWN_MIN", "int", 0, 240, 1),
            Tunable("max_hedges_per_day", "Daily cap", "hedges",
                    "CRUDEOILM_FMOVE_HEDGE_MAX_HEDGES_PER_DAY", "int", 0, 200, 1,
                    note="0 disables the cap"),
        ),
    ),
    Engine(
        slug="banknifty",
        title="BANKNIFTY &middot; &delta; band",
        subtitle="1-min &middot; NSE hours only &middot; flat band, no notional formula",
        tunables=(
            Tunable("band_units", "&delta; band", "units", "BNF_HEDGE_BAND_UNITS",
                    "float", 1, 10_000, 1,
                    note="NFO positions() reports units, not lots"),
            Tunable("cooldown_min", "Cooldown", "min", "BNF_HEDGE_COOLDOWN_MIN",
                    "int", 0, 240, 1),
            Tunable("max_hedges_per_day", "Daily cap", "hedges",
                    "BNF_HEDGE_MAX_LOTS_PER_DAY", "int", 0, 200, 1),
            Tunable("freeze_before_min", "Freeze before close", "min",
                    "BNF_HEDGE_FREEZE_BEFORE_MIN", "int", 0, 180, 1),
        ),
    ),
    Engine(
        slug="goldm",
        title="GOLDM &middot; F-move",
        subtitle="1-min &middot; SELLs ATM opt on trigger, walks OTM up to 3 strikes",
        tunables=(
            Tunable("trigger_inr", "F-move trigger", "&#8377;",
                    "GOLDM_HEDGE_TRIGGER_INR", "float", 10, 20_000, 10),
            Tunable("min_delta_units", "Min |&delta;| to act", "units",
                    "GOLDM_HEDGE_MIN_DELTA_UNITS", "float", 0, 1_000, 1),
            Tunable("max_lots_per_tick", "Max lots / hedge", "lots",
                    "GOLDM_HEDGE_MAX_LOTS_PER_TICK", "int", 1, 20, 1),
            Tunable("max_hedges_per_day", "Daily cap", "hedges",
                    "GOLDM_HEDGE_MAX_HEDGES_PER_DAY", "int", 0, 200, 1),
            Tunable("cooldown_min", "Cooldown", "min",
                    "GOLDM_HEDGE_COOLDOWN_MIN", "int", 0, 60, 1),
            Tunable("freeze_before_min", "Freeze before close", "min",
                    "GOLDM_HEDGE_FREEZE_BEFORE_MIN", "int", 0, 180, 1),
        ),
    ),
    Engine(
        slug="silverm_fastmove",
        title="SILVERM &middot; Fast-move guard",
        subtitle="10-sec 3-rule ladder &middot; on breach &delta;-neutralize via SELL &rarr; BUY &rarr; FUT (AUTO)",
        tunables=(
            Tunable("t5min_inr", "5-min |&Delta;F|", "&#8377;/kg",
                    "SILVERM_FASTMOVE_5MIN_INR", "float", 200, 20_000, 100),
            Tunable("t10min_inr", "10-min |&Delta;F|", "&#8377;/kg",
                    "SILVERM_FASTMOVE_10MIN_INR", "float", 200, 20_000, 100),
            Tunable("t15min_inr", "15-min |&Delta;F|", "&#8377;/kg",
                    "SILVERM_FASTMOVE_15MIN_INR", "float", 200, 20_000, 100),
            Tunable("residual_kg", "Target residual |&delta;|", "kg",
                    "SILVERM_FASTMOVE_RESIDUAL_KG", "float", 0.1, 20.0, 0.1),
            Tunable("max_lots", "Max lots / fire", "lots",
                    "SILVERM_FASTMOVE_MAX_LOTS", "int", 1, 20, 1),
        ),
    ),
    Engine(
        slug="goldm_fastmove",
        title="GOLDM &middot; Fast-move guard",
        subtitle="10-sec ladder &middot; SHORTs-only squareoff on any rule breach (bidirectional, one-shot/day)",
        tunables=(
            Tunable("t5min_inr", "5-min |&Delta;F|", "&#8377;",
                    "GOLDM_FASTMOVE_5MIN_INR", "float", 100, 10_000, 50),
            Tunable("t10min_inr", "10-min |&Delta;F|", "&#8377;",
                    "GOLDM_FASTMOVE_10MIN_INR", "float", 100, 10_000, 50),
            Tunable("t15min_inr", "15-min |&Delta;F|", "&#8377;",
                    "GOLDM_FASTMOVE_15MIN_INR", "float", 100, 10_000, 50),
            Tunable("hard_inr", "Hard-stop range", "&#8377;",
                    "GOLDM_FASTMOVE_HARD_INR", "float", 100, 20_000, 100,
                    note="max&minus;min of F in the hard-lookback window"),
            Tunable("hard_lookback_min", "Hard-stop lookback", "min",
                    "GOLDM_FASTMOVE_HARD_LOOKBACK_MIN", "int", 5, 120, 1),
        ),
    ),
    Engine(
        slug="silverm",
        title="SILVERM &middot; F-move",
        subtitle="1-min &middot; SELL-first ladder: SELL opt &rarr; BUY opposite &rarr; FUT",
        tunables=(
            Tunable("trigger_inr", "F-move trigger", "&#8377;/kg",
                    "SILVERM_HEDGE_TRIGGER_INR", "float", 50, 50_000, 50),
            Tunable("max_residual_kg", "Target residual |&delta;|", "kg",
                    "SILVERM_HEDGE_MAX_RESIDUAL_KG", "float", 0.1, 50.0, 0.1,
                    note="one ATM short is &asymp;2.5&nbsp;kg &delta; &mdash; below that this band cannot be met"),
            Tunable("max_lots_per_step", "Max lots / hedge", "lots",
                    "SILVERM_HEDGE_MAX_LOTS_PER_STEP", "int", 1, 20, 1),
            Tunable("cooldown_min", "Cooldown", "min", "SILVERM_HEDGE_COOLDOWN_MIN",
                    "int", 0, 240, 1),
            Tunable("max_hedges_per_day", "Daily cap", "hedges",
                    "SILVERM_HEDGE_MAX_HEDGES_PER_DAY", "int", 0, 200, 1),
        ),
    ),
    Engine(
        slug="silverm_roll",
        title="SILVERM &middot; deep-ITM roll",
        subtitle="first rung of the F-move hedge + fast-move guard &middot; buys back losing shorts at |&delta;| &ge; threshold, then SELLs only as many ATM lots as &delta; needs",
        tunables=(
            Tunable("enabled", "Enabled", "1/0", "SILVERM_ITM_ROLL_ENABLED",
                    "int", 0, 1, 1,
                    note="0 = off: hedges go straight to SELL &rarr; BUY opposite &rarr; futures"),
            Tunable("itm_delta", "Deep-ITM at |&delta;| &ge;", "", "SILVERM_ITM_ROLL_DELTA",
                    "float", 0.5, 0.95, 0.01),
            Tunable("max_buyback_lots", "Max buy-back / roll", "lots",
                    "SILVERM_ITM_ROLL_MAX_BUYBACK_LOTS", "int", 1, 20, 1,
                    note="one deep-ITM lot is &asymp;4&ndash;5&nbsp;kg &delta;"),
            Tunable("sell_rolls_per_day", "Rolls/day that may SELL", "rolls",
                    "SILVERM_ITM_ROLL_SELL_ROLLS_PER_DAY", "int", 0, 50, 1,
                    note="after this many, buy-back only; 0 = never sell (pure buy-back)"),
            Tunable("min_days_for_sell", "No SELL inside", "days",
                    "SILVERM_ITM_ROLL_MIN_DAYS_FOR_SELL", "float", 0, 30, 0.5,
                    note="days to expiry of the month the ATM sell would go into"),
            Tunable("max_spread_pct", "Max spread", "% of mid",
                    "SILVERM_ITM_ROLL_MAX_SPREAD_PCT", "float", 0.5, 50, 0.5,
                    note="legs with a wider bid-ask are skipped"),
        ),
    ),
)

_BY_SLUG = {e.slug: e for e in ENGINES}


def get_engine(slug: str) -> Engine | None:
    return _BY_SLUG.get(slug)


def engine_slugs() -> tuple[str, ...]:
    return tuple(e.slug for e in ENGINES)


def coerce(slug: str, key: str, raw: Any) -> float | int | None:
    """Parse + clamp `raw` for one tunable. None if unknown or unparseable."""
    eng = _BY_SLUG.get(slug)
    tun = eng.tunable(key) if eng else None
    if tun is None:
        return None
    try:
        return tun.coerce(raw)
    except (TypeError, ValueError):
        return None


def effective(settings: Any, slug: str, key: str) -> float | int:
    """Current value of one tunable: override if set, else the .env default.

    Call this *inside* the tick, never at scheduler-registration time — that is
    what makes a /control edit apply from the next rebalance.
    """
    from app import state

    eng = _BY_SLUG[slug]
    tun = eng.tunable(key)
    if tun is None:
        raise KeyError(f"{slug} has no tunable {key!r}")
    env_default = getattr(settings, tun.env_attr)
    return tun.coerce(state.get_hedge_tunable(slug, key, env_default))


def all_effective(settings: Any, slug: str) -> dict[str, float | int]:
    """Every tunable for one engine, resolved in one pass.

    The band engines resolve once per tick and thread the result through, so a
    single hedge decision can never be computed from two different generations
    of the config.
    """
    return {t.key: effective(settings, slug, t.key) for t in _BY_SLUG[slug].tunables}


def is_overridden(slug: str, key: str) -> bool:
    from app import state
    return state.get_hedge_tunable(slug, key, None) is not None
