from __future__ import annotations

import json
import logging
import os
import threading
from typing import Optional

log = logging.getLogger(__name__)

_lock = threading.Lock()
_OVERRIDES_PATH = "data/state_overrides.json"

# ── Session / mode state ──────────────────────────────────────────────────────
SESSION_INVALID: bool = False
TRADE_MODE: str = "BUY_OPTIONS"
STOCK_MODE: str = "FNO"  # "EQUITY" → CNC equity; "FNO" → options

# ── Live overrides — None means "use .env / config default" ──────────────────
_PAPER_MODE: Optional[bool] = None      # True=paper(dry-run), False=live; None=use .env
_EMERGENCY_STOP: bool = False           # blocks all new alert processing when True
_MAX_LOTS_OVERRIDE: Optional[int] = None
_MAX_DAILY_LOSS_OVERRIDE: Optional[float] = None
_SL_PCT_OVERRIDE: Optional[float] = None
_RR_RATIO_OVERRIDE: Optional[float] = None
_DAILY_PROFIT_TARGET_OVERRIDE: Optional[float] = None
_SELL_OPTIONS_PROFIT_PCT_OVERRIDE: Optional[float] = None
_ENTRY_WINDOW_START_OVERRIDE: Optional[str] = None  # "HH:MM"
_ENTRY_WINDOW_END_OVERRIDE: Optional[str] = None    # "HH:MM"
_NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE: Optional[bool] = None
_TRAILING_SL_ENABLED: bool = True
_WINDOW_STRADDLE_ENABLED: bool = False
_NG_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env NG_DELTA_HEDGE_ENABLED
_CRUDE_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env CRUDEOILM_HEDGE_ENABLED
_CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env CRUDEOILM_FMOVE_HEDGE_ENABLED
_NG_FMOVE_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env NG_FMOVE_HEDGE_ENABLED
_SILVERM_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env SILVERM_HEDGE_ENABLED
_SILVERM_LADDER_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env SILVERM_LADDER_ENABLED
_SILVERM_FASTMOVE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env SILVERM_FASTMOVE_ENABLED
_SILVERM_FASTMOVE_MODE_OVERRIDE: Optional[str] = None  # DISABLED/ALERT/AUTO; None = use .env
_GOLDM_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env GOLDM_HEDGE_ENABLED
_GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE: Optional[bool] = None  # None = use .env GOLDM_HEDGE_FALLBACK_FUT_ENABLED
_GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE: Optional[bool] = None  # None = use .env GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED
_GOLDM_FASTMOVE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env GOLDM_FASTMOVE_ENABLED
_GOLDM_FASTMOVE_MODE_OVERRIDE: Optional[str] = None  # DISABLED/ALERT/AUTO; None = use .env
_STRADDLE_DEFENSE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env STRADDLE_DEFENSE_ENABLED
_STRADDLE_DEFENSE_MODE_OVERRIDE: Optional[str] = None  # ALERT/SEMI_AUTO/AUTO; None = use .env
_PARTIAL_BOOKING_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env PARTIAL_BOOKING_ENABLED
_ENTRY_WINGS_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env STRADDLE_ENTRY_WINGS_ENABLED
_EMA_ANALYZER_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env EMA_ANALYZER_ENABLED
_EMA_ANALYZER_UNDERLYINGS_OVERRIDE: Optional[list] = None  # None = use .env EMA_ANALYZER_UNDERLYINGS
_MAX_TRADES_PER_DAY_OVERRIDE: Optional[int] = None
_MAX_OPEN_POSITIONS_OVERRIDE: Optional[int] = None
_CAPITAL_PER_TRADE_OVERRIDE: Optional[float] = None
_CONSECUTIVE_LOSSES_LIMIT_OVERRIDE: Optional[int] = None
_ADX_THRESHOLD_OVERRIDE: Optional[float] = None
_ORDERFLOW_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env ORDERFLOW_ENABLED
_ORDERFLOW_SYMBOLS_OVERRIDE: Optional[list] = None  # None = use .env ORDERFLOW_SYMBOLS
_IV_SCANNER_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env IV_SCANNER_ENABLED
_BNF_HEDGE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env BNF_HEDGE_ENABLED
_BNF_STOP_LOSS_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env BNF_STOP_LOSS_ENABLED
_SCHEDULED_STRADDLE_ENABLED_OVERRIDE: Optional[bool] = None  # None = use .env SCHEDULED_STRADDLE_ENABLED

# Per-engine rebalance thresholds, keyed "<engine_slug>.<tunable_key>" — e.g.
# "goldm.trigger_inr". A flat dict rather than a global per knob: six engines x
# ~5 knobs would otherwise be ~30 module globals and five places to forget one.
# The registry in app/hedge_tunables.py owns the labels, units and clamps; this
# module only stores. Absent key = use the .env default.
_HEDGE_TUNABLE_OVERRIDES: dict = {}

# Aegis cutover: Guardian book -> True when its rule gates that book's orders
# (app/guardian/authority.py). Absent = the old engine decides alone.
_GUARDIAN_AUTHORITY: dict = {}


# ── Persistence ───────────────────────────────────────────────────────────────

def _save_overrides() -> None:
    """Write current overrides to disk. Must be called while holding _lock."""
    data = {
        "trade_mode": TRADE_MODE,
        "stock_mode": STOCK_MODE,
        "paper_mode": _PAPER_MODE,
        "max_lots": _MAX_LOTS_OVERRIDE,
        "max_daily_loss": _MAX_DAILY_LOSS_OVERRIDE,
        "sl_pct": _SL_PCT_OVERRIDE,
        "rr_ratio": _RR_RATIO_OVERRIDE,
        "daily_profit_target": _DAILY_PROFIT_TARGET_OVERRIDE,
        "sell_options_profit_pct": _SELL_OPTIONS_PROFIT_PCT_OVERRIDE,
        "entry_window_start": _ENTRY_WINDOW_START_OVERRIDE,
        "entry_window_end": _ENTRY_WINDOW_END_OVERRIDE,
        "no_entry_on_expiry_day": _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE,
        "trailing_sl_enabled": _TRAILING_SL_ENABLED,
        "window_straddle_enabled": _WINDOW_STRADDLE_ENABLED,
        "ng_hedge_enabled": _NG_HEDGE_ENABLED_OVERRIDE,
        "crude_hedge_enabled": _CRUDE_HEDGE_ENABLED_OVERRIDE,
        "crudeoilm_fmove_hedge_enabled": _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE,
        "ng_fmove_hedge_enabled": _NG_FMOVE_HEDGE_ENABLED_OVERRIDE,
        "silverm_hedge_enabled": _SILVERM_HEDGE_ENABLED_OVERRIDE,
        "silverm_ladder_enabled": _SILVERM_LADDER_ENABLED_OVERRIDE,
        "goldm_hedge_enabled": _GOLDM_HEDGE_ENABLED_OVERRIDE,
        "goldm_hedge_fallback_fut": _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE,
        "goldm_hedge_fallback_buyopt": _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE,
        "goldm_fastmove_enabled": _GOLDM_FASTMOVE_ENABLED_OVERRIDE,
        "goldm_fastmove_mode": _GOLDM_FASTMOVE_MODE_OVERRIDE,
        "silverm_fastmove_enabled": _SILVERM_FASTMOVE_ENABLED_OVERRIDE,
        "silverm_fastmove_mode": _SILVERM_FASTMOVE_MODE_OVERRIDE,
        "straddle_defense_enabled": _STRADDLE_DEFENSE_ENABLED_OVERRIDE,
        "straddle_defense_mode": _STRADDLE_DEFENSE_MODE_OVERRIDE,
        "partial_booking_enabled": _PARTIAL_BOOKING_ENABLED_OVERRIDE,
        "entry_wings_enabled": _ENTRY_WINGS_ENABLED_OVERRIDE,
        "ema_analyzer_enabled": _EMA_ANALYZER_ENABLED_OVERRIDE,
        "ema_analyzer_underlyings": _EMA_ANALYZER_UNDERLYINGS_OVERRIDE,
        "max_trades_per_day": _MAX_TRADES_PER_DAY_OVERRIDE,
        "max_open_positions": _MAX_OPEN_POSITIONS_OVERRIDE,
        "capital_per_trade": _CAPITAL_PER_TRADE_OVERRIDE,
        "consecutive_losses_limit": _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE,
        "adx_threshold": _ADX_THRESHOLD_OVERRIDE,
        "orderflow_enabled": _ORDERFLOW_ENABLED_OVERRIDE,
        "orderflow_symbols": _ORDERFLOW_SYMBOLS_OVERRIDE,
        "iv_scanner_enabled": _IV_SCANNER_ENABLED_OVERRIDE,
        "bnf_hedge_enabled": _BNF_HEDGE_ENABLED_OVERRIDE,
        "bnf_stop_loss_enabled": _BNF_STOP_LOSS_ENABLED_OVERRIDE,
        "scheduled_straddle_enabled": _SCHEDULED_STRADDLE_ENABLED_OVERRIDE,
        "hedge_tunables": dict(_HEDGE_TUNABLE_OVERRIDES),
        "guardian_authority": dict(_GUARDIAN_AUTHORITY),
        # SESSION_INVALID and _EMERGENCY_STOP intentionally omitted — always reset on restart
    }
    # Write a sibling temp file and rename over the target. Writing in place
    # left a window where a reader — or a container killed mid-write — saw
    # truncated JSON, and a file that fails to parse silently reverts EVERY
    # override to its .env default on the next start. os.replace is atomic on
    # both POSIX and Windows, and the temp file shares the directory so the
    # rename never crosses a filesystem.
    tmp_path = f"{_OVERRIDES_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(_OVERRIDES_PATH) or ".", exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, _OVERRIDES_PATH)
    except Exception as exc:
        log.warning("state: failed to save overrides to %s: %s", _OVERRIDES_PATH, exc)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def load_overrides_from_disk() -> None:
    """Restore persisted overrides from disk. Call once at application startup."""
    global TRADE_MODE, STOCK_MODE, _PAPER_MODE
    global _MAX_LOTS_OVERRIDE, _MAX_DAILY_LOSS_OVERRIDE, _SL_PCT_OVERRIDE
    global _RR_RATIO_OVERRIDE, _DAILY_PROFIT_TARGET_OVERRIDE, _SELL_OPTIONS_PROFIT_PCT_OVERRIDE
    global _ENTRY_WINDOW_START_OVERRIDE, _ENTRY_WINDOW_END_OVERRIDE, _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE
    global _TRAILING_SL_ENABLED, _WINDOW_STRADDLE_ENABLED, _MAX_TRADES_PER_DAY_OVERRIDE
    global _MAX_OPEN_POSITIONS_OVERRIDE, _CAPITAL_PER_TRADE_OVERRIDE
    global _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE, _ADX_THRESHOLD_OVERRIDE
    global _NG_HEDGE_ENABLED_OVERRIDE, _CRUDE_HEDGE_ENABLED_OVERRIDE, _STRADDLE_DEFENSE_ENABLED_OVERRIDE
    global _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE, _NG_FMOVE_HEDGE_ENABLED_OVERRIDE
    global _SILVERM_HEDGE_ENABLED_OVERRIDE
    global _SILVERM_LADDER_ENABLED_OVERRIDE
    global _SILVERM_FASTMOVE_ENABLED_OVERRIDE, _SILVERM_FASTMOVE_MODE_OVERRIDE
    global _GOLDM_HEDGE_ENABLED_OVERRIDE
    global _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE, _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE
    global _GOLDM_FASTMOVE_ENABLED_OVERRIDE, _GOLDM_FASTMOVE_MODE_OVERRIDE
    global _STRADDLE_DEFENSE_MODE_OVERRIDE
    global _PARTIAL_BOOKING_ENABLED_OVERRIDE, _ENTRY_WINGS_ENABLED_OVERRIDE
    global _EMA_ANALYZER_ENABLED_OVERRIDE, _EMA_ANALYZER_UNDERLYINGS_OVERRIDE
    global _ORDERFLOW_ENABLED_OVERRIDE, _ORDERFLOW_SYMBOLS_OVERRIDE
    global _IV_SCANNER_ENABLED_OVERRIDE
    global _BNF_HEDGE_ENABLED_OVERRIDE, _BNF_STOP_LOSS_ENABLED_OVERRIDE
    global _SCHEDULED_STRADDLE_ENABLED_OVERRIDE
    global _HEDGE_TUNABLE_OVERRIDES, _GUARDIAN_AUTHORITY

    if not os.path.exists(_OVERRIDES_PATH):
        return
    try:
        with open(_OVERRIDES_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        log.warning("state: could not load overrides from %s: %s", _OVERRIDES_PATH, exc)
        return

    with _lock:
        if data.get("trade_mode"):
            TRADE_MODE = data["trade_mode"]
        if data.get("stock_mode"):
            STOCK_MODE = data["stock_mode"]
        if "paper_mode" in data:
            _PAPER_MODE = data["paper_mode"]
        if "max_lots" in data:
            _MAX_LOTS_OVERRIDE = data["max_lots"]
        if "max_daily_loss" in data:
            _MAX_DAILY_LOSS_OVERRIDE = data["max_daily_loss"]
        if "sl_pct" in data:
            _SL_PCT_OVERRIDE = data["sl_pct"]
        if "rr_ratio" in data:
            _RR_RATIO_OVERRIDE = data["rr_ratio"]
        if "daily_profit_target" in data:
            _DAILY_PROFIT_TARGET_OVERRIDE = data["daily_profit_target"]
        if "sell_options_profit_pct" in data:
            _SELL_OPTIONS_PROFIT_PCT_OVERRIDE = data["sell_options_profit_pct"]
        if "entry_window_start" in data:
            _ENTRY_WINDOW_START_OVERRIDE = data["entry_window_start"]
        if "entry_window_end" in data:
            _ENTRY_WINDOW_END_OVERRIDE = data["entry_window_end"]
        if "no_entry_on_expiry_day" in data:
            _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE = data["no_entry_on_expiry_day"]
        if "trailing_sl_enabled" in data:
            _TRAILING_SL_ENABLED = data["trailing_sl_enabled"]
        if "window_straddle_enabled" in data:
            _WINDOW_STRADDLE_ENABLED = data["window_straddle_enabled"]
        if "ng_hedge_enabled" in data:
            _NG_HEDGE_ENABLED_OVERRIDE = data["ng_hedge_enabled"]
        if "crude_hedge_enabled" in data:
            _CRUDE_HEDGE_ENABLED_OVERRIDE = data["crude_hedge_enabled"]
        if "crudeoilm_fmove_hedge_enabled" in data:
            _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE = data["crudeoilm_fmove_hedge_enabled"]
        if "ng_fmove_hedge_enabled" in data:
            _NG_FMOVE_HEDGE_ENABLED_OVERRIDE = data["ng_fmove_hedge_enabled"]
        if "silverm_hedge_enabled" in data:
            _SILVERM_HEDGE_ENABLED_OVERRIDE = data["silverm_hedge_enabled"]
        if "silverm_ladder_enabled" in data:
            _SILVERM_LADDER_ENABLED_OVERRIDE = data["silverm_ladder_enabled"]
        if "silverm_fastmove_enabled" in data:
            _SILVERM_FASTMOVE_ENABLED_OVERRIDE = data["silverm_fastmove_enabled"]
        if "silverm_fastmove_mode" in data:
            _SILVERM_FASTMOVE_MODE_OVERRIDE = data["silverm_fastmove_mode"]
        if "goldm_hedge_enabled" in data:
            _GOLDM_HEDGE_ENABLED_OVERRIDE = data["goldm_hedge_enabled"]
        if "goldm_hedge_fallback_fut" in data:
            _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE = data["goldm_hedge_fallback_fut"]
        if "goldm_hedge_fallback_buyopt" in data:
            _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE = data["goldm_hedge_fallback_buyopt"]
        if "goldm_fastmove_enabled" in data:
            _GOLDM_FASTMOVE_ENABLED_OVERRIDE = data["goldm_fastmove_enabled"]
        if "goldm_fastmove_mode" in data:
            _GOLDM_FASTMOVE_MODE_OVERRIDE = data["goldm_fastmove_mode"]
        if "straddle_defense_enabled" in data:
            _STRADDLE_DEFENSE_ENABLED_OVERRIDE = data["straddle_defense_enabled"]
        if "partial_booking_enabled" in data:
            _PARTIAL_BOOKING_ENABLED_OVERRIDE = data["partial_booking_enabled"]
        if "entry_wings_enabled" in data:
            _ENTRY_WINGS_ENABLED_OVERRIDE = data["entry_wings_enabled"]
        if "ema_analyzer_enabled" in data:
            _EMA_ANALYZER_ENABLED_OVERRIDE = data["ema_analyzer_enabled"]
        if "ema_analyzer_underlyings" in data:
            _EMA_ANALYZER_UNDERLYINGS_OVERRIDE = data["ema_analyzer_underlyings"]
        if "straddle_defense_mode" in data:
            _STRADDLE_DEFENSE_MODE_OVERRIDE = data["straddle_defense_mode"]
        if "max_trades_per_day" in data:
            _MAX_TRADES_PER_DAY_OVERRIDE = data["max_trades_per_day"]
        if "max_open_positions" in data:
            _MAX_OPEN_POSITIONS_OVERRIDE = data["max_open_positions"]
        if "capital_per_trade" in data:
            _CAPITAL_PER_TRADE_OVERRIDE = data["capital_per_trade"]
        if "consecutive_losses_limit" in data:
            _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE = data["consecutive_losses_limit"]
        if "adx_threshold" in data:
            _ADX_THRESHOLD_OVERRIDE = data["adx_threshold"]
        if "orderflow_enabled" in data:
            _ORDERFLOW_ENABLED_OVERRIDE = data["orderflow_enabled"]
        if isinstance(data.get("orderflow_symbols"), list):
            _ORDERFLOW_SYMBOLS_OVERRIDE = [str(x) for x in data["orderflow_symbols"]]
        if "iv_scanner_enabled" in data:
            _IV_SCANNER_ENABLED_OVERRIDE = data["iv_scanner_enabled"]
        if "bnf_hedge_enabled" in data:
            _BNF_HEDGE_ENABLED_OVERRIDE = data["bnf_hedge_enabled"]
        if "bnf_stop_loss_enabled" in data:
            _BNF_STOP_LOSS_ENABLED_OVERRIDE = data["bnf_stop_loss_enabled"]
        if "scheduled_straddle_enabled" in data:
            _SCHEDULED_STRADDLE_ENABLED_OVERRIDE = data["scheduled_straddle_enabled"]
        # Older overrides files predate this key — absent simply means "no
        # hedge threshold has been retuned yet", which is the correct default.
        if isinstance(data.get("hedge_tunables"), dict):
            _HEDGE_TUNABLE_OVERRIDES = {
                str(k): v for k, v in data["hedge_tunables"].items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        if isinstance(data.get("guardian_authority"), dict):
            _GUARDIAN_AUTHORITY = {str(k): True for k, v in data["guardian_authority"].items()
                                   if v is True}

    log.info("state: restored overrides from %s", _OVERRIDES_PATH)


# ── Session ───────────────────────────────────────────────────────────────────

def get_session_invalid() -> bool:
    with _lock:
        return SESSION_INVALID


def set_session_invalid(value: bool) -> None:
    global SESSION_INVALID
    with _lock:
        SESSION_INVALID = value


# ── Trade mode ────────────────────────────────────────────────────────────────

def get_trade_mode() -> str:
    with _lock:
        return TRADE_MODE


def set_trade_mode(value: str) -> None:
    global TRADE_MODE
    with _lock:
        TRADE_MODE = value
        _save_overrides()


def toggle_trade_mode() -> str:
    global TRADE_MODE
    _cycle = {"BUY_OPTIONS": "SELL_OPTIONS", "SELL_OPTIONS": "RANGE_SELL", "RANGE_SELL": "BUY_OPTIONS"}
    with _lock:
        TRADE_MODE = _cycle.get(TRADE_MODE, "BUY_OPTIONS")
        _save_overrides()
        return TRADE_MODE


# ── Stock mode (EQUITY CNC vs F&O OPTIONS for non-index NSE symbols) ─────────

def get_stock_mode() -> str:
    with _lock:
        return STOCK_MODE


def set_stock_mode(value: str) -> None:
    global STOCK_MODE
    with _lock:
        STOCK_MODE = value
        _save_overrides()


def toggle_stock_mode() -> str:
    global STOCK_MODE
    with _lock:
        STOCK_MODE = "EQUITY" if STOCK_MODE == "FNO" else "FNO"
        _save_overrides()
        return STOCK_MODE


# ── Paper / live mode (DRY_RUN override) ─────────────────────────────────────

def is_paper_mode(env_default: bool) -> bool:
    """Return effective dry-run flag; state override takes priority over .env.

    A paper-only instance (INSTANCE_LIVE_ALLOWED=false) is always paper,
    whatever the override file or .env DRY_RUN says."""
    from app import instance
    if not instance.live_allowed():
        return True
    with _lock:
        return _PAPER_MODE if _PAPER_MODE is not None else env_default


def set_paper_mode(paper: Optional[bool]) -> None:
    """Pass None to clear the override and fall back to the .env DRY_RUN value."""
    global _PAPER_MODE
    with _lock:
        _PAPER_MODE = paper
        _save_overrides()


def get_paper_mode_override() -> Optional[bool]:
    with _lock:
        return _PAPER_MODE


# ── Emergency stop ────────────────────────────────────────────────────────────

def is_emergency_stop() -> bool:
    with _lock:
        return _EMERGENCY_STOP


def set_emergency_stop(stop: bool) -> None:
    global _EMERGENCY_STOP
    with _lock:
        _EMERGENCY_STOP = stop


# ── Risk parameter overrides ──────────────────────────────────────────────────

def get_max_lots(env_default: int) -> int:
    with _lock:
        return _MAX_LOTS_OVERRIDE if _MAX_LOTS_OVERRIDE is not None else env_default


def set_max_lots(value: Optional[int]) -> None:
    """Pass None or 0 to reset to .env default."""
    global _MAX_LOTS_OVERRIDE
    with _lock:
        _MAX_LOTS_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_max_daily_loss(env_default: float) -> float:
    with _lock:
        return _MAX_DAILY_LOSS_OVERRIDE if _MAX_DAILY_LOSS_OVERRIDE is not None else env_default


def set_max_daily_loss(value: Optional[float]) -> None:
    global _MAX_DAILY_LOSS_OVERRIDE
    with _lock:
        _MAX_DAILY_LOSS_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_sl_pct(env_default: float) -> float:
    with _lock:
        return _SL_PCT_OVERRIDE if _SL_PCT_OVERRIDE is not None else env_default


def set_sl_pct(value: Optional[float]) -> None:
    global _SL_PCT_OVERRIDE
    with _lock:
        _SL_PCT_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_rr_ratio(env_default: float) -> float:
    with _lock:
        return _RR_RATIO_OVERRIDE if _RR_RATIO_OVERRIDE is not None else env_default


def set_rr_ratio(value: Optional[float]) -> None:
    global _RR_RATIO_OVERRIDE
    with _lock:
        _RR_RATIO_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_daily_profit_target(env_default: float) -> float:
    with _lock:
        return _DAILY_PROFIT_TARGET_OVERRIDE if _DAILY_PROFIT_TARGET_OVERRIDE is not None else env_default


def set_daily_profit_target(value: Optional[float]) -> None:
    global _DAILY_PROFIT_TARGET_OVERRIDE
    with _lock:
        _DAILY_PROFIT_TARGET_OVERRIDE = value if (value is not None and value >= 0) else None
        _save_overrides()


def get_sell_options_profit_pct(env_default: float) -> float:
    with _lock:
        return _SELL_OPTIONS_PROFIT_PCT_OVERRIDE if _SELL_OPTIONS_PROFIT_PCT_OVERRIDE is not None else env_default


def set_sell_options_profit_pct(value: Optional[float]) -> None:
    global _SELL_OPTIONS_PROFIT_PCT_OVERRIDE
    with _lock:
        _SELL_OPTIONS_PROFIT_PCT_OVERRIDE = value if (value is not None and 0 < value <= 1) else None
        _save_overrides()


def get_entry_window_start(env_default: str) -> str:
    with _lock:
        return _ENTRY_WINDOW_START_OVERRIDE if _ENTRY_WINDOW_START_OVERRIDE is not None else env_default


def set_entry_window_start(value: Optional[str]) -> None:
    global _ENTRY_WINDOW_START_OVERRIDE
    with _lock:
        _ENTRY_WINDOW_START_OVERRIDE = value or None
        _save_overrides()


def get_entry_window_end(env_default: str) -> str:
    with _lock:
        return _ENTRY_WINDOW_END_OVERRIDE if _ENTRY_WINDOW_END_OVERRIDE is not None else env_default


def set_entry_window_end(value: Optional[str]) -> None:
    global _ENTRY_WINDOW_END_OVERRIDE
    with _lock:
        _ENTRY_WINDOW_END_OVERRIDE = value or None
        _save_overrides()


def get_no_entry_on_expiry_day(env_default: bool) -> bool:
    with _lock:
        return _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE if _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE is not None else env_default


def set_no_entry_on_expiry_day(value: Optional[bool]) -> None:
    global _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE
    with _lock:
        _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE = value
        _save_overrides()


# ── Trailing SL enabled ───────────────────────────────────────────────────────

def is_trailing_enabled() -> bool:
    with _lock:
        return _TRAILING_SL_ENABLED


def set_trailing_enabled(value: bool) -> None:
    global _TRAILING_SL_ENABLED
    with _lock:
        _TRAILING_SL_ENABLED = value
        _save_overrides()


def toggle_trailing_enabled() -> bool:
    global _TRAILING_SL_ENABLED
    with _lock:
        _TRAILING_SL_ENABLED = not _TRAILING_SL_ENABLED
        _save_overrides()
        return _TRAILING_SL_ENABLED


# ── Window straddle strategy ──────────────────────────────────────────────────

def is_window_straddle_enabled() -> bool:
    with _lock:
        return _WINDOW_STRADDLE_ENABLED


def set_window_straddle_enabled(value: bool) -> None:
    global _WINDOW_STRADDLE_ENABLED
    with _lock:
        _WINDOW_STRADDLE_ENABLED = value
        _save_overrides()


def toggle_window_straddle() -> bool:
    global _WINDOW_STRADDLE_ENABLED
    with _lock:
        _WINDOW_STRADDLE_ENABLED = not _WINDOW_STRADDLE_ENABLED
        _save_overrides()
        return _WINDOW_STRADDLE_ENABLED


# ── NG delta-hedge cron (also gates half-exit / BNF stop-loss / straddle ladder,
#    since those all run inside the same tick — see app/delta_hedge.py) ────────

def is_ng_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return _NG_HEDGE_ENABLED_OVERRIDE if _NG_HEDGE_ENABLED_OVERRIDE is not None else env_default


def set_ng_hedge_enabled(value: bool) -> None:
    global _NG_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _NG_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_ng_hedge_enabled(env_default: bool) -> bool:
    global _NG_HEDGE_ENABLED_OVERRIDE
    with _lock:
        current = _NG_HEDGE_ENABLED_OVERRIDE if _NG_HEDGE_ENABLED_OVERRIDE is not None else env_default
        _NG_HEDGE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _NG_HEDGE_ENABLED_OVERRIDE


# ── CRUDEOILM delta-hedge (same cron tick, independent book and cadence) ──────

def is_crude_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return _CRUDE_HEDGE_ENABLED_OVERRIDE if _CRUDE_HEDGE_ENABLED_OVERRIDE is not None else env_default


def set_crude_hedge_enabled(value: bool) -> None:
    global _CRUDE_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _CRUDE_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_crude_hedge_enabled(env_default: bool) -> bool:
    global _CRUDE_HEDGE_ENABLED_OVERRIDE
    with _lock:
        current = _CRUDE_HEDGE_ENABLED_OVERRIDE if _CRUDE_HEDGE_ENABLED_OVERRIDE is not None else env_default
        _CRUDE_HEDGE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _CRUDE_HEDGE_ENABLED_OVERRIDE


# ── CRUDEOILM F-move (SELL-only, price-triggered) delta hedge ─────────────────

def is_crudeoilm_fmove_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return (_CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE
                if _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE is not None else env_default)


def set_crudeoilm_fmove_hedge_enabled(value: bool) -> None:
    global _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_crudeoilm_fmove_hedge_enabled(env_default: bool) -> bool:
    global _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE
    with _lock:
        current = (_CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE
                   if _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE is not None else env_default)
        _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE


# ── NATURALGAS F-move (SELL-only, price-triggered) delta hedge ────────────────
# The second NG trigger, alongside the band engine on the delta_hedge tick.
# They share no state — enabling both hedges the same book twice.

def is_ng_fmove_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return (_NG_FMOVE_HEDGE_ENABLED_OVERRIDE
                if _NG_FMOVE_HEDGE_ENABLED_OVERRIDE is not None else env_default)


def set_ng_fmove_hedge_enabled(value: bool) -> None:
    global _NG_FMOVE_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _NG_FMOVE_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_ng_fmove_hedge_enabled(env_default: bool) -> bool:
    global _NG_FMOVE_HEDGE_ENABLED_OVERRIDE
    with _lock:
        current = (_NG_FMOVE_HEDGE_ENABLED_OVERRIDE
                   if _NG_FMOVE_HEDGE_ENABLED_OVERRIDE is not None else env_default)
        _NG_FMOVE_HEDGE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _NG_FMOVE_HEDGE_ENABLED_OVERRIDE


# ── SILVERM F-move (BUY-wing, price-triggered) delta hedge ────────────────────

def is_silverm_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return (_SILVERM_HEDGE_ENABLED_OVERRIDE
                if _SILVERM_HEDGE_ENABLED_OVERRIDE is not None else env_default)


def set_silverm_hedge_enabled(value: bool) -> None:
    global _SILVERM_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _SILVERM_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_silverm_hedge_enabled(env_default: bool) -> bool:
    global _SILVERM_HEDGE_ENABLED_OVERRIDE
    with _lock:
        current = (_SILVERM_HEDGE_ENABLED_OVERRIDE
                   if _SILVERM_HEDGE_ENABLED_OVERRIDE is not None else env_default)
        _SILVERM_HEDGE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _SILVERM_HEDGE_ENABLED_OVERRIDE


# ── SILVERM expiry-day ladder (SELL-only, date-gated fallback) ────────────────

def is_silverm_ladder_enabled(env_default: bool) -> bool:
    with _lock:
        return (_SILVERM_LADDER_ENABLED_OVERRIDE
                if _SILVERM_LADDER_ENABLED_OVERRIDE is not None else env_default)


def set_silverm_ladder_enabled(value: bool) -> None:
    global _SILVERM_LADDER_ENABLED_OVERRIDE
    with _lock:
        _SILVERM_LADDER_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_silverm_ladder_enabled(env_default: bool) -> bool:
    global _SILVERM_LADDER_ENABLED_OVERRIDE
    with _lock:
        current = (_SILVERM_LADDER_ENABLED_OVERRIDE
                   if _SILVERM_LADDER_ENABLED_OVERRIDE is not None else env_default)
        _SILVERM_LADDER_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _SILVERM_LADDER_ENABLED_OVERRIDE


# ── SILVERM fast-move guard (rolling window δ-neutralize) ────────────────────

_SILVERM_FASTMOVE_MODES = ("DISABLED", "ALERT", "AUTO")


def is_silverm_fastmove_enabled(env_default: bool) -> bool:
    with _lock:
        return (_SILVERM_FASTMOVE_ENABLED_OVERRIDE
                if _SILVERM_FASTMOVE_ENABLED_OVERRIDE is not None else env_default)


def set_silverm_fastmove_enabled(value: bool) -> None:
    global _SILVERM_FASTMOVE_ENABLED_OVERRIDE
    with _lock:
        _SILVERM_FASTMOVE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_silverm_fastmove_enabled(env_default: bool) -> bool:
    global _SILVERM_FASTMOVE_ENABLED_OVERRIDE
    with _lock:
        current = (_SILVERM_FASTMOVE_ENABLED_OVERRIDE
                   if _SILVERM_FASTMOVE_ENABLED_OVERRIDE is not None else env_default)
        _SILVERM_FASTMOVE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _SILVERM_FASTMOVE_ENABLED_OVERRIDE


def get_silverm_fastmove_mode(env_default: str) -> str:
    with _lock:
        mode = (_SILVERM_FASTMOVE_MODE_OVERRIDE
                if _SILVERM_FASTMOVE_MODE_OVERRIDE is not None else env_default)
    return mode if mode in _SILVERM_FASTMOVE_MODES else "AUTO"


def set_silverm_fastmove_mode(value: Optional[str]) -> None:
    global _SILVERM_FASTMOVE_MODE_OVERRIDE
    with _lock:
        _SILVERM_FASTMOVE_MODE_OVERRIDE = value if value in _SILVERM_FASTMOVE_MODES else None
        _save_overrides()


def cycle_silverm_fastmove_mode(env_default: str) -> str:
    global _SILVERM_FASTMOVE_MODE_OVERRIDE
    with _lock:
        current = (_SILVERM_FASTMOVE_MODE_OVERRIDE
                   if _SILVERM_FASTMOVE_MODE_OVERRIDE is not None else env_default)
        if current not in _SILVERM_FASTMOVE_MODES:
            current = "AUTO"
        idx = (_SILVERM_FASTMOVE_MODES.index(current) + 1) % len(_SILVERM_FASTMOVE_MODES)
        _SILVERM_FASTMOVE_MODE_OVERRIDE = _SILVERM_FASTMOVE_MODES[idx]
        _save_overrides()
        return _SILVERM_FASTMOVE_MODE_OVERRIDE


# ── GOLDM F-move delta hedge (BUY/SELL FUT rebalance, price-triggered) ────────

def is_goldm_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return (_GOLDM_HEDGE_ENABLED_OVERRIDE
                if _GOLDM_HEDGE_ENABLED_OVERRIDE is not None else env_default)


def set_goldm_hedge_enabled(value: bool) -> None:
    global _GOLDM_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _GOLDM_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_goldm_hedge_enabled(env_default: bool) -> bool:
    global _GOLDM_HEDGE_ENABLED_OVERRIDE
    with _lock:
        current = (_GOLDM_HEDGE_ENABLED_OVERRIDE
                   if _GOLDM_HEDGE_ENABLED_OVERRIDE is not None else env_default)
        _GOLDM_HEDGE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _GOLDM_HEDGE_ENABLED_OVERRIDE


# ── GOLDM fallback tiers (FUT and BUY-option) ────────────────────────────────
# Live toggles for the two fallback tiers used when SELL-option can't fire.
# Kept as separate booleans (not a single tri-state) so either can be disabled
# independently without touching the other or the parent engine.

def is_goldm_hedge_fallback_fut_enabled(env_default: bool) -> bool:
    with _lock:
        return (_GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE
                if _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE is not None else env_default)


def toggle_goldm_hedge_fallback_fut(env_default: bool) -> bool:
    global _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE
    with _lock:
        current = (_GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE
                   if _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE is not None else env_default)
        _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE = not current
        _save_overrides()
        return _GOLDM_HEDGE_FALLBACK_FUT_OVERRIDE


def is_goldm_hedge_fallback_buyopt_enabled(env_default: bool) -> bool:
    with _lock:
        return (_GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE
                if _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE is not None else env_default)


def toggle_goldm_hedge_fallback_buyopt(env_default: bool) -> bool:
    global _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE
    with _lock:
        current = (_GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE
                   if _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE is not None else env_default)
        _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE = not current
        _save_overrides()
        return _GOLDM_HEDGE_FALLBACK_BUYOPT_OVERRIDE


# ── GOLDM fast-move guard (10-sec circuit breaker) ───────────────────────────
# Independent from the goldm delta-hedge engine — separate on/off switch, and
# a three-way mode (DISABLED · ALERT · AUTO). AUTO's one live effect on other
# engines is that on trigger it flips is_goldm_hedge_enabled off for the day
# (setter below).

_GOLDM_FASTMOVE_MODES = ("DISABLED", "ALERT", "AUTO")


def is_goldm_fastmove_enabled(env_default: bool) -> bool:
    with _lock:
        return (_GOLDM_FASTMOVE_ENABLED_OVERRIDE
                if _GOLDM_FASTMOVE_ENABLED_OVERRIDE is not None else env_default)


def set_goldm_fastmove_enabled(value: bool) -> None:
    global _GOLDM_FASTMOVE_ENABLED_OVERRIDE
    with _lock:
        _GOLDM_FASTMOVE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_goldm_fastmove_enabled(env_default: bool) -> bool:
    global _GOLDM_FASTMOVE_ENABLED_OVERRIDE
    with _lock:
        current = (_GOLDM_FASTMOVE_ENABLED_OVERRIDE
                   if _GOLDM_FASTMOVE_ENABLED_OVERRIDE is not None else env_default)
        _GOLDM_FASTMOVE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _GOLDM_FASTMOVE_ENABLED_OVERRIDE


def get_goldm_fastmove_mode(env_default: str) -> str:
    with _lock:
        mode = (_GOLDM_FASTMOVE_MODE_OVERRIDE
                if _GOLDM_FASTMOVE_MODE_OVERRIDE is not None else env_default)
    return mode if mode in _GOLDM_FASTMOVE_MODES else "ALERT"


def set_goldm_fastmove_mode(value: Optional[str]) -> None:
    global _GOLDM_FASTMOVE_MODE_OVERRIDE
    with _lock:
        _GOLDM_FASTMOVE_MODE_OVERRIDE = value if value in _GOLDM_FASTMOVE_MODES else None
        _save_overrides()


def cycle_goldm_fastmove_mode(env_default: str) -> str:
    global _GOLDM_FASTMOVE_MODE_OVERRIDE
    with _lock:
        current = (_GOLDM_FASTMOVE_MODE_OVERRIDE
                   if _GOLDM_FASTMOVE_MODE_OVERRIDE is not None else env_default)
        if current not in _GOLDM_FASTMOVE_MODES:
            current = "ALERT"
        idx = (_GOLDM_FASTMOVE_MODES.index(current) + 1) % len(_GOLDM_FASTMOVE_MODES)
        _GOLDM_FASTMOVE_MODE_OVERRIDE = _GOLDM_FASTMOVE_MODES[idx]
        _save_overrides()
        return _GOLDM_FASTMOVE_MODE_OVERRIDE


# ── BANKNIFTY spot-based delta hedge (NSE hours) ──────────────────────────────

def is_bnf_hedge_enabled(env_default: bool) -> bool:
    with _lock:
        return (_BNF_HEDGE_ENABLED_OVERRIDE
                if _BNF_HEDGE_ENABLED_OVERRIDE is not None else env_default)


def set_bnf_hedge_enabled(value: bool) -> None:
    global _BNF_HEDGE_ENABLED_OVERRIDE
    with _lock:
        _BNF_HEDGE_ENABLED_OVERRIDE = value
        _save_overrides()


# ── BANKNIFTY one-shot stop-loss (rides the hedge tick, own gate) ────────────

def is_bnf_stop_loss_enabled(env_default: bool) -> bool:
    with _lock:
        return (_BNF_STOP_LOSS_ENABLED_OVERRIDE
                if _BNF_STOP_LOSS_ENABLED_OVERRIDE is not None else env_default)


def set_bnf_stop_loss_enabled(value: bool) -> None:
    global _BNF_STOP_LOSS_ENABLED_OVERRIDE
    with _lock:
        _BNF_STOP_LOSS_ENABLED_OVERRIDE = value
        _save_overrides()


# ── Scheduled short straddles (CRUDEOILM 22:00 / NATURALGAS 22:05) ───────────
# The _PreciseTimer threads are registered at startup from the .env flag and
# fire regardless; the entry path re-reads this getter, so flipping it off here
# makes the timer a no-op without a restart.

def is_scheduled_straddle_enabled(env_default: bool) -> bool:
    with _lock:
        return (_SCHEDULED_STRADDLE_ENABLED_OVERRIDE
                if _SCHEDULED_STRADDLE_ENABLED_OVERRIDE is not None else env_default)


def set_scheduled_straddle_enabled(value: bool) -> None:
    global _SCHEDULED_STRADDLE_ENABLED_OVERRIDE
    with _lock:
        _SCHEDULED_STRADDLE_ENABLED_OVERRIDE = value
        _save_overrides()

# ── Partial profit booking (1-min cron) ───────────────────────────────────────

def is_partial_booking_enabled(env_default: bool) -> bool:
    with _lock:
        return (_PARTIAL_BOOKING_ENABLED_OVERRIDE
                if _PARTIAL_BOOKING_ENABLED_OVERRIDE is not None else env_default)


def set_partial_booking_enabled(value: Optional[bool]) -> None:
    global _PARTIAL_BOOKING_ENABLED_OVERRIDE
    with _lock:
        _PARTIAL_BOOKING_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_partial_booking_enabled(env_default: bool) -> bool:
    global _PARTIAL_BOOKING_ENABLED_OVERRIDE
    with _lock:
        current = (_PARTIAL_BOOKING_ENABLED_OVERRIDE
                   if _PARTIAL_BOOKING_ENABLED_OVERRIDE is not None else env_default)
        _PARTIAL_BOOKING_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _PARTIAL_BOOKING_ENABLED_OVERRIDE


# ── Defined-risk straddle: wings bought at entry ──────────────────────────────

def is_entry_wings_enabled(env_default: bool) -> bool:
    with _lock:
        return (_ENTRY_WINGS_ENABLED_OVERRIDE
                if _ENTRY_WINGS_ENABLED_OVERRIDE is not None else env_default)


def set_entry_wings_enabled(value: Optional[bool]) -> None:
    global _ENTRY_WINGS_ENABLED_OVERRIDE
    with _lock:
        _ENTRY_WINGS_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_entry_wings_enabled(env_default: bool) -> bool:
    global _ENTRY_WINGS_ENABLED_OVERRIDE
    with _lock:
        current = (_ENTRY_WINGS_ENABLED_OVERRIDE
                   if _ENTRY_WINGS_ENABLED_OVERRIDE is not None else env_default)
        _ENTRY_WINGS_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _ENTRY_WINGS_ENABLED_OVERRIDE


# ── EMA trend/crossover analyzer (1-min monitor; see app/ema_analyzer.py) ─────

def is_ema_analyzer_enabled(env_default: bool) -> bool:
    with _lock:
        return (_EMA_ANALYZER_ENABLED_OVERRIDE
                if _EMA_ANALYZER_ENABLED_OVERRIDE is not None else env_default)


def set_ema_analyzer_enabled(value: Optional[bool]) -> None:
    global _EMA_ANALYZER_ENABLED_OVERRIDE
    with _lock:
        _EMA_ANALYZER_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_ema_analyzer_enabled(env_default: bool) -> bool:
    global _EMA_ANALYZER_ENABLED_OVERRIDE
    with _lock:
        current = (_EMA_ANALYZER_ENABLED_OVERRIDE
                   if _EMA_ANALYZER_ENABLED_OVERRIDE is not None else env_default)
        _EMA_ANALYZER_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _EMA_ANALYZER_ENABLED_OVERRIDE


def get_ema_analyzer_underlyings(env_default: list) -> list:
    """Active scrips the analyzer trades. Override (chosen at /control) wins over .env."""
    with _lock:
        val = _EMA_ANALYZER_UNDERLYINGS_OVERRIDE
        return list(val) if val is not None else list(env_default)


def set_ema_analyzer_underlyings(value: Optional[list]) -> None:
    global _EMA_ANALYZER_UNDERLYINGS_OVERRIDE
    with _lock:
        _EMA_ANALYZER_UNDERLYINGS_OVERRIDE = list(value) if value is not None else None
        _save_overrides()


def toggle_ema_analyzer_underlying(symbol: str, env_default: list, allowed: list) -> list:
    """Flip one scrip's membership in the active set; returns the new active list.

    Unknown symbols (not in `allowed`) are ignored. The result is ordered by
    `allowed` for stable display, with any non-menu members preserved at the end.
    """
    global _EMA_ANALYZER_UNDERLYINGS_OVERRIDE
    symbol = (symbol or "").strip().upper()
    with _lock:
        current = list(
            _EMA_ANALYZER_UNDERLYINGS_OVERRIDE
            if _EMA_ANALYZER_UNDERLYINGS_OVERRIDE is not None else env_default
        )
        if symbol not in allowed:
            return current
        members = set(current)
        members.discard(symbol) if symbol in members else members.add(symbol)
        ordered = [s for s in allowed if s in members]
        extras = [s for s in current if s not in allowed and s in members]
        new_list = ordered + extras
        _EMA_ANALYZER_UNDERLYINGS_OVERRIDE = new_list
        _save_overrides()
        return list(new_list)


# ── Order-flow recorder (tick-stream footprint; see app/orderflow.py) ────────

def is_orderflow_enabled(env_default: bool) -> bool:
    with _lock:
        return (_ORDERFLOW_ENABLED_OVERRIDE
                if _ORDERFLOW_ENABLED_OVERRIDE is not None else env_default)


def set_orderflow_enabled(value: Optional[bool]) -> None:
    global _ORDERFLOW_ENABLED_OVERRIDE
    with _lock:
        _ORDERFLOW_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_orderflow_enabled(env_default: bool) -> bool:
    global _ORDERFLOW_ENABLED_OVERRIDE
    with _lock:
        current = (_ORDERFLOW_ENABLED_OVERRIDE
                   if _ORDERFLOW_ENABLED_OVERRIDE is not None else env_default)
        _ORDERFLOW_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _ORDERFLOW_ENABLED_OVERRIDE


def is_iv_scanner_enabled(env_default: bool) -> bool:
    with _lock:
        return (_IV_SCANNER_ENABLED_OVERRIDE
                if _IV_SCANNER_ENABLED_OVERRIDE is not None else env_default)


def set_iv_scanner_enabled(value: Optional[bool]) -> None:
    global _IV_SCANNER_ENABLED_OVERRIDE
    with _lock:
        _IV_SCANNER_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_iv_scanner_enabled(env_default: bool) -> bool:
    global _IV_SCANNER_ENABLED_OVERRIDE
    with _lock:
        current = (_IV_SCANNER_ENABLED_OVERRIDE
                   if _IV_SCANNER_ENABLED_OVERRIDE is not None else env_default)
        _IV_SCANNER_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _IV_SCANNER_ENABLED_OVERRIDE


def get_orderflow_symbols(env_default: list) -> list:
    """Scrips the recorder tracks. Override (chosen at /control) wins over .env."""
    with _lock:
        val = _ORDERFLOW_SYMBOLS_OVERRIDE
        return list(val) if val is not None else list(env_default)


def toggle_orderflow_symbol(symbol: str, env_default: list, allowed: list) -> list:
    """Flip one scrip's membership in the recorded set; returns the new list."""
    global _ORDERFLOW_SYMBOLS_OVERRIDE
    symbol = (symbol or "").strip().upper()
    with _lock:
        current = list(
            _ORDERFLOW_SYMBOLS_OVERRIDE
            if _ORDERFLOW_SYMBOLS_OVERRIDE is not None else env_default
        )
        if symbol not in allowed:
            return current
        members = set(current)
        members.discard(symbol) if symbol in members else members.add(symbol)
        new_list = [s for s in allowed if s in members]
        _ORDERFLOW_SYMBOLS_OVERRIDE = new_list
        _save_overrides()
        return list(new_list)


# ── Straddle defense (1-min monitor + alerts; see app/straddle_defense.py) ────

def is_straddle_defense_enabled(env_default: bool) -> bool:
    with _lock:
        return (_STRADDLE_DEFENSE_ENABLED_OVERRIDE
                if _STRADDLE_DEFENSE_ENABLED_OVERRIDE is not None else env_default)


def set_straddle_defense_enabled(value: bool) -> None:
    global _STRADDLE_DEFENSE_ENABLED_OVERRIDE
    with _lock:
        _STRADDLE_DEFENSE_ENABLED_OVERRIDE = value
        _save_overrides()


def toggle_straddle_defense_enabled(env_default: bool) -> bool:
    global _STRADDLE_DEFENSE_ENABLED_OVERRIDE
    with _lock:
        current = (_STRADDLE_DEFENSE_ENABLED_OVERRIDE
                   if _STRADDLE_DEFENSE_ENABLED_OVERRIDE is not None else env_default)
        _STRADDLE_DEFENSE_ENABLED_OVERRIDE = not current
        _save_overrides()
        return _STRADDLE_DEFENSE_ENABLED_OVERRIDE


_SD_MODES = ("ALERT", "SEMI_AUTO", "AUTO")


def get_straddle_defense_mode(env_default: str) -> str:
    with _lock:
        mode = (_STRADDLE_DEFENSE_MODE_OVERRIDE
                if _STRADDLE_DEFENSE_MODE_OVERRIDE is not None else env_default)
    return mode if mode in _SD_MODES else "ALERT"


def set_straddle_defense_mode(value: Optional[str]) -> None:
    """Pass None (or an unknown mode) to clear the override."""
    global _STRADDLE_DEFENSE_MODE_OVERRIDE
    with _lock:
        _STRADDLE_DEFENSE_MODE_OVERRIDE = value if value in _SD_MODES else None
        _save_overrides()


def cycle_straddle_defense_mode(env_default: str) -> str:
    global _STRADDLE_DEFENSE_MODE_OVERRIDE
    with _lock:
        current = (_STRADDLE_DEFENSE_MODE_OVERRIDE
                   if _STRADDLE_DEFENSE_MODE_OVERRIDE is not None else env_default)
        if current not in _SD_MODES:
            current = "ALERT"
        _STRADDLE_DEFENSE_MODE_OVERRIDE = _SD_MODES[(_SD_MODES.index(current) + 1) % len(_SD_MODES)]
        _save_overrides()
        return _STRADDLE_DEFENSE_MODE_OVERRIDE


# ── Additional risk overrides ─────────────────────────────────────────────────

def get_max_trades_per_day(env_default: int) -> int:
    with _lock:
        return _MAX_TRADES_PER_DAY_OVERRIDE if _MAX_TRADES_PER_DAY_OVERRIDE is not None else env_default


def set_max_trades_per_day(value: Optional[int]) -> None:
    global _MAX_TRADES_PER_DAY_OVERRIDE
    with _lock:
        _MAX_TRADES_PER_DAY_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_max_open_positions(env_default: int) -> int:
    with _lock:
        return _MAX_OPEN_POSITIONS_OVERRIDE if _MAX_OPEN_POSITIONS_OVERRIDE is not None else env_default


def set_max_open_positions(value: Optional[int]) -> None:
    global _MAX_OPEN_POSITIONS_OVERRIDE
    with _lock:
        _MAX_OPEN_POSITIONS_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_capital_per_trade(env_default: float) -> float:
    with _lock:
        return _CAPITAL_PER_TRADE_OVERRIDE if _CAPITAL_PER_TRADE_OVERRIDE is not None else env_default


def set_capital_per_trade(value: Optional[float]) -> None:
    global _CAPITAL_PER_TRADE_OVERRIDE
    with _lock:
        _CAPITAL_PER_TRADE_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_consecutive_losses_limit(env_default: int) -> int:
    with _lock:
        return _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE if _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE is not None else env_default


def set_consecutive_losses_limit(value: Optional[int]) -> None:
    global _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE
    with _lock:
        _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


def get_adx_threshold(env_default: float) -> float:
    with _lock:
        return _ADX_THRESHOLD_OVERRIDE if _ADX_THRESHOLD_OVERRIDE is not None else env_default


def set_adx_threshold(value: Optional[float]) -> None:
    global _ADX_THRESHOLD_OVERRIDE
    with _lock:
        _ADX_THRESHOLD_OVERRIDE = value if (value is not None and value > 0) else None
        _save_overrides()


# ── Hedge rebalance thresholds (see app/hedge_tunables.py for the registry) ──
# These are read inside every hedge tick, so an edit at /control takes effect on
# the next rebalance without a rebuild. Values are stored raw; the registry
# clamps them on the way out, so a hand-edited overrides file cannot arm a
# zero-width band.

def _tunable_key(slug: str, key: str) -> str:
    return f"{slug}.{key}"


def get_hedge_tunable(slug: str, key: str, env_default):
    """Override value for one knob, or `env_default` when none is set."""
    with _lock:
        val = _HEDGE_TUNABLE_OVERRIDES.get(_tunable_key(slug, key))
    return val if val is not None else env_default


def set_hedge_tunable(slug: str, key: str, value) -> None:
    """Store one override. Pass None to clear it and fall back to .env."""
    with _lock:
        k = _tunable_key(slug, key)
        if value is None:
            _HEDGE_TUNABLE_OVERRIDES.pop(k, None)
        else:
            _HEDGE_TUNABLE_OVERRIDES[k] = value
        _save_overrides()


def clear_hedge_tunables(slug: Optional[str] = None) -> None:
    """Reset one engine's thresholds to .env, or every engine's when slug is None."""
    with _lock:
        if slug is None:
            _HEDGE_TUNABLE_OVERRIDES.clear()
        else:
            prefix = f"{slug}."
            for k in [k for k in _HEDGE_TUNABLE_OVERRIDES if k.startswith(prefix)]:
                del _HEDGE_TUNABLE_OVERRIDES[k]
        _save_overrides()


def get_hedge_tunable_overrides() -> dict:
    with _lock:
        return dict(_HEDGE_TUNABLE_OVERRIDES)


def get_all_overrides() -> dict:
    """Return current effective override state for display."""
    with _lock:
        return {
            "paper_mode": _PAPER_MODE,
            "emergency_stop": _EMERGENCY_STOP,
            "max_lots": _MAX_LOTS_OVERRIDE,
            "max_daily_loss": _MAX_DAILY_LOSS_OVERRIDE,
            "sl_pct": _SL_PCT_OVERRIDE,
            "rr_ratio": _RR_RATIO_OVERRIDE,
            "daily_profit_target": _DAILY_PROFIT_TARGET_OVERRIDE,
            "sell_options_profit_pct": _SELL_OPTIONS_PROFIT_PCT_OVERRIDE,
            "entry_window_start": _ENTRY_WINDOW_START_OVERRIDE,
            "entry_window_end": _ENTRY_WINDOW_END_OVERRIDE,
            "no_entry_on_expiry_day": _NO_ENTRY_ON_EXPIRY_DAY_OVERRIDE,
            "trailing_sl_enabled": _TRAILING_SL_ENABLED,
            "window_straddle_enabled": _WINDOW_STRADDLE_ENABLED,
            "ng_hedge_enabled": _NG_HEDGE_ENABLED_OVERRIDE,
            "crude_hedge_enabled": _CRUDE_HEDGE_ENABLED_OVERRIDE,
            "crudeoilm_fmove_hedge_enabled": _CRUDEOILM_FMOVE_HEDGE_ENABLED_OVERRIDE,
            "ng_fmove_hedge_enabled": _NG_FMOVE_HEDGE_ENABLED_OVERRIDE,
            "silverm_hedge_enabled": _SILVERM_HEDGE_ENABLED_OVERRIDE,
            "silverm_ladder_enabled": _SILVERM_LADDER_ENABLED_OVERRIDE,
            "silverm_fastmove_enabled": _SILVERM_FASTMOVE_ENABLED_OVERRIDE,
            "silverm_fastmove_mode": _SILVERM_FASTMOVE_MODE_OVERRIDE,
            "goldm_hedge_enabled": _GOLDM_HEDGE_ENABLED_OVERRIDE,
            "straddle_defense_enabled": _STRADDLE_DEFENSE_ENABLED_OVERRIDE,
            "straddle_defense_mode": _STRADDLE_DEFENSE_MODE_OVERRIDE,
            "partial_booking_enabled": _PARTIAL_BOOKING_ENABLED_OVERRIDE,
            "entry_wings_enabled": _ENTRY_WINGS_ENABLED_OVERRIDE,
            "ema_analyzer_enabled": _EMA_ANALYZER_ENABLED_OVERRIDE,
            "ema_analyzer_underlyings": _EMA_ANALYZER_UNDERLYINGS_OVERRIDE,
            "max_trades_per_day": _MAX_TRADES_PER_DAY_OVERRIDE,
            "max_open_positions": _MAX_OPEN_POSITIONS_OVERRIDE,
            "capital_per_trade": _CAPITAL_PER_TRADE_OVERRIDE,
            "consecutive_losses_limit": _CONSECUTIVE_LOSSES_LIMIT_OVERRIDE,
            "adx_threshold": _ADX_THRESHOLD_OVERRIDE,
            "bnf_hedge_enabled": _BNF_HEDGE_ENABLED_OVERRIDE,
            "bnf_stop_loss_enabled": _BNF_STOP_LOSS_ENABLED_OVERRIDE,
            "goldm_hedge_enabled": _GOLDM_HEDGE_ENABLED_OVERRIDE,
            "scheduled_straddle_enabled": _SCHEDULED_STRADDLE_ENABLED_OVERRIDE,
            "hedge_tunables": dict(_HEDGE_TUNABLE_OVERRIDES),
            "guardian_authority": dict(_GUARDIAN_AUTHORITY),
        }


# ── Guardian authority (Aegis cutover; app/guardian/authority.py) ────────────

def get_guardian_authority() -> dict:
    with _lock:
        return dict(_GUARDIAN_AUTHORITY)


def set_guardian_authority(book: str, on: bool) -> None:
    """Store only. The readiness gate lives in guardian.authority.set_authority."""
    with _lock:
        if on:
            _GUARDIAN_AUTHORITY[book] = True
        else:
            _GUARDIAN_AUTHORITY.pop(book, None)
        _save_overrides()
