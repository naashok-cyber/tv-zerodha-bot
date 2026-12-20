# Trade Desk (`/control`) + the Book (`/book`) — the 4-tab dashboard

Four tabs, two pages. Home/Markets/Settings are panels of `/control`, rendered server-side in one response and swiped between client-side (CSS `scroll-snap`, no per-tab network round-trip). Built this way because the page is used almost entirely on an iPhone: a bottom tab bar (`.tabbar`, fixed) plus horizontal swipe between panels replaced the old single long-scrolling page. Shipped 2026-07-22 (commit 4d5819d), superseding the earlier two-column `.grid2` layout.

| Tab | `#panel` id | Contents |
|-----|------------|----------|
| Home | `home` | Today P&L hero + sparkline, **Live Futures tape**, risk-guard meters, Open Positions (live greeks), Straddle Defense, Quick Trade panel |
| Markets | `markets` | Ad-hoc IV Probe (any F&O underlying, on demand) + Volatility & Intelligence — one ATM-IV tile per tracked scrip, agent verdict folded in |
| Settings | `settings` | Today's Schedule, Mode (trade mode / venue / paper-live), Kite Session, the four generated switch groups (Programs, Protection, Hedging, Recording) — each hedging row carrying its own rebalance-trigger drawer — an Execution card (fair-price orders, read-only), Risk Parameters drawer |
| Book | — | Its own page, `/book`. Five segments of the trade record: Positions, Orders, GTTs, Closed, Signals. Footer links: Payoff, IV Screen, IV by Hour, Order Flow, Agents, Desk |

- `_status_strip(settings)` renders the emergency-stop banner + annunciator pill strip; `_shell()` calls it for **every** page (not just /control), so estop/paper/mode/session status is visible everywhere. Its feature pills come straight off `app/switches.py` (`strip_states`) and carry `data-strip='<key>'`, which is how `switch.js` repaints them when a row is toggled without a reload — before that the strip kept whatever state the page loaded with.
- `swipe.js`: tab tap gives instant feedback (active class + `#swipe` height + `sessionStorage`/URL-hash persistence all update synchronously, not on scroll-settle) and also drives the native swipe; a `ResizeObserver` on each panel keeps `#swipe`'s height pinned to the active panel even as async content (live positions, commodity cards) changes its size after first paint — panels differ a lot in natural height (~700px Home vs ~1950px Settings) and `align-items:flex-start` on the flex row stops them stretching to the tallest.
- **The tab bar's `<a href='/control#tab'>` markup must render *before* `.wrap`'s content in `shell.html`** — a script loaded inside `content` runs as the parser reaches it (the page scripts are plain `<script src>`, deliberately not `defer`, so they still execute where the inline blocks used to) and can't see DOM nodes that appear later in the HTML source. When tabbar rendered after content, `swipe.js` captured an empty node list and tab-highlighting silently no-opped while everything else worked (confusing partial failure). `position:fixed` makes the early placement visually harmless.
- Toggle/update POSTs under `/control/*` still redirect to plain `/control` (unchanged); the swiped-to tab survives that reload via `sessionStorage`, not a server-side redirect target.
- **Book is a tab that is not a panel.** `_TABS` entries carry their own href, so three of them point at `/control#<tab>` and Book points at `/book`. `swipe.js`'s click handler looks the tapped `data-tab` up with `names.indexOf` and returns on a miss, letting the link navigate — an earlier `idxOf` helper floored a miss to `0`, which would have made tapping Book scroll to Home.

## Switch rows, the safety sheet and the paper/live flip

- **Every on/off control is generated**, from `app/switches.py` via `_switch_rows(settings, extras=...)` — one `<div data-switch='key'>` per registry entry, grouped into a card per `GROUPS` entry. Chip pickers (EMA underlyings, orderflow symbols) and the defense Mode button ride along as `extras`, keyed by switch. Before this, 15 controls were hand-written blocks and five of them rendered **twice** on the same page, each copy computing its own label; `tests/test_switches.py` now asserts one row per key.
- **A hedging row owns its thresholds.** A `Switch` carrying `tunables_slug` renders `_tunable_drawer(settings, slug)` immediately beneath its row: a `<details class='cfgd tuned'>` whose summary quotes the engine's first two knobs and whose body is that engine's `POST /control/hedge/{slug}` form. Until Sep 2026 these lived in a separate "Rebalance Triggers" section further down the tab, so every hedge appeared twice — once to say whether it runs, once to say what makes it fire — and the reader matched "NATURALGAS δ band" to "NATURALGAS · δ band" by eye. Both halves are still generated: `app/switches.py` owns the link, `app/hedge_tunables.py` owns the knobs.
- **A group can carry one sentence of explanation**, from `switches.GROUP_NOTES[group]`, rendered as `.cnote` under the card title. The copy lives in the registry so a group and the sentence describing it cannot drift apart.
- **Rows patch in place.** `switch.js` intercepts `.swform` submits, POSTs `/api/switch/{key}` with `on=true|false` (a desired state, not a flip, so a double-tap is idempotent) and rewrites the pill, subtitle, button and strip pill from the JSON reply. Any button reading **Stop** needs a second tap — it becomes "Sure?" for 4s first — because turning a hedge off leaves a live book unmanaged.
- **Subtitles are computed, never typed.** Cadences come from `_cadence(interval_min, phase_min)` over the same config the scheduler registers with, and the window-straddle line is built from `WINDOW_STRADDLE_CFG`; the hand-typed versions had drifted from both.
- **The top bar carries STOP on every page**, opening `_safety_sheet()` — stop new entries (or resume), flatten everything, close, in worsening order of consequence so a hurried tap lands on the mildest. Flatten arms on the first tap and auto-disarms after 5s, so no single gesture anywhere in the app liquidates. `POST /api/flatten` needs `confirm=FLATTEN`, engages the emergency stop **first**, then calls `eod_squareoff_job` for MCX and then NSE/NFO with `shorts_first=True`, so a half-completed flatten cannot keep taking entries. The sheet sits at z-index 120/121, above the 100 tab bar.
- **Paper/Live is not a plain submit.** `POST /control/paper-mode/toggle` wants `confirm=PAPER|LIVE` naming the destination and returns 409 while `orders.open_legs()` reports any non-zero broker leg — or when `kite.positions()` cannot be read at all. Unreadable is not flat. The flip does not convert open rows, which keep their stamped `dry_run`; it converts everything placed *for* them afterwards, which is how a live short straddle ends up with a simulated wing.
- **Quick Trade's log and pending-order cards are `hidden` until they have rows.** Two permanently empty tables were a third of Home's scroll height on a phone.

## Styling & JS infrastructure

- `app/static/app.css` is a design-token system (CSS custom properties on `:root`, dark mode via `prefers-color-scheme`). Legacy class contracts (.card .ct .pill .btn .mr .mdr .rail .feed .sct …) are kept so the Book and the standalone pages inherit the skin without markup changes.
- `_shell` = single frosted sticky topbar (`.topbar/.tb-*`), adaptive theme-color metas, `xl=True` kwarg → 1200px wrap.
- Charts (day sparkline, equity curve, volatility grid `vol-grid.js`) read CSS variables at draw time and redraw on theme change. The grid pulls `/commodity-agents/{c}/iv-history` per scrip plus `/recommendations` once (both need the zb_session cookie — 401 when logged out).

## Where the markup lives

The page is still assembled in Python — routes build cards from live broker state
— but the parts that are pure markup or pure browser code are files now:

| | |
|---|---|
| `app/templates/shell.html` | topbar, safety sheet, tab bar, `.wrap` — everything `_shell()` used to concatenate |
| `app/templates/safety_sheet.html` | the panic drawer |
| `app/templates/trade_sheet.html` | the order box: floating button, scrim, bottom sheet |
| `app/templates/trade_log.html` | what the sheet did — session log + open limit orders |
| `app/templates/agents_*.html` | Agents dashboard / Analyze / Desk, formerly a second PWA |
| `app/static/app.css` | the whole design-token system, one cached file instead of ~24 KB per page view |
| `app/static/*.js` | `swipe`, `switch`, `control-live`, `book`, `inbox`, `vol-grid`, `safety`, `trade-sheet`, `quick-trade`, `agents-*` |

`app/render.py` holds the Jinja2 environment (autoescaping on; a route marks
pre-built markup with `render.safe()`). `app/assets.py` puts a content hash in
every asset URL, which is what lets them be served `immutable` for a year — a
changed file gets a changed URL, an unchanged file keeps the browser's copy.
The service worker's cache name carries that fingerprint too, so a deploy that
changes the stylesheet produces a different worker body; without that, browsers
see an identical worker, skip the install and keep serving the old CSS.

The three agent pages render inside `_shell` now rather than as standalone
documents with their own manifest and worker. Each one's original stylesheet is
scoped to a `.ag-dash` / `.ag-analyze` / `.ag-desk` wrapper, because all three
defined `.row`, `.badge` and bare `button` differently and would otherwise
overwrite each other and app.css. `/commodity-agents/sw.js` still answers, with
a worker whose only job is to unregister itself and drop its caches, so phones
that installed the old PWA clean up when they are next opened.

## Markets tab — ad-hoc IV probe (`app/iv_adhoc.py` + `static/iv-adhoc.js`)

Top card on the Markets panel. User types any F&O underlying → POST `/control/iv-adhoc/fetch` enqueues a job and 302s back to `/control?adhoc=<key>#markets`. On page render a `#adhoc-result[data-key]` placeholder is emitted; `static/iv-adhoc.js` polls `/control/iv-adhoc/status.json?key=…` every 2s and swaps in the PNG (served by `/control/iv-adhoc/plot.png?key=…`) plus stats + CSV download link when the job flips to `ok`.

- Concurrency: `app/iv_adhoc.py` uses a **single-worker ThreadPoolExecutor** so multiple simultaneous /control users don't stampede Kite's 3-req/sec quote quota. Successful jobs cache for 30 min per `(symbol, days, strikes)` triple — identical fetches within that window return the cached PNG immediately.
- Instrument-dump cache: NFO+NSE CSVs re-download at most hourly (module-level `_instr_cache`). First `/control` render after a container restart pays the ~1s cold-cache cost.
- IV model: BSM with q=0 (NSE stock options are on spot, not futures — do NOT use Black-76 here; that's for `iv_scanner`'s MCX rows). Solver output range-checked to `[0.05, 3.0]` before averaging so a stale-print blow-up doesn't dominate the median.
- Distinct from `app/iv_scanner.py` (cron-driven top-of-book cross-scrip screener at `/iv`) — the ad-hoc probe is user-initiated, per-underlying, and back-solves *historical* candles rather than the current quote.
- Failure mode: the fetch route validates `symbol` is alphanumeric and enqueues; deep errors (symbol not in F&O, empty chain, stale Kite session) surface via `job.status="error"` and `job.error`, which the JS renders in the `.ah-err` banner.

## Markets tab — volatility grid (`vol-grid.js`)

Small multiples + detail-on-demand, replacing the old single chart with its scrip dropdown. Every entry in `COMMODITY_AGENTS_COMMODITIES` gets a tile; the skeletons are server-rendered (`_VOL_LABELS` supplies display names, unlabelled scrips fall back to the raw key) and JS only fills `[data-r=…]` hooks, so the panel has its final shape before any fetch lands.

- **Collapsed** = bare trend-coloured sparkline, no axes/grid/date labels — at the ~150px a two-up phone grid allows, chrome would eat the line. Header shows the verdict pill; the trend pill shows the 24h delta alone (colour already carries direction, and pairing an arrow with a signed number reads as a double negative — note the two can legitimately disagree, e.g. a green `−0.0 pts` when the EMA turns up on a flat day).
- **Expanded** (`.vgt.on`, `grid-column:1/-1`) = the full axed chart with drag-zoom and tooltip, the stats readout, the agent's reasoning, and **Approve / Reject**. **All six start expanded and stack one below the other** (2026-11-08, user request — the full chart is the useful view). A header tap folds/unfolds just that tile, remembered in `localStorage['vg-closed']`; a collapsed tile expands on any tap, an expanded one only via `.vgt-h`, so dragging the chart or reaching for Approve can't fold it away. **Reset zoom** (shown only while a chart is zoomed) and a double-tap return to the full range without collapsing. Expanded canvases are `touch-action:none` and **direction-locked**: the first 8 px of a touch decide select (sideways) or scroll (vertical) for the whole gesture; scroll mode moves the page with `window.scrollBy` and a short momentum glide. (`pan-y` was tried 2026-11-08 and reverted: iOS claimed any drag that drifted vertically and cancelled the selection half-way.)
- **Commodity Intelligence was merged in, not moved.** It showed ATM IV / IV trend / VRP for the same six scrips the chart already plotted, and re-fetched `iv-history?limit=40` per scrip to do it. Full agent detail still lives at `/commodity-agents/dashboard` (linked from the Book's footer).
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

## The Book (`/book`)

One page, five segments, one filter bar. Before this the same record was five
pages — `/orders`, `/gtts`, `/history`, `/dashboard` and the Home positions
card — with five table vocabularies, five day-filter bars, no way to ask "only
CRUDEOILM", and a bottom tab whose whole job was holding links to them.

| `?seg=` | Rows | Built by |
|---|---|---|
| `positions` | Open legs, grouped into structures | `book.js`, client-side, from `/commodity-agents/portfolio-greeks` |
| `orders` | Every order beside the position, stop and outcome it became | `_seg_orders` |
| `gtts` | GTT rows beside their live Kite status | `_seg_gtts` |
| `closed` | Closed trades + the 90-day review (performance tiles, equity curve, heatmap, scorecard, 48h feed) | `_seg_closed` |
| `signals` | The raw TradingView webhook log | `_seg_signals` |

- **The four old URLs 302 into it** (`/orders`→`orders`, `/gtts`→`gtts`,
  `/history`→`closed`, `/dashboard`→`signals`), carrying `?days=` through. They
  have to keep answering: they are in installed home screens and were in the
  service worker's cached shell. 302 not 301 so a later change of address is
  not cached forever in someone's browser. `_sw_js()`'s shell is
  `["/control", "/book"]` now.
- **Filter chips are built from the rows in view**, never from a configured
  list — a chip cannot offer a filter that comes back empty. The underlying is
  read off the tradingsymbol's leading `[A-Z&-]+` run (`_sym_underlying`)
  rather than joined against `instruments`, which would drop any symbol the
  daily refresh has not seen yet. Comparison is exact, never a prefix: rule 6's
  trap (`CRUDEOIL` prefixes `CRUDEOILM`) applies here too.
- **Every segment is a real URL**, so filters bookmark and the back button
  works; the day and underlying chips are `<a>`, not buttons.
- **One table shape** (`_book_table`) — card, title, `.booktw` horizontal
  scroller, empty state, footer note. Nine columns never fit a phone, so the
  table scrolls inside its card rather than the page scrolling sideways.

## Structures — open positions, grouped (`app/structures.py`)

- **Pure.** No session, no kite, no quote: the caller assembles `Leg` records
  from data it already holds and calls `group()`. That is what lets the Book
  show the whole open book without a single extra Kite call — the legs ride the
  one `kite.quote()` round `/commodity-agents/portfolio-greeks` already does.
- **The grouping key is `(underlying, expiry, program)`.** `program_of()`
  collapses per-trade-unique `strategy_id`s (`voice_ab12cd`, `straddle_9f0e1d`,
  a bare epoch from TradingView) into the engine that placed them; the
  scorecard buckets closed trades with the same function, so a structure and
  its scorecard row can never disagree about which engine owns a trade.
- **Wings do not rename a structure.** A short straddle with protection reads
  "Short strangle (wings on)", not "4-leg position": the reader is looking for
  what is short. Any ACTIVE `HedgeAction` symbol counts as a wing — the
  `trigger="entry"` value from rule 8 governs which engine may unwind a wing,
  not how it is displayed.
- **`book.js` is the one renderer.** It draws into `#pos-wrap`, so the Home
  card and the Book's Positions segment cannot show different books, and it
  publishes the payload it fetched as a `zb:book` CustomEvent — `control-live.js`
  subscribes for the Today hero instead of fetching the same JSON again. The
  agents Desk shows the aggregate (per-straddle delta, book greeks, margin) and
  links here for the legs.

## Inbox — one queue for every pending decision (`app/inbox.py`)

Three engines ask for a human yes or no, and each used to ask somewhere else: a
wing hedge on the Straddle Defense card, a voice order in Quick Trade, a
commodity recommendation on its own agents page. Three inboxes means the one
you are not looking at is the one that expires — and all three expire (voice
token 60s, hedge proposal minutes, recommendation with its session).

`collect(session)` returns `PendingDecision` rows from all three, sorted
soonest-deadline-first. The card renders at the **top of the Home panel**,
above the Today hero: the hero is the first thing you read, but it is never the
first thing you must answer.

- **The surface merged, the backends did not.** Each `PendingDecision` carries
  a `Decide` describing how its answer travels back — the same endpoint, the
  same confirm token, the same audit row as before. Nothing in `inbox.py` can
  approve anything itself.
- **Hedge decisions stay `<form>` posts** so they work with JavaScript off, as
  they always have. Voice and agent decisions are JSON endpoints; those buttons
  carry their body in `data-ibx-body` and `static/inbox.js` posts it. The agent
  flow's two-step confirm token is issued and spent inside one tap — the second
  tap its own page asks for is the Inbox row, which already states the trade.
- **A vetoed recommendation is listed but blocked.** `/commodity-agents/decision`
  409s a risk-vetoed approve, so the button renders disabled with the reason on
  it rather than as one that always fails.
- **One broken source never takes the page down.** Each collector is wrapped;
  a failure is logged and skipped. An inbox missing one source still shows the
  other two.
- **The badge is on every page.** `inbox.js` loads from `shell.html`, polls
  `GET /api/inbox` every 20s, and paints both the Home tab badge and a pill in
  the annunciator strip. `/api/inbox` returns counts and headlines only — never
  a confirm token. `/control` seeds `window.__inbox` so the badge is right
  before the first poll lands.
- **No new Kite traffic**: all three collectors read DB rows and in-process
  state.

Four surfaces used to POST `/commodity-agents/decision`, each with its own
two-tap confirm token: the Markets tiles, the agents dashboard, the Analyze
page and the desk. They state the verdict and link to the Inbox now —
`static/inbox.js` is the only file in the app that posts that endpoint, and
`tests/test_main.py::test_no_page_but_the_inbox_carries_its_own_approve`
asserts it stays that way.

## Trade sheet — the order box behind a floating button

Quick Trade was a card at the foot of the Home panel: below the risk meters,
the positions list and the defense card. That is a long scroll to place an
order, and a lot of permanent screen for something used ten seconds at a time.
It is a bottom sheet now, opened by a floating button that clears the tab bar.

- **Page chrome, not a Home card.** `trade_sheet.html` renders after the
  carousel, so the button is one tap away from Markets too — which is where
  you decide you want an order. The session log and open limit orders stay on
  the Home panel as `trade_log.html`: a log you must open a sheet to read is a
  log nobody reads.
- **The order flow is untouched.** Same parse step, same confirmation with its
  countdown, same execute. `quick-trade.js` addresses everything by id, so the
  markup was re-parented rather than rewritten. `trade-sheet.js` only decides
  when the sheet is on screen, and loads first so `window.zbTrade` exists
  before the Markets tiles are drawn.
- **"Trade" on a Markets tile prefills the symbol and stops there.** A button
  that pre-composed "sell short straddle on CRUDEOILM" would put a direction
  and a strategy in the box on one tap; the parse step exists to read what the
  trader meant, not to confirm what a button assumed. It also never overwrites
  a half-typed order.
- **Two drawers, one geometry.** `.sheet` / `.sheet-scrim` are shared with the
  safety sheet (z-index 121/120, above the tab bar's 100); the trade sheet adds
  `.sheet-tall` for a capped-height scroll. `.wrap:has(.fab)` adds the bottom
  padding the floating button needs — where `:has()` is unsupported the page
  simply keeps its old padding.
- **The Markets tiles no longer approve.** A recommendation is answered in the
  Inbox; the tile states the verdict and links there. `vgDecide` and its
  two-step token are gone from `vol-grid.js`.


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

## /app — Aegis phone shell (Phase 3)

`GET /app` renders `templates/aegis.html` + `static/aegis.{css,js}`: four tabs
(Now, Books, Vol, Autopilot) plus an Ask sheet and the Safety sheet. It owns **no
decisions**; its own read-only routes are `/api/app/settings`, `/api/app/activity`,
`/api/app/hedges`, `/api/iv-screen.json` (see below) and `GET /api/app/autopilot` (switch
registry rows grouped per book via `_AEGIS_BOOKS` + Guardian shadow/authority +
the double-hedging flag). Everything else it reads from routes /control already
uses (`/api/control/summary`, `/api/payoff/books.json`, `/api/inbox`,
`/api/iv-hourly.json`, `/api/tape/stream`, `/api/ledger/events`) and every
action posts to an existing route (`/api/switch/{key}`,
`/api/guardian/authority/{book}`, `/control/voice/proxy/*`, `/api/flatten`,
`/control/emergency-stop/toggle`).

- The what-if payoff is computed in the browser by a JS port of `payoff.b76` /
  `leg_value` / `book_pnl` — keep the two in step; at spot it must equal the
  server's `greeks.pnl`.
- `[hidden] { display:none !important }` is load-bearing: `.sheet` sets
  `display:flex` and would otherwise open both sheets on load.
- `/app/manifest.json` is public (scope `/app`); `/app` and the feed sit behind
  `_auth_guard`. /control stays live alongside for a month after the switch.
- **Autopilot is per scrip** (Dec 2026, user feedback: hunting through one long
  list was the problem). A tile per `_AEGIS_BOOKS` entry plus "Programs &
  protection" (the unbooked switches); tapping one opens `#scrip-sheet` with
  every switch of that scrip, each with its thresholds behind a summary row
  (−/+ steppers, Save, Reset to defaults) and the scrip's Guardian rules. A
  search box above the tiles filters every switch and threshold label. The feed
  carries each switch's thresholds (`_tunables_json`, from the switch's
  `tunables_slug`); the sheet saves through `POST /api/tunables/{slug}` (JSON),
  which shares `_apply_hedge_tunables` with the `/control/hedge/{slug}` form, so
  clamping and "equal to .env clears the override" behave the same in both.
  Thresholds with unit `1/0` are hidden: that is the card's own toggle.
- **Vol tab units:** `iv_hourly.build` already scales the stored fraction to
  IV percent, so a cell's `chg` is vol points and `rel` is % of the IV level —
  show them as they come (an extra ×100 shipped once and read +80 for +0.8).
  Colour is the desktop page's `bin`. Date + day total sit in a fixed block;
  the 15 MCX hours scroll beside it (two grids, fixed 30px rows — `position:
  sticky` inside an overflowing grid mis-rendered).
- Type scale is 17px base (34px titles, 48px hero) — 15px read small on the
  phone next to the desktop page.
- **Vol tab IV chart** (Dec 2026): a sparkline tile per scrip doubles as the
  selector; the selected scrip gets the desk's IV-over-time chart (SVG, same
  EMA-slope trend colours and index-based x axis as `vol-grid.js`, 1D/3D/7D/All,
  touch scrub) from `/commodity-agents/{scrip}/iv-history`, then the agent desk
  verdict with a Run fresh button (`/commodity-agents/recommendations`, `POST
  /commodity-agents/run`), the hourly heatmap, the F&O IV screener
  (`GET /api/iv-screen.json`) and the ad-hoc IV probe (`POST /api/iv-adhoc`,
  JSON twin of the `/control/iv-adhoc/fetch` form; polls the existing
  `status.json` / `plot.png`).
- **Everything else from /control lives in /app now** (Dec 2026, user ask: "bring
  all of them"). TradingView-alert-only controls stay on the classic desk: trade
  mode, stock mode and the Book's Signals segment. Price alerts stay there too
  (they only send Telegram, which is not used).
  - Now: inbox items answered in place (`GET /api/app/inbox` items carry `approve`
    / `reject` = `inbox.Decide` as JSON; `confirm_first` does the agent two-step;
    `/api/inbox` stays bare — every page's badge polls it),
    six live futures tiles → a sheet with contract/roll, quote stats, ATM IV,
    order flow and the scrip's events (add/remove via `/api/events`), working
    limit orders with Cancel, Kite session, today's schedule.
  - Books: ±3% move table (browser B76, today and at expiry), per-leg *Close* →
    `/api/fair/preview` → *Place at fair* (`/api/fair/execute`), recent fair jobs
    with Cancel, and History (Orders / GTTs / Closed + 90-day daily P&L curve)
    from `GET /api/app/activity`. The full what-if builder stays a link to
    `/payoff`.
  - Autopilot: Account (Kite session, PAPER/LIVE flip through the 409-guarded
    route, voice channel), Risk limits (`/control/risk`), Scrip selection (EMA
    analyzer + order-flow chips). Engine cards carry the desk's extra buttons —
    fast-move mode cycle + reset, GOLDM tier 2/3, straddle-defense mode — from
    `_switch_extras` in the autopilot feed (`next` names the mode a tap moves to).
  - `GET /api/app/settings` feeds schedule (`_schedule_entries`, which
    `_todays_schedule` now renders from), session, risk fields (`_RISK_FIELDS`,
    shown in the units the form takes: SL and sell-profit in %), pickers.
  - `post()` uses `redirect: 'manual'`: the /control form routes answer 302 →
    /control, which is taken as success; an expired login (303 → /login) is
    caught by a follow-up `/api/me`.
