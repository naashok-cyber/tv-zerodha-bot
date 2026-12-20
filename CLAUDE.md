# tv-zerodha-bot

Production algo-trading bot: TradingView webhooks + voice commands → Zerodha Kite options/futures orders with delta-based strike selection, GTT OCO exits, trailing SL.

**Stack**: FastAPI + uvicorn · KiteConnect 5.2 (REST + WebSocket) · SQLAlchemy 2.0 + SQLite (`data/bot.db`) · Pydantic v2 · APScheduler 3 + `_PreciseTimer` threads · Anthropic Claude voice NLU · py_vollib/scipy greeks · Fernet token-at-rest.

## Deep-dive docs — read the relevant one BEFORE changing that area

| Working on… | Read first |
|---|---|
| `delta_hedge.py` / `hedge_core.py` / `hedge_ladder.py` / `itm_roll.py` / `tick_trigger.py` / `*_delta_hedge.py` / `*_fmove_hedge.py` / `hedge_tunables.py` / `vega_guard.py` (band formula, vega-first buy-only mode, dispatcher, order ladder, live thresholds, granularity rule, why BANKNIFTY is excluded) | `docs/claude/delta-hedge.md` |
| `scheduled_straddle.py`, `straddle_defense.py`, `entry_wings.py`, `partial_booking.py` | `docs/claude/straddles.md` |
| `ema_analyzer.py` | `docs/claude/ema-analyzer.md` |
| `orderflow.py`, `/orderflow`, tick-stream footprint (quote-rule classification, diagonal imbalances, why it costs no REST quota) | `docs/claude/orderflow.md` |
| `paper_trading.py` / anything touching `dry_run` scoping | `docs/claude/paper-trading.md` |
| `/control` UI, `/book`, `structures.py`, `inbox.py`, `_shell`, templates, static CSS/JS, live futures tape, `/payoff` (`live_tape.py`, `payoff.py`, `tape_ui.py`) | `docs/claude/trade-desk.md` |
| Instances (A/B), people & sign-in, paper-only lock, `/instances`, `/setup`, `app/instance.py`, `app/users.py` | `docs/claude/instances.md` |
| Routes, scheduled jobs, ORM models, config params, state overrides, security, auto-login, deployment | `docs/claude/reference.md` |

## Directory Map

```
app/
  main.py            — FastAPI app, all HTTP routes, signal processor _process_alert (~3200 lines)
  config.py          — Pydantic BaseSettings from .env; IST/UTC/enums
  state.py           — Runtime overrides (data/state_overrides.json) + session flags
  storage.py         — SQLAlchemy ORM models + init_db()
  orders.py          — place_entry, place_gtt_oco, modify_gtt, cancel_gtt, square_off, throttled_quote_call
  watcher.py         — OrderWatcher: WebSocket fill detection + 7s fallback poll
  gateway.py         — the one caller of kite.place_order: attributes the engine, shadow-checks, writes the ledger
  ledger.py          — append-only LedgerEvent log (orders, fills, snapshots) + 15-min replay-vs-Kite reconcile
  guardian/          — Aegis policy engine: pure rules shadow-compared to the live engines; fmove.py covers all four F-move engines
  trailing.py        — Tick-driven SL trailing, 30s GTT throttle
  scheduler.py       — APScheduler jobs + _PreciseTimer; EOD squareoffs
  strike_selector.py — Delta-based strike selection with liquidity guardrails
  greeks.py          — delta_bsm (NSE) + delta_b76 (MCX); IV solvers
  expiry_resolver.py — Nearest eligible expiry (weekly/monthly, skip-expiry-day)
  risk.py            — Position sizing + daily loss tracking
  kite_session.py    — OAuth token exchange + encrypted persistence
  auth.py            — IP allowlist, HMAC webhook verify, rate limiting
  symbol_mapper.py   — Instrument routing (NSE/NFO/MCX), tick rounding
  schemas.py         — AlertPayload (unified webhook schema)
  adx.py             — Wilder-smoothed ADX (stdlib-only)
  paper_trading.py   — Paper-mode fill/exit simulation
  partial_booking.py — Books part of a winner, re-arms GTT at breakeven
  entry_wings.py     — Defined-risk straddles: wings bought BEFORE short legs
  ema_analyzer.py    — 1-min EMA crossover → long CE/PE with fixed ₹ GTT band
  auto_login.py      — Headless Kite login (password + TOTP)
  delta_hedge.py     — Delta-hedge dispatcher: ONE tick, many books (NG + CRUDEOILM)
  hedge_core.py      — Shared band engine: process_underlying, band formula, order ladder
  hedge_ladder.py    — Shared order ladder: SELL option → BUY opposite → futures
  ng_delta_hedge.py  — NG spec + NG-gated one-shots (half-exit, BNF SL, straddle ladder)
  crudeoilm_delta_hedge.py — CRUDEOILM band-hedge spec
  ng_fmove_hedge.py  — NG 2nd trigger: F-move → SELL ATM (own cron :55)
  hedge_tunables.py  — Registry of live-editable rebalance thresholds (drives /control)
  vega_guard.py      — NG IV-episode guard: buys back shorts as IV rises; δ rebalance BUY-only while open
  itm_roll.py        — Optional rung 0 (off by default; NG + SILVERM): buy back deep-ITM losing shorts, δ-sized ATM sell only to undo overshoot
  tick_trigger.py    — Optional live-price wake per MCX book (off by default): fut ticks → run that book's hedge jobs now (2nd engine +25 s)
  switches.py        — Registry of every on/off control (drives /control rows, strip, /api/switch)
  orderflow.py       — Tick-stream bid×ask footprint recorder (read-only; /orderflow)
  iv_scanner.py      — F&O ATM-IV screener ranked by IV/HV20 (read-only; /iv)
  live_tape.py       — Tick cache for the 6 scrips' futures (SSE to /control Home) + Telegram price alerts
  payoff.py          — Per-scrip books from kite.positions(), Black-76 payoff/greeks (/payoff)
  tape_ui.py         — Markup/CSS/JS for the tape tiles and /payoff (incl. JS port of payoff.py)
  market_events.py   — EIA weekly releases (US-DST aware), NG 18:00 window, one-off events (data/market_events.json)
  fair_exec.py       — "Place at fair": smile-fair LIMIT orders stepping to fair ±5%, cancel on timeout (live gate env-only)
  scheduled_straddle.py — Automated short straddles (CRUDEOILM + NATURALGAS)
  straddle_defense.py — 1-min short-straddle monitor: IV alerts + wing hedging
  webauthn_routes.py — Dashboard login (password → session cookie)
  routes/voice.py, routes/admin_voice.py — voice endpoints
  voice/             — nlu, executor, pending store, config, audit, straddle validation
  structures.py      — Pure grouping layer: open legs → straddles/strangles (no I/O)
  inbox.py           — One PendingDecision queue over voice/defense/agent confirmations
  render.py          — Jinja2 environment for templates/ (autoescaped; render.safe for built markup)
  assets.py          — content-hashed /static URLs + the immutable-cache mount
  templates/         — shell, safety sheet, quick trade, the three agent pages
  static/            — app.css + every page script (swipe, switch, vol-grid, control-live, agents-*)
data/               — bot.db, access_token.enc, state_overrides.json, voice_config.json
tests/              — pytest suite; run `pytest tests/`
tools/vol_desk/     — local big-screen IV dashboard (`python tools/vol_desk/server.py`); mirrors VM IV samples over gcloud ssh, read-only
docs/claude/        — deep-dive docs (see table above)
terraform/          — GCP infrastructure
```

## Signal Pipeline (`_process_alert` in main.py)

```
POST /webhook → AlertPayload validation → IP + HMAC check → idempotency dedup
  → Alert row → 202 → background _process_alert:
      _check_risk_guards() → route by action:
        EXIT → cancel_gtt → square_off · STRADDLE_SHORT → _process_straddle()
        NATURALGAS → futures MARKET · EQUITY → CNC · BUY/SELL CE/PE → resolve_expiry
          → select_strike (delta) → compute_option_qty → place_entry
  → EntryFilledEvent (WS or 7s poll) → _on_entry_filled → place_gtt_oco + trailing
  → GttFilledEvent → _on_gtt_filled → ClosedTrade + PnL
```

**Risk guards** block entries on: emergency stop · invalid session · daily loss ≥ cap · trades/day ≥ max · open positions ≥ max · consecutive SLs ≥ limit · outside entry window (09:30–15:00 NSE / 09:30–23:00 MCX).

**Trade mode** (`state.get_trade_mode()`): `BUY_OPTIONS` = BUY→buy CE, SELL→buy PE; `SELL_OPTIONS` = BUY→sell PE, SELL→sell CE. Voice and EMA analyzer bypass it (explicit side).

## Hard rules — violating these silently breaks production

1. **MCX tick rounding**: every SL/target price through `round_to_tick(price, tick_size)` before GTT placement (0.05 NG, 0.10 crude options).
2. **MCX contract size**: Kite's instruments.csv says `lot_size=1` for MCX options — real multipliers come from `MCX_LOT_UNITS` in symbol_mapper (CRUDEOILM 10, NATURALGAS 1250, GOLDM 10, SILVERM 5, …).
3. **Routing**: NATURALGAS/NATGASMINI → MCX **futures**, not options — unless the payload carries an explicit `option_type` (EMA analyzer does), which routes to options.
4. **Paper/live isolation**: real squareoff/hedge jobs must filter `Order.dry_run == False`; guards and analytics are mode-scoped on `ClosedTrade.dry_run`. Never let one mode touch the other's rows.
5. **Kite rate limits**: 1 req/sec quotes — the five 1-min crons are offset by `second=` (hedge `:05`, ema `:15`, paper `:20`, partial `:35`, defense `:50`); the 5-min IV screener sits at `:57` to stay clear of them all. Route new quote/ltp calls through `app.orders.throttled_quote_call`.
6. **The *band* delta hedge is ONE dispatcher job** — the *code* is split per scrip (`ng_delta_hedge.py` / `crudeoilm_delta_hedge.py` over `hedge_core.py`), the *tick* is not; never add a second band cron (jobs would race the quote bucket + margin). F-move engines (`ng_fmove` :55, `crudeoilm_fmove` :25, `goldm` :45, `silverm` :30) *are* separate crons — that's fine only because each is offset by `second=` and no-ops instantly when disabled. Leg filtering must use `_matches_underlying` (substring matches the wrong book: `"CRUDEOIL"` prefixes `"CRUDEOILM…"`).
7. **Partial booking** uses `orders.place_entry` for the reducing order, not `square_off` (its 30s per-symbol dedup would swallow a real exit right after); GTT resized **before** the reducing order goes out.
8. **Entry wings** record `HedgeAction(trigger="entry")` — that value excludes them from straddle_defense's proposals and timed unwinds.
9. **`AlertPayload.symbol` caps at 20 chars** — long option tradingsymbols (BANKNIFTY monthly) fail validation when routed as EXIT symbols.
10. **`STRADDLE_DEFENSE_AUTO_EXECUTE` is env-only** — the AUTO mode gate must never become a UI toggle.
11. **/control UI**: tab bar markup renders **before** `.wrap` content in `_shell()` (inline JS can't see later DOM); `_status_strip` renders on every page. The safety sheet sits above the tab bar (z-index 120/121 vs 100).
12. **Runtime overrides** live in `data/state_overrides.json` via `app/state.py` getters — check there first when behavior contradicts `.env`. Orange dot on /control = override active.
13. **Hedge thresholds resolve per tick** via `app/hedge_tunables.py` (`/control` override → `.env` → clamped on read). Resolve once per tick with `all_effective()` and thread it through — never at scheduler-registration time, never twice in one decision.
14. **NG and CRUDEOILM each have two hedge engines** (band + F-move) with **separate state files, cooldowns and daily counters**. Enabling both on one underlying hedges the same book twice — allowed on purpose, flagged with a `DOUBLE-HEDGING` pill on /control and in the toggle's Telegram. NG's F-move floor `NG_FMOVE_HEDGE_MIN_DELTA_UNITS=625` is one ATM lot; below it a single 1250-mmBtu lot overshoots and flips δ's sign.
15. **F for δ comes from the future the options settle into**, never the nearest one — MCX options expire days before their contract, and the inter-month basis (439 pts / 4.5% on crude) makes a flat book read tens of units short. Use `expiry_resolver.resolve_underlying_future` / `resolve_future_for_legs`. Anything storing an F anchor or price window must also store `fut_symbol` and re-anchor when it rolls. In a **mixed-month book** never take `opts[0]`'s month: price each leg on its own month and hedge only into the front month (`silverm_delta_hedge.book_delta`).
16. **Orders outside the entry→GTT flow must carry a watcher-ignored Kite tag** (`watcher.IGNORED_TAGS`, e.g. `fairexec`). The watcher books every untagged, unwatched COMPLETE order as a GTT exit of any open bot Position on that symbol — ClosedTrade + straddle paired-leg squareoff. `FAIR_EXEC_LIVE_ENABLED` is env-only, like rule 10.
17. **Every on/off control comes from `app/switches.py`** — the row, the annunciator pill, the Telegram text and `POST /api/switch/{key}` are all generated from one `Switch` entry. Adding a feature toggle means adding a registry entry, never a hand-written block plus a route; anything that asks "is X on?" reads the registry or a `state` getter, never `settings.X_ENABLED` directly, or the UI and the engine drift apart. `STRADDLE_DEFENSE_AUTO_EXECUTE` stays out of the registry (see rule 10). A new override key must be added to **both** `_save_overrides` and `load_overrides_from_disk` in `app/state.py` — the NG F-move toggle was read but never written, so it reset on every deploy; `tests/test_switches.py` now compares the two key sets.
18. **PAPER/LIVE cannot be flipped against an open book** — `POST /control/paper-mode/toggle` 409s while `kite.positions()` reports any non-zero leg, and refuses just as hard when that call fails. Existing rows keep the `dry_run` they were stamped with; what the flip changes is every hedge, wing and exit placed for them from that moment.
19. **Every Kite order goes through `app/gateway.submit`** — never call `kite.place_order` directly (only `gateway.py` may). It names the engine that sent the order and writes `ORDER_PLACED` to the ledger; a direct call is invisible to the replay check (`POST /api/ledger/reconcile`). The gateway is **shadow** in Aegis Phase 1: its estop/duplicate checks only record `would_block`, and nothing that trades reads the ledger. Ledger writes must never raise into the order path.
20. **A book with a Guardian rule changes in two places** — `app/guardian/<book>.py` mirrors its engine's decisions in the same order, from the trace the engine records (`trace["outcome"]` at every exit). Change a gate, threshold use or ordering in the engine without the rule and the shadow reports `GUARDIAN_DIFF` on every tick it touches; `/api/guardian/shadow` is the cutover gate (five clean sessions with a real decision). Rules stay pure — no Kite, DB or file access — and `guardian.shadow` must never raise into an engine.
21. **Cutover is per book and gated** — `POST /api/guardian/authority/{book}` (not a switches.py row: it must be able to refuse) turns on only when `/api/guardian/shadow` marks the book `ready`; off is the rollback and always works. Under authority `gateway.submit` asks the rule once per tick and blocks orders it says HOLD/ANCHOR/ADVANCE to; UNKNOWN, vega_guard orders, orders outside a hedge tick and any error inside the check go through (fail-open — the old engine is the proven one). `GuardianVeto` is a `BaseException` so the per-rung `except Exception` in the order helpers can't retry it; every engine wrapper opens its tick with `_tok = guardian.begin(...)` **before** `try:` and catches the veto as outcome `vetoed`.
22. **`INSTANCE_LIVE_ALLOWED` is env-only, like rule 10** — false makes the instance paper-only: `state.is_paper_mode` forces paper, the PAPER→LIVE flip 409s, and `gateway.submit` / `orders.place_gtt_oco` refuse real writes. Never surface it as a switch or override key. Each instance has its own `.env`, `data/` volume and `app_users`; people are added only from the shell (`python -m app.users`), and dev-mode open access ends as soon as one person exists.
23. **Hedge orders go to Kite tagged `hedge`** (`orders.HEDGE_TAG`, set in `hedge_core._limit_then_market` — every hedge engine, vega guard and ITM roll place through it). The watcher ignores tagged fills (`watcher.IGNORED_TAGS`), so a hedge buying back a straddle leg is never booked as that leg's GTT exit — which used to square off the paired leg at the broker. Hedges therefore make no `ClosedTrade` rows: `risk.daily_loss_remaining` / `daily_realized_pnl` add `ledger.hedge_realized_pnl` (live only). A new hedge path must place through `_limit_then_market` or pass `tag=hedge_tag(settings)`. `orders.square_off` caps its quantity at the broker's net position and skips when Kite already holds the other side. `HEDGE_ORDER_TAGGING=false` in `.env` restores the untagged flow.

## Debugging quick map

| Symptom | Look at |
|---------|---------|
| Alert but no order | `_check_risk_guards()`; `data/state_overrides.json` |
| Wrong strike | `StrikeDecision` table → `candidates`/`rejection_reasons` JSON |
| GTT not placed | `Gtt.status=GTT_FAILED`; `_on_entry_filled` logs |
| SL not trailing | TrailingSlManager logs; 30s throttle |
| Session invalid | `daily_session_check()` / auto-login |
| MCX price off by tick | missing `round_to_tick` |
| δ disagrees with Kite by a lot | F resolved off the wrong futures month — see rule 15 |
| Straddle skipped | `[sched_straddle]` ADX gate logs |

## Deploy

Docker compose on GCP VM behind Caddy. Code changes need `docker compose build bot && docker compose up -d` — a restart alone runs the old image. `./data` volume persists DB + token + overrides.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
