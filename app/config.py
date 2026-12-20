from __future__ import annotations

from decimal import Decimal
from enum import Enum
from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict

# Module-level constants — import these directly rather than going through Settings.
IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")


class ProductType(str, Enum):
    NRML = "NRML"
    MIS = "MIS"
    CNC = "CNC"


class ExpiryRule(str, Enum):
    NEAREST_WEEKLY = "NEAREST_WEEKLY"
    NEAREST_MONTHLY = "NEAREST_MONTHLY"


class SizingMode(str, Enum):
    PREMIUM_BASED = "PREMIUM_BASED"
    UNDERLYING_RISK_BASED = "UNDERLYING_RISK_BASED"


class TradeMode(str, Enum):
    # BUY_OPTIONS:  BUY signal → buy CE,  SELL signal → buy PE  (directional)
    # SELL_OPTIONS: BUY signal → sell PE, SELL signal → sell CE  (theta decay, opposite type)
    # RANGE_SELL:   BUY signal → sell CE, SELL signal → sell PE  (contrarian, same type; only when ADX < threshold)
    BUY_OPTIONS = "BUY_OPTIONS"
    SELL_OPTIONS = "SELL_OPTIONS"
    RANGE_SELL = "RANGE_SELL"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── General ───────────────────────────────────────────────────────────────
    DRY_RUN: bool = True
    TRADING_ENABLED: bool = True  # kill switch; False blocks new entries, not exits
    LOG_LEVEL: str = "INFO"
    DATABASE_URL: str = "sqlite:///data/bot.db"

    # ── Security ──────────────────────────────────────────────────────────────
    # WEBHOOK_SECRET is empty by default; auth.py enforces non-empty at runtime
    # when DRY_RUN=False.
    WEBHOOK_SECRET: str = ""
    TV_ALLOWED_IPS: list[str] = [
        "52.89.214.238",
        "34.212.75.30",
        "54.218.53.128",
        "52.32.178.7",
    ]
    DASHBOARD_USERNAME: str = "admin"
    DASHBOARD_PASSWORD: str = ""

    # ── Kite Connect ──────────────────────────────────────────────────────────
    KITE_API_KEY: str = ""
    KITE_API_SECRET: str = ""
    KITE_REDIRECT_URL: str = ""
    KITE_ACCESS_TOKEN_FILE: str = "data/access_token.enc"
    KITE_MAX_TOKEN_AGE_HOURS: int = 20
    EXPECTED_EGRESS_IP: str = ""  # must match IP registered on developers.kite.trade
    PYOTP_AUTO_LOGIN: bool = False  # unofficial; keep False unless you accept Zerodha's stance
    KITE_USER_ID: str = ""          # required when PYOTP_AUTO_LOGIN=true
    KITE_PASSWORD: str = ""         # required when PYOTP_AUTO_LOGIN=true
    KITE_TOTP_SECRET: str = ""      # required when PYOTP_AUTO_LOGIN=true
    KITE_AUTO_LOGIN_TIME: str = "07:45"  # HH:MM IST; auto-login cron time

    # ── Telegram ──────────────────────────────────────────────────────────────
    TELEGRAM_BOT_TOKEN: str = ""  # notifier is a no-op when empty
    TELEGRAM_CHAT_ID: str = ""

    # ── Aegis Phase 1: ledger + order gateway (shadow) ───────────────────────
    # Which account this process trades. Every ledger event carries it, so a
    # second instance (the spouse's account) can share the database later
    # without its rows mixing with this one's.
    INSTANCE_ID: str = "A"
    # ── Aegis item 12: people and instances ──────────────────────────────────
    # Shown on the sign-in page and the app header ("Main", "Second", …).
    INSTANCE_LABEL: str = ""
    # Env-only and deliberately not a UI toggle: False makes this process
    # paper-only. Paper mode is forced on, the PAPER→LIVE flip is refused, and the
    # order gateway and GTT placement refuse any real broker write. A new
    # instance starts with this False and stays so until its owner edits .env.
    INSTANCE_LIVE_ALLOWED: bool = True
    # Every instance the sign-in picker offers, as ID|label|base-url entries
    # separated by ';' e.g. "A|Main|https://x.example;B|Second|https://b.x.example".
    # Each instance keeps its own users, database and broker token; the picker
    # only links between them.
    AEGIS_INSTANCES: str = ""
    # Append-only event ledger (app/ledger.py). Shadow only: nothing reads it to
    # trade, so turning it off changes no order the bot places.
    LEDGER_ENABLED: bool = True
    # The gateway notes (never blocks, in Phase 1) a second identical order from
    # the same engine inside this window.
    GATEWAY_DUPLICATE_WINDOW_SEC: float = 20.0
    # Every hedge order (hedge_core._limit_then_market: band, F-move, fast-move,
    # ladder, BNF, vega guard, ITM roll) goes to Kite tagged orders.HEDGE_TAG, so
    # the watcher never books a hedge fill as a straddle leg's GTT exit (which
    # also squared off the paired leg). Their P&L reaches the daily-loss cap via
    # the ledger instead (ledger.hedge_realized_pnl). false = old untagged flow.
    HEDGE_ORDER_TAGGING: bool = True

    # ── Risk ──────────────────────────────────────────────────────────────────
    DAILY_PROFIT_TARGET: float = 0.0   # ₹ daily profit cap; 0 = disabled; new entries blocked once hit
    CAPITAL_PER_TRADE: float = 100_000.0      # ₹ premium budget per trade
    TOTAL_CAPITAL: float = 100_000.0          # ₹ 1 Lakh; base for % loss cap
    RISK_PER_TRADE_PCT: float = 1.0           # used in UNDERLYING_RISK_BASED mode
    MAX_DAILY_LOSS_ABS: float = 10_000.0      # ₹ absolute daily loss cap
    MAX_TRADES_PER_DAY: int = 15
    MAX_OPEN_POSITIONS: int = 10
    MAX_LOTS_PER_ORDER: int = 5               # exchange freeze-quantity guard for futures
    MAX_LOTS_PER_TRADE: int = 1               # hard cap: at most 1 lot per trade, all instruments
    CONSECUTIVE_LOSSES_LIMIT: int = 5         # circuit breaker; resets only on manual intervention
    RR_RATIO: float = 2.0                     # target_dist = RR_RATIO × sl_dist
    MARKET_PROTECTION_PCT: float = -1.0       # -1 = kiteconnect default; mandatory on MARKET/SL-M

    # ── Product ───────────────────────────────────────────────────────────────
    PRODUCT_TYPE: ProductType = ProductType.NRML

    # ── Options (v2) ──────────────────────────────────────────────────────────
    NO_ENTRY_ON_EXPIRY_DAY: bool = True      # block SELL_OPTIONS on weekly expiry day
    SELL_OPTIONS_PROFIT_PCT: float = 0.50    # fallback flat target (used only when /control override is set)
    # Formula-based profit target: target_pct = max(FLOOR, BASE − fill × SLOPE)
    # At ₹100 → ~52%, ₹300 → ~46%, ₹500 → ~40%, ₹700 → ~34%, ₹1000+ → 25% floor
    SELL_OPTIONS_PROFIT_BASE: float = 0.55   # starting % at zero premium
    SELL_OPTIONS_PROFIT_SLOPE: float = 0.0003 # % reduction per ₹1 of premium
    SELL_OPTIONS_PROFIT_FLOOR: float = 0.25  # minimum target % regardless of premium
    TARGET_DELTA: float = 0.65
    DELTA_FALLBACK_STEPS: list[float] = [0.50, 0.35, 0.25]  # tried in order when primary delta strike exceeds capital
    SELL_OPTIONS_TARGET_DELTA: float = 0.50          # ATM for writing options (SELL_OPTIONS mode)
    SELL_OPTIONS_DELTA_FALLBACK_STEPS: list[float] = [0.40, 0.30, 0.20]  # OTM fallback for writing
    SELL_OPTIONS_MAX_LOTS: int = 1                   # hard cap on lots per trade when writing options; margin-based, not premium-based
    DELTA_TOLERANCE: float = 0.05
    OPTION_EXPIRY_RULE: ExpiryRule = ExpiryRule.NEAREST_WEEKLY
    MIN_DAYS_TO_EXPIRY_INDEX: int = 1
    MIN_DAYS_TO_EXPIRY_STOCK: int = 2
    WEEKLY_INDICES: list[str] = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
    SKIP_EXPIRY_DAY_CUTOFF_HOUR: int = 14    # legacy; superseded by SKIP_EXPIRY_CUTOFF_NSE
    SKIP_EXPIRY_DAY_CUTOFF_MINUTE: int = 30
    SKIP_EXPIRY_CUTOFF_NSE: str = "14:30"    # HH:MM IST; roll NSE expiry after this time
    SKIP_EXPIRY_CUTOFF_MCX: str = "22:00"    # HH:MM IST; roll MCX expiry after this time
    SESSION_CLOSE_NSE: str = "15:30"         # HH:MM IST; used for time_to_expiry in greeks
    SESSION_CLOSE_MCX: str = "23:30"
    MCX_FEED_MAX_STALE_SEC: int = 180        # last_trade_time older than this = dead feed, engines hold
    MCX_FEED_REANCHOR_AFTER_MIN: int = 15    # feed gap this long invalidates the anchor (holiday 17:00 open)
    SL_PREMIUM_PCT: float = 0.15             # Option A: SL if premium drops 15%; target = 2× SL dist (30%)
    USE_DELTA_TRANSLATED_SL: bool = False    # Option B: translate underlying SL via delta
    MIN_OPTION_PREMIUM_INDEX: float = 5.0    # ₹; sub-₹5 index options are illiquid
    MIN_OPTION_PREMIUM_STOCK: float = 2.0
    MIN_OI_INDEX: int = 1_000
    MIN_OI_STOCK: int = 100
    MAX_SPREAD_PCT: float = 0.05             # 5% of LTP bid-ask limit
    SIZING_MODE: SizingMode = SizingMode.PREMIUM_BASED
    TRADE_MODE: TradeMode = TradeMode.BUY_OPTIONS   # override in .env; can also be toggled live via /trade-mode/toggle
    ADX_THRESHOLD: float = 20.0                     # RANGE_SELL mode: skip trade when ADX >= this value
    RISK_FREE_RATE: float = 0.065            # India 10-yr G-sec proxy for Black-Scholes / Black-76
    DIVIDEND_YIELD_DEFAULT: float = 0.0     # q for all underlyings not in OVERRIDES
    DIVIDEND_YIELD_OVERRIDES: dict[str, float] = {}  # per-symbol q; e.g. {"INFY": 0.025}
    NATURAL_GAS_NAMES: list[str] = ["NATURALGAS", "NATGASMINI"]  # route to future, not option
    # MCX lot units: number of underlying units per lot (Kite quotes LTP per unit, orders in lots).
    # Kite instruments.csv stores lot_size=1 for MCX options; this map supplies the true contract size.
    MCX_LOT_UNITS: dict[str, int] = {
        "CRUDEOIL":   100,   # barrels/lot; LTP in INR/barrel
        "CRUDEOILM":  10,    # barrels/lot; LTP in INR/barrel
        "NATURALGAS": 1250,  # MMBtu/lot;   LTP in INR/MMBtu (routes to FUT but included for completeness)
        "NATGASMINI": 250,   # MMBtu/lot
        "GOLD":       100,   # × 10g units/lot (1 lot = 1 kg = 100 × 10 g); LTP in INR/10 g
        "GOLDM":      10,    # × 10g units/lot (1 lot = 100 g)
        "GOLDPETAL":  1,     # gram/lot; LTP in INR/gram
        "SILVER":     30,    # kg/lot (1 lot = 30 kg); LTP in INR/kg
        "SILVERM":    5,     # kg/lot (1 lot = 5 kg)
        "SILVERMIC":  1,     # kg/lot (1 lot = 1 kg)
        "COPPER":     2500,  # kg/lot (1 lot = 2.5 MT); LTP in INR/kg
        "ZINC":       5000,  # kg/lot (1 lot = 5 MT)
        "LEAD":       5000,  # kg/lot (1 lot = 5 MT)
        "ALUMINIUM":  5000,  # kg/lot (1 lot = 5 MT)
        "NICKEL":     1500,  # kg/lot (1 lot = 1500 kg)
    }
    FUTURES_SL_PCT: float = 0.015   # SL distance as fraction of price for futures (NG, CRUDE, etc.)
    EQUITY_SL_PCT: float = 0.01     # SL = 1% of fill price for CNC equity trades; target = RR_RATIO × SL

    # ── Risk module (risk.py) — Decimal for monetary precision ───────────────
    RISK_PCT: Decimal = Decimal("0.05")        # 5% per-trade risk fraction → ₹5,000 on ₹1L capital (futures sizing)
    MAX_DAILY_LOSS: Decimal = Decimal("10000") # absolute ₹ daily loss cap for risk.py
    SL_PERCENT: Decimal = Decimal("0.008")     # 0.8% futures SL distance fraction (risk.py default)

    # ── Breakeven & Trail (on option premium; future price for NATURALGAS) ────
    # BUY CE at ₹100, SL_PREMIUM_PCT=30% → SL=₹70, risk=₹30:
    #   breakeven  : premium ≥ entry + BREAKEVEN_RR × risk  (₹130) → GTT SL → entry
    #   trail start: premium ≥ entry + TRAIL_RR × risk      (₹145) → trail activates
    #   trailing SL: current_premium − TRAIL_DISTANCE_RR × risk (₹15); never decreases
    # Trail fires only on TradingView "TRAIL" webhook (bar-close); never tick-level.
    BREAKEVEN_RR: float = 1.0
    TRAIL_RR: float = 1.5
    TRAIL_DISTANCE_RR: float = 0.5

    # ── Scheduler (IST, "HH:MM") ──────────────────────────────────────────────
    SCHEDULER_HOUR_IST: int = 8    # hour for daily_session_check cron job
    SCHEDULER_MINUTE_IST: int = 0  # minute for daily_session_check cron job
    LOGIN_REMINDER_TIME: str = "07:30"
    INSTRUMENTS_REFRESH_TIME: str = "08:30"
    NSE_SQUAREOFF_TIME: str = "15:25"   # daily EOD squareoff for open NFO positions
    MCX_SQUAREOFF_TIME: str = "23:25"
    ENTRY_WINDOW_START: str = "09:30"         # HH:MM IST; block new entries before this
    ENTRY_WINDOW_END: str = "15:00"           # HH:MM IST; block new entries after this (MCX uses 23:00)
    EXPIRY_DAY_SQUAREOFF_TIME: str = "14:00"  # HH:MM IST; close expiry-day NFO positions early

    # ── Symbol / Instruments ──────────────────────────────────────────────────
    INSTRUMENTS_CSV_PATH: str = "data/instruments.csv"
    ROLLOVER_DAYS_BEFORE_EXPIRY: int = 1
    ATR_MULTIPLIER: float = 1.5
    NIFTY_FREEZE_QTY: int = 1800         # exchange single-order limit; slice via iceberg above this
    BANKNIFTY_FREEZE_QTY: int = 900

    # ── Encryption (token-at-rest) ────────────────────────────────────────────
    # Random 32+ char string; used to derive Fernet key via PBKDF2 for access_token encryption.
    SECRET_KEY: str = ""
    PBKDF2_ITERATIONS: int = 600_000   # OWASP 2023 minimum; tune so derivation takes ~100ms on your hardware

    # ── Rate limiting & retry ─────────────────────────────────────────────────
    MAX_OPS: int = 10                    # Kite API cap; above requires SEBI algo registration
    WEBHOOK_RATE_LIMIT_PER_MINUTE: int = 60  # per-IP token bucket capacity for inbound webhooks
    BACKOFF_MAX_TRIES: int = 5
    BACKOFF_INITIAL_WAIT_SECS: float = 1.0

    # ── Straddle ──────────────────────────────────────────────────────────────
    STRADDLE_STRIKE_INTERVAL: float = 2.5       # fallback strike spacing when not in STRADDLE_STRIKE_INTERVALS
    STRADDLE_STRIKE_INTERVALS: dict[str, float] = {
        "NATURALGAS": 5.0, "NATGASMINI": 2.5,
        "CRUDEOIL": 50.0,
        "NIFTY": 50.0, "BANKNIFTY": 100.0, "FINNIFTY": 50.0,
        "MIDCPNIFTY": 25.0, "SENSEX": 100.0,
    }
    STRADDLE_MAX_SPREAD_PCT: float = 1.0        # max bid-ask spread % per leg (1% default)
    STRADDLE_SL_MULTIPLIER: float = 1.5         # combined SL = net_credit × this
    STRADDLE_PER_LEG_SL_MULTIPLIER: float = 1.5 # per-leg hard SL = entry_premium × this
    STRADDLE_FILL_TIMEOUT_SECS: int = 5         # seconds to wait for concurrent leg fills
    STRADDLE_DELTA_TOLERANCE: float = 0.15      # ATM sanity: expect |delta| in 0.35–0.65
    OCO_SLIPPAGE_BUFFER_PCT: float = 0.002      # GTT limit offset from trigger (0.2%) to fill on gap moves

    # ── Scheduled straddle ────────────────────────────────────────────────────
    SCHEDULED_STRADDLE_ENABLED: bool = False
    NG_STRADDLE_TIME: str = "22:05"
    NG_STRADDLE_QTY: int = 1
    NG_STRADDLE_ADX_THRESHOLD: float = 25.0   # skip if ADX >= this
    STRADDLE_SQUAREOFF_TIME: str = "23:20"    # HH:MM IST

    # ── Straddle defense (monitor + IV-expansion wing hedging) ────────────────
    STRADDLE_DEFENSE_ENABLED: bool = False           # live-toggleable at /control
    STRADDLE_DEFENSE_DRAWDOWN_TRIGGER: float = 5000.0  # ₹ drawdown from peak straddle MTM
    STRADDLE_DEFENSE_IV_SAMPLES: int = 3             # consecutive rising IV deltas to confirm expansion
    STRADDLE_DEFENSE_MAX_ALERTS_PER_DAY: int = 2     # per straddle; hysteresis
    STRADDLE_DEFENSE_REARM_MINUTES: int = 20         # quiet period after an alert
    STRADDLE_DEFENSE_PREHEDGE_TIME: str = "17:45"    # daily pre-hedge window (IST; "" disables)
    # Phase 2: execution. ALERT = notify only. SEMI_AUTO = build wing proposal,
    # execute on two-tap approval at /control. AUTO = place wings unattended —
    # additionally hard-gated by STRADDLE_DEFENSE_AUTO_EXECUTE (env-only).
    STRADDLE_DEFENSE_MODE: str = "ALERT"             # ALERT | SEMI_AUTO | AUTO (cyclable at /control)
    STRADDLE_DEFENSE_AUTO_EXECUTE: bool = False      # env-only master gate for AUTO placement
    STRADDLE_DEFENSE_WING_STEPS: int = 2             # wing distance from short strike, in strike intervals
    STRADDLE_DEFENSE_MAX_HEDGE_COST: float = 6000.0  # ₹/day hedge-premium budget cap
    STRADDLE_DEFENSE_PROPOSAL_TTL_MINUTES: int = 10  # SEMI_AUTO proposal expiry
    STRADDLE_DEFENSE_SUSPEND_GTT: bool = True        # suspend short-leg GTT SLs while wings are on
    STRADDLE_DEFENSE_UNWIND_TIME: str = "20:45"      # scheduled wing exit after IV cool-off ("" disables)
    STRADDLE_DEFENSE_FORCE_UNWIND_TIME: str = "23:10"  # hard cutoff — unwind before straddle squareoff

    # ── Defined-risk straddle: buy wings at entry ─────────────────────────────
    # Protection goes on BEFORE the short legs, so the straddle is an iron
    # butterfly from t=0 instead of waiting for the defense monitor to react.
    STRADDLE_ENTRY_WINGS_ENABLED: bool = False       # live-toggleable at /control
    STRADDLE_ENTRY_WING_STEPS: int = 3               # wing distance from ATM, in strike intervals
    STRADDLE_ENTRY_WING_MAX_COST_PCT: float = 0.35   # skip wings above this share of straddle credit
    STRADDLE_ENTRY_WINGS_REQUIRED: bool = False      # True = no wings, no straddle

    # ── Partial profit booking (1-min cron) ───────────────────────────────────
    # Books part of a winning position once it has travelled far enough toward
    # target, then re-arms the GTT on the remainder at breakeven.
    PARTIAL_BOOKING_ENABLED: bool = False            # live-toggleable at /control
    PARTIAL_BOOK_TRIGGER_PCT: float = 0.60           # share of the entry→target distance
    PARTIAL_BOOK_QTY_PCT: float = 0.50               # share of open qty to book
    PARTIAL_BOOK_MOVE_SL_TO_BREAKEVEN: bool = True   # remainder rides risk-free after booking

    # ── ADX (for scheduled straddle gate) ─────────────────────────────────────
    ADX_PERIOD: int = 14
    ADX_CANDLE_INTERVAL: str = "10minute"     # Kite interval string for historical candles

    # ── EMA trend/crossover analyzer (1-min cron) ─────────────────────────────
    # Monitors 1-min candles for an EMA-fast/EMA-slow crossover confirmed by the
    # slow-EMA slope; on agreement, buys a long CE (bullish) or long PE (bearish)
    # through the normal alert pipeline with a fixed ₹ SL / ₹ target GTT band.
    # Default OFF and paper-first — enable at /control after a paper track record.
    EMA_ANALYZER_ENABLED: bool = False               # live-toggleable at /control
    EMA_ANALYZER_UNDERLYINGS: list[str] = ["NIFTY"]  # default active scrips; runtime-overridable at /control
    EMA_ANALYZER_ALLOWED_UNDERLYINGS: list[str] = [  # menu shown in the /control scrip picker
        "NIFTY", "BANKNIFTY", "CRUDEOILM", "NATURALGAS", "GOLDM", "SILVERM",
    ]
    EMA_ANALYZER_FAST: int = 9                        # fast EMA period
    EMA_ANALYZER_SLOW: int = 39                       # slow EMA period
    EMA_ANALYZER_SLOPE_LOOKBACK: int = 5             # bars over which slow-EMA slope is measured
    EMA_ANALYZER_SLOPE_MIN_PCT: float = 0.0003       # min |slow-EMA % change| over lookback to call a trend
    EMA_ANALYZER_CANDLE_INTERVAL: str = "minute"     # Kite historical interval
    EMA_ANALYZER_SL_INR: float = 3000.0              # fixed ₹ stop-loss band per position
    EMA_ANALYZER_TARGET_INR: float = 6000.0          # fixed ₹ target band per position
    EMA_ANALYZER_EXIT_ON_OPPOSITE: bool = False      # True = close open leg on an opposite crossover
    EMA_ANALYZER_SKIP_EXPIRY_DAY: bool = True        # skip new long-option entries on expiry day (theta/pin risk)

    # ── NATURALGAS delta hedge (5-min cron) ───────────────────────────────────
    NG_DELTA_HEDGE_ENABLED: bool = False
    NG_DELTA_HEDGE_THRESHOLD: float = 400.0   # mmBtu; flat band used only when ADX is unavailable
    NG_DELTA_HEDGE_LIMIT_WAIT_SEC: int = 20   # cancel + MARKET escalation after this

    # ── NG hedge band sizing ──────────────────────────────────────────────────
    # Hedge count scales as gamma²/band², and gamma scales linearly with lots —
    # so a flat band means 3x the lots costs ~9x the trades. Scaling the band as
    # lots^(2/3) (Whalley-Wilmott) holds the trade count to ~2x instead.
    #   band = BASE x (n_lots / REF_LOTS)^EXPONENT x adx_mult x side_mult x escalation
    # The band base is derived from LIVE front-month futures price each tick:
    #     band_units = HEDGE_BAND_NOTIONAL_INR / F x vol_factor
    # The job already fetches F for the delta model, so this is free. A constant
    # denominated in contract units silently drifts in risk terms whenever the
    # underlying re-rates (crude 5500 -> 7963 moved it ~45% with nothing to
    # flag it); a rupee-denominated one self-corrects and is shared by every
    # underlying. vol_factor is dimensionless and stays put as prices move.
    HEDGE_BAND_NOTIONAL_INR: float = 96_250.0   # = NG 350 mmBtu x F 275
    NG_HEDGE_VOL_FACTOR: float = 1.0            # NG is the calibration reference
    # Crude: 1.0 = notional parity (12.1 bbl), 1.75 = volatility parity (21.2).
    # 1.32 is the midpoint (16.0 bbl) — see the CRUDEOILM block below.
    CRUDEOILM_HEDGE_VOL_FACTOR: float = 1.32

    NG_HEDGE_BAND_BASE: float = 350.0         # fallback only: used if F is unusable
    NG_HEDGE_BAND_REF_LOTS: int = 10          # total short option lots the BASE is calibrated for
    NG_HEDGE_BAND_EXPONENT: float = 0.667     # 0 = flat band, 1 = linear in lots
    NG_HEDGE_BAND_MIN: float = 300.0          # mmBtu floor after all multipliers
    NG_HEDGE_BAND_MAX: float = 2000.0         # mmBtu ceiling after all multipliers

    # Hedge sizing: solve for the lots that land |δ| back inside the band rather
    # than firing a fixed 1-2 lots and re-triggering on the next tick.
    NG_HEDGE_RESIDUAL_RATIO: float = 0.4      # aim for |δ| = this x band (0 = hedge to flat)
    NG_HEDGE_MAX_LOTS_PER_TICK: int = 6       # hard cap on a single rebalance

    # Trend awareness: ADX(10-min) lags ~30 min, so confirm with δ velocity too.
    NG_HEDGE_VELOCITY_SAMPLES: int = 3        # consecutive same-direction δ samples = trending
    NG_HEDGE_ADVERSE_MULT: float = 0.7        # tighter band when δ is drifting away from zero
    NG_HEDGE_FAVOURABLE_MULT: float = 1.5     # wider band when δ is reverting on its own

    # Expiry-day skip: hedge is bypassed when time-to-expiry is below this.
    # Default = 1 day (avoid paying round-trip spread on premium that will evaporate).
    # Set to 0.0 to allow hedging up to the moment of expiry (accepts higher gamma risk).
    NG_HEDGE_MIN_T_YEARS: float = 1.0 / 365

    # Circuit breakers
    NG_HEDGE_COOLDOWN_MIN: int = 10           # min gap between hedges (0 disables)
    NG_HEDGE_COOLDOWN_BYPASS_MULT: float = 2.0   # |δ| above this x band ignores the cooldown
    NG_HEDGE_ESCALATION_PCT: float = 0.15     # widen band this much per hedge already done today
    NG_HEDGE_WIDEN_CAP: float = 0.0           # cap on ADX-regime x escalation widening (0 = no cap)
    NG_HEDGE_FREEZE_BEFORE_MIN: int = 20      # no new hedges this close to STRADDLE_SQUAREOFF_TIME
    NG_HEDGE_FREEZE_BYPASS_MULT: float = 3.0  # |δ| above this x band hedges anyway

    # Opt-in: skip hedging entirely while |δ| is shrinking on its own. Largely
    # subsumed by NG_HEDGE_FAVOURABLE_MULT — enable only to A/B the harder rule.
    NG_HEDGE_REVERSION_SKIP: bool = False
    NG_HEDGE_REVERSION_OVERRIDE_MULT: float = 1.8  # |δ| above this x band hedges regardless

    NG_HEDGE_STATE_PATH: str = "data/ng_hedge_state.json"  # per-underlying cooldown + δ history

    # Cadence. The job wakes every minute and each underlying picks its rhythm:
    # due when (minute % interval) == phase. NG uses odd minutes so it never
    # lands on :00, the most contended slot in the scheduler.
    NG_HEDGE_INTERVAL_MIN: int = 2            # :01 :03 :05 … :59
    NG_HEDGE_PHASE_MIN: int = 1

    # ── NATURALGAS F-move delta hedge (the SECOND NG trigger) ────────────────
    # Fires on futures-price travel from the last hedge fill, not on |δ| leaving
    # a band. Mirror of the CRUDEOILM F-move engine; see app/ng_fmove_hedge.py.
    # ENABLE ONE OR THE OTHER: this and the band engine share no state, so with
    # both on they hedge the same book twice on different clocks.
    #
    # Trigger sizing, against crude's ₹100/bbl on F=7963 (= 1.26% of F):
    #   notional parity   0.0126 x 275            = ₹3.46/mmBtu
    #   volatility parity 3.46 x (2.0% / 3.5%)    = ₹1.98/mmBtu
    # ₹3.00 is near the midpoint, matching how CRUDEOILM's vol_factor (1.32) was
    # picked between the same two anchors. Re-derive if NG re-rates materially.
    NG_FMOVE_HEDGE_ENABLED: bool = False        # live-toggleable at /control
    NG_FMOVE_HEDGE_TRIGGER_INR: float = 3.0     # ₹/mmBtu move from anchor
    # 625 mmBtu = delta of ONE ATM lot (0.5 x 1250). Below this a single lot
    # overshoots and flips the sign of δ — NG's granularity ratio is 0.56 where
    # crude's is 3.2. The band engine still catches sub-lot drift. Do not lower
    # without re-reading the granularity rule in docs/claude/delta-hedge.md.
    NG_FMOVE_HEDGE_MIN_DELTA_UNITS: float = 625.0
    NG_FMOVE_HEDGE_MAX_LOTS_PER_TICK: int = 3
    NG_FMOVE_HEDGE_COOLDOWN_MIN: int = 5
    NG_FMOVE_HEDGE_MAX_HEDGES_PER_DAY: int = 20
    NG_FMOVE_HEDGE_STATE_PATH: str = "data/ng_fmove_hedge_state.json"

    # ── NG vega guard (app/vega_guard.py) — rides the NG band tick ───────────
    # OFF = not evaluated. ALERT = tracks IV episodes and Telegrams the orders it
    # WOULD place; hedging behaviour is unchanged. LIVE = buys back shorts and
    # switches δ rebalancing to buy-only while an episode is open. Env-only on
    # purpose: arming live orders should take a deliberate edit + restart.
    NG_VEGA_GUARD_MODE: str = "OFF"
    NG_VEGA_GUARD_ENABLED: int = 1              # live /control on/off; mode above says what "on" means
    # Ladder: IV rise above the anchor (vol pts) → % of episode-start short vega cut.
    # A rung with 0 pp ends the ladder; each rung must rise in both columns.
    NG_VEGA_GUARD_L1_PP: float = 2.0
    NG_VEGA_GUARD_L1_CUT: float = 40.0
    NG_VEGA_GUARD_L2_PP: float = 3.0
    NG_VEGA_GUARD_L2_CUT: float = 60.0
    NG_VEGA_GUARD_L3_PP: float = 4.0
    NG_VEGA_GUARD_L3_CUT: float = 75.0
    NG_VEGA_GUARD_HOLD_MIN: int = 15            # a level must hold this long before acting
    NG_VEGA_GUARD_SMOOTH_MIN: int = 10          # day low = lowest 10-min median IV (not a single print)
    NG_VEGA_GUARD_OPEN_SKIP_MIN: int = 5        # ignore the first minutes of the session (thin books)
    NG_VEGA_GUARD_END_PP: float = 0.5           # episode ends when IV is back within this of the anchor
    NG_VEGA_GUARD_TREND_BIAS: float = 0.25      # post-hedge δ target = trend sign x this x band
    NG_VEGA_GUARD_MAX_OPT_LOTS: int = 10        # cap on options bought in one step
    NG_VEGA_GUARD_MAX_MINI_LOTS: int = 10       # cap on NATGASMINI lots in one step
    NG_VEGA_GUARD_ACTIVE_FROM: int = 1800       # HHMM IST — episodes start / step up only from here
    NG_VEGA_GUARD_ACTIVE_UNTIL: int = 2320      # HHMM IST — ...until here
    NG_VEGA_GUARD_ALL_DAY: int = 0              # 1 = active from the session open, ignoring ACTIVE_FROM
    NG_VEGA_GUARD_STATE_PATH: str = "data/ng_vega_guard_state.json"

    # ── NG deep-ITM roll (app/itm_roll.py) — first rung of the band + F-move hedges
    NG_ITM_ROLL_ENABLED: int = 0                # 1 = buy back deep-ITM losing shorts before SELL/BUY/FUT
    NG_ITM_ROLL_DELTA: float = 0.65             # a short is "deep ITM" at |δ| ≥ this
    NG_ITM_ROLL_MAX_BUYBACK_LOTS: int = 10      # cap on lots bought back in one roll
    NG_ITM_ROLL_SELL_ROLLS_PER_DAY: int = 2     # rolls/day that may also SELL ATM; after that buy-back only
    NG_ITM_ROLL_MIN_DAYS_FOR_SELL: float = 3.0  # no ATM sell this close to expiry (gamma)
    NG_ITM_ROLL_MAX_SPREAD_PCT: float = 5.0     # skip a leg whose bid-ask spread is wider than this % of mid
    NG_ITM_ROLL_STATE_PATH: str = "data/ng_itm_roll_state.json"

    # ── NG live-price wake (app/tick_trigger.py) — runs the NG hedge jobs early on a fast move
    NG_TICK_TRIGGER_ENABLED: int = 0            # 1 = watch the NG future's ticks and wake the hedges
    NG_TICK_TRIGGER_WAKE_MOVE_INR: float = 1.0  # wake when F has moved this much (₹/mmBtu) since the last wake
    NG_TICK_TRIGGER_MIN_GAP_SEC: int = 15       # at most one wake per this many seconds (REST budget)
    # Same wake for the other MCX books; default move ≈ 1/3 of each price trigger
    CRUDEOILM_TICK_TRIGGER_ENABLED: int = 0
    CRUDEOILM_TICK_TRIGGER_WAKE_MOVE_INR: float = 30.0   # ₹/bbl (F-move trigger ₹100)
    CRUDEOILM_TICK_TRIGGER_MIN_GAP_SEC: int = 15
    GOLDM_TICK_TRIGGER_ENABLED: int = 0
    GOLDM_TICK_TRIGGER_WAKE_MOVE_INR: float = 150.0      # ₹/10g (checkpoint trigger ₹500)
    GOLDM_TICK_TRIGGER_MIN_GAP_SEC: int = 15
    SILVERM_TICK_TRIGGER_ENABLED: int = 0
    SILVERM_TICK_TRIGGER_WAKE_MOVE_INR: float = 500.0    # ₹/kg (F-move trigger ₹1500)
    SILVERM_TICK_TRIGGER_MIN_GAP_SEC: int = 15

    # ── CRUDEOILM delta hedge ─────────────────────────────────────────────────
    # Band bounds are in BARRELS, not mmBtu — CRUDEOILM lots are 10 bbl against
    # NG's 1250 mmBtu. Calibrated at F_ng=275, F_crude=7963 against NG's 350
    # mmBtu band (= ₹96,250 of delta-notional):
    #   notional parity   350 x 275 / 7963      = 12.1 bbl  (same ₹ per 1-unit move)
    #   volatility parity 12.1 x (3.5% / 2.0%)  = 21.2 bbl  (same daily P&L swing,
    #                                                        hence similar trade count)
    # 16.0 is the midpoint (16.6). Notional parity alone would hedge crude more
    # eagerly than NG relative to how far crude actually moves; volatility parity
    # alone overshoots on absolute risk.
    # NOTE: price-dependent. Re-derive if either leg re-rates materially — crude
    # moving 5500 -> 7963 changes what "16 bbl" means by ~45%, with nothing in the
    # system to flag it. The vol ratio is an estimate; `iv_snapshots` has the data
    # to measure it properly.
    # Crude is the more granular of the two: one ATM lot carries ~5 bbl of delta
    # against a ~16 bbl band (ratio 3.2), where NG's ATM lot is ~625 mmBtu
    # against a 350 mmBtu band (ratio 0.56) — so crude can actually land inside
    # its band, while NG always overshoots slightly.
    CRUDEOILM_HEDGE_ENABLED: bool = False     # live-toggleable at /control
    CRUDEOILM_HEDGE_BAND_BASE: float = 16.0   # fallback only: used if F is unusable
    CRUDEOILM_HEDGE_BAND_REF_LOTS: int = 10
    # Floor must stay <= base x NG_HEDGE_ADVERSE_MULT (16 x 0.7 = 11.2), or the
    # clamp silently cancels the trend-tightening at reference size. 11.0 still
    # clears the granularity rule: 11.0 / (0.5 x 10) = 2.2 >= 2.
    CRUDEOILM_HEDGE_BAND_MIN: float = 11.0
    CRUDEOILM_HEDGE_BAND_MAX: float = 22.0
    CRUDEOILM_HEDGE_INTERVAL_MIN: int = 5     # :02 :07 :12 … :57
    CRUDEOILM_HEDGE_PHASE_MIN: int = 2
    CRUDEOILM_HEDGE_VELOCITY_SAMPLES: int = 2  # 2 x 5 min = 10-min trend window

    # ── CRUDEOILM F-move delta hedge (SELL-options-only, price-triggered) ────
    # Separate mechanism from the band-based CRUDEOILM_HEDGE_* above. Fires when
    # front-month FUT moves >= trigger from last hedge fill AND |δ| is growing.
    # Sells ATM CE (if δ>0) or ATM PE (if δ<0), sized to zero net δ, capped.
    # Live-toggleable at /control.
    CRUDEOILM_FMOVE_HEDGE_ENABLED: bool = False
    CRUDEOILM_FMOVE_HEDGE_TRIGGER_INR: float = 100.0     # ₹/bbl move from anchor
    CRUDEOILM_FMOVE_HEDGE_MIN_DELTA_UNITS: float = 5.0   # skip if |δ| below this
    CRUDEOILM_FMOVE_HEDGE_MAX_LOTS_PER_TICK: int = 3     # cap per hedge fire
    CRUDEOILM_FMOVE_HEDGE_COOLDOWN_MIN: int = 5          # min gap between hedges
    CRUDEOILM_FMOVE_HEDGE_MAX_HEDGES_PER_DAY: int = 20
    CRUDEOILM_FMOVE_HEDGE_STATE_PATH: str = "data/crudeoilm_fmove_hedge_state.json"

    # ── SILVERM F-move delta hedge (BUY OTM wings, price-triggered) ──────────
    # Silver's ₹/kg is 20-100× crude/gas, so notional-parity bands collapse
    # below one ATM lot's granularity (see CLAUDE.md granularity rule). This
    # hedger fires on futures-price movement from the last hedge fill and BUYs
    # OTM options as wings — never futures (5-kg lot = coarse) and never SELLs
    # (would add short γ to an already short-γ book). Turns the position into
    # an iron condor/butterfly over time. Live-toggleable at /control.
    SILVERM_HEDGE_ENABLED: bool = False
    SILVERM_HEDGE_TRIGGER_INR: float = 1500.0    # ₹/kg move from anchor (~0.6%)
    # Accept hedge if book |δ| ≤ this after. Was 1.0 when the hedger BUILT long
    # OTM wings (≈1.0-1.4 kg Δ/lot). The ladder now SELLs first, and an ATM
    # short is ≈2.5 kg/lot — at 1.0 kg every single hedge would land outside
    # the band with δ sign-flipped, and fire again next tick.
    SILVERM_HEDGE_MAX_RESIDUAL_KG: float = 2.6
    # Futures are 5 kg of δ per lot. On a book whose tolerance is 2.6 kg one
    # FUT lot can leave |δ| larger than before the hedge. Kill switch for the
    # last ladder rung; options-only when False.
    SILVERM_HEDGE_ALLOW_FUTURES: bool = True
    SILVERM_HEDGE_MAX_LOTS_PER_STEP: int = 3     # cap lots per hedge fire
    SILVERM_HEDGE_WING_MIN_OI: int = 200         # skip wing strikes thinner than this
    SILVERM_HEDGE_WING_MIN_DELTA: float = 0.10   # skip wings with |δ| < this (too far OTM)
    SILVERM_HEDGE_WING_MAX_DELTA: float = 0.45   # skip wings ≥ this (too close to ATM)
    SILVERM_HEDGE_COOLDOWN_MIN: int = 10         # min gap between hedges
    SILVERM_HEDGE_MAX_HEDGES_PER_DAY: int = 15
    SILVERM_HEDGE_STATE_PATH: str = "data/silverm_hedge_state.json"
    # Deep-ITM roll (rung 0 of the F-move hedge + fast-move guard) — app/itm_roll.py
    SILVERM_ITM_ROLL_ENABLED: int = 0             # 1 = buy back deep-ITM losing shorts before SELL/BUY/FUT
    SILVERM_ITM_ROLL_DELTA: float = 0.80          # a short is "deep ITM" at |δ| ≥ this
    SILVERM_ITM_ROLL_MAX_BUYBACK_LOTS: int = 4    # ~4–5 kg δ per deep-ITM lot
    SILVERM_ITM_ROLL_SELL_ROLLS_PER_DAY: int = 2
    SILVERM_ITM_ROLL_MIN_DAYS_FOR_SELL: float = 3.0
    SILVERM_ITM_ROLL_MAX_SPREAD_PCT: float = 5.0

    # ── SILVERM EXPIRY-DAY ladder (SELL ATM opposite side; expiry-only) ──────
    # Fallback for the main SILVERM_HEDGE_* which no-ops when T ≤ 24h because
    # buying wings is worthless at expiry. This job SELLS 1 lot at the new ATM
    # on the OTM side per ±TRIGGER move — a "sell into strength" ladder that
    # collects premium as F trends. Explicitly gated to a single ACTIVE_DATE
    # (empty string = never fires) so it cannot silently re-arm on future
    # expiries — user must set the date each time.
    SILVERM_LADDER_ENABLED: bool = False
    SILVERM_LADDER_ACTIVE_DATE: str = ""         # YYYY-MM-DD; empty = never fires
    SILVERM_LADDER_TRIGGER_INR: float = 1500.0   # ₹/kg move from anchor
    SILVERM_LADDER_MIN_PREMIUM_PER_KG: float = 500.0  # skip if new-ATM premium below
    SILVERM_LADDER_SKIP_IF_BOOK_DELTA_KG: float = 8.0  # alert-only if |book δ| > this
    SILVERM_LADDER_COOLDOWN_MIN: int = 15
    SILVERM_LADDER_MAX_HEDGES_PER_DAY: int = 3
    SILVERM_LADDER_FREEZE_BEFORE_MIN: int = 30   # no fires in last N min before squareoff
    # SILVERM fast-move hedge: no new hedges this close to STRADDLE_SQUAREOFF_TIME.
    # Used to read NG_HEDGE_FREEZE_BEFORE_MIN, so changing NG's moved SILVERM too.
    SILVERM_HEDGE_FREEZE_BEFORE_MIN: int = 20
    SILVERM_LADDER_STATE_PATH: str = "data/silverm_ladder_state.json"

    # Both SILVERM depth/price engines ignore ticks before this IST time. MCX
    # opens 09:00 but the first minutes quote wide, stale or one-sided. On
    # 2026-09-08 a pre-open baseline and a rolling window full of the previous
    # close each placed real orders within a minute of the open.
    SILVERM_ENGINE_START_TIME: str = "09:10"

    # ── SILVERM fast-move guard (rolling-window δ-neutralize) ────────────────
    # Independent of the 1-min silverm delta hedge. Polls SILVERM front FUT
    # every POLL_SECONDS, keeps a rolling ~20-min price history, checks 3 rules
    # (5/10/15-min windows) each tick. On any breach, computes current book δ
    # and — if |δ| > RESIDUAL_KG — BUYs the OTM wing that lands residual ≤
    # RESIDUAL_KG. Higher lot cap than the main hedge (MAX_LOTS) so a fast move
    # gets fully neutralized in one shot. Bidirectional.
    #
    # Rules — each is |ΔF|/kg over the named window, symmetric:
    #   R1  5-min   ≥ ₹1,000
    #   R2 10-min   ≥ ₹1,500
    #   R3 15-min   ≥ ₹2,000
    #
    # Modes: DISABLED · ALERT (poll + Telegram, no orders) · AUTO (act).
    # Default AUTO — action is delta-neutralize (mild, same as main hedge).
    # AUTO fire also advances the main hedge's anchor so it doesn't re-fire.
    SILVERM_FASTMOVE_ENABLED: bool = True
    SILVERM_FASTMOVE_MODE: str = "AUTO"  # DISABLED | ALERT | AUTO
    SILVERM_FASTMOVE_POLL_SECONDS: int = 10
    SILVERM_FASTMOVE_5MIN_INR: float = 1_000.0
    SILVERM_FASTMOVE_10MIN_INR: float = 1_500.0
    SILVERM_FASTMOVE_15MIN_INR: float = 2_000.0
    SILVERM_FASTMOVE_RESIDUAL_KG: float = 2.6    # target |book δ| after fire; see SILVERM_HEDGE_MAX_RESIDUAL_KG
    SILVERM_FASTMOVE_MAX_LOTS: int = 6           # lot cap per fire (2× main hedge)
    SILVERM_FASTMOVE_COOLDOWN_MIN: int = 5
    SILVERM_FASTMOVE_MAX_FIRES_PER_DAY: int = 5
    SILVERM_FASTMOVE_STATE_PATH: str = "data/silverm_fastmove_state.json"

    # ── NATURALGAS half-exit (profit-lock; piggybacks on delta-hedge cron) ────
    # Default True here (instead of in .env) so the running container picks it
    # up via a docker compose restart, without needing a recreate. Re-rebuilds
    # of the image will read .env normally.
    NG_HALF_EXIT_ENABLED: bool = True
    NG_HALF_EXIT_PNL_TRIGGER: float = 8000.0    # ₹ M2M-today threshold to fire
    NG_HALF_EXIT_FLAG_PATH: str = "data/ng_half_exit_done.flag"  # delete to re-arm

    # ── NG straddle-ladder (post half-exit trim) ──────────────────────────────
    # After the half-exit fires, this ladder trims 1 ATM straddle (1 short CE +
    # 1 short PE nearest F) each time today's m2m rises another
    # NG_STRADDLE_LADDER_STEP above the m2m at half-exit fire time.
    # State file records baseline and lots-closed count; delete to re-arm.
    NG_STRADDLE_LADDER_ENABLED: bool = True
    NG_STRADDLE_LADDER_STEP: float = 2000.0     # ₹ per ladder rung
    NG_STRADDLE_LADDER_STATE_PATH: str = "data/ng_ladder_state.json"

    # ── BANKNIFTY stop-loss / trailing (piggybacks on the same 5-min cron) ────
    # Fires when today's m2m on all BANKNIFTY legs <= trigger.
    # Trigger can be a loss limit (negative) OR a profit-lock floor (positive).
    # Closes ALL currently-open BANKNIFTY shorts at LIMIT, escalating to MARKET.
    BNF_STOP_LOSS_ENABLED: bool = True
    BNF_STOP_LOSS_TRIGGER: float = 3000.0       # ₹ M2M today; closes when m2m <= this
    BNF_STOP_LOSS_FLAG_PATH: str = "data/bnf_stop_loss_done.flag"  # delete to re-arm

    # ── Voice channel ──────────────────────────────────────────────────────────
    VOICE_AUTH_TOKEN: str = ""          # Required; 401 if empty or wrong
    ADMIN_AUTH_TOKEN: str = ""          # Required; 401 if empty or wrong
    ANTHROPIC_API_KEY: str = ""         # Required for NLU; 503 if empty
    OPENAI_API_KEY: str = ""            # Optional; needed only when TRANSCRIPTION_MODE=whisper
    VOICE_NLU_MODEL: str = "claude-sonnet-4-6"
    # Which backend parses the transcript. Voice is human-triggered one command
    # at a time, so it qualifies for the subscription shim the same way a manual
    # commodity analysis does — it reuses COMMODITY_AGENT_SHIM_URL/_TOKEN rather
    # than standing up a second host service.
    #   "api"           — metered Anthropic API (historical behaviour)
    #   "shim"          — subscription only; a spoken order fails if the shim is busy
    #   "shim_then_api" — shim first, API on any shim failure (recommended)
    # The shim serialises to one CLI run at a time and a commodity debate holds
    # it for ~150s, so shim-only will occasionally 429 mid-session.
    VOICE_NLU_BACKEND: str = "api"
    VOICE_NLU_SHIM_MODEL: str = "sonnet"    # CLI alias, not an API model id
    # Far below the commodity default of 600: an unparsed order is worthless
    # once the move is gone, and the API fallback needs room inside the caller's
    # patience. One `claude -p` on a 2K-token prompt lands well inside this.
    VOICE_NLU_SHIM_TIMEOUT: int = 60
    VOICE_ALLOWED_INSTRUMENTS: list[str] = [
        "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX",
        "CRUDEOIL", "GOLD", "SILVER",
        "NATURALGAS", "NATGASMINI",
    ]
    VOICE_NFO_INSTRUMENTS: list[str] = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
    VOICE_MCX_INSTRUMENTS: list[str] = ["CRUDEOIL", "GOLD", "SILVER", "NATURALGAS", "NATGASMINI"]
    WEBHOOK_BLOCKED_UNDERLYINGS: list[str] = ["CRUDEOILM"]
    VOICE_MAX_LOTS: int = 5
    VOICE_CONFIRM_TTL_SECONDS: int = 60
    VOICE_DEDUP_SECONDS: int = 10
    VOICE_RATE_LIMIT: int = 30          # max requests per 60-second window per token
    VOICE_CONFIG_PATH: str = "data/voice_config.json"

    # ── Commodity debate agents (decision-support; no auto-execution) ─────────
    COMMODITY_AGENTS_ENABLED: bool = False
    COMMODITY_AGENTS_COMMODITIES: list[str] = [
        "NATURALGAS", "CRUDEOILM", "GOLDM", "SILVERM", "NIFTY", "BANKNIFTY",
    ]
    COMMODITY_AGENTS_INTERVAL_MIN: int = 30
    COMMODITY_AGENTS_IV_SAMPLE_MIN: int = 5   # LLM-free IV/regime sample cadence
    COMMODITY_AGENTS_LIVE: bool = False   # Phase-6 live-execution gate (not implemented)
    COMMODITY_AGENTS_WEB_SEARCH: bool = True
    COMMODITY_AGENT_MODEL_TREND: str = "claude-sonnet-5"
    COMMODITY_AGENT_MODEL_EVENT: str = "claude-sonnet-5"
    COMMODITY_AGENT_MODEL_VOL: str = "claude-sonnet-5"
    COMMODITY_AGENT_MODEL_JUDGE: str = "claude-opus-4-8"
    # Claude Code shim backend: manual /run analyses can be routed through the
    # host's `claude` CLI (subscription) instead of the metered API. Scheduled
    # runs stay on the API — driving a subscription from a cron is not what it
    # is for, and the shim serialises to one call at a time anyway.
    COMMODITY_AGENT_SHIM_URL: str = ""        # e.g. http://host.docker.internal:8765
    COMMODITY_AGENT_SHIM_TOKEN: str = ""
    COMMODITY_AGENT_SHIM_MODEL: str = "sonnet"
    COMMODITY_AGENT_SHIM_TIMEOUT: int = 600
    COMMODITY_AGENT_MANUAL_BACKEND: str = "shim"   # "shim" | "api"
    COMMODITY_BLACKOUT_PRE_HOURS: float = 3.0
    COMMODITY_BLACKOUT_POST_HOURS: float = 1.0
    COMMODITY_MAX_LOSS_PER_LOT: float = 15000.0   # ₹ worst-case per lot cap
    COMMODITY_MAX_CONCURRENT: int = 2
    COMMODITY_MAX_MARGIN_UTIL_PCT: float = 60.0
    COMMODITY_AGENT_MAX_LOTS: int = 5
    # ADX at which a trend is "very strong" and even a defined-risk short is
    # refused. Between the classifier's own trending threshold (25) and this,
    # only capped structures (iron_fly) survive the gate.
    COMMODITY_TREND_BLOCK_ADX: float = 32.0
    COMMODITY_NOTIFY_MIN_CONFIDENCE: float = 0.6   # Telegram push threshold
    COMMODITY_DELTA_ALERT_THRESHOLD: float = 0.20  # straddle net delta/lot drift alert

    # ── Trade-review notifier (post-hoc LLM review; read-only, Telegram push) ─
    # Fires once per real ClosedTrade via a SQLAlchemy after_commit listener.
    # No trading side-effects; the review path never imports orders/state setters.
    TRADE_REVIEW_ENABLED: bool = False
    TRADE_REVIEW_MODEL: str = "claude-fable-5"
    TRADE_REVIEW_MAX_TOKENS: int = 400

    # ── BANKNIFTY delta hedge (NSE hours, 1-lot fixed, SELL-first) ───────────
    # Band ≥ 15 required (1 ATM BNF lot = 0.50 × 30 = 15 δ units); default 25
    # leaves ~10 units residual after hedge (40% of band, matches NG design).
    BNF_HEDGE_ENABLED: bool = False
    BNF_HEDGE_BAND_UNITS: float = 25.0
    BNF_HEDGE_COOLDOWN_MIN: int = 10
    BNF_HEDGE_COOLDOWN_BYPASS_MULT: float = 2.0
    BNF_HEDGE_FREEZE_BEFORE_MIN: int = 15
    BNF_HEDGE_FREEZE_BYPASS_MULT: float = 3.0
    BNF_HEDGE_MIN_T_DAYS: float = 1.0
    BNF_HEDGE_MAX_LOTS_PER_DAY: int = 8
    BNF_HEDGE_STATE_PATH: str = "data/bnf_hedge_state.json"

    # ── GOLDM delta hedge (MCX, 5-min cadence, price-movement triggered) ─────
    # Fires when F moves ±GOLDM_HEDGE_TRIGGER_INR from last hedge checkpoint.
    # Rebalances by SELLing options at the new ATM (or nearest OTM within
    # ±3 strikes if ATM fails liquidity/premium checks): δ>0 → sell CE,
    # δ<0 → sell PE. Uses the option-expiry sampled from the open book.
    # Adds short γ but collects premium. Trigger default 500 (was 300; user
    # asked for wider band after early-day whipsaws).
    GOLDM_HEDGE_ENABLED: bool = False
    GOLDM_HEDGE_TRIGGER_INR: float = 500.0
    GOLDM_HEDGE_MIN_DELTA_UNITS: float = 5.0
    GOLDM_HEDGE_FREEZE_BEFORE_MIN: int = 30
    GOLDM_HEDGE_MAX_LOTS_PER_TICK: int = 5
    GOLDM_HEDGE_MAX_HEDGES_PER_DAY: int = 20
    GOLDM_HEDGE_COOLDOWN_MIN: int = 2  # min minutes between fires; 0 disables
    GOLDM_HEDGE_STATE_PATH: str = "data/goldm_hedge_state.json"
    # Option-sell filters: ATM tried first, then walk outward up to N strikes
    # OTM (each step = 1 strike-interval, typically ₹1000 for GOLDM).
    GOLDM_HEDGE_OPT_STRIKE_STEPS: int = 3
    GOLDM_HEDGE_OPT_MIN_PREMIUM_PER_UNIT: float = 100.0  # ₹/10g; skip if below
    GOLDM_HEDGE_OPT_MIN_OI: int = 200
    # If option-expiry T falls below this, skip (premium too dust). In years.
    GOLDM_HEDGE_OPT_MIN_T_YEARS: float = 4.0 / (365.25 * 24)  # 4 hours
    # Fallback ladder: when Tier 1 (SELL option) can't fire — no options in book,
    # expiry too close, no strike passes filters, or Kite rejects — the engine
    # tries Tier 2 (SEP FUT hedge) and then Tier 3 (BUY option, ITM-only on
    # expiry day). Both default on; each is live-toggleable on /control.
    GOLDM_HEDGE_FALLBACK_FUT_ENABLED: bool = True
    GOLDM_HEDGE_FALLBACK_BUYOPT_ENABLED: bool = True

    # ── GOLDM fast-move guard (10-sec ladder, catastrophic-move circuit-break) ──
    # Independent engine from the F-move hedge above. Polls GOLDM SEP FUT every
    # POLL_SECONDS, maintains a rolling 35-min price history, checks four rules
    # each tick and (in AUTO mode) closes all SHORT GOLDM legs on the first
    # breach. Bidirectional (up or down); one-shot per day (manual reset only).
    #
    # Rules — each threshold is the |ΔF| that trips it, symmetric:
    #   R1 5-min   ≥ ₹600
    #   R2 10-min  ≥ ₹850
    #   R3 15-min  ≥ ₹1000
    #   R4 max-min in last HARD_LOOKBACK_MIN minutes ≥ ₹1500 (unsigned range)
    #
    # Modes: DISABLED · ALERT (poll + Telegram, no orders) · AUTO (poll +
    # Telegram + SHORT-only squareoff + freeze hedge engine for the day).
    # Default ALERT — flip to AUTO from /control after observing for a day.
    GOLDM_FASTMOVE_ENABLED: bool = True
    GOLDM_FASTMOVE_MODE: str = "ALERT"  # DISABLED | ALERT | AUTO
    GOLDM_FASTMOVE_POLL_SECONDS: int = 10
    GOLDM_FASTMOVE_5MIN_INR: float = 600.0
    GOLDM_FASTMOVE_10MIN_INR: float = 850.0
    GOLDM_FASTMOVE_15MIN_INR: float = 1000.0
    GOLDM_FASTMOVE_HARD_INR: float = 1500.0
    GOLDM_FASTMOVE_HARD_LOOKBACK_MIN: int = 30
    GOLDM_FASTMOVE_STATE_PATH: str = "data/goldm_fastmove_state.json"

    # ── Order-flow recorder (footprint from the live tick stream) ────────────
    # Rides the OrderWatcher WebSocket — no REST quota, no second connection.
    # Volume is split buy/sell by the quote rule (trade price vs best bid/ask),
    # binned into price rows, flushed to SQLite once a minute. Read at
    # /orderflow. Default OFF; live-toggleable at /control.
    ORDERFLOW_ENABLED: bool = False
    ORDERFLOW_SYMBOLS: list[str] = ["NATURALGAS", "CRUDEOILM"]

    # ── Fair-value order placement (/payoff what-if → "Place at fair") ───────
    # Sells start at the smile-fair price and step down to fair × (1 − band);
    # buys step up to fair × (1 + band). Unfilled quantity is cancelled, never
    # chased; a one-sided straddle/strangle fill is bought back at MARKET.
    # FAIR_EXEC_LIVE_ENABLED is env-only (like STRADDLE_DEFENSE_AUTO_EXECUTE):
    # the page can preview and paper-simulate, but only .env arms real orders.
    FAIR_EXEC_LIVE_ENABLED: bool = False
    FAIR_BAND_PCT: float = 5.0
    FAIR_EXEC_REPRICE_SEC: float = 12.0
    FAIR_EXEC_MAX_REPRICES: int = 8          # ≤ Kite's ~25 modifications per order
    FAIR_EXEC_MAX_LOTS: int = 10             # per leg
    ORDERFLOW_ALLOWED_SYMBOLS: list[str] = [   # menu shown in the /control picker
        "NATURALGAS", "CRUDEOILM", "GOLDM", "SILVERM", "NIFTY", "BANKNIFTY",
    ]
    ORDERFLOW_BAR_SECONDS: int = 60           # footprint bar width
    ORDERFLOW_ROW_TICKS: int = 5              # price row = tick_size x this
    ORDERFLOW_RETENTION_DAYS: int = 5         # nightly prune; cells are bulky
    ORDERFLOW_IMBALANCE_RATIO: float = 3.0    # diagonal ask/bid ratio
    ORDERFLOW_IMBALANCE_MIN_PCT: float = 1.0  # min cell size as % of bar volume
    ORDERFLOW_STACK_LEN: int = 3              # consecutive rows = a stacked level

    # ── F&O IV screener (app/iv_scanner.py) ──────────────────────────────────
    # Read-only ATM-IV scan across every NFO underlying, ranked by IV/HV20.
    # Read at /iv. Default OFF; live-toggleable at /control.
    IV_SCANNER_ENABLED: bool = False
    IV_SCANNER_MIN_DTE_DAYS: int = 2          # skip expiry-week noise; roll to next
    IV_SCANNER_MAX_SPREAD_PCT: float = 8.0    # wider top-of-book = IV not tradeable
    IV_SCANNER_MIN_OI: int = 100              # 0 disables the OI filter
    IV_SCANNER_HV_LOOKBACK_DAYS: int = 120    # daily candles pulled for HV20/HV60
    IV_SCANNER_RETENTION_DAYS: int = 5        # intraday rows; daily closes live in stock_hv
    IV_SCANNER_PERCENTILE_LOOKBACK_DAYS: int = 365
    IV_SCANNER_PERCENTILE_MIN_SESSIONS: int = 60   # below this, percentile stays null
    IV_SCANNER_ALERT_IV_HV: float = 1.5       # alert when IV >= this x HV20 …
    IV_SCANNER_ALERT_MIN_IV_PCT: float = 40.0  # … and IV is at least this rich


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
