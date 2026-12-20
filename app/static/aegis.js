/* Aegis — the five-tab app. Vanilla JS over the bot's existing JSON routes:
 *   /api/control/summary  /api/payoff/books.json  /api/inbox  /api/tape/stream
 *   /api/iv-hourly.json   /api/app/autopilot      /api/switch/{key}
 *   /api/guardian/*       /api/ledger/events      /control/voice/proxy/*
 * Nothing here decides anything; every action posts to a route /control uses.
 */
(function () {
  'use strict';
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const inr = (v, d) => v == null || isNaN(v) ? '—'
    : (v < 0 ? '−₹' : '₹') + Math.abs(v).toLocaleString('en-IN', { maximumFractionDigits: d || 0 });
  const signed = (v, d) => v == null || isNaN(v) ? '—'
    : (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v).toLocaleString('en-IN', { maximumFractionDigits: d || 0 });
  const cls = (v) => v > 0 ? 'pos' : v < 0 ? 'neg' : '';
  const kfmt = (v) => v == null ? '—' : (Math.abs(v) >= 1000 ? signed(v / 1000, 1) + 'K' : signed(v));

  const S = { tab: 'now', summary: null, books: null, inbox: null, tape: {}, auto: null,
              book: null, volScrip: 'NATURALGAS', what: null, horizon: 'today',
              settings: null, limits: [], schedAll: false };

  // ── fetch ──────────────────────────────────────────────────────────────────
  async function getJSON(url) {
    const r = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
    if (r.redirected && /\/login/.test(r.url)) { location.href = '/login'; throw new Error('login'); }
    if (!r.ok) throw new Error(url + ' → ' + r.status);
    return r.json();
  }
  async function post(url, body, json) {
    // The /control form routes answer 302 → /control. Following it would
    // re-render the whole desk for nothing and report a failure if that page
    // broke, so a redirect is taken as the success it is.
    const opt = { method: 'POST', credentials: 'same-origin', redirect: 'manual' };
    if (json) { opt.headers = { 'Content-Type': 'application/json' }; opt.body = JSON.stringify(body); }
    else if (body) { opt.body = new URLSearchParams(body); }
    const r = await fetch(url, opt);
    if (r.type === 'opaqueredirect') {
      // ...unless it was the login guard bouncing an expired session.
      await getJSON('/api/me');                     // sends the page to /login and throws if so
      return null;
    }
    let data = null;
    try { data = await r.json(); } catch (_) { /* redirects and empty bodies */ }
    if (!r.ok) throw new Error((data && (data.error || data.detail)) || ('HTTP ' + r.status));
    return data;
  }
  function toast(msg) {
    const t = $('#toast'); t.textContent = msg; t.hidden = false;
    clearTimeout(toast._t); toast._t = setTimeout(() => { t.hidden = true; }, 2600);
  }

  // ── tabs ───────────────────────────────────────────────────────────────────
  function go(tab) {
    S.tab = tab;
    $$('.tab').forEach((s) => { s.hidden = s.dataset.tab !== tab; });
    $$('.tabbar button').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.go === tab)));
    history.replaceState(null, '', '#' + tab);
    window.scrollTo(0, 0);
    render();
    if (tab === 'vol') loadVol();
    if (tab === 'autopilot') loadAuto();
    if (tab === 'books') { if (S.book) loadTimeline(S.book); booksShell(); loadActivity(); loadFairJobs(); }
  }
  $$('.tabbar button').forEach((b) => b.addEventListener('click', () => go(b.dataset.go)));

  function render() {
    if (S.tab === 'now') renderNow();
    if (S.tab === 'books') renderBooks();
    if (S.tab === 'autopilot') renderAuto();
  }

  // ── data loops ─────────────────────────────────────────────────────────────
  async function refresh() {
    const [sum, books, inbox, sett, lim] = await Promise.allSettled([
      getJSON('/api/control/summary'), getJSON('/api/payoff/books.json'), getJSON('/api/app/inbox'),
      getJSON('/api/app/settings'), getJSON('/control/voice/proxy/pending-orders')]);
    if (sum.status === 'fulfilled') S.summary = sum.value;
    if (sett.status === 'fulfilled') { S.settings = sett.value; if (S.tab === 'autopilot') paintSettingsTiles(); }
    if (lim.status === 'fulfilled') S.limits = lim.value.pending_limit_orders || [];
    if (books.status === 'fulfilled') S.books = books.value; else S.booksError = String(books.reason);
    if (inbox.status === 'fulfilled') S.inbox = inbox.value;
    const stop = S.summary && S.summary.emergency_stop;
    $('#stop-banner').hidden = !stop;
    if (S.summary) {
      document.body.dataset.paper = String(!!S.summary.paper);
      $('#mode-pill').textContent = S.me && !S.me.live_allowed ? 'PAPER ONLY' : (S.summary.paper ? 'PAPER' : 'LIVE');
    }
    if (!S.book) S.book = openBooks()[0] ? openBooks()[0][0] : null;
    if (S.tab === 'now' || S.tab === 'books') render();
  }
  function openBooks() {
    const b = (S.books && S.books.books) || {};
    return Object.entries(b).filter(([, x]) => (x.legs && x.legs.length) || x.realised != null);
  }
  function tapeF(name) {
    const r = S.tape[name];
    if (!r) return null;
    const q = r.fut || r.spot;
    return q && q.ltp ? q.ltp : null;
  }
  function startTape() {
    if (!window.EventSource) return;
    const es = new EventSource('/api/tape/stream');
    es.onmessage = (e) => {
      try { S.tape = JSON.parse(e.data).scrips || {}; } catch (_) { return; }
      $$('[data-live-f]').forEach((el) => {
        const f = tapeF(el.dataset.liveF);
        if (f) el.textContent = f.toLocaleString('en-IN', { maximumFractionDigits: 2 });
      });
      $$('[data-live-c]').forEach((el) => {
        const r = S.tape[el.dataset.liveC] || {}, c = chg(r.fut || r.spot);
        if (c != null) { el.textContent = signed(c, 2) + '%'; el.className = 'vt-d num ' + cls(c); }
      });
    };
  }

  // ── payoff math (mirrors app/payoff.py: b76, leg_value, book_pnl) ─────────
  const ncdf = (x) => 0.5 * (1 + erf(x / Math.SQRT2));
  function erf(x) {                      // Abramowitz–Stegun 7.1.26, |err| < 1.5e-7
    const s = Math.sign(x); x = Math.abs(x);
    const t = 1 / (1 + 0.3275911 * x);
    const y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-x * x);
    return s * y;
  }
  function b76(flag, F, K, t, r, sig) {
    if (t <= 0 || sig <= 0 || F <= 0 || K <= 0) return flag === 'c' ? Math.max(F - K, 0) : Math.max(K - F, 0);
    const sd = sig * Math.sqrt(t), d1 = (Math.log(F / K) + 0.5 * sd * sd) / sd, d2 = d1 - sd, df = Math.exp(-r * t);
    return flag === 'c' ? df * (F * ncdf(d1) - K * ncdf(d2)) : df * (K * ncdf(-d2) - F * ncdf(-d1));
  }
  function legValue(leg, Sx, S0, tau, r) {
    const scale = S0 ? Sx / S0 : 1;
    if (leg.kind === 'FUT') return leg.mark * scale;
    const t = Math.max(leg.t - tau, 0);
    return b76(leg.kind === 'CE' ? 'c' : 'p', leg.F0 * scale, leg.K, t, r || 0, Math.max(leg.iv || 0, 0.001));
  }
  function bookPnl(book, Sx, tau) {
    return book.const + book.legs.reduce((a, l) => a + l.units * legValue(l, Sx, book.S0, tau, book.r), 0);
  }
  function horizonTau(book) {
    return S.horizon === 'expiry' ? (book.nearest_t || 0) + 1e-9 : 0;
  }

  // ── NOW ────────────────────────────────────────────────────────────────────
  function renderNow() {
    const el = $('#tab-now');
    const sm = S.summary || {};
    const books = openBooks();
    let openPnl = 0, vega = 0, theta = 0;
    books.forEach(([, b]) => { if (b.greeks) { openPnl += b.greeks.pnl || 0; vega += b.greeks.vega || 0; theta += b.greeks.theta || 0; } });
    const realised = sm.realized || 0;
    const total = realised + openPnl;
    const lossUsed = sm.max_loss ? Math.min(100, 100 * (sm.today_loss || 0) / sm.max_loss) : 0;
    el.innerHTML = `
      <div class="card hero">
        <div class="muted small">Day P&amp;L · all books</div>
        <div class="big num ${cls(total)}">${signed(total)}</div>
        <div class="muted small num">Realised ${signed(realised)} · open ${signed(openPnl)}</div>
        <div class="grid3">
          <div class="stat"><span>Net vega</span><b class="num">${kfmt(vega)}</b></div>
          <div class="stat"><span>Theta/day</span><b class="num">${kfmt(theta)}</b></div>
          <div class="stat"><span>Loss cap</span><b class="num">${Math.round(lossUsed)}%</b></div>
        </div>
      </div>
      ${inboxCards()}
      <div class="h2">Markets</div>${marketTiles()}
      <div class="h2">Books</div>
      ${books.length ? books.map(([name, b]) => bookRow(name, b)).join('')
        : `<div class="card empty">${S.booksError ? 'Positions unavailable — ' + esc(S.booksError) : 'No open books.'}</div>`}
      <div class="h2">Today</div>
      <div class="card">
        <div class="row"><span>Trades</span><b class="num">${sm.trades_today ?? '—'} / ${sm.max_trades ?? '—'}</b></div>
        <div class="row"><span>Open positions</span><b class="num">${sm.open_positions ?? '—'} / ${sm.max_positions ?? '—'}</b></div>
        <div class="row"><span>Consecutive SLs</span><b class="num">${sm.consec_losses ?? '—'} / ${sm.consec_limit ?? '—'}</b></div>
        ${sessionRow()}
      </div>
      ${limitCard()}
      ${scheduleCard()}`;
    $$('.book', el).forEach((b) => b.addEventListener('click', () => { S.book = b.dataset.book; S.what = null; go('books'); }));
    $$('[data-mkt]', el).forEach((b) => b.addEventListener('click', () => openMarket(b.dataset.mkt)));
    wireInbox(el); wireLimits(el);
    const more = $('#sched-more', el);
    if (more) more.addEventListener('click', () => { S.schedAll = !S.schedAll; renderNow(); });
  }
  function bookRow(name, b) {
    const g = b.greeks || {};
    const legs = (b.legs || []).length;
    const pnl = g.pnl != null ? g.pnl : b.realised;
    const f = tapeF(name) || b.S0;
    return `<div class="card book" data-book="${esc(name)}">
      <div class="row">
        <div><div class="name">${esc(b.label || name)}</div>
          <div class="sub num"><span data-live-f="${esc(name)}">${f ? f.toLocaleString('en-IN', { maximumFractionDigits: 2 }) : '—'}</span> · ${legs} leg${legs === 1 ? '' : 's'}${b.atm_iv ? ' · IV ' + (b.atm_iv * 100).toFixed(1) + '%' : ''}</div></div>
        <div class="right"><div class="num ${cls(pnl)}" style="font-weight:700">${signed(pnl)}</div>
          <div class="sub num">δ ${g.delta != null ? signed(g.delta, 1) : '—'}</div></div>
      </div>${b.error ? `<div class="small warn">${esc(b.error)}</div>` : ''}</div>`;
  }

  // ── BOOKS ──────────────────────────────────────────────────────────────────
  function booksShell() {
    const tab = $('#tab-books');
    if (!$('#books-main', tab)) {
      tab.innerHTML = `<div id="books-main"></div><div id="fair-jobs"></div>
        <a class="btn wide link-btn" href="/payoff">What-if builder, roll ideas &amp; margin →</a>
        <div id="books-act"></div><div style="height:64px"></div>`;
      loadActivity(); loadFairJobs();
    }
    return $('#books-main', tab);
  }
  function renderBooks() {
    const el = booksShell();
    const books = openBooks();
    if (!books.length) { el.innerHTML = '<div class="h1">Books</div><div class="card empty">No open books.</div>'; return; }
    if (!S.book || !books.find(([n]) => n === S.book)) S.book = books[0][0];
    const b = S.books.books[S.book];
    const chips = books.map(([n, x]) => `<button data-book="${esc(n)}" aria-pressed="${n === S.book}">${esc(x.label || n)}</button>`).join('');
    if (!b.legs || !b.legs.length || !b.S0) {
      el.innerHTML = `<div class="chips">${chips}</div><div class="card empty">${esc(b.error || 'Closed today')} ${b.realised != null ? '· realised ' + signed(b.realised) : ''}</div>`;
      bindChips(el); return;
    }
    const S0 = b.S0, lo = S0 * 0.94, hi = S0 * 1.06;
    if (S.what == null) S.what = S0;
    const tau = horizonTau(b);
    const now = bookPnl(b, S0, 0), what = bookPnl(b, S.what, 0), exp = bookPnl(b, S.what, (b.nearest_t || 0) + 1e-9);
    const g = b.greeks || {};
    el.innerHTML = `
      <div class="chips">${chips}</div>
      <div class="card">
        <div class="row"><div><div class="h1" style="margin:0;font-size:22px">${esc(b.label || S.book)}</div>
          <div class="muted small num">F <span data-live-f="${esc(S.book)}">${S0.toLocaleString('en-IN')}</span>${b.atm_iv ? ' · IV ' + (b.atm_iv * 100).toFixed(1) + '%' : ''}${b.nearest_expiry ? ' · exp ' + esc(b.nearest_expiry) : ''}</div></div>
          <div class="right"><div class="num ${cls(now)}" style="font-size:22px;font-weight:700">${signed(now)}</div><div class="muted small">open P&amp;L</div></div></div>
        <div class="chips" style="margin-top:8px">
          <button data-h="today" aria-pressed="${S.horizon === 'today'}">Today</button>
          <button data-h="expiry" aria-pressed="${S.horizon === 'expiry'}">Expiry</button></div>
        ${chart(b, lo, hi, tau)}
        <div class="muted small">What if futures go to <b class="num">${S.what.toLocaleString('en-IN', { maximumFractionDigits: 2 })}</b> (${signed(100 * (S.what / S0 - 1), 2)}%)</div>
        <input type="range" id="what" min="${lo}" max="${hi}" step="${(hi - lo) / 240}" value="${S.what}" aria-label="Move the futures price">
        <div class="grid3">
          <div class="stat"><span>P&amp;L now</span><b class="num ${cls(what)}">${signed(what)}</b></div>
          <div class="stat"><span>At expiry</span><b class="num ${cls(exp)}">${signed(exp)}</b></div>
          <div class="stat"><span>δ units</span><b class="num">${g.delta != null ? signed(g.delta, 1) : '—'}</b></div>
          <div class="stat"><span>θ / day</span><b class="num">${kfmt(g.theta)}</b></div>
          <div class="stat"><span>Vega / pt</span><b class="num">${kfmt(g.vega)}</b></div>
          <div class="stat"><span>Γ</span><b class="num">${g.gamma != null ? signed(g.gamma, 3) : '—'}</b></div>
        </div>
      </div>
      ${moveTable(b)}
      <div class="h2">Legs</div>
      <div class="card">${b.legs.map((l) => `<div class="leg">
          <span class="${l.qty < 0 ? 'side-s' : 'side-b'}">${l.qty < 0 ? 'SELL' : 'BUY'} ${Math.abs(l.qty)}</span>
          <span>${esc(l.sym)}<div class="muted small num">avg ${l.avg != null ? l.avg.toFixed(2) : '—'} · mark ${l.mark != null ? l.mark.toFixed(2) : '—'}${l.iv ? ' · IV ' + (l.iv * 100).toFixed(1) + '%' : ''}</div></span>
          <span class="right"><b class="num ${cls(l.units * (l.mark - (l.avg || 0)))}">${signed(l.units * (l.mark - (l.avg || 0)))}</b>
            ${/(CE|PE)$/.test(l.sym || '') && l.qty ? `<div><button class="btn mini" data-close-leg="${esc(l.sym)}" aria-label="Close ${esc(l.sym)} at fair price">Close</button></div>` : ''}</span></div>`).join('')}</div>
      <div class="h2">Timeline</div>
      <div class="card" id="timeline"><div class="muted small">Loading…</div></div>`;
    bindChips(el);
    $$('[data-close-leg]', el).forEach((x) => x.addEventListener('click', () => {
      const leg = b.legs.find((l) => l.sym === x.dataset.closeLeg);
      if (leg) closeAtFair(leg);
    }));
    $$('[data-h]', el).forEach((x) => x.addEventListener('click', () => { S.horizon = x.dataset.h; renderBooks(); loadTimeline(S.book); }));
    $('#what', el).addEventListener('input', (e) => { S.what = +e.target.value; renderBooks(); loadTimeline(S.book, true); });
    loadTimeline(S.book, true);
  }
  function bindChips(el) {
    $$('.chips [data-book]', el).forEach((x) => x.addEventListener('click', () => { S.book = x.dataset.book; S.what = null; renderBooks(); }));
  }
  function chart(b, lo, hi, tau) {
    const W = 340, H = 200, N = 80;
    const xs = Array.from({ length: N + 1 }, (_, i) => lo + (hi - lo) * i / N);
    const ys = xs.map((x) => bookPnl(b, x, tau));
    const ye = S.horizon === 'today' ? xs.map((x) => bookPnl(b, x, (b.nearest_t || 0) + 1e-9)) : null;
    const all = ys.concat(ye || []).concat([0]);
    const mn = Math.min(...all), mx = Math.max(...all), pad = (mx - mn) * 0.08 || 1;
    const X = (x) => (x - lo) / (hi - lo) * W, Y = (y) => H - (y - mn + pad) / (mx - mn + 2 * pad) * H;
    const path = (arr) => arr.map((y, i) => (i ? 'L' : 'M') + X(xs[i]).toFixed(1) + ' ' + Y(y).toFixed(1)).join(' ');
    return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Payoff">
      <line class="zero" x1="0" x2="${W}" y1="${Y(0)}" y2="${Y(0)}"/>
      ${ye ? `<path class="expiry" d="${path(ye)}"/>` : ''}
      <path class="today" d="${path(ys)}"/>
      <line class="now" x1="${X(b.S0)}" x2="${X(b.S0)}" y1="0" y2="${H}"/>
      <line class="what" x1="${X(S.what)}" x2="${X(S.what)}" y1="0" y2="${H}"/></svg>`;
  }
  const _tl = {};
  async function loadTimeline(book, cached) {
    const box = $('#timeline');
    if (!box) return;
    if (cached && _tl[book]) { box.innerHTML = _tl[book]; return; }
    try {
      const d = await getJSON('/api/ledger/events?limit=300');
      const mine = (d.events || []).filter((e) => (e.symbol || '').startsWith(book)
        || ((e.payload || {}).book || '').toUpperCase().startsWith(book.slice(0, 4))).slice(0, 25);
      _tl[book] = mine.length ? mine.map((e) => `<div class="event"><b>${esc(e.kind.replace(/_/g, ' ').toLowerCase())}${e.symbol ? ' · ' + esc(e.symbol) : ''}</b>
        <span class="muted small num">${esc(e.ts.slice(5, 16).replace('T', ' '))}${e.side ? ' · ' + esc(e.side) + ' ' + esc(e.qty) : ''}${e.price ? ' @ ' + esc(e.price) : ''}${e.source ? ' · ' + esc(e.source) : ''}</span></div>`).join('')
        : '<div class="muted small">Nothing recorded for this book yet.</div>';
    } catch (err) { _tl[book] = `<div class="muted small">Timeline unavailable (${esc(err.message)})</div>`; }
    if ($('#timeline')) $('#timeline').innerHTML = _tl[book];
  }

  // ── VOL ────────────────────────────────────────────────────────────────────
  // Top: a sparkline tile per scrip (current IV, 24 h change) that doubles as
  // the selector. Then the selected scrip's IV over time, drawn the way the
  // desk's IV charts draw it, then its hour-by-hour heatmap.
  // Series: /commodity-agents/{scrip}/iv-history (IV as a fraction, oldest
  // first; the 5-min IV_SAMPLE runs). Colour = the desk's EMA-slope hysteresis:
  // red while IV expands (hurts short premium), green while it contracts.
  const VOL = [['NATURALGAS', 'Natural Gas'], ['CRUDEOILM', 'Crude Oil M'], ['GOLDM', 'Gold M'],
               ['SILVERM', 'Silver M'], ['NIFTY', 'Nifty'], ['BANKNIFTY', 'Bank Nifty']];
  const VOL_SHORT = { NATURALGAS: 'NG', CRUDEOILM: 'Crude', GOLDM: 'Gold', SILVERM: 'Silver', NIFTY: 'Nifty', BANKNIFTY: 'BNF' };
  const MO = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  S.ivCache = S.ivCache || {};
  S.ivRange = Number(localStorage.getItem('aegis-iv-range') || 3);
  const ivLimit = (d) => d <= 1 ? 300 : d <= 3 ? 800 : d <= 7 ? 1600 : 2000;
  async function ivSeries(scrip) {
    const need = ivLimit(S.ivRange), c = S.ivCache[scrip];
    if (c && c.limit >= need && Date.now() - c.at < 240000) return c.pts;
    const d = await getJSON(`/commodity-agents/${scrip}/iv-history?limit=${need}`);
    const pts = (d.points || []).map((p) => ({ t: new Date(p.t), iv: p.iv * 100,
      rv: p.rv == null ? null : p.rv * 100, vrp: p.vrp == null ? null : p.vrp * 100 }))
      .filter((p) => isFinite(p.iv) && !isNaN(p.t.getTime()));
    S.ivCache[scrip] = { pts, at: Date.now(), limit: need };
    return pts;
  }
  const inRange = (all) => {
    if (S.ivRange >= 99 || !all.length) return all;
    const cut = all[all.length - 1].t.getTime() - S.ivRange * 86400000;
    return all.filter((p) => p.t.getTime() >= cut);
  };
  function trendStates(pts) {
    const st = new Array(pts.length).fill(0);
    if (pts.length < 3) return st;
    let m = 0; for (let i = 1; i < pts.length; i++) m += (pts[i].iv - pts[i - 1].iv) ** 2;
    const thr = Math.min(0.5, Math.max(0.015, 0.45 * Math.sqrt(m / (pts.length - 1))));
    let ema = 0, cur = 0;
    for (let j = 1; j < pts.length; j++) {
      ema = 0.25 * (pts[j].iv - pts[j - 1].iv) + 0.75 * ema;
      if (ema > thr) cur = 1; else if (ema < -thr) cur = -1;
      st[j] = cur;
    }
    return st;
  }
  // newest sample at least 24 h older than the last (MCX sessions cross midnight)
  function dayAgo(pts) {
    if (!pts.length) return null;
    const ref = pts[pts.length - 1].t.getTime() - 86400000;
    for (let i = pts.length - 1; i >= 0; i--) if (pts[i].t.getTime() <= ref) return pts[i];
    return pts[0];
  }
  const TREND_COL = (s) => s === 1 ? 'var(--neg)' : s === -1 ? 'var(--pos)' : 'var(--muted)';
  // trend-coloured polyline runs over an index-based x axis (no overnight gaps)
  function ivPath(pts, X, Y) {
    const st = trendStates(pts);
    let out = '', i0 = 0;
    for (let k = 1; k <= pts.length; k++) {
      if (k === pts.length || st[k] !== st[i0]) {
        const end = Math.min(k, pts.length - 1);
        let d = `M${X(i0).toFixed(1)},${Y(pts[i0].iv).toFixed(1)}`;
        for (let q = i0 + 1; q <= end; q++) d += `L${X(q).toFixed(1)},${Y(pts[q].iv).toFixed(1)}`;
        out += `<path d="${d}" stroke="${TREND_COL(st[i0])}"/>`;
        i0 = k;
      }
    }
    return { svg: out, last: st[st.length - 1] || 0 };
  }
  function spark(pts) {
    if (pts.length < 2) return '<svg class="spark" viewBox="0 0 100 34"></svg>';
    let lo = Infinity, hi = -Infinity; pts.forEach((p) => { lo = Math.min(lo, p.iv); hi = Math.max(hi, p.iv); });
    const span = Math.max(0.6, hi - lo); lo -= span * 0.1; hi += span * 0.1;
    const X = (i) => 1 + (i / (pts.length - 1)) * 98, Y = (v) => 2 + (1 - (v - lo) / (hi - lo)) * 30;
    return `<svg class="spark" viewBox="0 0 100 34" preserveAspectRatio="none">${ivPath(pts, X, Y).svg}</svg>`;
  }
  async function loadVol() {
    const el = $('#tab-vol');
    const tiles = VOL.map(([k]) => `<button class="vt" data-v="${k}" aria-pressed="${k === S.volScrip}">
        <span class="vt-n">${VOL_SHORT[k]}</span><span class="vt-iv num" id="vt-iv-${k}">—</span>
        <span class="vt-d num" id="vt-d-${k}">&nbsp;</span><span id="vt-s-${k}">${spark([])}</span></button>`).join('');
    el.innerHTML = `<div class="h1">Volatility</div><div class="muted small">ATM implied vol · sampled every 5 min · no quote cost</div>
      <div class="vt-grid">${tiles}</div>
      <div id="vol-chart"><div class="card empty">Loading…</div></div>
      <div id="vol-body"></div><div id="vol-screen"></div>${probeCard()}
      <a class="btn wide link-btn" href="/iv-hourly">Full IV-by-hour page →</a><div style="height:64px"></div>`;
    wireProbe(el); loadScreener();
    $$('[data-v]', el).forEach((b) => b.addEventListener('click', () => { S.volScrip = b.dataset.v; loadVol(); }));
    VOL.forEach(([k]) => ivSeries(k).then((all) => paintTile(k, all)).catch(() => {}));
    renderIvChart();
    try {
      const g = await getJSON('/api/iv-hourly.json?scrip=' + S.volScrip + '&days=8');
      S.volGrid = g;
      const paint = () => {
        $('#vol-body').innerHTML = volBody(S.volGrid);
        $$('[data-u]', $('#vol-body')).forEach((b) => b.addEventListener('click', () => { S.volUnit = b.dataset.u; paint(); }));
      };
      paint();
    } catch (err) { $('#vol-body').innerHTML = `<div class="card empty">Hourly IV unavailable (${esc(err.message)})</div>`; }
  }
  function paintTile(k, all) {
    const pts = inRange(all), iv = $('#vt-iv-' + k);
    if (!iv) return;
    if (!pts.length) { iv.textContent = '—'; return; }
    const last = pts[pts.length - 1], ref = dayAgo(pts);
    const d = ref ? last.iv - ref.iv : 0;
    iv.innerHTML = `${last.iv.toFixed(1)}<small>%</small>`;
    const de = $('#vt-d-' + k); de.textContent = `${d > 0 ? '+' : d < 0 ? '−' : ''}${Math.abs(d).toFixed(1)} 24h`;
    de.className = 'vt-d num ' + (d > 0.05 ? 'neg' : d < -0.05 ? 'pos' : 'muted');
    $('#vt-s-' + k).innerHTML = spark(pts);
  }
  async function renderIvChart() {
    const box = $('#vol-chart'), scrip = S.volScrip;
    const name = (VOL.find(([k]) => k === scrip) || [scrip, scrip])[1];
    let all;
    try { all = await ivSeries(scrip); } catch (err) { box.innerHTML = `<div class="card empty">IV history unavailable (${esc(err.message)})</div>`; return; }
    if (scrip !== S.volScrip || !$('#vol-chart')) return;
    const pts = inRange(all);
    const ranges = [[1, '1D'], [3, '3D'], [7, '7D'], [99, 'All']].map(([d, l]) =>
      `<button data-r="${d}" aria-pressed="${d === S.ivRange}">${l}</button>`).join('');
    if (pts.length < 2) {
      box.innerHTML = `<div class="card"><div class="ivc-head"><b>${esc(name)}</b><div class="seg">${ranges}</div></div><div class="empty">Not enough IV samples yet.</div></div>`;
      wireRange(box); return;
    }
    const last = pts[pts.length - 1], ref = dayAgo(pts), d24 = ref ? last.iv - ref.iv : 0;
    let lo = Infinity, hi = -Infinity; pts.forEach((p) => { lo = Math.min(lo, p.iv); hi = Math.max(hi, p.iv); });
    const rlo = lo, rhi = hi;
    const W = Math.max(280, box.clientWidth - 36), H = 230, pad = { l: 40, r: 10, t: 12, b: 24 };
    const span = Math.max(0.6, hi - lo); lo -= span * 0.1; hi += span * 0.1;
    const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
    const X = (i) => pad.l + (i / (pts.length - 1)) * iw, Y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * ih;
    // y grid
    const stp = (hi - lo) >= 8 ? 2 : (hi - lo) >= 3 ? 1 : 0.5;
    let grid = '';
    for (let v = Math.ceil(lo / stp) * stp; v <= hi; v += stp) {
      grid += `<line class="g" x1="${pad.l}" x2="${W - pad.r}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}"/>
        <text class="yl" x="${pad.l - 6}" y="${(Y(v) + 4).toFixed(1)}">${v.toFixed(stp < 1 ? 1 : 0)}%</text>`;
    }
    // x labels: hours on 1D, day starts otherwise (with a divider)
    let xl = '';
    const dk = (t) => `${t.getFullYear()}-${t.getMonth()}-${t.getDate()}`;
    const hm = (t) => `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`;
    if (S.ivRange <= 1) {
      const step = Math.max(1, Math.floor(pts.length / 4));
      const clampX = (x) => Math.max(pad.l + 16, Math.min(W - pad.r - 16, x));
      for (let i = 0; i < pts.length; i += step) xl += `<text class="xl" x="${clampX(X(i)).toFixed(1)}" y="${H - 6}">${hm(pts[i].t)}</text>`;
      // a 24 h window can straddle two sessions: mark where the day changes
      for (let i = 1; i < pts.length; i++) {
        if (dk(pts[i].t) !== dk(pts[i - 1].t)) xl += `<line class="g brk" x1="${X(i).toFixed(1)}" x2="${X(i).toFixed(1)}" y1="${pad.t}" y2="${H - pad.b}"/>`;
      }
    } else {
      let prev = null, n = 0;
      const days = new Set(pts.map((p) => dk(p.t))).size, every = Math.ceil(days / 5);
      pts.forEach((p, i) => {
        const k = dk(p.t);
        if (k === prev) return;
        prev = k;
        if (i > 0) xl += `<line class="g" x1="${X(i).toFixed(1)}" x2="${X(i).toFixed(1)}" y1="${pad.t}" y2="${H - pad.b}"/>`;
        if (n++ % every === 0) xl += `<text class="xl" x="${Math.min(W - 24, X(i) + 2).toFixed(1)}" y="${H - 6}" text-anchor="start">${p.t.getDate()} ${MO[p.t.getMonth()]}</text>`;
      });
    }
    let area = `M${X(0)},${H - pad.b}`; pts.forEach((p, i) => { area += `L${X(i).toFixed(1)},${Y(p.iv).toFixed(1)}`; }); area += `L${X(pts.length - 1)},${H - pad.b}Z`;
    const line = ivPath(pts, X, Y);
    const lc = TREND_COL(line.last);
    const state = line.last === 1 ? '<span class="neg">Expanding</span>' : line.last === -1 ? '<span class="pos">Contracting</span>' : '<span class="muted">Steady</span>';
    const sg = (v, u) => v == null ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(1)}${u}`;
    box.innerHTML = `<div class="card ivc">
      <div class="ivc-head"><div><b>${esc(name)}</b> · ${state}</div><div class="seg">${ranges}</div></div>
      <div class="ivc-now"><span class="big num">${last.iv.toFixed(1)}<small>%</small></span>
        <span class="num ${d24 > 0.05 ? 'neg' : d24 < -0.05 ? 'pos' : 'muted'}">${sg(d24, ' pts')} vs 24h ago</span></div>
      <div class="ivc-read muted small" id="ivc-read">Touch the chart to read a point · ${hm(last.t)} latest</div>
      <svg class="ivc-svg" id="ivc-svg" viewBox="0 0 ${W} ${H}" width="100%" height="${H}">
        ${grid}${xl}<path class="area" d="${area}"/>${line.svg}
        <circle cx="${X(pts.length - 1).toFixed(1)}" cy="${Y(last.iv).toFixed(1)}" r="8" fill="${lc}" opacity=".22"/>
        <circle cx="${X(pts.length - 1).toFixed(1)}" cy="${Y(last.iv).toFixed(1)}" r="3.5" fill="${lc}"/>
        <line id="ivc-x" class="cross" x1="0" x2="0" y1="${pad.t}" y2="${H - pad.b}" visibility="hidden"/>
        <circle id="ivc-dot" r="4.5" class="cdot" visibility="hidden"/>
      </svg>
      <div class="grid3 ivc-stats">
        <div class="stat"><span>Range</span><b class="num">${rlo.toFixed(1)}–${rhi.toFixed(1)}%</b></div>
        <div class="stat"><span>Realised vol</span><b class="num">${last.rv == null ? '—' : last.rv.toFixed(1) + '%'}</b></div>
        <div class="stat"><span>IV − RV</span><b class="num">${sg(last.vrp, ' pts')}</b></div>
      </div><div id="ivc-agent"></div></div>`;
    wireRange(box);
    agentCard(scrip);
    // scrub: nearest sample under the finger
    const svg = $('#ivc-svg'), read = $('#ivc-read'), cx = $('#ivc-x'), dot = $('#ivc-dot');
    const at = (ev) => {
      const r = svg.getBoundingClientRect();
      const x = ((ev.touches ? ev.touches[0].clientX : ev.clientX) - r.left) * (W / r.width);
      const i = Math.max(0, Math.min(pts.length - 1, Math.round(((x - pad.l) / iw) * (pts.length - 1))));
      const p = pts[i];
      cx.setAttribute('x1', X(i)); cx.setAttribute('x2', X(i)); cx.setAttribute('visibility', 'visible');
      dot.setAttribute('cx', X(i)); dot.setAttribute('cy', Y(p.iv)); dot.setAttribute('visibility', 'visible');
      read.innerHTML = `<b class="num">${p.iv.toFixed(2)}%</b> · ${p.t.getDate()} ${MO[p.t.getMonth()]} ${hm(p.t)}${p.rv != null ? ` · RV ${p.rv.toFixed(1)}%` : ''}`;
    };
    svg.addEventListener('pointerdown', (e) => { svg.setPointerCapture(e.pointerId); at(e); });
    svg.addEventListener('pointermove', (e) => { if (e.buttons || e.pointerType === 'touch') at(e); });
  }
  function wireRange(box) {
    $$('[data-r]', box).forEach((b) => b.addEventListener('click', () => {
      S.ivRange = Number(b.dataset.r);
      try { localStorage.setItem('aegis-iv-range', String(S.ivRange)); } catch (_) { /* private mode */ }
      renderIvChart();
      VOL.forEach(([k]) => ivSeries(k).then((all) => paintTile(k, all)).catch(() => {}));
    }));
  }
  function volBody(g) {
    const hours = g.hours || [], rows = g.rows || [];
    // iv_hourly already works in IV percent: a cell's `chg` is vol points
    // (31.2% → 32.0% = +0.8) and `rel` is that change as a % of the IV level.
    // `bin` (−3…+3) is the desktop page's colour step, from `rel`.
    const unit = S.volUnit === 'rel' ? 'rel' : 'chg';
    const SH = [22, 42, 64];
    const cell = (c, cls) => {
      if (!c || c[unit] == null) return `<div class="${cls || ''}" style="background:var(--card2)"></div>`;
      const v = c[unit], b = c.bin || 0;
      const mix = b ? `color-mix(in srgb, ${b > 0 ? 'var(--neg)' : 'var(--pos)'} ${SH[Math.abs(b) - 1]}%, transparent)` : null;
      const bg = mix ? `background:linear-gradient(${mix},${mix}),var(--card)` : 'background:var(--card2)';   // opaque: the Day column is sticky
      const tip = `IV ${(c.from != null ? c.from : c.open).toFixed(1)} → ${(c.to != null ? c.to : c.close).toFixed(1)}% · ${c.chg > 0 ? '+' : ''}${c.chg.toFixed(2)} pts · ${c.rel > 0 ? '+' : ''}${(c.rel || 0).toFixed(1)}% of IV`;
      return `<div class="${cls || ''}" style="${bg}" title="${esc(tip)}">${v > 0 ? '+' : ''}${v.toFixed(1)}${unit === 'rel' ? '%' : ''}</div>`;
    };
    // Date and the day's total sit in a fixed block on the left; the hours
    // scroll sideways beside it (MCX trades 09–23, fifteen columns — more than
    // a phone is wide). Every cell is the same height, so the rows line up.
    const grid = rows.length ? `<div class="heat-wrap">
        <div class="heat heat-fixed" style="grid-template-columns:48px 50px">
          <div class="hd"></div><div class="hd">Day</div>
          ${rows.map((r) => `<div class="hd lbl">${esc(String(r.label || r.date || '').slice(0, 6))}</div>${cell(r, 'tot')}`).join('')}
        </div>
        <div class="heat-scroll"><div class="heat" style="grid-template-columns:repeat(${hours.length},44px)">
          ${hours.map((h) => `<div class="hd">${esc(String(h).padStart(2, '0'))}</div>`).join('')}
          ${rows.map((r) => hours.map((h) => cell((r.cells || {})[h])).join('')).join('')}
        </div></div>
      </div><div class="muted small" style="margin-top:8px"><span class="pos">■</span> IV fell · <span class="neg">■</span> IV rose · ${unit === 'rel' ? 'change as % of the IV level' : 'vol points (31.2% → 32.0% = +0.8)'}</div>`
      : '<div class="muted small">Not enough sessions yet.</div>';
    return `<div class="h2">IV change by hour · last 8 sessions</div>
      <div class="chips"><button data-u="chg" aria-pressed="${unit === 'chg'}">Vol points</button><button data-u="rel" aria-pressed="${unit === 'rel'}">% of IV</button></div>
      <div class="card">${grid}</div>
      <a class="btn wide" style="display:flex;align-items:center;justify-content:center;text-decoration:none" href="/iv">F&amp;O IV scanner →</a>`;
  }

  // ── AUTOPILOT ──────────────────────────────────────────────────────────────
  // A tile per scrip; tapping one opens a sheet with every option that scrip
  // has — on/off switches, their thresholds, its Guardian rules. A search box
  // finds any option across all of them.
  const SCRIP_COLOR = { NATURALGAS: '#38BDF8', CRUDEOILM: '#F59E0B', GOLDM: '#EAB308',
                        SILVERM: '#A3B1C6', BANKNIFTY: '#A78BFA', OTHER: '#4F8CFF' };
  const txt = (html) => { const t = document.createElement('textarea'); t.innerHTML = html || ''; return t.value.replace(/<[^>]*>/g, ''); };
  const short = (s) => { const n = txt(s.label).replace(/^(NATURALGAS|CRUDEOILM|GOLDM|SILVERM|BANKNIFTY)\s+/i, ''); return n.charAt(0).toUpperCase() + n.slice(1); };
  // An engine's "Enabled 1/0" threshold is the toggle on its own card — not shown twice.
  const knobs = (t) => (t ? t.items.filter((x) => x.unit !== '1/0') : []);
  S.thrOpen = S.thrOpen || {};
  async function loadAuto() {
    const [a] = await Promise.allSettled([getJSON('/api/app/autopilot'), S.settings ? null : loadSettings()]);
    if (a.status === 'fulfilled') { S.auto = a.value; S.autoError = null; } else S.autoError = a.reason.message;
    renderAuto();
    if (S.scrip && !$('#scrip-sheet').hidden) renderScrip();
  }
  function scrips() {
    if (!S.auto) return [];
    const list = S.auto.books.map((b) => ({ ...b }));
    if (S.auto.other.length) {
      list.push({ name: 'OTHER', label: 'Programs & protection', switches: S.auto.other, guardian: {},
                  armed: S.auto.other.filter((s) => s.on).length, double_hedging: false });
    }
    return list;
  }
  function renderAuto() {
    const el = $('#tab-autopilot');
    if (!S.auto) { el.innerHTML = `<div class="h1">Autopilot</div><div class="card empty">${S.autoError ? esc(S.autoError) : 'Loading…'}</div>`; return; }
    const had = document.activeElement && document.activeElement.id === 'auto-q';
    el.innerHTML = `<div class="h1">Autopilot</div>
      <div class="muted">Tap a scrip to see and change everything it runs.</div>
      <input class="search" id="auto-q" type="search" placeholder="Find a setting — e.g. trigger, roll, wake" value="${esc(S.autoQ || '')}" autocomplete="off">
      <div id="auto-body"></div><div id="auto-settings"></div><div style="height:64px"></div>`;
    paintSettingsTiles();
    const q = $('#auto-q', el);
    q.addEventListener('input', () => { S.autoQ = q.value; renderAutoBody(); });
    if (had) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); }
    renderAutoBody();
  }
  function renderAutoBody() {
    const body = $('#auto-body');
    const q = (S.autoQ || '').trim().toLowerCase();
    if (q) {
      const hits = [];
      for (const sc of scrips()) {
        for (const s of sc.switches) {
          const hay = [txt(s.label), txt(s.subtitle), ...knobs(s.tunables).map((t) => txt(t.label) + ' ' + txt(t.note))].join(' ').toLowerCase();
          if (q.split(/\s+/).every((w) => hay.includes(w))) hits.push([sc, s]);
        }
      }
      body.innerHTML = hits.length
        ? `<div class="card">${hits.map(([sc, s]) => `<div class="hit"><button class="hit-go" data-scrip="${esc(sc.name)}" data-focus="${esc(s.key)}">
            <span class="dot" style="--c:${SCRIP_COLOR[sc.name] || SCRIP_COLOR.OTHER}"></span>
            <span><b>${esc(short(s))}</b><span class="s">${esc(sc.label)}${knobs(s.tunables).length ? ' · ' + knobs(s.tunables).length + ' thresholds' : ''}</span></span></button>
            ${toggle(s)}</div>`).join('')}</div>`
        : '<div class="card empty">No setting matches.</div>';
    } else {
      body.innerHTML = `<div class="scrip-grid">${scrips().map(tile).join('')}</div>`;
    }
    $$('[data-scrip]', body).forEach((b) => b.addEventListener('click', () => openScrip(b.dataset.scrip, b.dataset.focus)));
    $$('.toggle', body).forEach((t) => t.addEventListener('click', () => flip(t)));
  }
  function guardSummary(sc) {
    const g = Object.values(sc.guardian || {});
    if (!g.length) return '';
    const gating = g.filter((x) => x.authority).length;
    const best = Math.max(0, ...g.map((x) => x.clean_streak || 0));
    return gating ? `<span class="pos">Guardian gates ${gating}/${g.length}</span>` : `Guardian shadow · ${best}/5`;
  }
  function tile(sc) {
    const on = sc.switches.filter((s) => s.on);
    const names = on.slice(0, 3).map((s) => `<span class="tag on">${esc(short(s))}</span>`).join('') + (on.length > 3 ? `<span class="tag">+${on.length - 3}</span>` : '');
    return `<button class="scrip" data-scrip="${esc(sc.name)}" style="--c:${SCRIP_COLOR[sc.name] || SCRIP_COLOR.OTHER}">
      <span class="nm">${esc(sc.label)}</span>
      <span class="ct num">${on.length}<small>/${sc.switches.length} on</small></span>
      <span class="tags">${names || '<span class="tag">all off</span>'}</span>
      ${sc.double_hedging ? '<span class="badge">Double hedging</span>' : ''}
      <span class="gs">${guardSummary(sc)}</span>
      <span class="chev">›</span></button>`;
  }
  function toggle(s) {
    return `<button class="toggle${s.danger ? ' danger' : ''}" role="switch" aria-checked="${!!s.on}" aria-label="${esc(txt(s.label))}"
      data-key="${esc(s.key)}" data-danger="${s.danger ? 1 : 0}"></button>`;
  }
  // threshold values read the way the desk writes them: ₹ prefixes, units suffix
  function fmtVal(t, v) {
    const u = txt(t.unit);
    const n = Number(v).toLocaleString('en-IN', { maximumFractionDigits: 4 });
    if (u.startsWith('₹')) return '₹' + n + u.slice(1);
    if (u === '×') return n + '×';
    return u ? n + ' ' + u : n;
  }
  function openScrip(name, focus) {
    S.scrip = name;
    if (focus) S.thrOpen[focus] = true;
    renderScrip();
    $('#scrip-sheet').hidden = false;
    if (focus) setTimeout(() => { const n = $(`#eng-${CSS.escape(focus)}`); if (n) n.scrollIntoView({ block: 'center' }); }, 60);
  }
  function renderScrip() {
    const sc = scrips().find((x) => x.name === S.scrip);
    const body = $('#scrip-body');
    if (!sc) { body.innerHTML = '<div class="empty">Gone.</div>'; return; }
    const on = sc.switches.filter((s) => s.on).length;
    body.innerHTML = `<div class="sheet-head scrip-head" style="--c:${SCRIP_COLOR[sc.name] || SCRIP_COLOR.OTHER}">
        <div><div class="nm">${esc(sc.label)}</div><div class="muted small">${on} of ${sc.switches.length} on · changes apply from the next tick</div></div>
        <button class="icon-btn" data-close aria-label="Close">&times;</button></div>
      ${sc.double_hedging ? '<div class="note warn"><b>Double hedging.</b> The δ band and F-move both act on this book — allowed on purpose.</div>' : ''}
      ${sc.switches.map(engCard).join('')}
      ${Object.keys(sc.guardian || {}).length ? `<div class="h2">Guardian</div><div class="card">${Object.entries(sc.guardian).map(([gb, s]) => `
        <div class="sw"><div><div class="t">${esc(gb)}</div><div class="s">${s.authority ? 'Rule gates this book\'s orders' : 'Shadow — watching, not gating'} · ${s.clean_streak || 0}/5 clean sessions</div></div>
        ${s.authority ? `<button class="btn" data-uncut="${esc(gb)}">Roll back</button>` : s.ready ? `<button class="btn primary" data-cut="${esc(gb)}">Cut over</button>` : ''}</div>`).join('')}</div>` : ''}`;
    $$('.toggle', body).forEach((t) => t.addEventListener('click', () => flip(t)));
    $$('[data-cut]', body).forEach((b) => b.addEventListener('click', () => cut(b.dataset.cut, true)));
    $$('[data-uncut]', body).forEach((b) => b.addEventListener('click', () => cut(b.dataset.uncut, false)));
    $$('[data-thr]', body).forEach((b) => b.addEventListener('click', () => { S.thrOpen[b.dataset.thr] = !S.thrOpen[b.dataset.thr]; renderScrip(); }));
    $$('.stepper', body).forEach(wireStepper);
    $$('[data-extra]', body).forEach((b) => b.addEventListener('click', () => runExtra(b.dataset.extra, +b.dataset.i)));
    $$('[data-save]', body).forEach((b) => b.addEventListener('click', () => saveThr(b.dataset.save, b.closest('.eng'))));
    $$('[data-reset]', body).forEach((b) => b.addEventListener('click', () => resetThr(b.dataset.reset)));
  }
  function engCard(s) {
    const items = knobs(s.tunables);
    const t = items.length ? s.tunables : null;
    const open = !!S.thrOpen[s.key];
    const nOvr = items.filter((x) => x.overridden).length;
    return `<div class="eng${s.on ? ' is-on' : ''}" id="eng-${esc(s.key)}">
      <div class="eng-head"><div><div class="t">${esc(short(s))}</div><div class="s">${esc(txt(s.subtitle))}</div></div>${toggle(s)}</div>
      ${s.conflicts && s.conflicts.length ? `<div class="note warn small">Runs alongside ${esc(s.conflicts.join(', '))}.</div>` : ''}
      ${extrasHtml(s)}
      ${t ? `<button class="thr" data-thr="${esc(s.key)}" aria-expanded="${open}">
          <span>${items.slice(0, 2).map((x) => `${esc(txt(x.label))} <b>${esc(fmtVal(x, x.value))}</b>`).join(' · ')}${nOvr ? ` <span class="warn small">· ${nOvr} changed</span>` : ''}</span>
          <span class="chev">${open ? '⌃' : '⌄'}</span></button>
        ${open ? `<div class="thr-body" data-slug="${esc(t.slug)}">${items.map((x) => `
          <div class="stepper" data-step="${x.step}" data-lo="${x.lo}" data-hi="${x.hi}" data-kind="${esc(x.kind)}">
            <div class="lbl">${esc(txt(x.label))}${x.overridden ? ' <span class="warn small">changed</span>' : ''}
              ${x.note ? `<div class="s">${esc(txt(x.note))}</div>` : ''}
              ${x.default != null && x.overridden ? `<div class="s">Default ${esc(fmtVal(x, x.default))}</div>` : ''}</div>
            <div class="ctl"><button class="step-btn" data-d="-1" aria-label="Less">−</button>
              <input type="number" inputmode="decimal" name="${esc(x.key)}" value="${x.value}" min="${x.lo}" max="${x.hi}" step="${x.step}">
              <button class="step-btn" data-d="1" aria-label="More">+</button></div>
            <div class="unit">${esc(txt(x.unit))}</div></div>`).join('')}
          <div class="thr-actions"><button class="btn primary" data-save="${esc(t.slug)}" disabled>Save</button>
            ${nOvr ? `<button class="btn" data-reset="${esc(t.slug)}">Reset to defaults</button>` : ''}</div></div>` : ''}` : ''}
    </div>`;
  }
  function wireStepper(st) {
    const inp = $('input', st);
    const step = Number(st.dataset.step) || 1, lo = Number(st.dataset.lo), hi = Number(st.dataset.hi);
    const dirty = () => { const save = $('[data-save]', st.closest('.eng')); if (save) save.disabled = false; st.classList.add('dirty'); };
    $$('.step-btn', st).forEach((b) => b.addEventListener('click', () => {
      let v = (Number(inp.value) || 0) + Number(b.dataset.d) * step;
      v = Math.min(hi, Math.max(lo, v));
      inp.value = st.dataset.kind === 'int' ? Math.round(v) : Number(v.toFixed(6));
      dirty();
    }));
    inp.addEventListener('input', dirty);
  }
  async function saveThr(slug, card) {
    const values = {};
    $$('.stepper.dirty input', card).forEach((i) => { values[i.name] = i.value; });
    try { await post('/api/tunables/' + encodeURIComponent(slug), { values }, true); toast('Saved — applies from the next tick'); }
    catch (err) { toast('Not saved: ' + err.message); }
    await loadAuto();
  }
  async function resetThr(slug) {
    if (!confirm('Put every threshold of this engine back to its .env default?')) return;
    try { await post('/api/tunables/' + encodeURIComponent(slug), { reset: true }, true); toast('Back to defaults'); }
    catch (err) { toast('Not reset: ' + err.message); }
    await loadAuto();
  }
  async function flip(t) {
    const on = t.getAttribute('aria-checked') !== 'true';
    if (t.dataset.danger === '1' && !confirm((on ? 'Turn ON ' : 'Turn OFF ') + t.getAttribute('aria-label') + '? This moves money.')) return;
    t.disabled = true;
    t.setAttribute('aria-checked', String(on));                       // feel it at once
    try { await post('/api/switch/' + encodeURIComponent(t.dataset.key), { on: on ? 'true' : 'false' }); toast(t.getAttribute('aria-label') + (on ? ' on' : ' off')); }
    catch (err) { toast('Not changed: ' + err.message); }
    await loadAuto();
  }
  async function cut(book, on) {
    if (!confirm(on ? `Let the Guardian rule gate ${book}'s orders?` : `Roll ${book} back to shadow?`)) return;
    try { await post('/api/guardian/authority/' + encodeURIComponent(book), { on: on ? 'true' : 'false' }); toast(book + (on ? ' cut over' : ' rolled back')); }
    catch (err) { toast(err.message); }
    loadAuto();
  }

  // ── ASK ────────────────────────────────────────────────────────────────────
  const askLog = $('#ask-log');
  function say(html, me) { const d = document.createElement('div'); d.className = 'bubble' + (me ? ' me' : ''); d.innerHTML = html; askLog.appendChild(d); d.scrollIntoView({ block: 'end' }); return d; }
  const ALIAS = { NG: 'NATURALGAS', GAS: 'NATURALGAS', CRUDE: 'CRUDEOILM', GOLD: 'GOLDM', SILVER: 'SILVERM', BNF: 'BANKNIFTY', BANKNIFTY: 'BANKNIFTY' };
  function bookIn(q) {
    const u = q.toUpperCase();
    for (const k of Object.keys(ALIAS)) if (new RegExp('\\b' + k + '\\b').test(u)) return ALIAS[k];
    for (const [n] of openBooks()) if (u.includes(n)) return n;
    return null;
  }
  async function ask(q) {
    say(esc(q), true);
    const book = bookIn(q);
    if (/\bdelta\b|δ/i.test(q) && book) {
      const b = S.books && S.books.books[book];
      const g = b && b.greeks;
      return say(g ? `<b class="num">${signed(g.delta, 1)}</b> units of ${esc(book)} δ — open P&amp;L ${signed(g.pnl)}.` : `No open ${esc(book)} book.`);
    }
    if (/why.*hedge|hedge.*why|last hedge/i.test(q)) {
      try {
        const d = await getJSON('/api/ledger/events?limit=300&kind=ORDER_PLACED');
        const e = (d.events || []).find((x) => (!book || (x.symbol || '').startsWith(book)) && /hedge|fmove|guard|ladder|roll/i.test(x.source || ''));
        return say(e ? `${esc(e.source)} ${esc(e.side)} ${esc(e.qty)} ${esc(e.symbol)} at ${esc(e.ts.slice(11, 16))}. The engine's trace is on the book's timeline.` : 'No hedge order recorded yet.');
      } catch (err) { return say('Ledger unavailable: ' + esc(err.message)); }
    }
    if (/hedge cost/i.test(q)) {
      try {
        const d = await getJSON('/api/app/hedges?days=7');
        if (!d.orders && !d.fills) return say('No tagged hedge orders in the last 7 days. Tagging started with this build, so older hedges are not counted.');
        const days = (d.days || []).filter((x) => x.orders || x.fills)
          .map((x) => `${esc(x.date.slice(5))}: ${x.orders} sent · ${signed(x.realized)}`).join('<br>');
        return say(`Last 7 days: <b class="num">${signed(d.realized)}</b> realized on ${d.fills} hedge fills (${d.orders} orders).<div class="small muted">${days}</div><div class="small muted">A hedge still open counts once it is closed.</div>`);
      } catch (err) { return say('Ledger unavailable: ' + esc(err.message)); }
    }
    // Anything else is a trade instruction for the voice parser: preview, then confirm.
    const wait = say('<span class="muted">Parsing…</span>');
    try {
      const d = await post('/control/voice/proxy/transcribe', { text: q }, true);
      wait.remove();
      preview(d);
    } catch (err) { wait.innerHTML = 'Could not parse: ' + esc(err.message); }
  }
  function preview(d) {
    if (!d || !d.confirmation_token) return say(esc((d && (d.message || d.summary)) || 'Nothing to do.'));
    const p = d.parsed_order || {};
    const b = say(`<div><b>Order preview</b></div><div class="preview small">${esc(d.summary || '')}
        <div class="muted">${Object.entries(p).filter(([, v]) => v != null && v !== '').slice(0, 8).map(([k, v]) => esc(k) + ': ' + esc(v)).join(' · ')}</div>
        ${d.low_confidence ? '<div class="warn">Low confidence — read it carefully.</div>' : ''}
        ${d.double_confirm_required ? '<div class="warn">This closes positions.</div>' : ''}</div>
      <div style="display:flex;gap:8px;margin-top:8px"><button class="btn primary" data-ok>Confirm</button><button class="btn" data-no>Cancel</button></div>`);
    $('[data-ok]', b).addEventListener('click', async () => {
      if (d.double_confirm_required && !confirm('Confirm: this closes positions.')) return;
      try { const r = await post('/control/voice/proxy/confirm', { confirmation_token: d.confirmation_token, approved: true }, true); say(esc(r.message || r.status || 'Sent.')); }
      catch (err) { say('Not sent: ' + esc(err.message)); }
      b.querySelectorAll('button').forEach((x) => { x.disabled = true; });
    });
    $('[data-no]', b).addEventListener('click', async () => {
      try { await post('/control/voice/proxy/cancel', { confirmation_token: d.confirmation_token }, true); } catch (_) { /* expires anyway */ }
      say('Cancelled — nothing sent to the broker.');
      b.querySelectorAll('button').forEach((x) => { x.disabled = true; });
    });
  }
  $('#ask-form').addEventListener('submit', (e) => { e.preventDefault(); const v = $('#ask-input').value.trim(); if (v) { $('#ask-input').value = ''; ask(v); } });
  $$('#ask-chips [data-q]').forEach((c) => c.addEventListener('click', () => ask(c.dataset.q)));

  // ── the rest of the classic desk ───────────────────────────────────────────
  // Everything /control did that the four tabs did not: inbox answers, live
  // futures, limit orders, schedule, session, the ±3% table, close-at-fair,
  // events, order history, the IV screener and probe, agent verdicts, risk
  // limits, scrip pickers and PAPER/LIVE. TradingView-only pieces (trade mode,
  // stock mode, the webhook Signals log) stay on the classic desk.
  const SCRIP_LABEL = { NATURALGAS: 'Natural Gas', CRUDEOILM: 'Crude Oil M', GOLDM: 'Gold M', SILVERM: 'Silver M', NIFTY: 'Nifty', BANKNIFTY: 'Bank Nifty' };
  const SCRIPS6 = Object.keys(SCRIP_LABEL);
  const fmtN = (v, d) => v == null || isNaN(v) ? '—' : Number(v).toLocaleString('en-IN', { maximumFractionDigits: d == null ? 2 : d });
  const hhmm = (iso) => { if (!iso) return '—'; const d = new Date(iso); return isNaN(d) ? String(iso).slice(11, 16) : `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`; };
  const dmy = (iso) => { if (!iso) return '—'; const d = new Date(iso); return isNaN(d) ? String(iso).slice(0, 10) : `${d.getDate()} ${MO[d.getMonth()]} ${hhmm(iso)}`; };

  // a full-height sheet for whatever needs room
  function openInfo(title, sub, html, wire) {
    $('#info-body').innerHTML = `<div class="sheet-head scrip-head"><div><div class="nm">${esc(title)}</div>${sub ? `<div class="muted small">${sub}</div>` : ''}</div>
      <button class="icon-btn" data-close aria-label="Close">&times;</button></div>${html}`;
    $('#info-sheet').hidden = false;
    if (wire) wire($('#info-body'));
  }

  // ── inbox: answer in place ──
  async function answer(d, which, btn) {
    const how = d && d[which];
    if (!how) return;
    if (which === 'approve' && d.blocked) { toast(d.blocked); return; }
    if (which === 'approve' && !confirm(`Approve: ${d.title}?`)) return;
    btn.disabled = true;
    try {
      const body = Object.assign({}, how.fields || {});
      if (how.kind === 'json') {
        let r = await post(how.url, body, true);
        if (how.confirm_first && r && r.confirm_token) { body.confirm_token = r.confirm_token; r = await post(how.url, body, true); }
      } else {
        await post(how.url, body);
      }
      toast(which === 'approve' ? 'Approved' : 'Rejected');
    } catch (err) { toast('Not sent: ' + err.message); btn.disabled = false; return; }
    refresh();
  }
  function inboxCards() {
    const items = (S.inbox && S.inbox.items) || [];
    return items.map((d, i) => `<div class="card needs">
      <div class="kicker">NEEDS YOU · ${esc(d.source).toUpperCase()}${d.paper ? ' · PAPER' : ''}${d.expires_in_sec ? ' · ' + Math.ceil(d.expires_in_sec / 60) + ' min' : ''}</div>
      <div style="margin:6px 0 4px;font-weight:600">${esc(d.title)}</div>
      ${d.detail ? `<div class="muted small" style="margin-bottom:10px">${esc(d.detail)}</div>` : ''}
      ${d.blocked ? `<div class="warn small" style="margin-bottom:8px">${esc(d.blocked)}</div>` : ''}
      <div class="btn-row">${d.approve ? `<button class="btn primary" data-ibx="${i}" data-w="approve"${d.blocked ? ' disabled' : ''}>Approve</button>` : ''}
        ${d.reject ? `<button class="btn" data-ibx="${i}" data-w="reject">Reject</button>` : ''}</div></div>`).join('');
  }
  function wireInbox(el) {
    const items = (S.inbox && S.inbox.items) || [];
    $$('[data-ibx]', el).forEach((b) => b.addEventListener('click', () => answer(items[+b.dataset.ibx], b.dataset.w, b)));
  }

  // ── markets: six live futures ──
  function chg(q) { return q && q.ltp && q.close ? 100 * (q.ltp / q.close - 1) : null; }
  function marketTiles() {
    return `<div class="mkt-grid">${SCRIPS6.map((k) => {
      const r = S.tape[k] || {}, q = r.fut || r.spot || {}, c = chg(q);
      return `<button class="mkt" data-mkt="${k}"><span class="vt-n">${VOL_SHORT[k]}${r.open === false ? ' · shut' : ''}</span>
        <span class="mkt-p num" data-live-f="${k}">${q.ltp ? fmtN(q.ltp) : '—'}</span>
        <span class="vt-d num ${cls(c)}" data-live-c="${k}">${c == null ? '&nbsp;' : signed(c, 2) + '%'}</span></button>`;
    }).join('')}</div>`;
  }
  let _meta = null, _metaAt = 0;
  async function tapeMeta() {
    if (_meta && Date.now() - _metaAt < 60000) return _meta;
    _meta = await getJSON('/api/tape/meta.json'); _metaAt = Date.now();
    return _meta;
  }
  async function openMarket(k) {
    const sub = 'live from the tick stream · no quote cost';
    openInfo(SCRIP_LABEL[k], sub, '<div class="card empty">Loading…</div>');
    let m = {};
    try { m = await tapeMeta(); } catch (err) { m = {}; }
    const r = S.tape[k] || {}, q = r.fut || r.spot || {}, c = (m.contracts || {})[k] || {};
    const iv = (m.iv || {})[k], of = (m.orderflow || {})[k], hg = (m.hedge || {})[k], evs = (m.events || {})[k] || [];
    const eng = hg && hg.engines ? Object.entries(hg.engines).filter(([, v]) => v).map(([n]) => n) : [];
    const html = `
      <div class="card"><div class="muted small">${esc(c.fut || q.symbol || '')}${c.fut_expiry ? ' · exp ' + esc(c.fut_expiry) : ''}</div>
        <div class="ivc-now"><span class="big num">${q.ltp ? fmtN(q.ltp) : '—'}</span><span class="num ${cls(chg(q))}">${chg(q) == null ? '' : signed(chg(q), 2) + '%'}</span></div>
        <div class="grid3">
          <div class="stat"><span>Bid / ask</span><b class="num small-b">${fmtN(q.bid)} / ${fmtN(q.ask)}</b></div>
          <div class="stat"><span>High / low</span><b class="num small-b">${fmtN(q.high)} / ${fmtN(q.low)}</b></div>
          <div class="stat"><span>VWAP</span><b class="num small-b">${fmtN(q.vwap)}</b></div>
          <div class="stat"><span>Prev close</span><b class="num small-b">${fmtN(q.close)}</b></div>
          <div class="stat"><span>OI</span><b class="num small-b">${fmtN(q.oi, 0)}</b></div>
          <div class="stat"><span>ATM IV</span><b class="num small-b">${iv && iv.iv != null ? (iv.iv * 100).toFixed(1) + '%' : '—'}</b></div></div>
        ${c.next ? `<div class="row small" style="margin-top:8px"><span class="muted">Roll to</span><b>${esc(c.next)}${c.next_expiry ? ' · ' + esc(c.next_expiry) : ''}${r.next && r.next.ltp && q.ltp ? ` · spread ${signed(r.next.ltp - q.ltp, 2)}` : ''}</b></div>` : ''}
        ${c.opt_expiry ? `<div class="row small"><span class="muted">Options expire</span><b>${esc(c.opt_expiry)}</b></div>` : ''}
        ${eng.length ? `<div class="row small"><span class="muted">Hedging</span><b>${esc(eng.join(' + '))}${hg.double ? ' · <span class="warn">double</span>' : ''}</b></div>` : ''}</div>
      ${of ? `<div class="h2">Order flow · today</div><div class="card"><div class="grid3">
          <div class="stat"><span>Bought</span><b class="num pos small-b">${fmtN(of.buy, 0)}</b></div>
          <div class="stat"><span>Sold</span><b class="num neg small-b">${fmtN(of.sell, 0)}</b></div>
          <div class="stat"><span>Net</span><b class="num small-b ${cls(of.delta)}">${signed(of.delta)}</b></div></div>
          <div class="muted small" style="margin-top:8px">Last 15 min: net <b class="num ${cls(of.recent_delta)}">${signed(of.recent_delta)}</b></div>
          <a class="btn wide link-btn" href="/orderflow">Footprint chart →</a></div>` : ''}
      <div class="h2">Events · next 72 h</div><div class="card">${eventRows(evs)}
        <form class="ev-form" id="ev-form"><input name="title" placeholder="Event, e.g. OPEC meeting" required>
          <input name="at" type="datetime-local" required><button class="btn primary">Add</button></form>
        <div class="muted small">EIA and other weekly releases are added automatically. An event added here shows for ${esc(SCRIP_LABEL[k])} only.</div></div>
      <div class="btn-row" style="margin-top:12px"><button class="btn" data-go-vol="${k}">IV chart</button>${S.books && S.books.books && S.books.books[k] ? `<button class="btn" data-go-book="${k}">Payoff</button>` : ''}</div>`;
    openInfo(SCRIP_LABEL[k], sub, html, (b) => {
      $$('[data-ev-del]', b).forEach((x) => x.addEventListener('click', async () => {
        if (!confirm('Remove this event?')) return;
        try { await post(`/api/events/${encodeURIComponent(x.dataset.evDel)}/delete`); _meta = null; openMarket(k); } catch (err) { toast(err.message); }
      }));
      $('#ev-form', b).addEventListener('submit', async (e) => {
        e.preventDefault();
        const f = new FormData(e.target);
        try { await post('/api/events', { title: f.get('title'), at: f.get('at'), scrips: [k] }, true); toast('Event added'); _meta = null; openMarket(k); }
        catch (err) { toast('Not added: ' + err.message); }
      });
      $$('[data-go-vol]', b).forEach((x) => x.addEventListener('click', () => { $('#info-sheet').hidden = true; S.volScrip = k; go('vol'); }));
      $$('[data-go-book]', b).forEach((x) => x.addEventListener('click', () => { $('#info-sheet').hidden = true; S.book = k; S.what = null; go('books'); }));
    });
  }
  function eventRows(evs) {
    if (!evs.length) return '<div class="muted small">Nothing scheduled.</div>';
    return evs.map((e) => `<div class="row small"><span>${esc(e.title)}<div class="muted">${esc(dmy(e.at))} · ${e.in_min < 0 ? Math.abs(e.in_min) + ' min ago' : e.in_min < 120 ? 'in ' + e.in_min + ' min' : 'in ' + Math.round(e.in_min / 60) + ' h'}</div></span>
      ${e.kind === 'custom' && e.id ? `<button class="btn" data-ev-del="${esc(e.id)}">Remove</button>` : `<span class="tag">${esc(e.kind)}</span>`}</div>`).join('');
  }

  // ── limit orders still working ──
  function limitCard() {
    const rows = S.limits || [];
    if (!rows.length) return '';
    return `<div class="h2">Working limit orders</div><div class="card">${rows.map((o) => `<div class="row">
      <span><b class="${o.transaction_type === 'SELL' ? 'side-s' : 'side-b'}">${esc(o.transaction_type)} ${esc(o.quantity)}</b> ${esc(o.tradingsymbol)}
        <div class="muted small num">@ ${fmtN(o.price)} · ${esc(o.placed_at)}${o.dry_run ? ' · paper' : ''}</div></span>
      <button class="btn danger" data-cancel-order="${o.id}">Cancel</button></div>`).join('')}</div>`;
  }
  function wireLimits(el) {
    $$('[data-cancel-order]', el).forEach((b) => b.addEventListener('click', async () => {
      if (!confirm('Cancel this limit order?')) return;
      b.disabled = true;
      try { await post('/control/voice/proxy/cancel-order', { order_id: +b.dataset.cancelOrder }, true); toast('Order cancelled'); }
      catch (err) { toast('Not cancelled: ' + err.message); }
      refresh();
    }));
  }

  // ── schedule + session ──
  function scheduleCard() {
    const st = S.settings;
    if (!st) return '';
    const all = st.schedule || [];
    const show = S.schedAll ? all : all.filter((e) => e.status === 'next' || e.status === 'later').slice(0, 4);
    const mark = { off: '<span class="muted">off</span>', done: '<span class="pos">✓</span>', next: '<b class="accent">next</b>', later: '<span class="muted">–</span>' };
    return `<div class="h2">Today's schedule</div><div class="card">
      ${st.weekend ? '<div class="warn small">Weekend — markets closed; jobs idle.</div>' : ''}
      ${show.length ? show.map((e) => `<div class="sched ${e.status}"><span class="num">${esc(e.hhmm)}</span><span>${esc(e.label)}${e.note ? `<span class="muted small"> · ${esc(e.note)}</span>` : ''}</span><span>${mark[e.status] || ''}</span></div>`).join('')
        : '<div class="muted small">Nothing left today.</div>'}
      <button class="btn wide" id="sched-more">${S.schedAll ? 'Show only what is left' : `All ${all.length} jobs`}</button></div>`;
  }
  function sessionRow() {
    const s = S.settings && S.settings.session;
    if (!s) return '';
    return `<div class="row"><span>Kite session</span><b class="${s.valid ? 'pos' : 'neg'}">${s.valid ? 'Valid' : 'Invalid'}${s.age_hours != null ? ` · ${Number(s.age_hours).toFixed(1)} h old` : ''}</b></div>
      ${s.valid ? '' : '<a class="btn wide link-btn danger" href="/kite/login">Log in to Kite again</a>'}`;
  }

  // ── books: ±3% table, close at fair, fair jobs ──
  function moveTable(b) {
    const rows = [];
    for (let i = -6; i <= 6; i++) {
      const p = i / 2, F = b.S0 * (1 + p / 100), a = bookPnl(b, F, 0), e = bookPnl(b, F, (b.nearest_t || 0) + 1e-9);
      rows.push(`<tr class="${i === 0 ? 'now' : ''}"><td class="num">${p > 0 ? '+' : p < 0 ? '−' : ''}${Math.abs(p).toFixed(1)}%</td><td class="num">${fmtN(F)}</td>
        <td class="num ${cls(a)}">${signed(a)}</td><td class="num ${cls(e)}">${signed(e)}</td></tr>`);
    }
    return `<div class="h2">If futures move</div><div class="card tbl-card"><table class="tbl"><thead><tr><th>Move</th><th>Futures</th><th>P&amp;L now</th><th>At expiry</th></tr></thead>
      <tbody>${rows.join('')}</tbody></table></div>`;
  }
  async function closeAtFair(leg) {
    const side = leg.qty < 0 ? 'BUY' : 'SELL';
    openInfo('Close at fair', esc(leg.sym), '<div class="card empty">Pricing…</div>');
    let p;
    try { p = await post('/api/fair/preview', { legs: [{ sym: leg.sym, side, qty: Math.abs(leg.qty) }] }, true); }
    catch (err) { openInfo('Close at fair', esc(leg.sym), `<div class="card empty">${esc(err.message)}</div>`); return; }
    const L = (p.legs || [])[0] || {};
    const blocked = (p.blocked || []).slice();
    if (!p.token && !blocked.length && !L.fair) blocked.push('no fair value');
    openInfo('Close at fair', `${esc(side)} ${esc(L.lots || '')} lot${L.lots === 1 ? '' : 's'} · ${esc(leg.sym)}`, `
      <div class="card"><div class="grid3">
        <div class="stat"><span>Bid</span><b class="num small-b">${fmtN(L.bid)}</b></div>
        <div class="stat"><span>Fair</span><b class="num small-b">${fmtN(L.fair)}</b></div>
        <div class="stat"><span>Ask</span><b class="num small-b">${fmtN(L.ask)}</b></div>
        <div class="stat"><span>Starts at</span><b class="num small-b">${fmtN(L.start)}</b></div>
        <div class="stat"><span>${side === 'BUY' ? 'Cap' : 'Floor'}</span><b class="num small-b">${fmtN(L.bound)}</b></div>
        <div class="stat"><span>Fair IV</span><b class="num small-b">${L.fair_iv ? (L.fair_iv * 100).toFixed(1) + '%' : '—'}</b></div></div>
        <div class="muted small" style="margin-top:10px">Starts at fair and walks ${p.band_pct != null ? fmtN(p.band_pct, 1) + '% ' : ''}toward the ${side === 'BUY' ? 'cap' : 'floor'} over ${esc(p.max_reprices || '—')} re-prices, ${esc(p.reprice_sec || '—')} s apart, then cancels. ${p.paper ? '<b class="warn">PAPER — simulated.</b>' : ''}</div>
        ${(p.warnings || []).map((w) => `<div class="warn small" style="margin-top:6px">${esc(w)}</div>`).join('')}
        ${blocked.map((w) => `<div class="neg small" style="margin-top:6px">Blocked: ${esc(w)}</div>`).join('')}
        <button class="btn primary wide" id="fair-go"${p.token ? '' : ' disabled'}>Place at fair</button></div>
      <div class="muted small">Fair = Black-76 at the neighbouring strikes' IV, latest F and days to expiry.</div>`, (b) => {
      const go2 = $('#fair-go', b);
      go2.addEventListener('click', async () => {
        if (!confirm(`${side} ${L.lots} × ${leg.sym} starting at ${fmtN(L.start)}?`)) return;
        go2.disabled = true;
        try { const j = await post('/api/fair/execute', { token: p.token }, true); toast('Working: job ' + (j.id || '')); $('#info-sheet').hidden = true; loadFairJobs(); }
        catch (err) { toast('Not placed: ' + err.message); go2.disabled = false; }
      });
    });
  }
  async function loadFairJobs() {
    const box = $('#fair-jobs');
    if (!box) return;
    let jobs = [];
    try { jobs = (await getJSON('/api/fair/jobs.json')).jobs || []; } catch (_) { box.innerHTML = ''; return; }
    const recent = jobs.slice(-5).reverse();
    box.innerHTML = recent.length ? `<div class="h2">Fair-price orders</div><div class="card">${recent.map((j) => `<div class="row">
        <span><b>${esc(j.status)}</b> ${(j.legs || []).map((l) => esc(l.side + ' ' + l.lots + '× ' + l.sym)).join(', ')}
          <div class="muted small">${esc((j.created_at || '').slice(11, 16))}${j.paper ? ' · paper' : ''}${(j.log || []).length ? ' · ' + esc(j.log[j.log.length - 1]) : ''}</div></span>
        ${j.status === 'RUNNING' ? `<button class="btn danger" data-job-cancel="${esc(j.id)}">Cancel</button>` : ''}</div>`).join('')}</div>` : '';
    $$('[data-job-cancel]', box).forEach((b) => b.addEventListener('click', async () => {
      try { await post(`/api/fair/jobs/${encodeURIComponent(b.dataset.jobCancel)}/cancel`); toast('Cancelling'); } catch (err) { toast(err.message); }
      loadFairJobs();
    }));
  }

  // ── books: order history ──
  S.actSeg = 'orders'; S.actDays = 1;
  async function loadActivity() {
    const box = $('#books-act');
    if (!box) return;
    const segs = [['orders', 'Orders'], ['gtts', 'Stops (GTT)'], ['closed', 'Closed']];
    const days = [[1, 'Today'], [3, '3D'], [7, '7D'], [0, 'All']];
    box.innerHTML = `<div class="h2">History</div>
      <div class="chips">${segs.map(([k, l]) => `<button data-seg="${k}" aria-pressed="${k === S.actSeg}">${l}</button>`).join('')}</div>
      <div class="seg" style="margin-bottom:10px">${days.map(([d, l]) => `<button data-days="${d}" aria-pressed="${d === S.actDays}">${l}</button>`).join('')}</div>
      <div id="act-body"><div class="card empty">Loading…</div></div>`;
    $$('[data-seg]', box).forEach((b) => b.addEventListener('click', () => { S.actSeg = b.dataset.seg; loadActivity(); }));
    $$('[data-days]', box).forEach((b) => b.addEventListener('click', () => { S.actDays = +b.dataset.days; loadActivity(); }));
    let d;
    try { d = await getJSON(`/api/app/activity?seg=${S.actSeg}&days=${S.actDays}`); }
    catch (err) { if ($('#act-body')) $('#act-body').innerHTML = `<div class="card empty">${esc(err.message)}</div>`; return; }
    if (!$('#act-body')) return;
    const rows = d.rows || [];
    let html = '';
    if (S.actSeg === 'orders') {
      const tot = rows.reduce((a, r) => a + (r.pnl || 0), 0);
      html = rows.length ? `<div class="card"><div class="muted small">Closed P&amp;L in window <b class="num ${cls(tot)}">${signed(tot)}</b> · ${rows.length} orders</div>${rows.map((r) => `<div class="leg">
          <span class="${r.side === 'SELL' ? 'side-s' : 'side-b'}">${esc(r.side)} ${esc(r.lots)}</span>
          <span>${esc(r.sym)}<div class="muted small num">${esc(dmy(r.t))}${r.entry != null ? ' · in ' + fmtN(r.entry) : ''}${r.sl != null ? ' · SL ' + fmtN(r.sl) : ''}${r.target != null ? ' · tgt ' + fmtN(r.target) : ''}</div></span>
          <span class="right"><b class="num ${cls(r.pnl)}">${r.pnl != null ? signed(r.pnl) : ''}</b><div><span class="tag${r.status === 'OPEN' ? ' on' : ''}">${esc(r.status)}</span></div></span></div>`).join('')}</div>`
        : '<div class="card empty">No orders in this window.</div>';
    } else if (S.actSeg === 'gtts') {
      html = rows.length ? `<div class="card">${rows.map((r) => `<div class="leg two">
          <span>${esc(r.sym)}<div class="muted small num">SL ${fmtN(r.sl)} · target ${fmtN(r.target)} · at ${fmtN(r.at)} · ${esc(dmy(r.t))}</div></span>
          <span class="muted small">${r.kite ? 'Kite ' + esc(r.kite) : ''}</span></div>`).join('')}</div>`
        : '<div class="card empty">No active stops in this window.</div>';
    } else {
      const live = rows.filter((r) => !r.paper), tot = live.reduce((a, r) => a + r.pnl, 0);
      html = perfCard(d.perf_days || []) + (rows.length ? `<div class="card"><div class="muted small">Live P&amp;L in window <b class="num ${cls(tot)}">${signed(tot)}</b>${rows.length > live.length ? ` · ${rows.length - live.length} paper not counted` : ''}</div>${rows.map((r) => `<div class="leg two">
          <span>${esc(r.sym)}<div class="muted small">${esc(dmy(r.t))} · ${esc((r.reason || '').replace(/_/g, ' ').toLowerCase())}${r.paper ? ' · paper' : ''}</div></span>
          <b class="num ${cls(r.pnl)}">${signed(r.pnl)}</b></div>`).join('')}</div>` : '<div class="card empty">Nothing closed in this window.</div>');
    }
    $('#act-body').innerHTML = html;
  }
  function perfCard(pd) {
    if (!pd.length) return '';
    let cum = 0, pk = 0, dd = 0;
    const eq = pd.map(([, v]) => { cum += v; pk = Math.max(pk, cum); dd = Math.min(dd, cum - pk); return cum; });
    const wins = pd.filter(([, v]) => v > 0).length;
    const best = Math.max(...pd.map(([, v]) => v)), worst = Math.min(...pd.map(([, v]) => v));
    const lo = Math.min(0, ...eq), hi = Math.max(0, ...eq), W = 320, H = 90;
    const X = (i) => eq.length > 1 ? (i / (eq.length - 1)) * W : W / 2, Y = (v) => H - 4 - ((v - lo) / ((hi - lo) || 1)) * (H - 8);
    const path = eq.map((v, i) => (i ? 'L' : 'M') + X(i).toFixed(1) + ' ' + Y(v).toFixed(1)).join(' ');
    return `<div class="card"><div class="row"><span class="muted small">Live P&amp;L · 90 days · by day</span><b class="num ${cls(cum)}">${signed(cum)}</b></div>
      <svg class="eq" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><line x1="0" x2="${W}" y1="${Y(0).toFixed(1)}" y2="${Y(0).toFixed(1)}" class="zero"/><path d="${path}" class="${cum >= 0 ? 'up' : 'down'}"/></svg>
      <div class="grid3"><div class="stat"><span>Win days</span><b class="num">${wins}/${pd.length}</b></div>
        <div class="stat"><span>Best / worst</span><b class="num small-b">${signed(best)} / ${signed(worst)}</b></div>
        <div class="stat"><span>Drawdown</span><b class="num neg small-b">${signed(dd)}</b></div></div></div>`;
  }

  // ── vol: agent verdict, screener, probe ──
  let _recs = null, _recsAt = 0;
  async function agentCard(scrip) {
    const box = $('#ivc-agent');
    if (!box) return;
    try {
      if (!_recs || Date.now() - _recsAt > 120000) { _recs = await getJSON('/commodity-agents/recommendations'); _recsAt = Date.now(); }
    } catch (err) { box.innerHTML = ''; return; }
    if (!$('#ivc-agent') || S.volScrip !== scrip) return;
    const r = (_recs.recommendations || {})[scrip], run = (_recs.last_runs || {})[scrip];
    const noTrade = r && (r.strategy_type === 'NO_TRADE' || r.direction === 'NO_TRADE');
    const verdict = !r ? 'No verdict yet' : r.risk_vetoed ? 'Vetoed by risk' : noTrade ? 'No trade' : `${esc(r.direction || '')} ${esc((r.strategy_type || '').replace(/_/g, ' ').toLowerCase())}`;
    const conf = r && r.confidence != null ? Math.round(r.confidence <= 1 ? r.confidence * 100 : r.confidence) : null;
    box.innerHTML = `<div class="agent"><div class="row"><span><span class="muted small">Agent desk verdict</span><div><b>${verdict}</b>${conf != null ? ` · ${conf}% conf.` : ''}${r && r.suggested_lots ? ` · ${esc(r.suggested_lots)} lot${r.suggested_lots === 1 ? '' : 's'}` : ''}</div></span>
        <button class="btn" id="agent-run">Run fresh</button></div>
      ${r && r.headline ? `<div class="small" style="margin-top:4px">${esc(r.headline)}</div>` : ''}
      ${r && (r.plain_reasons || []).length ? `<ul class="small muted reasons">${r.plain_reasons.slice(0, 3).map((x) => `<li>${esc(x)}</li>`).join('')}</ul>` : ''}
      <div class="muted small">${r ? 'From ' + esc(dmy(r.created_at)) : ''}${run && run.status && !/sample/i.test(run.status) ? ' · last run ' + esc(String(run.status).toLowerCase()) : ''} · <a href="/commodity-agents/desk">full desk</a></div></div>`;
    $('#agent-run', box).addEventListener('click', async (e) => {
      e.target.disabled = true;
      try { const d = await post('/commodity-agents/run', { commodity: scrip }, true); toast(`Analysis started${d && d.backend ? ' on ' + d.backend : ''} — a few minutes`); }
      catch (err) { toast(err.message); e.target.disabled = false; }
    });
  }
  S.ivSort = 'ratio';
  async function loadScreener() {
    const box = $('#vol-screen');
    if (!box) return;
    let d;
    try { d = await getJSON('/api/iv-screen.json?limit=15&sort=' + S.ivSort); } catch (err) { box.innerHTML = ''; return; }
    if (!$('#vol-screen')) return;
    const sorts = [['ratio', 'IV / HV'], ['iv', 'Raw IV'], ['percentile', 'IV %ile']];
    box.innerHTML = `<div class="h2">F&amp;O IV screener</div><div class="card">
      ${!d.enabled ? '<div class="warn small" style="margin-bottom:8px">Screener is off — turn on "F&amp;O IV screener" under Autopilot → Programs &amp; protection.</div>' : ''}
      <div class="seg">${sorts.map(([k, l]) => `<button data-sort="${k}" aria-pressed="${k === S.ivSort}">${l}</button>`).join('')}</div>
      ${d.rows.length ? `<table class="tbl"><thead><tr><th>Symbol</th><th>ATM IV</th><th>HV20</th><th>IV/HV</th><th>%ile</th></tr></thead><tbody>
        ${d.rows.map((r) => `<tr><td>${esc(r.underlying)}</td><td class="num">${fmtN(r.atm_iv_pct, 1)}</td><td class="num">${fmtN(r.hv20_pct, 1)}</td>
          <td class="num ${r.iv_hv_ratio > 1.2 ? 'warn' : ''}">${fmtN(r.iv_hv_ratio, 2)}</td><td class="num">${r.iv_percentile == null ? '—' : fmtN(r.iv_percentile, 0)}</td></tr>`).join('')}</tbody></table>`
        : '<div class="muted small" style="margin-top:8px">No usable rows yet.</div>'}
      <div class="muted small" style="margin-top:6px">${d.at ? 'Scan ' + esc(dmy(d.at)) + ' · ' : ''}${d.usable}/${d.scanned} usable · IV/HV above 1 = options price more movement than delivered.</div></div>`;
    $$('[data-sort]', box).forEach((b) => b.addEventListener('click', () => { S.ivSort = b.dataset.sort; loadScreener(); }));
  }
  function probeCard() {
    return `<div class="h2">Ad-hoc IV probe</div><div class="card"><form id="probe-form" class="probe">
      <input name="symbol" placeholder="Any F&amp;O symbol, e.g. RELIANCE" autocapitalize="characters" required value="${esc(S.probeSym || '')}">
      <div class="probe-row"><select name="days"><option value="7">7 days</option><option value="14">14 days</option><option value="30" selected>30 days</option><option value="45">45 days</option></select>
      <select name="strikes"><option value="3">ATM ±3</option><option value="5" selected>ATM ±5</option><option value="8">ATM ±8</option></select>
      <button class="btn primary">Fetch IV</button></div></form>
      <div class="muted small">5-min BSM IV, dynamic ATM. First run for a symbol takes 30–60 s; results cache 30 min.</div>
      <div id="probe-out"></div></div>`;
  }
  function wireProbe(el) {
    const f = $('#probe-form', el);
    if (!f) return;
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      const v = Object.fromEntries(new FormData(f));
      S.probeSym = String(v.symbol || '').trim().toUpperCase();
      try { const j = await post('/api/iv-adhoc', { symbol: S.probeSym, days: +v.days, strikes: +v.strikes }, true); pollProbe(j.key); }
      catch (err) { $('#probe-out').innerHTML = `<div class="neg small">${esc(err.message)}</div>`; }
    });
    if (S.probeKey) pollProbe(S.probeKey);
  }
  async function pollProbe(key) {
    S.probeKey = key;
    const out = $('#probe-out');
    if (!out) return;
    let j;
    try { j = await getJSON('/control/iv-adhoc/status.json?key=' + encodeURIComponent(key)); }
    catch (err) { out.innerHTML = `<div class="neg small">${esc(err.message)}</div>`; S.probeKey = null; return; }
    if (j.has_plot) {
      const stats = j.stats && typeof j.stats === 'object' ? Object.entries(j.stats).filter(([, v]) => typeof v !== 'object').slice(0, 9) : [];
      out.innerHTML = `<img class="probe-img" alt="IV over time for ${esc(j.symbol)}" src="/control/iv-adhoc/plot.png?key=${encodeURIComponent(key)}">
        ${stats.length ? `<div class="grid3">${stats.map(([k, v]) => `<div class="stat"><span>${esc(k.replace(/_/g, ' '))}</span><b class="num small-b">${esc(typeof v === 'number' ? fmtN(v) : v)}</b></div>`).join('')}</div>` : ''}
        <a class="muted small" href="/control/iv-adhoc/data.csv?key=${encodeURIComponent(key)}">Download CSV</a>`;
      return;
    }
    if (j.error || /error|fail/i.test(j.status || '')) { out.innerHTML = `<div class="neg small">${esc(j.error || j.status)}</div>`; S.probeKey = null; return; }
    out.innerHTML = `<div class="muted small">${esc(j.symbol)} · ${esc(j.progress || j.status || 'working')}…</div>`;
    setTimeout(() => { if (S.probeKey === key && $('#probe-out')) pollProbe(key); }, 3000);
  }

  // ── autopilot: account, risk limits, scrip pickers ──
  function settingsTiles() {
    const st = S.settings;
    const ovr = st ? st.risk.filter((r) => r.overridden).length : 0;
    const cap = st ? (st.risk.find((r) => r.key === 'max_daily_loss') || {}).value : null;
    return `<div class="h2">Account &amp; limits</div><div class="scrip-grid">
      <button class="scrip" data-set="account" style="--c:#4F8CFF"><span class="nm">Account</span>
        <span class="ct">${st ? (st.paper ? 'PAPER' : 'LIVE') : '…'}</span>
        <span class="tags"><span class="tag ${st && st.session.valid ? 'on' : 'warn'}">Kite ${st && st.session.valid ? 'OK' : 'check'}</span></span><span class="chev">›</span></button>
      <button class="scrip" data-set="risk" style="--c:#FF5A5F"><span class="nm">Risk limits</span>
        <span class="ct num">${cap != null ? inr(cap) : '…'}<small> loss cap</small></span>
        <span class="tags">${ovr ? `<span class="tag warn">${ovr} changed</span>` : '<span class="tag">defaults</span>'}</span><span class="chev">›</span></button>
      <button class="scrip" data-set="scrips" style="--c:#2FBF71"><span class="nm">Scrip selection</span>
        <span class="ct num">${st ? st.ema.active.length + st.orderflow.active.length : '…'}<small> picked</small></span>
        <span class="tags"><span class="tag">EMA analyzer · order flow</span></span><span class="chev">›</span></button>
    </div>`;
  }
  function paintSettingsTiles() {
    const box = $('#auto-settings');
    if (!box) return;
    box.innerHTML = settingsTiles();
    $$('[data-set]', box).forEach((b) => b.addEventListener('click', () => openSetting(b.dataset.set)));
  }
  async function loadSettings() {
    try { S.settings = await getJSON('/api/app/settings'); } catch (_) { /* keep the last copy */ }
    return S.settings;
  }
  function openSetting(which) {
    const st = S.settings;
    if (!st) { toast('Settings still loading'); return; }
    if (which === 'risk') {
      const ew = st.entry_window;
      openInfo('Risk limits', 'same values as the classic desk · guard new entries', `
        <form id="risk-form"><div class="card">${st.risk.map((r) => `<label class="field"><span>${esc(r.label)}${r.overridden ? `<span class="warn small"> · changed, default ${fmtN(r.default)}</span>` : ''}</span>
            <span class="ctl"><input type="number" inputmode="decimal" step="any" name="${esc(r.key)}" value="${r.value == null ? '' : r.value}"><span class="unit">${esc(r.unit)}</span></span></label>`).join('')}
          <label class="field"><span>Entry window</span><span class="ctl"><input type="time" name="entry_window_start" value="${esc(ew.start)}"><span class="unit">to</span><input type="time" name="entry_window_end" value="${esc(ew.end)}"></span></label>
          <label class="field"><span>Block SELL entries on expiry day</span><span class="ctl"><select name="no_entry_on_expiry_day"><option value="1"${ew.no_entry_on_expiry_day ? ' selected' : ''}>Yes</option><option value="0"${ew.no_entry_on_expiry_day ? '' : ' selected'}>No</option></select></span></label></div>
          <button class="btn primary wide" id="risk-save" disabled>Save</button>
          <button class="btn wide" type="button" id="risk-reset">Reset all to .env defaults</button></form>`, (b) => {
        const f = $('#risk-form', b), save = $('#risk-save', b);
        const dirty = new Set();
        $$('input,select', f).forEach((i) => { const mark = () => { dirty.add(i.name); save.disabled = false; }; i.addEventListener('input', mark); i.addEventListener('change', mark); });
        f.addEventListener('submit', async (e) => {
          e.preventDefault();
          const body = {};
          dirty.forEach((n) => { body[n] = f.elements[n].value; });
          try { await post('/control/risk', body); toast('Risk limits saved'); } catch (err) { toast('Not saved: ' + err.message); }
          await loadSettings(); openSetting('risk'); refresh();
        });
        $('#risk-reset', b).addEventListener('click', async () => {
          if (!confirm('Put every risk limit back to its .env default?')) return;
          try { await post('/control/risk', { reset: '1' }); toast('Back to defaults'); } catch (err) { toast(err.message); }
          await loadSettings(); openSetting('risk'); refresh();
        });
      });
    } else if (which === 'scrips') {
      const chips = (kind, url) => st[kind].allowed.map((s) => `<button data-pick="${esc(s)}" data-url="${url}" aria-pressed="${st[kind].active.includes(s)}">${esc(s)}</button>`).join('');
      openInfo('Scrip selection', 'which scrips each program watches', `
        <div class="card"><b>EMA analyzer</b><div class="muted small">1-min EMA crossover → long CE/PE. Its on/off is under Programs &amp; protection.</div>
          <div class="chips wrap">${chips('ema', '/control/ema-analyzer/underlyings')}</div></div>
        <div class="card"><b>Order-flow recorder</b><div class="muted small">Bid×ask footprint off the tick stream, no quote cost. On/off is under Programs &amp; protection.</div>
          <div class="chips wrap">${chips('orderflow', '/control/orderflow/symbols')}</div></div>`, (b) => {
        $$('[data-pick]', b).forEach((x) => x.addEventListener('click', async () => {
          x.disabled = true;
          try { await post(x.dataset.url, { symbol: x.dataset.pick }); } catch (err) { toast(err.message); }
          await loadSettings(); openSetting('scrips');
        }));
      });
    } else {
      const target = st.paper ? 'LIVE' : 'PAPER';
      openInfo('Account', '', `
        <div class="card">${sessionRow()}<a class="btn wide link-btn" href="/kite/login">Re-login to Kite</a></div>
        <div class="card"><div class="row"><span>Trading mode</span><b class="${st.paper ? 'warn' : 'pos'}">${st.paper ? 'PAPER' : 'LIVE'}</b></div>
          ${st.live_allowed || !st.paper ? `<button class="btn wide ${target === 'LIVE' ? 'danger' : ''}" id="mode-flip">Switch to ${target}</button>
            <div class="muted small" style="margin-top:6px">Refused while the broker shows any open leg. Rows already open keep the mode they were placed in.</div>`
            : '<div class="muted small">This instance is paper-only — set in its .env, not here.</div>'}</div>
        <div class="card"><div class="row"><span>Voice &amp; quick-trade channel</span><b id="voice-st">…</b></div>
          <button class="btn wide" id="voice-flip" disabled>Toggle</button>
          <div class="muted small" style="margin-top:6px">Ask uses this channel to turn a sentence into an order preview.</div></div>`, async (b) => {
        const mf = $('#mode-flip', b);
        if (mf) mf.addEventListener('click', async () => {
          const typed = prompt(`Type ${target} to switch the bot to ${target}.`);
          if (typed == null) return;
          if (typed.trim().toUpperCase() !== target) { toast('Not switched — the word did not match'); return; }
          try { await post('/control/paper-mode/toggle', { confirm: target }); toast('Now ' + target); }
          catch (err) { toast('Refused: ' + err.message); }
          await loadSettings(); refresh(); openSetting('account');
        });
        const vs = $('#voice-st', b), vf = $('#voice-flip', b);
        const paint = (d) => {
          const on = d && typeof d.voice_channel_enabled === 'boolean' ? d.voice_channel_enabled : null;
          vs.textContent = on == null ? 'unknown' : on ? 'ON' : 'OFF'; vs.className = on ? 'pos' : 'muted';
          vf.disabled = false; vf.textContent = on ? 'Turn off' : 'Turn on';
        };
        try { paint(await getJSON('/control/voice/proxy/status')); } catch (err) { vs.textContent = 'unavailable'; }
        vf.addEventListener('click', async () => { vf.disabled = true; try { paint(await post('/control/voice/proxy/toggle', null, true)); } catch (err) { toast(err.message); vf.disabled = false; } });
      });
    }
  }
  // the buttons a desk row carried beside its on/off
  function extrasHtml(s) {
    if (!s.extras || !s.extras.length) return '';
    return `<div class="extras"><div class="btn-row">${s.extras.map((x, i) => `<button class="btn" data-extra="${esc(s.key)}" data-i="${i}">${esc(x.label)}${x.value ? `: <b>${esc(x.value)}</b>` : ''}${x.kind === 'cycle' ? ' ⟳' : ''}</button>`).join('')}</div>
      ${s.extras.filter((x) => x.note).map((x) => `<div class="muted small">${esc(x.note)}</div>`).join('')}</div>`;
  }
  async function runExtra(key, i) {
    const s = scrips().flatMap((sc) => sc.switches).find((x) => x.key === key);
    const x = s && s.extras && s.extras[i];
    if (!x) return;
    const q = x.kind === 'cycle' ? `Change ${short(s)} ${x.label.toLowerCase()} from ${x.value} to ${x.next || 'the next one'}?`
      : x.kind === 'toggle' ? `Turn ${x.label} ${x.value === 'ON' ? 'OFF' : 'ON'}?` : `${x.label} — ${short(s)}?`;
    if (!confirm(q)) return;
    try { await post(x.url); toast('Done'); } catch (err) { toast(err.message); }
    await loadAuto();
    if (!$('#scrip-sheet').hidden) renderScrip();
  }

  // ── sheets + safety ────────────────────────────────────────────────────────
  function openSheet(id) { $(id).hidden = false; }
  $$('.sheet').forEach((s) => s.addEventListener('click', (e) => { if (e.target === s || e.target.hasAttribute('data-close')) s.hidden = true; }));
  $('#ask-open').addEventListener('click', () => { openSheet('#ask-sheet'); setTimeout(() => $('#ask-input').focus(), 50); });
  $('#safety-open').addEventListener('click', () => { renderSafety(); openSheet('#safety-sheet'); });
  function renderSafety() {
    const sm = S.summary || {};
    const used = sm.max_loss ? Math.min(100, 100 * (sm.today_loss || 0) / sm.max_loss) : 0;
    $('#safety-body').innerHTML = `
      <div class="row"><span>Mode</span><b>${sm.paper ? 'PAPER' : 'LIVE'}</b></div>
      <div class="muted small">${S.me && !S.me.live_allowed ? 'This instance is paper-only — set in its .env, not here.' : 'Switch PAPER / LIVE under Autopilot → Account; it is refused while any leg is open.'}</div>
      <div class="row" style="margin-top:8px"><span>Daily loss cap</span><b class="num">${inr(sm.today_loss)} of ${inr(sm.max_loss)}</b></div>
      <div class="meter"><i style="width:${used}%;background:${used > 75 ? 'var(--neg)' : 'var(--pos)'}"></i></div>`;
    $('#estop-btn').textContent = sm.emergency_stop ? 'Resume new entries' : 'Stop all new entries';
  }
  $('#estop-btn').addEventListener('click', async () => {
    const on = !(S.summary && S.summary.emergency_stop);
    if (!confirm(on ? 'Stop all new entries?' : 'Resume new entries?')) return;
    try { await post('/control/emergency-stop/toggle'); } catch (_) { /* 302 to /control */ }
    await refresh(); renderSafety(); toast(on ? 'Emergency stop ON' : 'Entries resumed');
  });
  $('#flatten-confirm').addEventListener('input', (e) => { $('#flatten-btn').disabled = e.target.value.trim() !== 'FLATTEN'; });
  $('#flatten-btn').addEventListener('click', async () => {
    try { const r = await post('/api/flatten', { confirm: 'FLATTEN' }); toast(`Flattened: ${r.closed} closed${r.errors && r.errors.length ? ', ' + r.errors.length + ' errors' : ''}`); }
    catch (err) { toast('Flatten failed: ' + err.message); }
    $('#safety-sheet').hidden = true; refresh();
  });

  // ── who / which instance ───────────────────────────────────────────────────
  async function loadMe() {
    try { S.me = await getJSON('/api/me'); } catch (_) { return; }
    const pill = $('#inst-pill');
    pill.textContent = S.me.instance.label + (S.me.instances.length > 1 ? ' ▾' : '');
    pill.hidden = false;
    if (!S.me.live_allowed) $('#mode-pill').textContent = 'PAPER ONLY';
  }

  // ── boot ───────────────────────────────────────────────────────────────────
  const start = (location.hash || '#now').slice(1);
  go(['now', 'books', 'vol', 'autopilot'].includes(start) ? start : 'now');
  loadMe();
  refresh().catch(() => {});
  setInterval(() => { if (!document.hidden) refresh().catch(() => {}); }, 20000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh().catch(() => {}); });
  startTape();
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
}());
