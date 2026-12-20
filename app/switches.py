"""Registry of every live-toggleable switch on /control.

The problem this solves: each switch used to be written three times — a block
of `x_enabled / x_pill / x_label / x_lbl / x_cls` locals in `control_page`, a
near-identical POST handler with its own Telegram line, and a pill in
`_status_strip`. Fifteen switches meant fifteen chances to forget one, and the
NG F-move override spent its whole life missing from `_save_overrides` for
exactly that reason.

Layout mirrors `app/hedge_tunables.py`: a tuple of `Switch`es, everything
downstream generated from it — the Engines rows, the annunciator strip, the
single `POST /api/switch/{key}` route, the Telegram push.

Resolution order for any switch:

    state override (data/state_overrides.json)  →  Settings attr (.env)

`state` is the only writer; this module never touches the file directly.

Two rules the registry enforces that hand-written toggles kept breaking:

* **Every switch reads its live value through `state`, never `settings`.** A
  job that gates on `settings.X` cannot be turned on without a redeploy, which
  is what left the GOLDM and BANKNIFTY hedges without a usable switch.
* **`danger=True` marks a switch whose flip moves money on its own** — the UI
  requires a second confirming tap and the flip pushes a Telegram line. Turning
  a hedge off while its book is open is not a settings change.

`tunables_slug` names the engine in `app/hedge_tunables.py` a switch belongs to,
so the row can carry that engine's thresholds as its own drawer. The two used to
be separate sections of the Engines tab, which listed every hedge twice — once
to say whether it runs, once to say what makes it fire — and left the reader to
match "NATURALGAS δ band" against "NATURALGAS · δ band" by eye.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)

__all__ = [
    "Switch", "SWITCHES", "GROUPS", "GROUP_NOTES", "get_switch", "switch_keys",
    "is_on", "set_on", "all_states", "strip_states", "strip_label",
]


@dataclass(frozen=True)
class Switch:
    """One on/off control.

    `key` is stable: it forms the POST path (`/api/switch/<key>`) and the DOM
    id, so renaming one breaks saved bookmarks and nothing else — the override
    itself is keyed by whatever `getter`/`setter` use.

    `subtitle` is a callable rather than a string because the row must quote
    *live* values (a retuned trigger, the scrips actually recording). A static
    string would keep advertising the default the engine no longer uses.
    """
    key: str
    group: str
    label: str
    getter: Callable[[Any], bool]          # (settings) -> current effective value
    setter: Callable[[bool], None]         # (value) -> None
    subtitle: Callable[[Any], str] = lambda s: ""
    env_attr: str | None = None            # Settings field holding the default
    danger: bool = False                   # money-moving: confirm + Telegram
    telegram_name: str | None = None       # None = no push (read-only features)
    telegram_icon: str = "⚡"          # ⚡ hedges/programs, 🛡 protection
    strip_label: str | None = None         # shown in the annunciator strip
    on_word: str = "ON"
    off_word: str = "OFF"
    conflicts_with: tuple[str, ...] = field(default_factory=tuple)
    on_change: Callable[[bool, Any], None] | None = None
    tunables_slug: str | None = None       # app/hedge_tunables.py engine, if any

    def default(self, settings: Any) -> bool:
        if self.env_attr is None:
            return False
        return bool(getattr(settings, self.env_attr, False))

    def is_on(self, settings: Any) -> bool:
        return bool(self.getter(settings))


# ── Group ordering on the Engines tab ────────────────────────────────────────
GROUPS: tuple[tuple[str, str], ...] = (
    ("programs", "Programs"),
    ("protection", "Protection"),
    ("hedging", "Hedging"),
    ("recording", "Recording"),
)


# Copy shown once under a group's title. Lives here rather than in the page so
# a group and the sentence explaining it cannot drift apart.
GROUP_NOTES: dict[str, str] = {
    "hedging": (
        "Each row's drawer holds that engine's rebalance triggers. Edits apply "
        "from the <b>next rebalance</b> &mdash; no rebuild, no restart. Values "
        "survive a redeploy; Reset drops back to the <code>.env</code> default."
    ),
}


def _lazy_state():
    from app import state
    return state


# ── Subtitle builders ────────────────────────────────────────────────────────
# Each quotes the values its engine actually resolves at tick time. They import
# hedge_tunables lazily because the registry is imported at module scope by
# main.py and must not drag the tunables graph into every import of switches.

def _tun(settings: Any, slug: str) -> dict:
    from app import hedge_tunables
    return hedge_tunables.all_effective(settings, slug)


def _sub_window_straddle(settings: Any) -> str:
    """Generated from WINDOW_STRADDLE_CFG, never typed.

    The hand-written label read "NIFTY×2 BNF×1 CO×5 NG×2" long after CRUDEOILM
    left the config — a label nobody could trust is worse than no label.
    """
    from app.window_straddle import WINDOW_STRADDLE_CFG
    parts = [f"{und}&times;{cfg['qty']}" for und, cfg in WINDOW_STRADDLE_CFG.items()]
    return " &middot; ".join(parts) if parts else "no windows configured"


def _sub_scheduled_straddle(settings: Any) -> str:
    return (
        f"NATURALGAS {settings.NG_STRADDLE_TIME} &times;{settings.NG_STRADDLE_QTY} "
        f"&middot; ADX&lt;{settings.NG_STRADDLE_ADX_THRESHOLD:g} gate "
        f"&middot; squareoff {settings.STRADDLE_SQUAREOFF_TIME}"
    )


def _sub_ema(settings: Any) -> str:
    state = _lazy_state()
    active = state.get_ema_analyzer_underlyings(settings.EMA_ANALYZER_UNDERLYINGS)
    return (
        f"1-min EMA{settings.EMA_ANALYZER_FAST}/{settings.EMA_ANALYZER_SLOW} cross "
        f"&rarr; long CE/PE &middot; &#8377;{settings.EMA_ANALYZER_SL_INR:.0f} SL / "
        f"&#8377;{settings.EMA_ANALYZER_TARGET_INR:.0f} target &middot; "
        f"{', '.join(active) if active else 'no scrips selected'}"
    )


def _sub_partial(settings: Any) -> str:
    return (
        f"books {settings.PARTIAL_BOOK_QTY_PCT * 100:.0f}% of qty at "
        f"{settings.PARTIAL_BOOK_TRIGGER_PCT * 100:.0f}% to target, remainder to breakeven"
    )


def _sub_wings(settings: Any) -> str:
    req = " &middot; required" if settings.STRADDLE_ENTRY_WINGS_REQUIRED else ""
    return (
        f"buys wings {settings.STRADDLE_ENTRY_WING_STEPS} strikes OTM before "
        f"every new short straddle{req}"
    )


def _sub_defense(settings: Any) -> str:
    from app.straddle_defense import effective_mode
    return (
        f"1-min monitor &middot; mode {effective_mode(settings)} &middot; "
        f"drawdown &#8377;{settings.STRADDLE_DEFENSE_DRAWDOWN_TRIGGER:,.0f} + IV rising"
    )


def _slot(job_id: str) -> str:
    """The cron's own slot, read from app.scheduler.CRON_SLOTS.

    Typing these by hand is how a row ends up advertising a second-offset the
    scheduler stopped using. Imported lazily: scheduler pulls in the engines.
    """
    from app.scheduler import cron_cadence

    return cron_cadence(job_id)


def _cadence(interval_min: int, phase_min: int) -> str:
    """How often one band spec is due inside the shared :05 dispatcher tick.

    Both band engines ride ONE cron; each is due when `minute % interval ==
    phase`. Reading the pair off settings keeps the row honest when either is
    retuned.
    """
    if interval_min <= 1:
        return "every min"
    return f"every {interval_min} min (:{phase_min:02d} of each)"


def _sub_ng_band(settings: Any) -> str:
    t = _tun(settings, "ng")
    return (
        f"{_cadence(settings.NG_HEDGE_INTERVAL_MIN, settings.NG_HEDGE_PHASE_MIN)} "
        f"&middot; band {t['band_min']:g}&ndash;{t['band_max']:g} mmBtu "
        f"&middot; cooldown {t['cooldown_min']:g}m &middot; "
        + (f"max widening &times;{float(t['widen_cap']):g}" if float(t['widen_cap']) > 0
           else "no widening cap")
        + " &middot; incl. half-exit and straddle ladder"
    )


def _sub_ng_fmove(settings: Any) -> str:
    t = _tun(settings, "ng_fmove")
    return (
        f"{_slot('ng_fmove_hedge')} &middot; SELL ATM on &plusmn;&#8377;{t['trigger_inr']:.2f}/mmBtu "
        f"F move &middot; min |&delta;| {t['min_delta_units']:g}"
    )


def _sub_crude_band(settings: Any) -> str:
    t = _tun(settings, "crudeoilm_band")
    return (
        f"{_cadence(settings.CRUDEOILM_HEDGE_INTERVAL_MIN, settings.CRUDEOILM_HEDGE_PHASE_MIN)} "
        f"&middot; band {t['band_min']:g}&ndash;{t['band_max']:g} bbl "
        f"&middot; cooldown {t['cooldown_min']:g}m"
    )


def _sub_crude_fmove(settings: Any) -> str:
    t = _tun(settings, "crudeoilm_fmove")
    return (
        f"{_slot('crudeoilm_fmove_hedge')} &middot; SELL ATM on &plusmn;&#8377;{t['trigger_inr']:.0f} F move"
    )


def _sub_silverm(settings: Any) -> str:
    t = _tun(settings, "silverm")
    return (
        f"{_slot('silverm_hedge')} &middot; BUY OTM wing on &plusmn;&#8377;{t['trigger_inr']:.0f}/kg "
        f"F move &middot; residual &le; {t['max_residual_kg']:g}kg"
    )


def _sub_goldm(settings: Any) -> str:
    t = _tun(settings, "goldm")
    state = _lazy_state()
    # Ladder order is the engine's (goldm_delta_hedge._run_traced): T2 is the
    # BUY-option rung, T3 the FUT rung. The VM's hand-written row had them
    # the other way round, so its "T2" button armed the FUT tier.
    t2 = state.is_goldm_hedge_fallback_buyopt_enabled(settings.GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED)
    t3 = state.is_goldm_hedge_fallback_fut_enabled(settings.GOLDM_HEDGE_FALLBACK_FUT_ENABLED)
    return (
        f"{_slot('goldm_delta_hedge')} &middot; T1 SELL ATM option on &plusmn;&#8377;{t['trigger_inr']:.0f}/10g "
        f"F move &middot; min |&delta;| {t['min_delta_units']:g} &middot; "
        f"T2 BUY option {'on' if t2 else 'off'} &middot; T3 FUT {'on' if t3 else 'off'}"
    )


def _sub_bnf(settings: Any) -> str:
    t = _tun(settings, "banknifty")
    return (
        f"{_slot('bnf_delta_hedge')} &middot; NSE hours &middot; band &plusmn;{t['band_units']:g} "
        f"&delta; units &middot; cooldown {t['cooldown_min']:g}m"
    )


def _sub_bnf_sl(settings: Any) -> str:
    """Quotes the live trigger, and says so when the one-shot is already spent.

    The flag file is the difference between a switch that is on and a switch
    that will actually do something: once it exists the stop-loss no-ops until
    someone deletes it, and a row reading ON would be lying about that.
    """
    trigger = float(getattr(settings, "BNF_STOP_LOSS_TRIGGER", 0.0))
    flag = str(getattr(settings, "BNF_STOP_LOSS_FLAG_PATH", "") or "")
    spent = bool(flag) and os.path.exists(flag)
    return (
        f"rides the hedge tick &middot; closes every open BANKNIFTY leg once "
        f"today's m2m is &le; &#8377;{trigger:,.0f}"
        + (f" &middot; already fired &mdash; delete {flag} to re-arm" if spent else "")
    )



# ── Subtitles for the engines that arrived from the VM branch ────────────────
# Each quotes what its row on the VM's /control used to say, read live.

def _tunable_on(settings: Any, slug: str) -> bool:
    from app import hedge_tunables
    return bool(int(hedge_tunables.effective(settings, slug, "enabled")))


def _set_tunable_on(slug: str, value: bool) -> None:
    _lazy_state().set_hedge_tunable(slug, "enabled", 1 if value else 0)


def _sub_roll(slug: str, scope: str) -> Callable[[Any], str]:
    def sub(settings: Any) -> str:
        t = _tun(settings, slug)
        return (
            f"first step of {scope} &middot; buys back losing shorts at |&delta;| &ge; "
            f"{t['itm_delta']:g} &middot; ATM sell only to undo overshoot "
            f"({t['sell_rolls_per_day']}/day)"
        )
    return sub


def _sub_wake(slug: str, scrip: str, unit: str) -> Callable[[Any], str]:
    def sub(settings: Any) -> str:
        t = _tun(settings, slug)
        return (
            f"runs the {scrip} hedge immediately on a &#8377;{t['wake_move_inr']:g}{unit} "
            f"F move or a price-trigger cross &middot; min gap {t['min_gap_sec']}s"
        )
    return sub


def _sub_ng_vega(settings: Any) -> str:
    t = _tun(settings, "ng_vega")
    return (
        f"buys back shorts as IV rises &middot; +{t['l1_pp']:g}/+{t['l2_pp']:g}/+{t['l3_pp']:g} pp "
        f"&rarr; cut {t['l1_cut']:g}/{t['l2_cut']:g}/{t['l3_cut']:g}% &middot; &delta; rebalance "
        "BUY-only while open"
    )


def _sub_silverm_ladder(settings: Any) -> str:
    from datetime import datetime
    from app.config import IST
    on = _lazy_state().is_silverm_ladder_enabled(settings.SILVERM_LADDER_ENABLED)
    active = settings.SILVERM_LADDER_ACTIVE_DATE
    armed = on and active == datetime.now(IST).date().isoformat()
    status = "ARMED today" if armed else ("not armed today" if on else "")
    return (
        f"every 1 min (:03) &middot; SELL 1 lot new-ATM PE(up)/CE(down) on "
        f"&plusmn;&#8377;{settings.SILVERM_LADDER_TRIGGER_INR:.0f}/kg &middot; skew skip "
        f"{settings.SILVERM_LADDER_SKIP_IF_BOOK_DELTA_KG:g}kg &middot; active: "
        f"{active or 'unset (never fires)'}" + (f" &middot; <b>{status}</b>" if status else "")
    )


def _gauge(val: Any, thresh: Any) -> str:
    if val is None:
        return "<span style='color:var(--ink3)'>&mdash;</span>"
    pct = abs(val) / thresh if thresh else 0
    color = "#e05252" if pct >= 0.9 else ("#d99a2b" if pct >= 0.5 else "#5cb85c")
    return f"<span style='color:{color}'>{val:+.0f}</span>"


def _sub_silverm_fastmove(settings: Any) -> str:
    from app.silverm_fastmove_guard import snapshot
    mode = _lazy_state().get_silverm_fastmove_mode(settings.SILVERM_FASTMOVE_MODE)
    g = snapshot(settings)
    f_now = g.get("F_now")
    return (
        f"mode <b>{mode}</b> &middot; 10s poll &middot; "
        f"{'F=&#8377;%s/kg' % format(f_now, ',.0f') if f_now is not None else 'F=&mdash;'} &middot; "
        f"5m {_gauge(g.get('d5'), g['t5'])}/{g['t5']:.0f} &middot; "
        f"10m {_gauge(g.get('d10'), g['t10'])}/{g['t10']:.0f} &middot; "
        f"15m {_gauge(g.get('d15'), g['t15'])}/{g['t15']:.0f} &middot; "
        f"fires {g.get('fires_today', 0)}/{int(settings.SILVERM_FASTMOVE_MAX_FIRES_PER_DAY)} &middot; "
        f"AUTO = &delta;-neutralize (max {int(settings.SILVERM_FASTMOVE_MAX_LOTS)} lots, "
        f"&le;{settings.SILVERM_FASTMOVE_RESIDUAL_KG:g}kg residual)"
    )


def _sub_goldm_fastmove(settings: Any) -> str:
    from app.goldm_fastmove_guard import snapshot
    mode = _lazy_state().get_goldm_fastmove_mode(settings.GOLDM_FASTMOVE_MODE)
    g = snapshot(settings)
    f_now = g.get("F_now")
    trig = (f"<b>TRIGGERED {g['triggered_at'][11:19] if g.get('triggered_at') else ''}</b>"
            if g.get("triggered") else "armed")
    rng = g.get("range_hard", 0) or 0
    return (
        f"mode <b>{mode}</b> &middot; {trig} &middot; 10s poll &middot; "
        f"{'F=%s' % format(f_now, ',.0f') if f_now is not None else 'F=&mdash;'} &middot; "
        f"5m {_gauge(g.get('d5'), g['t5'])}/{g['t5']:.0f} &middot; "
        f"10m {_gauge(g.get('d10'), g['t10'])}/{g['t10']:.0f} &middot; "
        f"15m {_gauge(g.get('d15'), g['t15'])}/{g['t15']:.0f} &middot; "
        f"range {rng:.0f}/{g['t_hard']:.0f} ({g['hard_lookback_min']}m) &middot; "
        "SHORTs-only squareoff on breach (AUTO)"
    )


def _sub_iv_scanner(settings: Any) -> str:
    return (
        f"read-only &middot; every 5 min &middot; ranks "
        f"{settings.IV_SCANNER_ALERT_MIN_IV_PCT:.0f}%+ IV by IV/HV20 &middot; "
        "<a href='/iv' style='color:inherit'>view</a>"
    )

def _sub_orderflow(settings: Any) -> str:
    state = _lazy_state()
    active = state.get_orderflow_symbols(settings.ORDERFLOW_SYMBOLS)
    return (
        f"rides the tick socket (no Kite quota) &middot; {settings.ORDERFLOW_BAR_SECONDS}s "
        f"footprint bars &middot; {', '.join(active) if active else 'no scrips selected'}"
    )


def _hook_orderflow(on: bool, settings: Any) -> None:
    """Subscribe the recorder's tokens the moment it is switched on.

    Without this the first footprint bar waits for the next :10 flush, so a tap
    looks like it did nothing for up to a minute.
    """
    if not on:
        return
    from app import main as _main
    watcher = getattr(_main, "_watcher", None)
    session_factory = getattr(_main, "_SessionFactory", None)
    if watcher is None or session_factory is None:
        return
    from app.orderflow import get_recorder
    recorder = get_recorder()
    if recorder is None:
        return
    with session_factory() as sess:
        tokens = recorder.resolve_tokens(sess)
    if tokens:
        watcher.subscribe_full(tokens)


def _sub_trailing(settings: Any) -> str:
    return "tick-driven SL trailing on long options &middot; 30s GTT throttle"


def _sub_tv(settings: Any) -> str:
    state = _lazy_state()
    return (
        f"mode {state.get_trade_mode().replace('_', ' ')} &middot; window "
        f"{state.get_entry_window_start(settings.ENTRY_WINDOW_START)}&ndash;"
        f"{state.get_entry_window_end(settings.ENTRY_WINDOW_END)}"
    )


# ── The registry ─────────────────────────────────────────────────────────────
# Order within a group is the order rendered on /control. `danger` is set on
# every switch whose flip can leave a live book unmanaged or start placing
# orders on its own; read-only recorders and analysis features are not danger.

SWITCHES: tuple[Switch, ...] = (
    # ── Programs — things that OPEN positions ────────────────────────────────
    Switch(
        key="scheduled_straddle", group="programs", label="Scheduled straddle",
        getter=lambda s: _lazy_state().is_scheduled_straddle_enabled(
            s.SCHEDULED_STRADDLE_ENABLED),
        setter=lambda v: _lazy_state().set_scheduled_straddle_enabled(v),
        subtitle=_sub_scheduled_straddle, env_attr="SCHEDULED_STRADDLE_ENABLED",
        danger=True, telegram_name="Scheduled straddle",
        strip_label="Sched. straddle",
    ),
    Switch(
        key="window_straddle", group="programs", label="Window straddle",
        getter=lambda s: _lazy_state().is_window_straddle_enabled(),
        setter=lambda v: _lazy_state().set_window_straddle_enabled(v),
        subtitle=_sub_window_straddle,
        danger=True, telegram_name="Window straddle",
        strip_label="Window straddle",
    ),
    Switch(
        key="ema_analyzer", group="programs", label="EMA analyzer",
        getter=lambda s: _lazy_state().is_ema_analyzer_enabled(s.EMA_ANALYZER_ENABLED),
        setter=lambda v: _lazy_state().set_ema_analyzer_enabled(v),
        subtitle=_sub_ema, env_attr="EMA_ANALYZER_ENABLED",
        danger=True, telegram_name="EMA analyzer",
    ),

    # ── Protection — things that DEFEND an open position ─────────────────────
    Switch(
        key="straddle_defense", group="protection", label="Straddle defense",
        getter=lambda s: _lazy_state().is_straddle_defense_enabled(
            s.STRADDLE_DEFENSE_ENABLED),
        setter=lambda v: _lazy_state().set_straddle_defense_enabled(v),
        subtitle=_sub_defense, env_attr="STRADDLE_DEFENSE_ENABLED",
        danger=True, telegram_name="Straddle defense", telegram_icon="🛡",
        strip_label="Defense",
    ),
    Switch(
        key="entry_wings", group="protection", label="Defined-risk wings",
        getter=lambda s: _lazy_state().is_entry_wings_enabled(
            s.STRADDLE_ENTRY_WINGS_ENABLED),
        setter=lambda v: _lazy_state().set_entry_wings_enabled(v),
        subtitle=_sub_wings, env_attr="STRADDLE_ENTRY_WINGS_ENABLED",
        danger=True, telegram_name="Defined-risk wings", telegram_icon="🛡",
    ),
    Switch(
        key="partial_booking", group="protection", label="Partial profit booking",
        getter=lambda s: _lazy_state().is_partial_booking_enabled(
            s.PARTIAL_BOOKING_ENABLED),
        setter=lambda v: _lazy_state().set_partial_booking_enabled(v),
        subtitle=_sub_partial, env_attr="PARTIAL_BOOKING_ENABLED",
        danger=True, telegram_name="Partial booking", telegram_icon="🛡",
    ),
    Switch(
        key="bnf_stop_loss", group="protection", label="BANKNIFTY stop-loss",
        getter=lambda s: _lazy_state().is_bnf_stop_loss_enabled(s.BNF_STOP_LOSS_ENABLED),
        setter=lambda v: _lazy_state().set_bnf_stop_loss_enabled(v),
        subtitle=_sub_bnf_sl, env_attr="BNF_STOP_LOSS_ENABLED",
        danger=True, telegram_name="BANKNIFTY stop-loss", telegram_icon="🛡",
    ),
    Switch(
        key="silverm_fastmove", group="protection", label="SILVERM fast-move guard",
        getter=lambda s: _lazy_state().is_silverm_fastmove_enabled(s.SILVERM_FASTMOVE_ENABLED),
        setter=lambda v: _lazy_state().set_silverm_fastmove_enabled(v),
        subtitle=_sub_silverm_fastmove, env_attr="SILVERM_FASTMOVE_ENABLED",
        danger=True, telegram_name="SILVERM Fast-Move Guard", telegram_icon="🛡",
        tunables_slug="silverm_fastmove",
    ),
    Switch(
        key="goldm_fastmove", group="protection", label="GOLDM fast-move guard",
        getter=lambda s: _lazy_state().is_goldm_fastmove_enabled(s.GOLDM_FASTMOVE_ENABLED),
        setter=lambda v: _lazy_state().set_goldm_fastmove_enabled(v),
        subtitle=_sub_goldm_fastmove, env_attr="GOLDM_FASTMOVE_ENABLED",
        danger=True, telegram_name="GOLDM Fast-Move Guard", telegram_icon="🛡",
        tunables_slug="goldm_fastmove",
    ),
    Switch(
        key="trailing", group="protection", label="Trailing SL",
        getter=lambda s: _lazy_state().is_trailing_enabled(),
        setter=lambda v: _lazy_state().set_trailing_enabled(v),
        subtitle=_sub_trailing,
        strip_label="Trailing",
    ),

    # ── Hedging — one row per engine, including the two that were env-only ───
    Switch(
        key="ng_hedge", group="hedging", label="NATURALGAS &delta; band",
        getter=lambda s: _lazy_state().is_ng_hedge_enabled(s.NG_DELTA_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_ng_hedge_enabled(v),
        subtitle=_sub_ng_band, env_attr="NG_DELTA_HEDGE_ENABLED",
        danger=True, telegram_name="NG Delta Hedge",
        strip_label="NG hedge", conflicts_with=("ng_fmove_hedge",),
        tunables_slug="ng",
    ),
    Switch(
        key="ng_fmove_hedge", group="hedging", label="NATURALGAS F-move",
        getter=lambda s: _lazy_state().is_ng_fmove_hedge_enabled(s.NG_FMOVE_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_ng_fmove_hedge_enabled(v),
        subtitle=_sub_ng_fmove, env_attr="NG_FMOVE_HEDGE_ENABLED",
        danger=True, telegram_name="NG F-move Hedge",
        conflicts_with=("ng_hedge",),
        tunables_slug="ng_fmove",
    ),
    Switch(
        key="ng_roll", group="hedging", label="NATURALGAS deep-ITM roll",
        getter=lambda s: _tunable_on(s, "ng_roll"),
        setter=lambda v: _set_tunable_on("ng_roll", v),
        subtitle=_sub_roll("ng_roll", "both NG hedges"), env_attr="NG_ITM_ROLL_ENABLED",
        danger=True, telegram_name="NG Deep-ITM Roll",
        tunables_slug="ng_roll",
    ),
    Switch(
        key="ng_tick", group="hedging", label="NATURALGAS live-price wake",
        getter=lambda s: _tunable_on(s, "ng_tick"),
        setter=lambda v: _set_tunable_on("ng_tick", v),
        subtitle=_sub_wake("ng_tick", "NG band", ""), env_attr="NG_TICK_TRIGGER_ENABLED",
        danger=True, telegram_name="NG Live-Price Wake",
        tunables_slug="ng_tick",
    ),
    Switch(
        key="ng_vega", group="hedging", label="NATURALGAS vega guard",
        getter=lambda s: _tunable_on(s, "ng_vega"),
        setter=lambda v: _set_tunable_on("ng_vega", v),
        subtitle=_sub_ng_vega, env_attr="NG_VEGA_GUARD_ENABLED",
        danger=True, telegram_name="NG Vega Guard",
        tunables_slug="ng_vega",
    ),
    Switch(
        key="crude_hedge", group="hedging", label="CRUDEOILM &delta; band",
        getter=lambda s: _lazy_state().is_crude_hedge_enabled(s.CRUDEOILM_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_crude_hedge_enabled(v),
        subtitle=_sub_crude_band, env_attr="CRUDEOILM_HEDGE_ENABLED",
        danger=True, telegram_name="CRUDEOILM Delta Hedge",
        conflicts_with=("crudeoilm_fmove_hedge",),
        tunables_slug="crudeoilm_band",
    ),
    Switch(
        key="crudeoilm_fmove_hedge", group="hedging", label="CRUDEOILM F-move",
        getter=lambda s: _lazy_state().is_crudeoilm_fmove_hedge_enabled(
            s.CRUDEOILM_FMOVE_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_crudeoilm_fmove_hedge_enabled(v),
        subtitle=_sub_crude_fmove, env_attr="CRUDEOILM_FMOVE_HEDGE_ENABLED",
        danger=True, telegram_name="CRUDEOILM F-move Hedge",
        conflicts_with=("crude_hedge",),
        tunables_slug="crudeoilm_fmove",
    ),
    Switch(
        key="crudeoilm_tick", group="hedging", label="CRUDEOILM live-price wake",
        getter=lambda s: _tunable_on(s, "crudeoilm_tick"),
        setter=lambda v: _set_tunable_on("crudeoilm_tick", v),
        subtitle=_sub_wake("crudeoilm_tick", "CRUDEOILM", "/bbl"), env_attr="CRUDEOILM_TICK_TRIGGER_ENABLED",
        danger=True, telegram_name="CRUDEOILM Live-Price Wake",
        tunables_slug="crudeoilm_tick",
    ),
    Switch(
        key="silverm_hedge", group="hedging", label="SILVERM F-move",
        getter=lambda s: _lazy_state().is_silverm_hedge_enabled(s.SILVERM_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_silverm_hedge_enabled(v),
        subtitle=_sub_silverm, env_attr="SILVERM_HEDGE_ENABLED",
        danger=True, telegram_name="SILVERM Hedge",
        tunables_slug="silverm",
    ),
    Switch(
        key="silverm_roll", group="hedging", label="SILVERM deep-ITM roll",
        getter=lambda s: _tunable_on(s, "silverm_roll"),
        setter=lambda v: _set_tunable_on("silverm_roll", v),
        subtitle=_sub_roll("silverm_roll", "the F-move hedge and fast-move guard"), env_attr="SILVERM_ITM_ROLL_ENABLED",
        danger=True, telegram_name="SILVERM Deep-ITM Roll",
        tunables_slug="silverm_roll",
    ),
    Switch(
        key="silverm_tick", group="hedging", label="SILVERM live-price wake",
        getter=lambda s: _tunable_on(s, "silverm_tick"),
        setter=lambda v: _set_tunable_on("silverm_tick", v),
        subtitle=_sub_wake("silverm_tick", "SILVERM", "/kg"), env_attr="SILVERM_TICK_TRIGGER_ENABLED",
        danger=True, telegram_name="SILVERM Live-Price Wake",
        tunables_slug="silverm_tick",
    ),
    Switch(
        key="silverm_ladder", group="hedging", label="SILVERM expiry ladder",
        getter=lambda s: _lazy_state().is_silverm_ladder_enabled(s.SILVERM_LADDER_ENABLED),
        setter=lambda v: _lazy_state().set_silverm_ladder_enabled(v),
        subtitle=_sub_silverm_ladder, env_attr="SILVERM_LADDER_ENABLED",
        danger=True, telegram_name="SILVERM Expiry Ladder",
    ),
    Switch(
        key="goldm_hedge", group="hedging", label="GOLDM F-move",
        getter=lambda s: _lazy_state().is_goldm_hedge_enabled(s.GOLDM_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_goldm_hedge_enabled(v),
        subtitle=_sub_goldm, env_attr="GOLDM_HEDGE_ENABLED",
        danger=True, telegram_name="GOLDM Hedge",
        tunables_slug="goldm",
    ),
    Switch(
        key="goldm_tick", group="hedging", label="GOLDM live-price wake",
        getter=lambda s: _tunable_on(s, "goldm_tick"),
        setter=lambda v: _set_tunable_on("goldm_tick", v),
        subtitle=_sub_wake("goldm_tick", "GOLDM", "/10g"), env_attr="GOLDM_TICK_TRIGGER_ENABLED",
        danger=True, telegram_name="GOLDM Live-Price Wake",
        tunables_slug="goldm_tick",
    ),
    Switch(
        key="bnf_hedge", group="hedging", label="BANKNIFTY &delta; band",
        getter=lambda s: _lazy_state().is_bnf_hedge_enabled(s.BNF_HEDGE_ENABLED),
        setter=lambda v: _lazy_state().set_bnf_hedge_enabled(v),
        subtitle=_sub_bnf, env_attr="BNF_HEDGE_ENABLED",
        danger=True, telegram_name="BANKNIFTY Hedge",
        tunables_slug="banknifty",
    ),

    # ── Recording — read-only, never places an order, so never danger ────────
    Switch(
        key="iv_scanner", group="recording", label="F&amp;O IV screener",
        getter=lambda s: _lazy_state().is_iv_scanner_enabled(s.IV_SCANNER_ENABLED),
        setter=lambda v: _lazy_state().set_iv_scanner_enabled(v),
        subtitle=_sub_iv_scanner, env_attr="IV_SCANNER_ENABLED",
        on_word="SCANNING", off_word="OFF",
    ),
    Switch(
        key="orderflow", group="recording", label="Order-flow recorder",
        getter=lambda s: _lazy_state().is_orderflow_enabled(s.ORDERFLOW_ENABLED),
        setter=lambda v: _lazy_state().set_orderflow_enabled(v),
        subtitle=_sub_orderflow, env_attr="ORDERFLOW_ENABLED",
        on_word="RECORDING", off_word="OFF", on_change=_hook_orderflow,
    ),
)

_BY_KEY: dict[str, Switch] = {sw.key: sw for sw in SWITCHES}


def get_switch(key: str) -> Switch | None:
    return _BY_KEY.get(key)


def switch_keys() -> tuple[str, ...]:
    return tuple(_BY_KEY)


def is_on(key: str, settings: Any) -> bool:
    sw = _BY_KEY[key]
    return sw.is_on(settings)


def set_on(key: str, value: bool, settings: Any, *, notify: bool = True) -> dict:
    """Apply a switch, run its side effects, and describe the result.

    Idempotent by design: the UI sends the state it wants, not "flip". A
    double-tap or a retried request therefore cannot land the switch in the
    opposite state from the one the row is showing — which the old
    `toggle_*` handlers could, since two taps racing on one connection both
    read the same "before" value and inverted it twice.

    Ordering matters. The state write lands first and is the only step allowed
    to fail the request; the hook and the Telegram push are best-effort, so a
    dead socket or a rate-limited bot cannot make an applied switch look
    rejected and tempt the user into tapping again.
    """
    sw = _BY_KEY[key]
    before = sw.is_on(settings)
    sw.setter(bool(value))
    after = sw.is_on(settings)
    conflicts = [
        k for k in sw.conflicts_with
        if k in _BY_KEY and after and _BY_KEY[k].is_on(settings)
    ]
    log.warning("[switch] %s %s -> %s%s", key, before, after,
                f" (also on: {', '.join(conflicts)})" if conflicts else "")

    if sw.on_change is not None:
        try:
            sw.on_change(after, settings)
        except Exception as exc:
            log.warning("[switch] %s on_change hook failed: %s", key, exc)

    if notify and sw.telegram_name:
        _notify(sw, after, conflicts, settings)

    return {
        "key": key, "label": sw.label, "on": after, "changed": before != after,
        "subtitle": sw.subtitle(settings), "conflicts": conflicts,
        "danger": sw.danger, "word": sw.on_word if after else sw.off_word,
        "overridden": _is_overridden(sw, settings),
    }


def _notify(sw: Switch, on: bool, conflicts: list[str], settings: Any) -> None:
    from app.commodity_agents.notify import send_telegram

    text = (f"{sw.telegram_icon} {sw.telegram_name} "
            f"{'STARTED' if on else 'STOPPED'} via /control")
    if conflicts:
        names = ", ".join(_BY_KEY[k].telegram_name or _BY_KEY[k].label for k in conflicts)
        text += (f"\n⚠️ {names} also RUNNING — same book hedged by both "
                 "engines, on separate state.")
    try:
        send_telegram(settings, text)
    except Exception as exc:
        log.warning("[switch] %s telegram notify failed: %s", sw.key, exc)


def all_states(settings: Any) -> list[dict]:
    """Every switch's current value — one read for rows, strip and JSON poll."""
    out: list[dict] = []
    for sw in SWITCHES:
        on = sw.is_on(settings)
        try:
            subtitle = sw.subtitle(settings)
        except Exception as exc:            # a broken subtitle must not blank the page
            log.warning("[switch] subtitle for %s failed: %s", sw.key, exc)
            subtitle = ""
        out.append({
            "key": sw.key, "group": sw.group, "label": sw.label, "on": on,
            "subtitle": subtitle, "danger": sw.danger,
            "word": sw.on_word if on else sw.off_word,
            "overridden": _is_overridden(sw, settings),
            "conflicts": [
                k for k in sw.conflicts_with
                if on and k in _BY_KEY and _BY_KEY[k].is_on(settings)
            ],
        })
    return out


def _is_overridden(sw: Switch, settings: Any) -> bool:
    """True when the live value differs from the .env default.

    Switches with no `env_attr` (trailing, window straddle) hold their state
    entirely in the overrides file, so "overridden" is not a meaningful label
    for them and they always report False.
    """
    if sw.env_attr is None:
        return False
    return sw.is_on(settings) != sw.default(settings)


def strip_states(settings: Any) -> list[dict]:
    """Subset shown as annunciator pills on every page."""
    return [s for s in all_states(settings)
            if _BY_KEY[s["key"]].strip_label is not None]


def strip_label(key: str) -> str:
    sw = _BY_KEY[key]
    return sw.strip_label or sw.label
