# Delta Hedge — multi-underlying dispatcher (`app/delta_hedge.py`)

`run_delta_hedge_job` wakes **every minute** and is a dispatcher only: shared guards → **one** `kite.positions()` → the BANKNIFTY stop-loss (own `bnf_stop_loss` switch, odd minutes) → NG's one-shots (half-exit / ladder, gated on the NG toggle) → `process_underlying` for each *due* spec. Never split into one cron per underlying: APScheduler's `max_instances` only excludes a job from itself, so two jobs would race for the 1 req/sec quote bucket and the same margin pool.

## Module layout (split Aug 2026)

| File | Holds |
|---|---|
| `app/delta_hedge.py` | the dispatcher, `_build_specs`, and back-compat re-exports |
| `app/hedge_core.py` | the whole band engine — `process_underlying`, `_compute_band`, `_notional_band_base`, `_limit_then_market`, `HedgeSpec`, state helpers |
| `app/ng_delta_hedge.py` | NG's `build_spec()`, the two NG-gated one-shots (half-exit, straddle ladder), and `maybe_bnf_stop_loss()` — which lives here for the shared `positions()` payload but answers to its own switch |
| `app/crudeoilm_delta_hedge.py` | CRUDEOILM's `build_spec()` |

The *code* is per scrip so thresholds, toggles and state move independently; the *tick* stays shared for the quote-bucket and margin reasons above. `app.delta_hedge` still re-exports `_limit_then_market`, `_compute_band`, `_matches_underlying` and friends — the GOLDM / SILVERM / CRUDEOILM-F-move hedgers and the test suite import them from there.

The BANKNIFTY stop-loss lives in `ng_delta_hedge.py`, not `bnf_delta_hedge.py`, because it reads the `positions()` payload the NG tick already fetched — its own cron would cost a second broker call every minute for a control that fires once. It no longer *answers* to the NG toggle, though (Sep 2026): it is a stop-loss on a different book, and switching the gas hedge off used to disarm it silently. The dispatcher resolves `state.is_bnf_stop_loss_enabled()` once per tick, runs `maybe_bnf_stop_loss()` **first** (a firing half-exit returns early, and nothing on this tick gets to skip a stop-loss), and stays awake for it on odd minutes even when every band spec is disabled. There is deliberately no second `settings.BNF_STOP_LOSS_ENABLED` read inside the function: that one would still answer to `.env` after the `/control` row had been switched on. `tests/test_delta_hedge_dispatch.py` pins the gating.

`BNF_STOP_LOSS_TRIGGER` is a **₹ m2m level, not a loss size** — the function fires when today's total BANKNIFTY m2m is `<=` it, so a positive value closes the book on a small win.

Log prefixes: dispatcher-level lines (guards, cadence, `positions()` failures) are now `[hedge_dispatch]` — they used to be `[ng_hedge]` back when NG was the only book. Per-spec lines are unchanged (`[naturalgas_hedge]`, `[crudeoilm_hedge]` from `spec.prefix`), as are `[ng_halfexit]`, `[ng_ladder]` and `[bnf_sl]`.

| Spec | interval | phase | Fires at |
|------|----------|-------|----------|
| NATURALGAS | 2 | 1 | `:01 :03 :05 … :59` (odd — avoids `:00`, the most contended slot) |
| CRUDEOILM | 5 | 2 | `:02 :07 :12 … :57` |

- Both due 6×/hour (`:07 :17 :27 :37 :47 :57`). **At most one underlying places orders per tick** (bounds tick duration — `_limit_then_market` blocks ~20s — and stops two hedges competing for margin); the loser sets `carryover` and is force-run the next minute.
- `HedgeSpec` holds the **dimensional** knobs (`band_base/min/max` in contract units, `ref_lots`, cadence, `velocity_samples`, `lot_units`) plus the four live-tunable ones (`band_notional_inr`, `vol_factor`, `cooldown_min`, `max_lots_per_tick`) and its registry `slug`. Dimensionless ratios (exponent, residual, escalation, direction multipliers, freeze) stay global in `Settings` — they mean the same thing on any underlying.
- **`_matches_underlying` is mandatory** for leg filtering — `"CRUDEOIL"` is a prefix of `"CRUDEOILM25JUL5900CE"`, so a substring test silently hedges the wrong book. It requires an expiry digit after the name.
- **A leg whose IV won't solve is never dropped from net δ** (`hedge_core._interp_iv` / `_nearby_chain_ivs`).
  Its δ is Black-76 at the live F with IV borrowed from the nearest strikes that did solve — the book's own
  legs first (linear in log-moneyness, flat beyond the outermost), else one throttled quote of the 3 nearest
  same-expiry OTM strikes — and only then ±0.95 ITM / 0 OTM. Logged as `[δ-FALLBACK]`, one Telegram per leg
  per day when |δ| ≥ 5 units. Why: 2026-11-10 17:00 reopen after a holiday morning, CRUDEOILM gapped −174;
  a short 9200PE ×6 had a stale print below intrinsic, its IV failed, the old code skipped it and read
  δ −2.5 instead of ≈ +55 — no hedge until the user closed the leg by hand. (The F-move / GOLDM / SILVERM /
  BNF engines already had a ±0.95 fallback.)
- State file `data/ng_hedge_state.json` is keyed per underlying (`{date, naturalgas: {...}, crudeoilm: {...}}`) so NG's cooldown/escalation never gates crude. Resets on date rollover; delete to clear a cooldown. Each tick also writes `last_band` (band units, δ, F, fut, at) — display-only for /payoff; nothing in the engine reads it back.
- ADX is cached 10 min per underlying (candles are 10-min; recomputing each tick burned the 3 req/sec bucket for an identical answer).

## Band formula

Units are per-spec: mmBtu for NG, barrels for CRUDEOILM.

Hedge frequency scales as `gamma² / band²` and gamma scales linearly with lots, so a flat band makes a 3× bigger book trade ~9× as often. The band is therefore computed per tick rather than fixed:

```
band = NG_HEDGE_BAND_BASE
     × (n_lots / NG_HEDGE_BAND_REF_LOTS) ^ NG_HEDGE_BAND_EXPONENT   # 2/3 power (Whalley-Wilmott)
     × adx_regime_mult          # CHOPPY 2.00 / MILD 1.43 / TRENDING 1.00
     × direction_mult           # ADVERSE 0.7 when |δ| growing, FAVOURABLE 1.5 when reverting
     × (1 + NG_HEDGE_ESCALATION_PCT × hedges_today)
     clamped to [NG_HEDGE_BAND_MIN, NG_HEDGE_BAND_MAX]
```

- `NG_HEDGE_BAND_BASE=350`, `NG_HEDGE_BAND_REF_LOTS=10`, `NG_HEDGE_BAND_EXPONENT=0.667` — at ref size this reproduces the old flat 350/500/700 bands exactly
- `NG_HEDGE_RESIDUAL_RATIO=0.4`, `NG_HEDGE_MAX_LOTS_PER_TICK=6` — lots are **solved** so one order lands `|δ|` back inside the band; each fallback path (roll / opposite-BUY / futures) re-solves its own size since delta-per-lot differs
- `NG_HEDGE_VELOCITY_SAMPLES=3` — δ-velocity trend confirm; faster than 10-min ADX. Pre-hedge fires at 0.6× band on one vote (imbalance **or** velocity), 0.5× on both
- `NG_HEDGE_COOLDOWN_MIN=10` (bypass at 2× band), `NG_HEDGE_FREEZE_BEFORE_MIN=20` (bypass at 3× band) — no hedging in the last 20 min before `STRADDLE_SQUAREOFF_TIME`
- `NG_HEDGE_REVERSION_SKIP=false` — opt-in hard skip while `|δ|` is shrinking; mostly subsumed by `NG_HEDGE_FAVOURABLE_MULT`
- `NG_DELTA_HEDGE_THRESHOLD=400` — now only the base when the ADX call fails
- `CRUDEOILM_HEDGE_ENABLED=false`, `CRUDEOILM_HEDGE_BAND_BASE=16.0` **barrels**, `CRUDEOILM_HEDGE_BAND_MIN=11.0`, `MAX=22.0`, `VELOCITY_SAMPLES=2` (2 × 5 min = 10-min trend window). At `MAX=22` the ceiling clips a book ~3× ref size — intended, but it means crude's band stops scaling with size well before NG's does.

## Notional-derived band base

**The band base is derived from live futures price, not a constant.** `F` is already fetched each tick for the delta model, so this is free:

```
band_units = HEDGE_BAND_NOTIONAL_INR / F × vol_factor        # then ADX × size × dir × esc
```

- `HEDGE_BAND_NOTIONAL_INR=96250` (= NG 350 mmBtu × F 275) — **one number for every underlying**, expressed as ₹ of delta-notional the book may be wrong by
- `vol_factor` is per-spec and dimensionless, so it does **not** go stale as prices move: NG `1.0` (the calibration reference), CRUDEOILM `1.32`
- `*_BAND_BASE` are now **fallbacks only**, used if `F` is zero/garbage (`_notional_band_base` returns source `"LIVE"` or `"STATIC"`; the log line shows which)
- Only the ADX *multiplier* is cached (10 min) — the price-derived base is recomputed every tick so a moving `F` flows through immediately

Why: a constant denominated in mmBtu/barrels silently changes meaning whenever the underlying re-rates. Crude moving 5500 → 7963 made a static `16.0` about **30% too tight in rupee terms** with nothing to flag it — at 5500 the correct band was 23.1 bbl.

**Choosing `vol_factor`** (crude, at `F_ng=275` / `F_crude=7963`):

| Anchor | vol_factor | Crude band | Equalises |
|---|---|---|---|
| Notional parity | 1.00 | 12.1 bbl | ₹ exposure per 1-unit move |
| Volatility parity — `× (3.5%/2.0%)` | 1.75 | 21.2 bbl | daily P&L swing → trade frequency |
| **Configured (midpoint)** | **1.32** | **16.0 bbl** | |

Notional parity alone hedges crude too eagerly for how far it actually moves; vol parity alone takes too much absolute risk. The vol ratio is an estimate — `iv_snapshots` has the data to measure it properly.

`BAND_MIN` has a ceiling as well as a floor: it must stay **≤ `band_base × NG_HEDGE_ADVERSE_MULT`**, or the clamp clips the adverse band short of its intended value (at `MIN=12` the adverse band read 12.0 instead of 11.2 — still tighter than neutral, but only 25% tightening instead of 30%).

## Live rebalance thresholds (`app/hedge_tunables.py`)

Retuning a trigger used to mean editing `.env`, rebuilding the image and restarting. It doesn't any more: every engine re-resolves its thresholds **at the top of each tick**, and `/control` writes them to `data/state_overrides.json`, which sits on the persistent `./data` volume and so survives `docker compose build`.

```
state override (data/state_overrides.json)  →  Settings attr (.env)  →  clamped to the registry's [lo, hi]
```

`ENGINES` in `app/hedge_tunables.py` is the single source: the `/control` drawers, the POST route and the reset action are all generated from it. Adding an underlying is one `Engine` entry, not new UI code — plus the `tunables_slug` on that underlying's `Switch`, which is what hangs the drawer under its own row instead of in a list of its own.

| slug | engine | first two knobs |
|---|---|---|
| `ng` | NATURALGAS δ band | band notional ₹, vol factor |
| `ng_fmove` | `app/ng_fmove_hedge.py` | F-move trigger ₹/mmBtu, min &#124;δ&#124; |
| `crudeoilm_band` | CRUDEOILM δ band | band notional ₹, vol factor |
| `crudeoilm_fmove` | `app/crudeoilm_fmove_hedge.py` | F-move trigger ₹/bbl, min &#124;δ&#124; |
| `banknifty` | `app/bnf_delta_hedge.py` | δ band units, cooldown |
| `goldm` | `app/goldm_delta_hedge.py` | F-move trigger ₹, min &#124;δ&#124; |
| `silverm` | `app/silverm_delta_hedge.py` | F-move trigger ₹/kg, residual kg |

Rules that matter:

- **Resolve once per tick, then thread the result through.** `all_effective(settings, slug)` returns every knob in one pass; SILVERM passes it into `_pick_wing` rather than re-reading. Two resolutions in one tick can straddle an edit and size a hedge against a target the trigger check never saw.
- **Never resolve at scheduler-registration time** — that pins the value for the life of the process and puts the redeploy cycle back.
- **The clamp is the safety rail, not the form.** `data/state_overrides.json` is hand-editable, so `effective()` clamps on read, not just on write. A zero-width band would breach every tick and drain the quote bucket and the margin pool.
- **NG and CRUDEOILM share `HEDGE_BAND_NOTIONAL_INR` as a default but have independent override slots** — retuning one no longer drags the other along.
- `band_notional_inr` floors at **0**, not at a sane minimum: 0 is the documented sentinel for "ignore the formula, use the static `*_BAND_BASE`". Small-but-nonzero values are caught by the band floor anyway.
- Posting a value equal to the `.env` default **clears** the override rather than pinning it, so the orange "overridden" marker keeps meaning something.
- Non-trigger knobs (state paths, enable flags, SILVERM's wing OI/δ filters, BNF's bypass multipliers and `MIN_T_DAYS`) stay `.env`-only.

## Two triggers per underlying — band vs F-move

NG and CRUDEOILM each have **two independent engines**, on two different philosophies:

| | δ band | F-move |
|---|---|---|
| NG | `ng_delta_hedge.py` + `hedge_core.py`, on the dispatcher tick | `ng_fmove_hedge.py`, own cron at `:55` |
| CRUDEOILM | `crudeoilm_delta_hedge.py`, same dispatcher tick | `crudeoilm_fmove_hedge.py`, own cron at `:25` |
| Fires on | `\|net δ\|` escaping a price-derived band | `\|F − anchor\| ≥ trigger` **and** `\|δ\|` growing |
| Anchor | none — it is a level check | re-anchors on every hedge and every skip |
| Quiet tape | can still fire (δ drifts on theta/vega) | cannot — needs price travel |
| Instrument | SELL/roll per the order ladder | SELL ATM, then the shared ladder |

**They share no state.** Different files, different cooldowns, different daily counters, and neither reads the other's. Running both on the same underlying hedges the same book twice on different clocks. `/control` shows a `DOUBLE-HEDGING` pill and the toggle's Telegram message says so, but nothing in code prevents it — that is deliberate, since the combination is occasionally what you want during a fast trend.

**NG's F-move engine has a granularity floor the crude one does not need.** One NG lot is 1250 mmBtu, so one ATM lot carries ~625 mmBtu of δ, and the lot solver rounds toward zeroing δ. `NG_FMOVE_HEDGE_MIN_DELTA_UNITS` defaults to exactly 625 (one ATM lot) so the engine never fires on a breach a single lot would overshoot and sign-flip. Crude needs no such care — its ratio is 3.2 against NG's 0.56. Lowering NG's floor re-opens the ping-pong.

Trigger sizing, from crude's ₹100/bbl on F=7963 (1.26% of F): notional parity gives NG ₹3.46/mmBtu, volatility parity `× (2.0%/3.5%)` gives ₹1.98. The default ₹3.00 sits near the midpoint — the same way `CRUDEOILM_HEDGE_VOL_FACTOR=1.32` was picked between the same two anchors.

## The order ladder — SELL first, everywhere

Every engine now runs the same chain, factored into `app/hedge_ladder.py`:

1. **SELL the deficit-side option.** `δ > 0` → SELL CE; `δ < 0` → SELL PE (a short put carries +δ). Earns premium, so the hedge pays for itself. This is the rung that gets margin-blocked — MCX shorts lock SPAN + exposure.
2. **BUY the opposite type.** Costs premium but locks no margin, so it clears exactly when rung 1 could not. Also puts long γ back into a short-γ book.
3. **Futures.** δ = ±1/unit exactly, no γ/θ/vega — and the coarsest instrument on the ladder, one lot being a full `lot_units` of δ.

Rung 2 is only attempted when rung 1 returned `INSUFFICIENT_FUNDS`. Any other rejection (bad expiry, frozen contract, dead quote) will fail the same way on the next rung, so the ladder stops rather than firing three doomed orders into the same tick.

**Each rung re-solves its own lot count.** Delta-per-lot differs by rung; reusing rung 1's size over- or under-hedges.

`hedge_core` (NG + CRUDEOILM band) keeps one extra rung the shared module does not have: a **ROLL** of a deep-OTM short to an ATM short, tried between rungs 1 and 2 and gated on `T > 7/365`. It frees margin instead of spending it, but only pays when there is enough time left to sell.

Two knobs exist because the ladder is not free everywhere:
- `allow_futures=False` drops rung 3 on underlyings whose residual tolerance is finer than one futures lot. SILVERM exposes this as `SILVERM_HEDGE_ALLOW_FUTURES`.
- `lot_rounding="round"` keeps the F-move engines' original sizing. They target δ = 0 rather than a band edge, so the band engines' `ceil` would systematically overshoot and flip the sign.

**GOLDM orders its tiers through `/control` arming flags rather than the shared module**, but in the same sequence: T1 SELL opt (always) → T2 BUY opt (gated) → T3 FUT (gated). `bnf_delta_hedge.py` runs SELL → BUY-opposite and deliberately has no futures rung — see the granularity rule below.

**The cost of SELL-first on silver.** An ATM SILVERM short is ≈2.5 kg of δ per lot and a futures lot is 5 kg, against a residual tolerance that was 1.0 kg when the hedger bought long OTM wings (≈1.0–1.4 kg/lot). Uniform ladder ordering was chosen over that finer granularity; `SILVERM_HEDGE_MAX_RESIDUAL_KG` and `SILVERM_FASTMOVE_RESIDUAL_KG` widen to **2.6** so one ATM short lands inside the band instead of outside it with δ sign-flipped.

## Hedge orders are tagged (Dec 2026)

`_limit_then_market` sends every order with Kite tag `hedge` (`orders.HEDGE_TAG`; off with `HEDGE_ORDER_TAGGING=false`). Before this, the watcher booked any untagged fill on a symbol with an open bot `Position` as that position's GTT exit: a hedge buying back a short straddle leg wrote a `ClosedTrade` for the whole leg **and** squared off the paired leg at the broker (the ledger's `BOT_ORDER_AS_EXIT` events were the evidence).

Now:
- `watcher.IGNORED_TAGS` contains `hedge`, so tagged fills reach the ledger but never `_on_gtt_filled`.
- Hedge P&L comes from `ledger.hedge_realized_pnl(session, since)`: each symbol's tagged fills are matched FIFO against the live `Position` on that symbol (at its entry premium) and earlier hedge fills; MCX scaled by `MCX_LOT_UNITS`. Open hedges realize nothing yet. `risk.daily_loss_remaining` adds each symbol's realized loss, `daily_realized_pnl` the total — live mode only.
- The leg's `Position.quantity` no longer shrinks when a hedge buys part of it back, so `orders.square_off` caps at Kite's net quantity and skips when Kite holds the other side.
- `GET /api/app/hedges?days=7` (and Ask → "Hedge cost this week" in `/app`) reads `ledger.hedge_days`.
- Known gap: the leg's GTT still carries its original quantity after a partial buyback. That was true before tagging as well.

SILVERM's fast-move freeze reads `SILVERM_HEDGE_FREEZE_BEFORE_MIN` (default 20); it used to borrow `NG_HEDGE_FREEZE_BEFORE_MIN`.

## Deep-ITM roll — optional rung 0 (`app/itm_roll.py`, /control `ng_roll`, **off by default**)

Runs at the top of the breach path in **both** NG engines (band in `hedge_core`, after the LIVE-episode branch; F-move after `sells_blocked`), before rung 1. Built after 2026-10-16, when the SELL-first ladder added shorts into a crash and was margin-rejected twice.

1. **Buy back** losing-side shorts (position δ has the book's sign) with `|δ| ≥ itm_delta` (0.65), most ITM first, capped at `max_buyback_lots`; legs whose bid-ask > `max_spread_pct` of mid are skipped.
2. **Sell same-type ATM only to undo an overshoot**, sized by δ and never more lots than were bought back. Equal lot counts are *not* neutral — ITM ≈0.73 δ vs ATM ≈0.47, so 10-for-10 on 2026-10-16 left +1144.
3. `plan()` brute-forces (k buy-back lots, m sell lots): fewest lots landing `|δ| ≤ tol`, ties → smaller |δ|; never returns a plan that worsens |δ|. `tol` = `NG_HEDGE_RESIDUAL_RATIO × band` (band) / `min_delta_units` (F-move).
4. The SELL half is dropped (buy-back only) while **any** vega episode is open (ALERT included), inside `min_days_for_sell` of expiry, after `sell_rolls_per_day` selling rolls today (`data/ng_itm_roll_state.json`, shared by both engines — it is one book), or when the ATM book is too wide.
5. Nothing qualifies → returns None → normal ladder. Every buy-back rejected → also normal ladder. Buy-backs go first (they free the margin the sell needs); a partial fill re-solves the sell against what filled.

**What the replay showed (2026-10-17, stylized, margin not modelled):** on 2026-10-16 the roll cut the worst point (−₹40k vs −₹49k) and the end book (34 vs 54 short lots) but closed *worse* (−₹12.9k vs −₹2.8k) — it bought 315PE back near the low and missed the recovery. On a centred strangle, 2–3% days never push a short to 0.65 and the roll does nothing. It earns its keep in sustained trends (Sep 22: −₹17k vs −₹59k, 59 vs 169 short lots). It is a risk/size control, not a P&L enhancer.

**Widen cap** (`ng` → `widen_cap`, `NG_HEDGE_WIDEN_CAP`, 0 = off): caps ADX-regime × escalation in `_compute_band`. ADX lagged the 2026-10-16 crash (16.3 at 17:50, 25 only at 18:05) and 7 hedges had escalated ×2.05, so the band sat clamped at ±2000 through the move. ADX has no continuation edge on NG (event study, 384 moves) — don't add ADX gates.

## Live-price wake (`app/tick_trigger.py`, /control `ng_tick` · `crudeoilm_tick` · `goldm_tick` · `silverm_tick`, each **off by default**)

Not a hedger and not a cron (rule 6 holds). It rides the OrderWatcher's WebSocket fan-out (after trailing SL and order-flow) and watches, per book, the future its options settle into — each engine hands it that contract via `tick_trigger.watch(name, token, symbol)` every tick. When F has moved `wake_move_inr` since the last wake, or crosses the price-trigger engine's threshold from its anchor (once per anchor), it runs that book's jobs early by bringing their `next_run_time` forward. APScheduler's `max_instances=1` still applies, and the cron recomputes its usual next fire time afterwards; a delayed wake never pushes back a run already due sooner.

| Book | Woken (delay) | Anchor read for the cross | Default wake move |
|---|---|---|---|
| NATURALGAS | band via `request_run` + `ng_delta_hedge` (0 s) → `ng_fmove_hedge` (25 s) | ng_fmove `F_anchor` | ₹1/mmBtu |
| CRUDEOILM | band via `request_run` + `ng_delta_hedge` (0 s) → `crudeoilm_fmove_hedge` (25 s) | crudeoilm_fmove `F_anchor` | ₹30/bbl |
| GOLDM | `goldm_delta_hedge` (0 s) | goldm `F_checkpoint` | ₹150/10g |
| SILVERM | `silverm_hedge` (0 s) | silverm `F_anchor` | ₹500/kg |

**Why the 25 s stagger:** woken together, band and F-move both read `positions()` before either fill lands and hedge the same δ twice; 25 s > `NG_DELTA_HEDGE_LIMIT_WAIT_SEC` (20), so the first hedge has filled or gone MARKET. The GOLDM/SILVERM fast-move guards are not woken — they already poll every 10 s. `min_gap_sec` (15) caps each book at ~4 wakes/min; quotes go through `throttled_quote_call`. Replay of NG 2026-10-16 17:00–20:00 at 10-s resolution: +₹8.7k vs the 1/2-min cadence (+₹10.6k with widen cap 1.5); with the wake on, the band hedge alone matched band + F-move.

/control: every add-on (roll, each wake) has a Start/Stop row in Background Jobs (`/control/hedge-engine/{slug}/toggle`, which flips the `enabled` tunable) as well as its Rebalance Triggers card.

## Vega guard — the one place the ladder is BUY-only (`app/vega_guard.py`)

The δ band cannot see a pure vol move: F flat + IV up keeps net δ in the band while the book loses vega × ΔIV, and when δ *does* breach, rung 1 sells an ATM option — the most vega of any strike — into the expansion. Replay of NG 2026-09-25 21:00–23:00 (F +1.1, IV +2.7pp, book −₹4,658/vol pt): do-nothing −₹11.8k, sell-first rebalancing −₹17.6k and 36% *shorter* vega, a 330CE wing bought at 21:00 −₹7.7k.

Runs **inside the NG band tick, before the cooldown check** (`HedgeSpec.vega_guard=True`) — not a new cron (rule 6):

- **IV** = vega-weighted IV of the book's *short* legs, from bid/ask mid (LTP only when one-sided).
- **Episode** starts when IV − (low of the last `lookback_min`, or the previous session's closing IV if lower) ≥ rung 1 and holds for `hold_min`; the anchor freezes. The previous close stays an anchor candidate for the whole next session (new session = ≥90 min since the last sample; ignored if older than 4 days) — otherwise a gapped-up open *becomes* the rolling low and the overnight/weekend jump is never defended.
- **Active window** `active_from`–`active_until` (default 18:00–23:20 IST), or from the session open with `all_day=1` — all three live on /control. Outside it IV is still sampled (rolling low / previous close stay correct) and an open episode can still END and keep sells blocked, but nothing starts, steps up, or runs a hold clock. With the evening window a next-day gap-up is only acted on after 18:00. Replay (8 NG sessions, 1pp/15m): evening-only +₹18.8k vs all-day +₹37.0k — all-day caught Sep 24's pre-EIA drift in the morning.
- **Ladder** (live on /control, `l1_pp/l1_cut` … `l3_pp/l3_cut`): default **+2pp → cut 40%**, **+3pp → 60%**, **+4pp → 75%** of the short vega at episode start. A rung's pp = 0 ends the ladder; rungs must rise in both columns or the rest is dropped (`ladder()`). Each step jointly picks buy-backs on the expanding side (preferred) and buy-backs / ATM buys on the other side (`plan_step`) so vega lands on the target and δ stays within the band; the book is never left net long vega. Lot-based covering plus "buy puts for δ" flipped the book to +₹2,100–2,900/pt long in the 2026-09-24/25 replay.
- **δ target** = trend sign (F over the window, 0.2% deadzone) × `trend_bias` × band; NATGASMINI trims whatever the step leaves. A band breach during an episode (`long_only_rebalance`) buys the ATM option pulling δ back only while book vega stays ≤ 0, mini for the rest.
- **While a LIVE episode is open**: the band's breach path calls `long_only_rebalance` instead of SELL/ROLL, and `ng_fmove_hedge` returns before its SELL ladder (`vega_guard.sells_blocked`).
- **Episode end** (IV ≤ anchor + `end_pp`): Telegram only. Re-selling covered lots and closing guard-bought legs is manual.
- **NATGASMINI is part of the NG book.** `HedgeSpec.mini_name/mini_units` adds mini FUT legs to δ in `hedge_core`, and `ng_fmove_hedge` counts them too — `_matches_underlying(sym, "NATURALGAS")` alone misses them and would hedge a mini-flattened book a second time.
- **On/off**: `enabled` (1/0) on /control switches the guard on or off live. What "on" means is `NG_VEGA_GUARD_MODE` in .env: `OFF` (default) · `ALERT` (Telegram + shadow bookkeeping, hedging unchanged) · `LIVE` — so the page can always turn it off but never arms live orders by itself. `DRY_RUN` forces ALERT behaviour. State: `data/ng_vega_guard_state.json`, **not** reset at date rollover.
- It only runs when the NG band engine itself is enabled (it rides that tick).

## Granularity rule

Before adding any underlying, check `band ÷ (0.5 × lot_units)`. The band must exceed the delta of one ATM lot, or the smallest possible hedge overshoots and the book ping-pongs forever:

| | δ of 1 ATM lot | band | ratio | |
|---|---|---|---|---|
| CRUDEOILM | 5 bbl | 16 | **3.2** | ✅ lands comfortably inside |
| NATURALGAS | 625 mmBtu | 350–728 | **0.56–1.16** | ⚠️ always overshoots slightly |
| BANKNIFTY | 7.5 units | ~1.5 at parity | **0.20** | ❌ unhedgeable at notional parity |

**BANKNIFTY is deliberately excluded** from this job. Beyond the granularity failure: NFO `positions()` reports quantity in *units* not lots (delta would be 15× off, and `n_lots` would read 15 lots as 225); `MCX_LOT_UNITS.get(name, 1250)` would silently give it 1250; `compute_delta` needs **spot** for NSE, not the futures price this job resolves; and `T` uses `SESSION_CLOSE_MCX` (23:30) against a 15:30 close. If ever wanted, it belongs in its own NSE-hours job.

## F must come from the future the options settle into

MCX lists **options on futures**, and the option expires a few days *before* the contract it references. Every engine used to resolve F with `order_by(Instrument.expiry.asc()).first()` — the nearest future — with no reference to the option legs' expiry. In contango or backwardation that prices the book off the wrong contract month.

On 2026-09-20 CRUDEOILM 26OCT options (expiry 10-15) were priced off `CRUDEOILM26SEPFUT` at 9,667 instead of `CRUDEOILM26OCTFUT` at 9,228 — a **439-point (4.5%)** error. δ_CE inflated 0.4739 → 0.6596, δ_PE deflated −0.5218 → −0.4011, and a flat 9400 straddle read **−32.4 bbl** when the truth was **+0.05 bbl**. Every hedge that day chased a phantom; selling puts to "fix" it pushed a neutral book long.

Basis at the time of the fix:

| | front option month | next option month |
|---|---|---|
| CRUDEOILM / CRUDEOIL | −439 (−4.5%) | −814 (−8.4%) |
| NATURALGAS / NATGASMINI | same contract ✅ | +13.50 (+4.8%) |
| GOLDM | same contract ✅ | +932 (+0.6%) |
| SILVERM | same contract ✅ | +5,078 (+3.4%) — Dec options settle into **FEB** FUT (2026-11-21) |

`app/expiry_resolver.py` owns the rule:

- `resolve_underlying_future(session, name, exchange, opt_expiry)` — first FUT with `expiry >= opt_expiry`. Falls back to the nearest contract when `opt_expiry` is None or no listed future survives that long.
- `resolve_future_for_legs(session, name, exchange, tradingsymbols)` — same, keyed off whatever legs are open. Uses the **nearest** leg expiry: in a mixed-month book the near legs dominate δ, and a near option priced off a far future is the bigger error.

**Anchors and price windows are per-contract.** The F-move engines (`F_anchor`) and GOLDM's checkpoint store `fut_symbol` alongside; when the resolved contract rolls they re-anchor, because the inter-month basis would otherwise read as a move that never happened. The two fast-move guards do the same for their rolling `prices` window.

**The guards split the two uses of F.** `silverm_fastmove_guard` keeps its move window on the front month (one consistent series) but re-quotes the option-matched contract inside `_compute_book_delta` — a move measurement and a pricing forward are different things. `goldm_fastmove_guard` only detects moves, so it needs no pricing forward at all.

**Mixed-month books (SILVERM): price every leg on its own month, hedge only into the front month.** All three SILVERM engines (F-move, fast-move guard, expiry ladder) go through `silverm_delta_hedge.book_delta()`. It gives each leg its own T and settlement future, counts expired legs at intrinsic δ, and returns `hedge_expiry`, the nearest month still open, which is where new hedges go. Before this change each engine took `opts[0]`'s month for everything. Kite lists DEC before NOV, so on 2026-11-20 a Nov+Dec book was priced with 35 days and the Feb future: the Nov 148–152k CEs read deep ITM and the book read −15 kg against a true −2 kg. Hedges also went into Dec. On the front month's expiry day the F-move engine stands down, as before. The fast-move guard hedges into the expiring month (SELL only; Kite blocks BUY-to-open). After a fire, the guard advances the main anchor using the price of the contract recorded in the main state's `fut_symbol`, not its own window's contract.

**Deep-ITM roll on SILVERM** (`silverm_roll`, off by default): `silverm_delta_hedge.try_roll` is rung 0 of the F-move hedge and the fast-move guard. It uses the same `itm_roll.plan` as NG, with tol = the engine's residual kg and a default cap of 4 lots (≈4–5 kg δ each). It quotes depth only for the candidate legs.

**Deliberately still front-month**, don't "fix" these: `scheduled_straddle` (ADX candle series) and the entry-path resolvers in `symbol_mapper` / `main` / `ema_analyzer` (routing a new trade, where front month *is* the target).
