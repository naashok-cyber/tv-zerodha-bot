# Trade Desk (`/control`) — swipeable 4-tab dashboard

Single page, single request — all 4 tabs are rendered server-side in one response and swiped between client-side (CSS `scroll-snap`, no per-tab network round-trip). Built this way because the page is used almost entirely on an iPhone: a bottom tab bar (`.tabbar`, fixed) plus horizontal swipe between panels replaced the old single long-scrolling page. Shipped 2026-07-22 (commit 4d5819d), superseding the earlier two-column `.grid2` layout.

| Tab | `#panel` id | Contents |
|-----|------------|----------|
| Home | `home` | Today P&L hero + sparkline, **Live Futures tape**, risk-guard meters, Open Positions (live greeks), Straddle Defense, Quick Trade panel |
| Markets | `markets` | Payoff link card, Ad-hoc IV Probe (any F&O underlying, on demand) + Volatility & Intelligence tile grid for tracked scrips |
| Settings | `settings` | Today's Schedule, Mode switches, Risk Controls (partial booking/entry wings), Kite Session, Background Jobs, Risk Parameters drawer |
| More | `more` | Link-tiles to the rarely-used pages: Orders, GTTs, History, Alerts, Agents, Desk |

- `_status_strip(settings)` renders the emergency-stop banner + annunciator pill strip; `_shell()` calls it for **every** page (not just /control), so estop/paper/mode/session status is visible everywhere.
- `_SWIPE_JS`: tab tap gives instant feedback (active class + `#swipe` height + `sessionStorage`/URL-hash persistence all update synchronously, not on scroll-settle) and also drives the native swipe; a `ResizeObserver` on each panel keeps `#swipe`'s height pinned to the active panel even as async content (live positions, commodity cards) changes its size after first paint — panels differ a lot in natural height (~280px More vs ~1950px Settings) and `align-items:flex-start` on the flex row stops them stretching to the tallest.
- **The tab bar's `<a href='/control#tab'>` markup must render *before* `.wrap`'s content in `_shell()`** — an inline script inside `content` runs as the parser reaches it and can't see DOM nodes that appear later in the HTML source. When tabbar rendered after content, `_SWIPE_JS` captured an empty node list and tab-highlighting silently no-opped while everything else worked (confusing partial failure). `position:fixed` makes the early placement visually harmless.
- Toggle/update POSTs under `/control/*` still redirect to plain `/control` (unchanged); the swiped-to tab survives that reload via `sessionStorage`, not a server-side redirect target.
- Orders and GTTs cross-link via a `.seg` control (`_book_seg`) instead of being separate tabs. Performance/scorecard/activity-feed content that used to live on /control now lives on `/history` (see `_performance_blocks`/`_scorecard_html`/`_activity_feed_html`, shared helpers next to `_shell`).

## Styling & JS infrastructure

- `_CSS` in app/main.py is a design-token system (CSS custom properties on `:root`, dark mode via `prefers-color-scheme`). Legacy class contracts (.card .ct .pill .btn .mr .mdr .rail .feed .sct …) are kept so /orders, /gtts, /history inherit the skin without markup changes.
- `_shell` = single frosted sticky topbar (`.topbar/.tb-*`), adaptive theme-color metas, `xl=True` kwarg → 1200px wrap.
- Charts (day sparkline, equity curve, volatility grid `_VOL_GRID_JS`) read CSS variables at draw time and redraw on theme change. The grid pulls `/commodity-agents/{c}/iv-history` per scrip plus `/recommendations` once (both need the zb_session cookie — 401 when logged out).

## Markets tab — ad-hoc IV probe (`app/iv_adhoc.py` + `_IV_ADHOC_JS`)

Top card on the Markets panel. User types any F&O underlying → POST `/control/iv-adhoc/fetch` enqueues a job and 302s back to `/control?adhoc=<key>#markets`. On page render a `#adhoc-result[data-key]` placeholder is emitted; `_IV_ADHOC_JS` polls `/control/iv-adhoc/status.json?key=…` every 2s and swaps in the PNG (served by `/control/iv-adhoc/plot.png?key=…`) plus stats + CSV download link when the job flips to `ok`.

- Concurrency: `app/iv_adhoc.py` uses a **single-worker ThreadPoolExecutor** so multiple simultaneous /control users don't stampede Kite's 3-req/sec quote quota. Successful jobs cache for 30 min per `(symbol, days, strikes)` triple — identical fetches within that window return the cached PNG immediately.
- Instrument-dump cache: NFO+NSE CSVs re-download at most hourly (module-level `_instr_cache`). First `/control` render after a container restart pays the ~1s cold-cache cost.
- IV model: BSM with q=0 (NSE stock options are on spot, not futures — do NOT use Black-76 here; that's for `iv_scanner`'s MCX rows). Solver output range-checked to `[0.05, 3.0]` before averaging so a stale-print blow-up doesn't dominate the median.
- Distinct from `app/iv_scanner.py` (cron-driven top-of-book cross-scrip screener at `/iv`) — the ad-hoc probe is user-initiated, per-underlying, and back-solves *historical* candles rather than the current quote.
- Failure mode: the fetch route validates `symbol` is alphanumeric and enqueues; deep errors (symbol not in F&O, empty chain, stale Kite session) surface via `job.status="error"` and `job.error`, which the JS renders in the `.ah-err` banner.

## Markets tab — volatility grid (`_VOL_GRID_JS`)

Small multiples + detail-on-demand, replacing the old single chart with its scrip dropdown. Every entry in `COMMODITY_AGENTS_COMMODITIES` gets a tile; the skeletons are server-rendered (`_VOL_LABELS` supplies display names, unlabelled scrips fall back to the raw key) and JS only fills `[data-r=…]` hooks, so the panel has its final shape before any fetch lands.

- **Collapsed** = bare trend-coloured sparkline, no axes/grid/date labels — at the ~150px a two-up phone grid allows, chrome would eat the line. Header shows the verdict pill; the trend pill shows the 24h delta alone (colour already carries direction, and pairing an arrow with a signed number reads as a double negative — note the two can legitimately disagree, e.g. a green `−0.0 pts` when the EMA turns up on a flat day).
- **Expanded** (`.vgt.on`, `grid-column:1/-1`) = the full axed chart with drag-zoom and tooltip, the stats readout, the agent's reasoning, and **Approve / Reject**. **All six start expanded and stack one below the other** (2026-11-08, user request — the full chart is the useful view). A header tap folds/unfolds just that tile, remembered in `localStorage['vg-closed']`; a collapsed tile expands on any tap, an expanded one only via `.vgt-h`, so dragging the chart or reaching for Approve can't fold it away. **Reset zoom** (shown only while a chart is zoomed) and a double-tap return to the full range without collapsing. Expanded canvases are `touch-action:none` and **direction-locked**: the first 8 px of a touch decide select (sideways) or scroll (vertical) for the whole gesture; scroll mode moves the page with `window.scrollBy` and a short momentum glide. (`pan-y` was tried 2026-11-08 and reverted: iOS claimed any drag that drifted vertically and cancelled the selection half-way.)
- **Commodity Intelligence was merged in, not moved.** It showed ATM IV / IV trend / VRP for the same six scrips the chart already plotted, and re-fetched `iv-history?limit=40` per scrip to do it. Full agent detail still lives at `/commodity-agents/dashboard` (linked from More).
- Action buttons only ever render inside `.vgt-x`, which is `display:none` while collapsed — a money button is never one stray tap from a sparkline. The POST still needs a second confirming tap (`confirm_token`).
- `limitFor(rangeDays)` scales the fetch to the range (300/800/1600/2000) instead of always pulling 2000 — six tiles × 2000 rows on a phone was the alternative. The cache is keyed by scrip **and** limit, so widening the range refetches.
- **Redraw after expand is synchronous, not `requestAnimationFrame`.** The `.on` class is already applied to layout, so reading `clientWidth/Height` yields the new box; a rAF callback never fires at all if the page isn't compositing, which leaves the expanded tile stretching its 62px sparkline bitmap over 190px. rAF stays only in the coalescing `redraw()` used by the ResizeObserver and theme-change paths.
- **Drag-to-zoom paints from a snapshot.** `draw()` = `drawCore()` + copy of the result into `t.bg`; during a
  drag `band()` blits `t.bg` + the highlight + a live "from → to" label once per animation frame. Before
  (2026-11-08) every pointermove re-ran the full render — canvas realloc, series filter, stats DOM — and lagged
  on the iPhone. The direction lock decides select vs scroll; `pointercancel` (iOS took the gesture) drops the selection instead of zooming into it.
- Touch: collapsed tiles leave touch alone so a horizontal swipe still moves the tab carousel. A horizontal swipe that starts on an expanded chart zooms rather than switching tabs — swipe on a header or the stats instead.
- Phone grid is pinned to `minmax(0,1fr) minmax(0,1fr)` under 420px, not `auto-fit`: at 375px the track only just fits, and a scrollbar or a wider safe-area inset silently drops it to one column. `minmax(0,…)` rather than a bare `1fr` because `1fr` floors at min-content, which lets a long badge like `BUY · APPROVED` widen its column and skew the pair.
- `/api/control/summary` 30s JSON poll patches meters/hero/kite-pill/next-job in place; page self-reloads when estop/paper/trade-mode change server-side. `PnlSnapshot` table + `pnl_snapshot_job` (5-min cron Mon–Fri 09–23 IST, prunes >60 days) feeds the Today-card intraday sparkline.
- Mobile-first: user drives this from an iPhone (390px). 16px inputs/selects (Safari auto-zoom), 44px touch targets under `(hover:none) and (pointer:coarse)`, `env(safe-area-inset-*)` padding. Verify zero horizontal overflow via `document.documentElement.scrollWidth`.

## Browser-pane testing quirk

`swipe.scrollTo({behavior:'smooth'})` doesn't reliably animate in the Claude Browser pane's automated rendering context (direct `scrollLeft=` assignment always works; second+ smooth calls sometimes never progress). Harness quirk, not a Safari issue — the instant-feedback design sidesteps it.

## Live futures tape (`app/live_tape.py`, Home tab) and `/payoff` (`app/payoff.py`)

Shipped 2026-11-07. All markup/CSS/JS lives in `app/tape_ui.py` (main.py only wires it).

**Tape.** A seventh tick consumer (`_fan_out_ticks`, last — after the wake) caches the latest
quote for each of NATURALGAS, CRUDEOILM, GOLDM, SILVERM, NIFTY, BANKNIFTY: the future the nearest
options settle into (`strikes.pricing_future`, rule 15), the next month (roll basis) and, for the
two indices, the spot index. `/api/tape/stream` is SSE — one JSON snapshot per second from memory,
zero Kite REST. The only REST is a one-off `kite.quote()` seed for tokens that never ticked
(restart after hours), at most every 5 min. `/api/tape/snapshot.json` is the polling fallback.
- Tokens are **pinned** on the watcher (`OrderWatcher.pin`) and FULL mode (for the spread).
  `unsubscribe()` skips pinned tokens — before this, closing an NG futures trade unsubscribed the
  same contract that the hedges' tick_trigger was watching. `subscribe()` now re-asserts FULL mode
  for depth tokens (a plain re-subscribe drops a token back to quote mode server-side).
- The SSE route checks the session cookie itself (`_cookie_session_ok`) rather than `_auth_guard`:
  a yield dependency would hold a DB session open for the stream's life. Streams end after 10 min;
  EventSource reconnects (and re-auths). The service worker skips `text/event-stream` requests.
- `start_background()` (startup with a stored token, `/kite/callback`, auto-login restart) re-resolves
  contracts every 5 min so ticks, history and alerts run with no page open.
- Tile status: green dot = tick < 10 s old inside hours; amber "no tick Ns" = inside hours but silent
  (the dangerous case — a frozen price looks like a live one); grey = closed / seeded.
- `/api/tape/meta.json` (30 s): contracts, hedge context (F-move anchor ± trigger from the engine's own
  state file — dropped if `fut_symbol` is another month), DOUBLE-HEDGING flag, order-flow buy−sell
  (today + 15 min, from `OrderFlowBar`), ATM IV (`AgentRun.atm_iv` ≤ 3 days, else the book's), alerts.
- **Price alerts**: one-shot, `data/price_alerts.json` (not state_overrides — not an .env override).
  Direction is fixed at creation from the current price; crossing fires one Telegram from a worker
  thread (never on the WebSocket thread) and disarms.

**Payoff.** `build_books` reads `kite.positions()["net"]` in live mode — not the Position table, which
misses hedge-ladder legs, futures hedges and manual trades — grouped by `_matches_underlying`.
P&L uses Kite's identity `pnl = (sell_value − buy_value) + qty·multiplier·price`, so today's realised
on closed legs sits in the constant. Paper mode uses dry-run Position rows (open legs only).
- Black-76 on each leg's own forward: MCX → that option's settlement future (a DEC leg in a NOV book is
  priced off DECFUT, scaled with the axis); NFO → spot axis with F = S·e^{(r−q)t} (= BSM). IVs solved from
  the **mid** (last print when one side is empty); legs that don't solve use the nearest-ATM IV (flagged).
  Verified 2026-11-07 against live books: model P&L at S0 equals Kite's `pnl` to the rupee.
- "At expiry" = nearest expiry in the book; later legs keep time value (Sensibull convention).
- `PAYOFF_ENGINE_JS` is a port of payoff.py so sliders (target date, IV shift, ±3/6/10 % range) and the
  per-second live reprice need no server round-trip. JS vs Python agree to < ₹0.15 (erf approximation).
  Keep them in step; tests pin the Python side.
- Books cache 15 s server-side (Home tiles + /payoff share it); clients poll every 60 s.

### Decision aids on /payoff (2026-11-08)

All read-only; nothing here places an order.
- **Status line** per card: short/long γ, δ vs the band hedge's last band, nearest breakeven in σ-to-expiry,
  Θ/day, days to expiry, distance to (or past) the F-move trigger, DOUBLE-HEDGING, IV vs realised
  (`AgentRun.analytics_json → vrp.realized_vol_pct`), next event, where the daily loss cap would be hit.
- **Expected move** = F × IV × √(years to expiry) — calendar time, the basis the IVs are solved on.
  The tile's "1σ day" uses IV/√252 (≈ calendar IV spread over trading days).
- **Chart/table markers**: F-move ▲/▼ levels (engine state file), band-breach zones where |δ(S)| > the band
  (`hedge_core` now writes `last_band` into `ng_hedge_state.json` each tick — display-only; dropped when
  > 6 h old or on another futures month), SL levels (bot `Position.current_sl` converted to the underlying
  price by scanning the leg's model value), and the account's daily-loss-cap line
  (`books.json → risk`, same numbers as the Home meter). The table's "What happens" column names the first
  row where each fires; the F-move note says "sell ATM PE/CE" by δ sign, or "anchor moves" when |δ| < min.
- **Target date**: hourly slider plus −1 day / +1 day / Next open buttons (the buttons keep the slider's
  hourly granularity; Next open lands on 09:00 MCX / 09:15 NSE exactly — weekdays only, holidays not modelled).
  Stats show **Decay → next open** and **Decay next 24 h** from now, price and IV frozen (ideal-world theta,
  capped at the nearest expiry); Θ/day at target appears once the slider has moved. All times render in IST.
- **Odds & decay**: POP and expected P&L at the nearest expiry (driftless lognormal at ATM IV), touch odds
  per breakeven (reflection rule), and a now/+1d/+3d/expiry × (−1σ day, flat, +1σ day) grid.
- **Legs & risk**: legs sorted by worst P&L on a ±1% move; the short with the largest |Δ| (> 0.45) is TESTED;
  "Roll ideas" pulls the chain (`/api/payoff/chain.json`, ±10 strikes, one throttled quote, cached 20 s) and
  proposes the ~30Δ OTM strike, which "Try in what-if" loads as close + open.
- **What-if builder**: hypothetical legs (chain strikes, FUT, or ticking "Close?") enter at the model price
  at the moment they're added; overlaid in `--whatif` purple with a now-vs-what-if comparison.
  "Check margin" = `kite.basket_order_margins(consider_positions=True)` via `/api/payoff/margin`
  (quantities in Kite units: NFO units, MCX lots).
- **Events** (`app/market_events.py`): EIA gas storage (Thu) and crude inventories (Wed) at 10:30 ET — so IST
  follows US DST — plus the NG 18:00 IST shock window, and one-off events added on /payoff
  (`data/market_events.json`). Shown on tiles (next 24 h) and in status lines.

### Fair value & "Place at fair" (`app/fair_exec.py`, 2026-11-08)

- **Smile-fair** (`payoff.smile_iv`): an option's own IV always reprices it to its own price, so fair comes
  from the *neighbours* — a weighted quadratic in log-moneyness over the 6 nearest well-quoted strikes
  (OTM side's mid-IV, spread ≤ 30 % of mid), **leaving the strike itself out**, clamped to the observed IV
  range ±25 %. `chain.json` carries `bid/ask/fair/fair_iv/fair_pts` per option; < 3 points → shown as "rough".
- **Check**: the What-if strike picker shows fair, with a panel for bid/ask/mid, sell floor / buy cap and
  ₹/lot given away selling at the bid or buying at the ask. Legs & risk → "Check fair values" does the same
  for open legs (cost to close at the touch vs fair).
- **Place at fair**: preview (one-time token, 120 s) → confirm tap → worker thread. SELL starts at fair and
  steps linearly to fair × (1 − `FAIR_BAND_PCT`/100) over `FAIR_EXEC_MAX_REPRICES` re-prices
  `FAIR_EXEC_REPRICE_SEC` apart, re-reading the smile each time; BUY mirrors up to the cap. Ticks round
  *inside* the band. Timeout → **cancel**, never MARKET. A *paired* basket (2 SELL legs, CE+PE, same lots and
  expiry) that ends one-sided buys back the excess lots at MARKET — the only MARKET order.
- Orders carry Kite tag `fairexec` (watcher ignores them — CLAUDE.md rule 16) and create no Position rows.
- Gates: `FAIR_EXEC_LIVE_ENABLED` (env-only, default off) for live; paper mode simulates fills against the
  live bid/ask; refused under emergency stop, invalid session, or closed market. Options only (no futures).
- Jobs are in memory (lost on restart — a restart mid-job leaves any open LIMIT working at Kite; check the
  order book). Telegram summary at the end of each job.
