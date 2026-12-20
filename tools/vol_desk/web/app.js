/* Vol Desk — big-screen view of the IV samples the commodity agents take
   every 5 min. Data: /api/data (server.py mirrors the VM's
   commodity_agent_runs over gcloud ssh); /api/status is polled for a version
   bump. Every chart is Plotly; every chart also has a text route (end labels,
   tile numbers, or the table view). */
(function () {
'use strict';

var SCRIPS = ['NATURALGAS', 'CRUDEOILM', 'GOLDM', 'SILVERM', 'NIFTY', 'BANKNIFTY'];
var LABEL = { NATURALGAS: 'Natural Gas', CRUDEOILM: 'Crude Oil M', GOLDM: 'Gold M',
  SILVERM: 'Silver M', NIFTY: 'Nifty', BANKNIFTY: 'Bank Nifty' };
var INDEX = { NIFTY: 1, BANKNIFTY: 1 };
var DEFAULT_ON = ['NATURALGAS', 'CRUDEOILM', 'GOLDM', 'SILVERM', 'NIFTY'];
var RANGES = [['1D', 1], ['3D', 3], ['1W', 7], ['2W', 14], ['1M', 30], ['3M', 90], ['All', 0]];
var NUM = ['iv', 'rv', 'vrp', 'ivp', 'adx', 'bbw', 'rr25', 'put_iv', 'call_iv', 'near_iv', 'next_iv',
  'term', 'pcr', 'max_pain', 'call_wall', 'put_wall', 'vix', 'px', 'em_pct', 'em_pts', 'edge', 'dte'];
var DOW = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
var MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
var DAY = 864e5;
var CFG = { displaylogo: false, responsive: true, scrollZoom: false,
  modeBarButtonsToRemove: ['lasso2d', 'select2d', 'autoScale2d', 'toggleSpikelines'],
  toImageButtonOptions: { format: 'png', scale: 2 } };

/* ── helpers ────────────────────────────────────────────────────────────── */
function $(id) { return document.getElementById(id); }
function tk(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }
function pref(k, d) { try { var v = localStorage.getItem('vd-' + k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } }
function save(k, v) { try { localStorage.setItem('vd-' + k, JSON.stringify(v)); } catch (e) {} }
function esc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
  return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
function ok(v) { return v != null && isFinite(v); }
function fmt(v, d, suf) { return ok(v) ? v.toFixed(d) + (suf || '') : '—'; }
function sgn(v, d, suf) { return ok(v) ? (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(d) + (suf || '') : '—'; }
function inr(v) { return ok(v) ? (v < 0 ? '−₹' : '₹') + Math.abs(Math.round(v)).toLocaleString('en-IN') : '—'; }
function pad(n) { return (n < 10 ? '0' : '') + n; }
function color(s) { return tk('--s' + (SCRIPS.indexOf(s) + 1)); }
function alpha(hex, a) {
  var h = hex.replace('#', ''); if (h.length === 3) h = h.replace(/./g, '$&$&');
  var n = parseInt(h, 16); return 'rgba(' + (n >> 16 & 255) + ',' + (n >> 8 & 255) + ',' + (n & 255) + ',' + a + ')';
}
/* Timestamps are IST wall-clock strings. Parse them as if UTC and read them back
   with getUTC*, so the page shows IST whatever timezone this PC is set to. */
function ms(t) { return Date.UTC(+t.slice(0, 4), +t.slice(5, 7) - 1, +t.slice(8, 10), +t.slice(11, 13), +t.slice(14, 16), +(t.slice(17, 19) || 0)); }
function stamp(m) { var d = new Date(m); return DOW[d.getUTCDay()] + ' ' + d.getUTCDate() + ' ' + MON[d.getUTCMonth()] + ' ' + pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()); }
function hm(m) { var d = new Date(m); return pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()); }
function dur(mins) {
  mins = Math.max(0, mins);
  if (mins < 60) return Math.round(mins) + ' min';
  if (mins < 1440) return Math.floor(mins / 60) + 'h ' + Math.round(mins % 60) + 'm';
  return Math.floor(mins / 1440) + 'd ' + Math.floor((mins % 1440) / 60) + 'h';
}
function lowerBound(pts, m) { var lo = 0, hi = pts.length; while (lo < hi) { var mid = (lo + hi) >> 1; if (pts[mid].ms < m) lo = mid + 1; else hi = mid; } return lo; }
function lastVal(pts, f, back) { for (var i = pts.length - 1, n = 0; i >= 0 && n < (back || 40); i--, n++) if (ok(pts[i][f])) return pts[i][f]; return null; }

/* ── state ──────────────────────────────────────────────────────────────── */
var S = {
  version: -1, status: null, pts: {}, latest: {}, recs: {}, newest: 0, cards: {},
  range: pref('range', 7), on: pref('on', DEFAULT_ON), detail: pref('detail', 'NATURALGAS'),
  gaps: pref('gaps', true), theme: pref('theme', 'system')
};
function visible() { return SCRIPS.filter(function (s) { return S.on.indexOf(s) >= 0; }); }
function istNow() {
  var st = S.status;
  if (st && st.vm_time && st.last_ok) return ms(st.vm_time) + (Date.now() - st.last_ok * 1000);
  return S.newest || Date.now();
}

function prepare(d) {
  var cols = d.cols || [];
  SCRIPS.forEach(function (s) {
    var rows = (d.series && d.series[s]) || [];
    var pts = [];
    rows.forEach(function (r) {
      var p = {};
      for (var i = 0; i < cols.length; i++) p[cols[i]] = r[i];
      if (!(p.iv > 0)) return;
      p.ms = ms(p.t);
      p.vrp = ok(p.rv) ? p.iv - p.rv : null;
      pts.push(p);
    });
    pts.sort(function (a, b) { return a.ms - b.ms; });
    /* A bad chain read lands a wild ATM IV, sometimes flip-flopping for a
       while; one of those flattens every other sample on the axis. Drop a
       sample that sits >30% (and >4 pts) off the median of its 11 neighbours.
       A real step survives: past its first sample the window is mostly new level. */
    var W = 5, keep = [];
    for (var i = 0; i < pts.length; i++) {
      var win = [];
      for (var j = Math.max(0, i - W); j <= Math.min(pts.length - 1, i + W); j++) win.push(pts[j].iv);
      if (win.length < 7) { keep.push(pts[i]); continue; }
      win.sort(function (a, b) { return a - b; });
      var med = win[win.length >> 1], dev = Math.abs(pts[i].iv - med);
      if (!(dev > 4 && dev > med * .3)) keep.push(pts[i]);
    }
    S.pts[s] = keep;
  });
  S.latest = d.latest || {};
  S.recs = d.recs || {};
}

function computeNewest() {
  var list = visible(); if (!list.length) list = SCRIPS;
  S.newest = 0;
  list.forEach(function (s) { var p = S.pts[s]; if (p && p.length) S.newest = Math.max(S.newest, p[p.length - 1].ms); });
}
function sliceRange(pts) {
  if (!pts || !pts.length) return [];
  if (!S.range) return pts;
  return pts.slice(lowerBound(pts, S.newest - S.range * DAY));
}
/* Bucket-average down to <= max points so a 3M or All view stays responsive. */
function thin(pts, max) {
  if (pts.length <= max) return { pts: pts, k: 1 };
  var k = Math.ceil(pts.length / max), out = [];
  for (var i = 0; i < pts.length; i += k) {
    var b = pts.slice(i, i + k), o = Object.assign({}, b[b.length - 1]);
    NUM.forEach(function (f) {
      var sum = 0, n = 0;
      b.forEach(function (p) { if (ok(p[f])) { sum += p[f]; n++; } });
      o[f] = n ? sum / n : null;
    });
    out.push(o);
  }
  return { pts: out, k: k };
}
/* Collapse weekends and the overnight hours between the first and last sample
   of the day, taken from the data (MCX 09:00–23:30, NSE 09:15–15:30). */
function breaks(lists) {
  if (!S.gaps) return [];
  var mn = 1440, mx = 0, any = false;
  lists.forEach(function (pts) {
    pts.forEach(function (p) { var m = (p.ms % DAY) / 6e4; if (m < mn) mn = m; if (m > mx) mx = m; any = true; });
  });
  var rb = [{ bounds: ['sat', 'mon'] }];
  if (any && mn >= 10 && mx <= 1425 && mx - mn < 1380) rb.push({ pattern: 'hour', bounds: [(mx + 8) / 60, (mn - 8) / 60] });
  return rb;
}

/* ── plotly chrome ──────────────────────────────────────────────────────── */
function layout(extra) {
  return Object.assign({
    paper_bgcolor: tk('--surface'), plot_bgcolor: tk('--surface'),
    font: { family: 'system-ui, -apple-system, "Segoe UI", sans-serif', size: 12, color: tk('--ink2') },
    margin: { l: 54, r: 18, t: 10, b: 34 }, hovermode: 'x unified', showlegend: false, dragmode: 'zoom',
    hoverlabel: { bgcolor: tk('--raised'), bordercolor: tk('--axis'), font: { color: tk('--ink'), size: 12 } }
  }, extra);
}
function xAxis(rb, extra) {
  return Object.assign({
    type: 'date', rangebreaks: rb, gridcolor: tk('--grid'), linecolor: tk('--axis'), showline: true,
    zeroline: false, tickfont: { color: tk('--muted'), size: 11 }, hoverformat: '%a %d %b %H:%M',
    showspikes: true, spikemode: 'across', spikesnap: 'cursor', spikecolor: tk('--muted'),
    spikethickness: 1, spikedash: 'solid'
  }, extra || {});
}
function yAxis(extra) {
  return Object.assign({ gridcolor: tk('--grid'), zeroline: false, tickfont: { color: tk('--muted'), size: 11 },
    automargin: true, nticks: 6 }, extra || {});
}
function refLine(yref, v) {
  return { type: 'line', xref: 'paper', x0: 0, x1: 1, yref: yref, y0: v, y1: v, layer: 'below',
    line: { color: tk('--axis'), width: 1 } };
}
function line(pts, f, name, col, extra) {
  return Object.assign({ type: 'scatter', mode: 'lines', name: name, x: pts.map(function (p) { return p.t; }),
    y: pts.map(function (p) { return p[f]; }), line: { color: col, width: 2 }, connectgaps: false }, extra || {});
}
function empty(id, msg) {
  Plotly.react(id, [], layout({ xaxis: { visible: false }, yaxis: { visible: false },
    annotations: [{ text: msg, showarrow: false, xref: 'paper', yref: 'paper', x: .5, y: .5, font: { color: tk('--muted'), size: 13 } }] }), CFG);
}
/* Nudge end labels apart so none sit closer than ~15px. */
function declutter(items, lo, hi, px) {
  var sep = (hi - lo) * 15 / Math.max(px, 1);
  var s = items.slice().sort(function (a, b) { return a.y - b.y; });
  s.forEach(function (it) { it.ly = Math.min(Math.max(it.y, lo), hi); });
  for (var i = 1; i < s.length; i++) if (s[i].ly - s[i - 1].ly < sep) s[i].ly = s[i - 1].ly + sep;
  var over = s.length ? s[s.length - 1].ly - hi : 0;
  if (over > 0) s.forEach(function (it) { it.ly -= over; });
}

/* ── controls ───────────────────────────────────────────────────────────── */
function renderControls() {
  var seg = $('range');
  if (!seg.childElementCount) {
    RANGES.forEach(function (r) {
      var b = el('button', null, r[0]); b.type = 'button'; b.dataset.d = r[1];
      b.addEventListener('click', function () { S.range = r[1]; save('range', S.range); renderAll(); });
      seg.append(b);
    });
    var chips = $('chips');
    SCRIPS.forEach(function (s) {
      var b = el('button', 'chip'); b.type = 'button'; b.dataset.s = s;
      b.append(el('span', 'key'), document.createTextNode(LABEL[s]));
      b.addEventListener('click', function () {
        var i = S.on.indexOf(s);
        if (i >= 0) { if (S.on.length > 1) S.on.splice(i, 1); } else S.on.push(s);
        save('on', S.on); renderAll();
      });
      chips.append(b);
    });
    $('gaps').addEventListener('change', function (e) { S.gaps = e.target.checked; save('gaps', S.gaps); renderAll(); });
    $('sync-now').addEventListener('click', function () {
      fetch('/api/sync', { method: 'POST' }).then(function () { setTimeout(poll, 400); });
    });
    $('theme').addEventListener('click', function () {
      S.theme = S.theme === 'system' ? 'light' : (S.theme === 'light' ? 'dark' : 'system');
      save('theme', S.theme); applyTheme(); renderAll();
    });
    $('d-tablev').addEventListener('toggle', function () { if ($('d-tablev').open) renderTable(); });
  }
  Array.prototype.forEach.call(seg.children, function (b) { b.setAttribute('aria-pressed', String(+b.dataset.d === S.range)); });
  Array.prototype.forEach.call($('chips').children, function (b) {
    b.setAttribute('aria-pressed', String(S.on.indexOf(b.dataset.s) >= 0));
    b.firstChild.style.background = color(b.dataset.s);
  });
  $('gaps').checked = S.gaps;
}
function applyTheme() {
  if (S.theme === 'system') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.setAttribute('data-theme', S.theme);
  $('theme').textContent = 'Theme: ' + S.theme;
}

/* ── board ──────────────────────────────────────────────────────────────── */
/* EMA-slope hysteresis over the last 24h, same rule as /control's vol grid. */
function trendState(pts) {
  if (pts.length < 3) return 0;
  var difs = [], m = 0;
  for (var i = 1; i < pts.length; i++) { var d = pts[i].iv - pts[i - 1].iv; difs.push(d); m += d * d; }
  var thr = Math.min(.5, Math.max(.015, .45 * Math.sqrt(m / difs.length)));
  var ema = 0, st = 0;
  difs.forEach(function (d) { ema = .25 * d + .75 * ema; if (ema > thr) st = 1; else if (ema < -thr) st = -1; });
  return st;
}
function verdict(rec) {
  if (!rec) return { cls: 'pill', txt: 'No verdict' };
  if (rec.risk_vetoed) return { cls: 'pill warn', txt: '⚠ Risk veto' };
  var txt = rec.direction === 'NO_TRADE' ? 'No trade' : rec.direction;
  if (rec.status && rec.status !== 'PROPOSED') txt += ' · ' + rec.status.toLowerCase();
  return { cls: rec.direction === 'SELL' ? 'pill sell' : 'pill', txt: txt };
}
function nextEvent(L, now) {
  if (!L || !L.events) return null;
  var best = null;
  L.events.forEach(function (e) {
    if (!e || !e.time_ist) return;
    var t = ms(e.time_ist.replace('T', ' '));
    if (t > now && (!best || t < best.t)) best = { t: t, e: e };
  });
  if (!best) return null;
  return (best.e.impact === 'high' ? '◆ ' : '◇ ') + best.e.name + ' · ' + stamp(best.t) + ' · in ' + dur((best.t - now) / 6e4);
}
function renderBoard() {
  var host = $('board'), now = istNow();
  host.textContent = '';
  visible().forEach(function (s) {
    var all = S.pts[s] || [], last = all[all.length - 1], rec = (S.recs[s] || [])[0];
    var t = el('article', 'tile' + (s === S.detail ? ' sel' : ''));
    t.tabIndex = 0; t.setAttribute('role', 'button'); t.setAttribute('aria-label', LABEL[s] + ' detail');
    t.addEventListener('click', function () { selectDetail(s, true); });
    t.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); selectDetail(s, true); } });
    var h = el('div', 'tile-h'), key = el('span', 'key'); key.style.background = color(s);
    var v = verdict(rec);
    h.append(key, el('b', null, LABEL[s]), el('span', 'exch', INDEX[s] ? 'NFO' : 'MCX'), el('span', v.cls, v.txt));
    t.append(h);
    if (!last) { t.append(el('div', 'note', 'No samples yet')); host.append(t); return; }

    var refI = lowerBound(all, last.ms - DAY + 1) - 1, ref = all[Math.max(0, refI)];
    var st = trendState(all.slice(lowerBound(all, last.ms - DAY)));
    var hero = el('div', 'hero');
    hero.append(el('span', 'iv', fmt(last.iv, 1, '%')), el('span', 'unit', 'ATM IV'));
    t.append(hero);
    var tr = el('div', 'trend'), arr = el('span', 'arr ' + (st === 1 ? 'up' : st === -1 ? 'down' : ''), st === 1 ? '▲' : st === -1 ? '▼' : '■');
    tr.append(arr, document.createTextNode(' ' + (st === 1 ? 'Expanding' : st === -1 ? 'Contracting' : 'Steady') +
      ' · ' + sgn(last.iv - ref.iv, 1, ' pts') + ' vs 24h ago'));
    t.append(tr);

    var rv = lastVal(all, 'rv'), em = lastVal(all, 'em_pct'), adx = lastVal(all, 'adx');
    var regime = last.regime || '';
    var items = [
      ['IV %ile', fmt(lastVal(all, 'ivp'), 0)], ['Edge', sgn(ok(rv) ? last.iv - rv : null, 1, ' pts')],
      ['Realised', fmt(rv, 1, '%')], ['IV ÷ RV', ok(rv) && rv > 0 ? (last.iv / rv).toFixed(2) + '×' : '—'],
      ['Skew', sgn(lastVal(all, 'rr25'), 1)], ['Term', fmt(lastVal(all, 'term'), 2)],
      ['Exp. move', ok(em) ? '±' + em.toFixed(2) + '%' : '—'], ['Imp÷real', fmt(lastVal(all, 'edge'), 2, '×')],
      ['ADX', fmt(adx, 0) + (regime ? ' ' + regime : '')], ['DTE', fmt(lastVal(all, 'dte'), 1, 'd')]
    ];
    if (INDEX[s]) items.push(['India VIX', fmt(lastVal(all, 'vix'), 2)], ['PCR', fmt(lastVal(all, 'pcr'), 2)]);
    else items.push(['PCR', fmt(lastVal(all, 'pcr'), 2)], ['Samples', all.length.toLocaleString('en-IN')]);
    var dl = el('dl', 'kv');
    items.forEach(function (it) { var dd = el('dd', null, it[1]); dd.title = it[1]; dl.append(el('dt', null, it[0]), dd); });
    t.append(dl);

    var age = (now - last.ms) / 6e4, f = el('div', 'tile-f');
    f.append(age > 15 ? el('span', 'stale', 'Last sample ' + stamp(last.ms) + ' (market closed or sampler idle)')
      : el('span', null, 'Sampled ' + dur(age) + ' ago · ' + hm(last.ms) + ' IST'));
    var ev = nextEvent(S.latest[s], now);
    if (ev) f.append(el('span', 'event', ev));
    t.append(f);
    host.append(t);
  });
}

/* ── compare ────────────────────────────────────────────────────────────── */
function compareChart(id, f, opt) {
  var traces = [], labels = [], lists = [], lo = Infinity, hi = -Infinity, k = 1;
  visible().forEach(function (s) {
    var th = thin(sliceRange(S.pts[s]), opt.max || 2500), pts = th.pts; k = Math.max(k, th.k);
    lists.push(pts);
    var c = color(s);
    traces.push(line(pts, f, LABEL[s], c, { hovertemplate: '%{y:.' + opt.dec + 'f}' + opt.unit }));
    var lastP = null;
    for (var i = pts.length - 1; i >= 0; i--) if (ok(pts[i][f])) { lastP = pts[i]; break; }
    pts.forEach(function (p) { var v = p[f]; if (ok(v)) { if (v < lo) lo = v; if (v > hi) hi = v; } });
    if (lastP) labels.push({ s: s, c: c, y: lastP[f] });
  });
  if (opt.range) { lo = opt.range[0]; hi = opt.range[1]; }
  else if (isFinite(lo)) { var p = Math.max((hi - lo) * .06, .5); lo -= p; hi += p; }
  else { lo = 0; hi = 1; }
  if (!labels.length) { empty(id, 'No samples in this range'); return k; }
  declutter(labels, lo, hi, ($(id).clientHeight || 380) - 44);
  var anns = labels.map(function (L) {
    return { xref: 'paper', x: 1, xanchor: 'left', xshift: 10, yref: 'y', y: L.ly, yanchor: 'middle', showarrow: false, align: 'left',
      text: '<span style="color:' + L.c + '">━━</span> ' + LABEL[L.s] + '  <b>' + (opt.sign && L.y >= 0 ? '+' : '') + L.y.toFixed(opt.dec) + opt.unit + '</b>',
      font: { size: 11.5, color: tk('--ink') } };
  });
  var shapes = (opt.refs || []).map(function (v) { return refLine('y', v); });
  Plotly.react(id, traces, layout({
    margin: { l: 50, r: 168, t: 8, b: 34 }, xaxis: xAxis(breaks(lists)),
    yaxis: yAxis({ range: [lo, hi], ticksuffix: opt.tick || '' }), annotations: anns, shapes: shapes,
    uirevision: id + S.range + S.gaps + visible().join()
  }), CFG);
  return k;
}
function renderCompare() {
  var k = compareChart('cmp-iv', 'iv', { dec: 1, unit: '%', tick: '%' });
  compareChart('cmp-ivp', 'ivp', { dec: 0, unit: '', range: [0, 102], refs: [20, 80], max: 400 });
  compareChart('cmp-vrp', 'vrp', { dec: 1, unit: ' pts', refs: [0], sign: true });
  $('cmp-note').textContent = (S.range ? 'Last ' + RANGES.filter(function (r) { return r[1] === S.range; })[0][0] : 'All history') +
    ' · IST · ' + (k > 1 ? 'averaged per ' + k * 5 + ' min' : '5-min samples') + ' · drag to zoom, double-click to reset';
}

/* ── small multiples ────────────────────────────────────────────────────── */
function renderMultiples() {
  var host = $('multiples');
  SCRIPS.forEach(function (s) {
    var card = S.cards[s];
    if (!card) {
      card = { root: el('figure', 'card'), head: el('div', 'mcard-h'), chart: el('div', 'chart mchart') };
      card.chart.id = 'm-' + s;
      var b = el('button'); b.type = 'button';
      b.addEventListener('click', function () { selectDetail(s, true); });
      card.btn = b; card.stat = el('span', 'stat');
      var lg = el('span', 'legend'), l1 = el('span'), l2 = el('span');
      card.key1 = el('span', 'key'); card.key2 = el('span', 'key');
      l1.append(card.key1, document.createTextNode('ATM IV')); l2.append(card.key2, document.createTextNode('Realised vol'));
      lg.append(l1, l2);
      card.head.append(b, card.stat, lg);
      card.root.append(card.head, card.chart);
      host.append(card.root);
      S.cards[s] = card;
    }
    var on = S.on.indexOf(s) >= 0;
    card.root.hidden = !on;
    if (!on) return;
    var c = color(s), pts = thin(sliceRange(S.pts[s]), 1500).pts;
    card.btn.textContent = '';
    var key = el('span', 'key'); key.style.background = c;
    card.btn.append(key, document.createTextNode(LABEL[s] + ' →'));
    card.key1.style.background = c; card.key2.style.background = tk('--muted');
    var last = pts[pts.length - 1];
    card.stat.textContent = last ? 'IV ' + fmt(last.iv, 1, '%') + ' · RV ' + fmt(last.rv, 1, '%') + ' · edge ' + sgn(last.vrp, 1, ' pts') + ' · %ile ' + fmt(last.ivp, 0) : '';
    if (pts.length < 2) { empty(card.chart.id, 'No samples in this range'); return; }
    var rvCover = pts.filter(function (p) { return ok(p.rv); }).length / pts.length;
    Plotly.react(card.chart.id, [
      line(pts, 'rv', 'Realised vol', tk('--muted'), { line: { color: tk('--muted'), width: 1.5 }, hovertemplate: '%{y:.1f}%' }),
      line(pts, 'iv', 'ATM IV', c, { fill: rvCover > .8 ? 'tonexty' : 'none', fillcolor: alpha(c, .12), hovertemplate: '%{y:.1f}%' })
    ], layout({ margin: { l: 46, r: 14, t: 6, b: 30 }, xaxis: xAxis(breaks([pts])), yaxis: yAxis({ ticksuffix: '%' }),
      uirevision: 'm' + s + S.range + S.gaps }), CFG);
  });
}

/* ── detail ─────────────────────────────────────────────────────────────── */
function selectDetail(s, scroll) {
  S.detail = s; save('detail', s);
  renderBoard(); renderTabs(); renderDetail();
  if (scroll) $('detail').scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function renderTabs() {
  var host = $('tabs'); host.textContent = '';
  visible().forEach(function (s) {
    var b = el('button', 'tab'); b.type = 'button'; b.setAttribute('role', 'tab');
    b.setAttribute('aria-selected', String(s === S.detail));
    var key = el('span', 'key'); key.style.background = color(s);
    b.append(key, document.createTextNode(LABEL[s]));
    b.addEventListener('click', function () { selectDetail(s, false); });
    host.append(b);
  });
}
function renderDetail() {
  if (visible().indexOf(S.detail) < 0) S.detail = visible()[0];
  var s = S.detail, raw = sliceRange(S.pts[s]), th = thin(raw, 3000), pts = th.pts, c = color(s);
  $('d-note').textContent = LABEL[s] + ' · ' + raw.length.toLocaleString('en-IN') + ' samples in range · ' +
    (th.k > 1 ? 'averaged per ' + th.k * 5 + ' min' : '5-min samples') + ' · all rows share one time axis';
  renderStack(s, raw, pts, c);
  renderVerdict(s);
  renderSmile(s, c);
  renderStress(s);
  renderPositioning(s);
  var hist = S.pts[s] || [];
  renderCandles(hist);
  renderHeat(hist);
  if ($('d-tablev').open) renderTable();
}

function renderStack(s, raw, pts, c) {
  var id = 'd-stack';
  if (pts.length < 2) { empty(id, 'No samples in this range'); return; }
  var ink2 = tk('--ink2'), muted = tk('--muted');
  var hv = function (d, u) { return { hovertemplate: '%{y:.' + d + 'f}' + (u || '') }; };
  var rows = [
    { h: 1.0, title: INDEX[s] ? 'Index spot' : 'Futures price', tr: [line(pts, 'px', 'Underlying', c, hv(2))] },
    { h: 1.8, title: 'ATM IV <span style="color:' + c + '">━━</span>  vs realised vol <span style="color:' + muted + '">━━</span>' +
        (INDEX[s] ? '  · India VIX <span style="color:' + ink2 + '">┅┅</span>' : '') + '  · %', tr: [
      line(pts, 'rv', 'Realised vol', muted, Object.assign({ line: { color: muted, width: 1.5 } }, hv(2, '%'))),
      line(pts, 'iv', 'ATM IV', c, Object.assign({ fill: 'tonexty', fillcolor: alpha(c, .10) }, hv(2, '%')))
    ].concat(INDEX[s] ? [line(pts, 'vix', 'India VIX', ink2, Object.assign({ line: { color: ink2, width: 1.5, dash: 'dot' } }, hv(2)))] : []) },
    { h: .9, title: 'Premium edge · IV − realised, pts', ref: [0], tr: [line(pts, 'vrp', 'Edge', c, hv(2, ' pts'))] },
    { h: .8, title: 'IV percentile rank · guides at 20 and 80', ref: [20, 80], range: [0, 102], tr: [line(pts, 'ivp', 'IV %ile', c, hv(0))] },
    { h: .9, title: 'Skew · 25Δ put IV − call IV, pts (below 0 = calls richer)', ref: [0], tr: [line(pts, 'rr25', '25Δ RR', c, {
      customdata: pts.map(function (p) { return [p.put_iv, p.call_iv]; }),
      hovertemplate: '%{y:.2f} pts (put %{customdata[0]:.1f}% · call %{customdata[1]:.1f}%)' })] },
    { h: .9, title: 'Term structure · near IV ÷ next-expiry IV (above 1 = front rich)', ref: [1], tr: [line(pts, 'term', 'Near÷next', c, {
      customdata: pts.map(function (p) { return [p.near_iv, p.next_iv]; }),
      hovertemplate: '%{y:.3f} (near %{customdata[0]:.1f}% · next %{customdata[1]:.1f}%)' })] },
    { h: .9, title: 'Implied ÷ realised move · above 1 = seller paid more than the tape moves', ref: [1], tr: [line(pts, 'edge', 'Imp÷real', c, {
      customdata: pts.map(function (p) { return [p.em_pct, p.dte]; }),
      hovertemplate: '%{y:.2f}× (±%{customdata[0]:.2f}% · %{customdata[1]:.1f} DTE)' })] },
    { h: .9, title: 'ADX · trend strength (25 = trending)', ref: [25], tr: [line(pts, 'adx', 'ADX', c, {
      customdata: pts.map(function (p) { return [p.regime || '']; }), hovertemplate: '%{y:.1f} %{customdata[0]}' })] },
    { h: .8, title: 'Put/call open-interest ratio', ref: [1], tr: [line(pts, 'pcr', 'PCR', c, hv(2))] }
  ];
  var n = rows.length, gap = .024, sumH = rows.reduce(function (a, r) { return a + r.h; }, 0);
  var top = 1, traces = [], shapes = [], anns = [], lay = layout({
    margin: { l: 64, r: 22, t: 26, b: 36 }, hoversubplots: 'axis', uirevision: 'stack' + s + S.range + S.gaps
  });
  rows.forEach(function (r, i) {
    var hgt = r.h / sumH * (1 - gap * (n - 1)), dom = [Math.max(0, top - hgt), top];
    top = dom[0] - gap;
    var yname = i ? 'y' + (i + 1) : 'y';
    lay[i ? 'yaxis' + (i + 1) : 'yaxis'] = yAxis({ domain: dom, anchor: 'x', nticks: r.h > 1.2 ? 6 : 4,
      range: r.range, ticksuffix: i === 1 ? '%' : '' });
    r.tr.forEach(function (t) { t.xaxis = 'x'; t.yaxis = yname; traces.push(t); });
    (r.ref || []).forEach(function (v) { shapes.push({ type: 'line', xref: 'paper', x0: 0, x1: 1, yref: yname, y0: v, y1: v,
      layer: 'below', line: { color: tk('--axis'), width: 1 } }); });
    anns.push({ xref: 'paper', yref: 'paper', x: 0, y: dom[1], xanchor: 'left', yanchor: 'bottom', showarrow: false,
      text: '<b>' + r.title + '</b>', font: { size: 12, color: tk('--ink') } });
  });
  lay.xaxis = xAxis(breaks([pts]), { anchor: 'y' + n, domain: [0, 1] });

  /* expiry rolls: days-to-expiry jumps up when the sampler moves to the next contract */
  for (var i = 1; i < raw.length; i++) {
    if (ok(raw[i].dte) && ok(raw[i - 1].dte) && raw[i].dte > raw[i - 1].dte + .5) {
      shapes.push({ type: 'line', xref: 'x', x0: raw[i].t, x1: raw[i].t, yref: 'paper', y0: 0, y1: 1, layer: 'below',
        line: { color: tk('--muted'), width: 1, dash: 'dot' } });
      anns.push({ xref: 'x', x: raw[i].t, yref: 'paper', y: 1, yanchor: 'bottom', xanchor: 'left', showarrow: false,
        text: 'expiry roll', font: { size: 10.5, color: tk('--muted') }, yshift: 12 });
    }
  }
  /* agent verdicts on the IV row */
  var recs = (S.recs[s] || []).map(function (r) { return Object.assign({ ms: ms(r.t) }, r); })
    .filter(function (r) { return raw.length && r.ms >= raw[0].ms && r.ms <= raw[raw.length - 1].ms + 36e5; });
  if (recs.length) {
    var ys = recs.map(function (r) { var j = Math.min(raw.length - 1, lowerBound(raw, r.ms)); return raw[j].iv; });
    traces.push({ type: 'scatter', mode: 'markers', name: 'Agent verdict', xaxis: 'x', yaxis: 'y2',
      x: recs.map(function (r) { return r.t; }), y: ys,
      marker: { size: 11, color: tk('--ink'), line: { color: tk('--surface'), width: 2 },
        symbol: recs.map(function (r) { return r.direction === 'SELL' ? 'triangle-down' : r.direction === 'BUY' ? 'triangle-up' : 'circle-open'; }) },
      text: recs.map(function (r) {
        return esc(r.direction + (r.risk_vetoed ? ' (risk veto)' : '') + (ok(r.confidence) ? ' · ' + Math.round(r.confidence * 100) + '%' : '') +
          (r.outcome ? ' · ' + r.outcome : '')); }),
      hovertemplate: '%{text}' });
    anns.push({ xref: 'paper', yref: 'paper', x: 1, y: rows[1] && lay.yaxis2.domain[1], xanchor: 'right', yanchor: 'bottom', showarrow: false,
      text: '▼ sell verdict  ○ no trade  (agent runs)', font: { size: 11, color: tk('--muted') } });
  }
  lay.shapes = shapes; lay.annotations = anns;
  Plotly.react(id, traces, lay, CFG);
}

function renderVerdict(s) {
  var box = $('d-verdict'), list = S.recs[s] || [], rec = list[0];
  box.textContent = '';
  var h = el('h3'), v = verdict(rec);
  h.append(document.createTextNode('Agent verdict'), el('span', v.cls, v.txt));
  box.append(h);
  if (!rec) { box.append(el('p', null, 'No analysis run has produced a recommendation for this scrip yet.')); return; }
  box.append(el('p', null, rec.headline || (rec.summary || '').slice(0, 320)));
  if (rec.reasons && rec.reasons.length) {
    var ul = el('ul');
    rec.reasons.slice(0, 4).forEach(function (r) { ul.append(el('li', null, typeof r === 'string' ? r : JSON.stringify(r))); });
    box.append(ul);
  }
  var meta = [stamp(ms(rec.t)) + ' IST', rec.strategy];
  if (ok(rec.confidence)) meta.push('confidence ' + Math.round(rec.confidence * 100) + '%');
  if (rec.lots != null) meta.push(rec.lots + ' lot' + (rec.lots === 1 ? '' : 's'));
  box.append(el('div', 'meta', meta.filter(Boolean).join(' · ')));
  var tally = {};
  list.forEach(function (r) { if (r.outcome) tally[r.outcome] = (tally[r.outcome] || 0) + 1; });
  var keys = Object.keys(tally);
  if (keys.length) box.append(el('div', 'meta', 'Scored outcomes (last ' + list.length + ' verdicts): ' +
    keys.map(function (k) { return k.toLowerCase() + ' ' + tally[k]; }).join(' · ')));
  var L = S.latest[s];
  if (L && L.last_analysis) box.append(el('div', 'meta', 'Last full analysis run ' + stamp(ms(L.last_analysis.t)) + ' · ' + L.last_analysis.status.toLowerCase().replace(/_/g, ' ')));
}

function renderSmile(s, c) {
  var L = S.latest[s], id = 'd-smile';
  if (!L || !L.strikes || !L.strikes.length) { $('d-smile-sub').textContent = ''; empty(id, 'No strike data'); return; }
  var atm = lastVal(S.pts[s] || [], 'iv') || 0;
  var good = L.strikes.filter(function (x) { return ok(x.iv) && ok(x.strike) && (!atm || x.iv < atm * 2.5); });
  var em = L.expected_move || {};
  $('d-smile-sub').textContent = stamp(ms(L.t)) + ' · ' + (good[0] ? 'expiry ' + good[0].expiry : '') + ' · shaded = implied move';
  function series(type, name, col, sym) {
    var p = good.filter(function (x) { return x.type === type; }).sort(function (a, b) { return a.strike - b.strike; });
    return { type: 'scatter', mode: 'lines+markers', name: name, x: p.map(function (x) { return x.strike; }), y: p.map(function (x) { return x.iv; }),
      line: { color: col, width: 2 }, marker: { size: 9, symbol: sym, color: col, line: { color: tk('--surface'), width: 2 } },
      text: p.map(function (x) { return esc(x.sym) + ' · Δ ' + fmt(x.delta, 2) + ' · ltp ' + fmt(x.ltp, 2); }),
      hovertemplate: '%{y:.1f}%  %{text}<extra>' + name + '</extra>' };
  }
  var shapes = [], anns = [];
  if (ok(em.breakeven_lower) && ok(em.breakeven_upper)) shapes.push({ type: 'rect', xref: 'x', yref: 'paper', x0: em.breakeven_lower, x1: em.breakeven_upper,
    y0: 0, y1: 1, layer: 'below', line: { width: 0 }, fillcolor: alpha(tk('--muted'), .12) });
  if (ok(em.underlying_price)) {
    shapes.push({ type: 'line', xref: 'x', yref: 'paper', x0: em.underlying_price, x1: em.underlying_price, y0: 0, y1: 1, line: { color: tk('--ink2'), width: 1 } });
    anns.push({ xref: 'x', x: em.underlying_price, yref: 'paper', y: 1, yanchor: 'bottom', showarrow: false, text: (INDEX[s] ? 'spot ' : 'fut ') + em.underlying_price, font: { size: 11, color: tk('--ink2') } });
  }
  Plotly.react(id, [series('CE', 'Calls', c, 'circle'), series('PE', 'Puts', tk('--ink2'), 'diamond')], layout({
    hovermode: 'closest', showlegend: true, legend: { orientation: 'h', x: 0, y: -0.18, font: { size: 11.5, color: tk('--ink2') } },
    margin: { l: 46, r: 12, t: 20, b: 56 }, shapes: shapes, annotations: anns,
    xaxis: yAxis({ linecolor: tk('--axis'), showline: true, tickformat: ',' }), yaxis: yAxis({ ticksuffix: '%' })
  }), CFG);
}

function renderStress(s) {
  var L = S.latest[s], id = 'd-stress', st = L && L.stress;
  if (!st || !st.rows || !st.rows.length) { $('d-stress-sub').textContent = ''; empty(id, 'No stress table'); return; }
  $('d-stress-sub').textContent = '1 lot (' + st.lot_units + ' units), P&L in ₹ by underlying move';
  var x = st.rows.map(function (r) { return (r.move_pct > 0 ? '+' : '') + r.move_pct + '%'; });
  function bars(f, name, col) {
    return { type: 'bar', name: name, x: x, y: st.rows.map(function (r) { return r[f]; }), marker: { color: col },
      text: st.rows.map(function (r) { return inr(r[f]); }), textposition: 'none', hovertemplate: '%{text}' };
  }
  Plotly.react(id, [bars('pnl_at_expiry', 'At expiry', tk('--ink2')), bars('pnl_iv_up5', 'Now, IV +' + (st.iv_shock_pts || 5) + ' pts', tk('--muted'))], layout({
    barmode: 'group', bargap: .28, bargroupgap: .12, hovermode: 'x unified', showlegend: true,
    legend: { orientation: 'h', x: 0, y: -0.22, font: { size: 11.5, color: tk('--ink2') } },
    margin: { l: 60, r: 12, t: 8, b: 58 }, shapes: [refLine('y', 0)],
    xaxis: yAxis({ type: 'category', showline: false }), yaxis: yAxis({ tickprefix: '₹', tickformat: '~s' })
  }), CFG);
}

function renderPositioning(s) {
  var box = $('d-pos'), L = S.latest[s];
  box.textContent = '';
  box.append(el('h4', null, 'Positioning & reads'));
  if (!L) { box.append(el('div', 'note', 'No analytics yet')); return; }
  var em = L.expected_move || {}, po = L.positioning || {}, px = em.underlying_price;
  function vsPx(v) { return ok(v) ? v.toLocaleString('en-IN') + (ok(px) && px ? '  (' + sgn((v - px) / px * 100, 1, '%') + ')' : '') : '—'; }
  var dl = el('dl', 'poslist');
  [['Underlying', ok(px) ? px.toLocaleString('en-IN') : '—'],
   ['Implied move', ok(em.implied_move_pts) ? '±' + em.implied_move_pts + ' (±' + fmt(em.implied_move_pct, 2, '%') + ')' : '—'],
   ['Realised move', ok(em.realized_move_pts) ? '±' + em.realized_move_pts : '—'],
   ['Breakevens', ok(em.breakeven_lower) ? em.breakeven_lower + ' – ' + em.breakeven_upper : '—'],
   ['Days to expiry', fmt(em.days_to_expiry, 1)],
   ['Max pain', vsPx(po.max_pain)], ['Call wall', vsPx(po.call_wall)], ['Put wall', vsPx(po.put_wall)],
   ['PCR (OI)', fmt(po.pcr, 2)],
   ['Regime', (L.regime && L.regime.label) || '—']
  ].forEach(function (r) { dl.append(el('dt', null, r[0]), el('dd', null, r[1])); });
  box.append(dl);
  var reads = el('ul', 'reads');
  [['Skew', L.skew && L.skew.read], ['Term', L.term && L.term.read], ['Edge', L.vrp && L.vrp.read]]
    .concat(((L.regime && L.regime.notes) || []).map(function (n) { return ['Regime', n]; }))
    .forEach(function (r) { if (!r[1]) return; var li = el('li'); li.append(el('b', null, r[0] + ': '), document.createTextNode(r[1])); reads.append(li); });
  if (reads.childElementCount) box.append(reads);
  var ev = el('ul', 'reads'), now = istNow();
  (L.events || []).forEach(function (e) {
    if (!e || !e.time_ist) return;
    var t = ms(e.time_ist.replace('T', ' '));
    var li = el('li'); li.append(el('b', null, (e.impact === 'high' ? '◆ ' : '◇ ') + e.name + ': '),
      document.createTextNode(stamp(t) + (t > now ? ' · in ' + dur((t - now) / 6e4) : ' · passed') + (e.blackout_active ? ' · blackout active' : '')));
    ev.append(li);
  });
  if (ev.childElementCount) { box.append(el('h4', null, 'Events')); box.lastChild.style.marginTop = '12px'; box.append(ev); }
}

function sessions(hist) {
  var by = {}, order = [];
  hist.forEach(function (p) {
    var d = p.t.slice(0, 10);
    if (!by[d]) { by[d] = []; order.push(d); }
    by[d].push(p);
  });
  return order.map(function (d) { return { d: d, pts: by[d] }; });
}
function renderCandles(hist) {
  var id = 'd-candles', ss = sessions(hist).slice(-30);
  if (!ss.length) { empty(id, 'No sessions'); return; }
  var o = [], h = [], l = [], c = [], x = [], rv = [];
  ss.forEach(function (s) {
    var ivs = s.pts.map(function (p) { return p.iv; });
    var d = new Date(ms(s.d + ' 00:00:00'));
    x.push(DOW[d.getUTCDay()] + ' ' + d.getUTCDate() + ' ' + MON[d.getUTCMonth()]);
    o.push(ivs[0]); c.push(ivs[ivs.length - 1]); h.push(Math.max.apply(null, ivs)); l.push(Math.min.apply(null, ivs));
    rv.push(lastVal(s.pts, 'rv', 1000));
  });
  var up = tk('--neg'), dn = tk('--pos');
  Plotly.react(id, [
    { type: 'candlestick', name: 'ATM IV', x: x, open: o, high: h, low: l, close: c,
      increasing: { line: { color: up, width: 1.5 }, fillcolor: up }, decreasing: { line: { color: dn, width: 1.5 }, fillcolor: dn } },
    { type: 'scatter', mode: 'lines+markers', name: 'Realised vol (close)', x: x, y: rv, line: { color: tk('--muted'), width: 1.5 },
      marker: { size: 5, color: tk('--muted') }, hovertemplate: '%{y:.1f}%' }
  ], layout({ margin: { l: 50, r: 14, t: 8, b: 56 }, showlegend: true, legend: { orientation: 'h', x: 0, y: -0.2, font: { size: 11.5, color: tk('--ink2') } },
    xaxis: yAxis({ type: 'category', rangeslider: { visible: false }, showline: true, linecolor: tk('--axis'), nticks: 12 }),
    yaxis: yAxis({ ticksuffix: '%' }), uirevision: 'candles' + S.detail }), CFG);
}
function renderHeat(hist) {
  var id = 'd-heat', ss = sessions(hist).slice(-20);
  if (!ss.length) { empty(id, 'No sessions'); return; }
  var mn = 1440, mx = 0;
  ss.forEach(function (s) { s.pts.forEach(function (p) { var m = (p.ms % DAY) / 6e4; if (m < mn) mn = m; if (m > mx) mx = m; }); });
  var start = Math.floor(mn / 30) * 30, nb = Math.max(1, Math.ceil((mx - start + 1) / 30));
  var xs = []; for (var b = 0; b < nb; b++) { var mm = start + b * 30; xs.push(pad(Math.floor(mm / 60)) + ':' + pad(mm % 60)); }
  var z = [], ys = [], absVals = [];
  ss.forEach(function (s) {
    /* baseline = session median, not the first print: the day's opening sample
       is often a stale carry-over that would tint the whole row one colour */
    var sortedIv = s.pts.map(function (p) { return p.iv; }).sort(function (a, b) { return a - b; });
    var sum = new Array(nb).fill(0), cnt = new Array(nb).fill(0), open = sortedIv[sortedIv.length >> 1];
    s.pts.forEach(function (p) { var bi = Math.floor(((p.ms % DAY) / 6e4 - start) / 30); if (bi >= 0 && bi < nb) { sum[bi] += p.iv; cnt[bi]++; } });
    var row = sum.map(function (v, i) { if (!cnt[i]) return null; var d = v / cnt[i] - open; absVals.push(Math.abs(d)); return +d.toFixed(2); });
    var d = new Date(ms(s.d + ' 00:00:00'));
    ys.push(DOW[d.getUTCDay()] + ' ' + d.getUTCDate() + ' ' + MON[d.getUTCMonth()]);
    z.push(row);
  });
  absVals.sort(function (a, b) { return a - b; });
  var M = Math.max(.5, absVals.length ? absVals[Math.floor(absVals.length * .95)] : 1);
  Plotly.react(id, [{ type: 'heatmap', x: xs, y: ys, z: z, zmin: -M, zmax: M, zmid: 0, xgap: 2, ygap: 2, hoverongaps: false,
    colorscale: [[0, tk('--pos')], [.5, tk('--mid')], [1, tk('--neg')]],
    colorbar: { thickness: 10, len: .9, outlinewidth: 0, ticksuffix: ' pts', tickfont: { size: 11, color: tk('--muted') } },
    hovertemplate: '%{y} %{x} IST<br><b>%{z:+.2f} pts</b> vs session median<extra></extra>' }],
  layout({ hovermode: 'closest', margin: { l: 84, r: 10, t: 8, b: 40 },
    xaxis: yAxis({ type: 'category', nticks: 16, showgrid: false }), yaxis: yAxis({ type: 'category', showgrid: false, nticks: 20 }) }), CFG);
}

function renderTable() {
  var s = S.detail, pts = sliceRange(S.pts[s]).slice().reverse().slice(0, 2000), host = $('d-table');
  var cols = [['t', 'Time (IST)', null], ['iv', 'ATM IV %', 2], ['rv', 'RV %', 2], ['vrp', 'Edge pts', 2], ['ivp', 'IV %ile', 0],
    ['rr25', '25Δ RR', 2], ['term', 'Near÷next', 3], ['em_pct', 'Exp move %', 2], ['edge', 'Imp÷real', 2], ['adx', 'ADX', 1],
    ['regime', 'Regime', null], ['pcr', 'PCR', 2], ['px', 'Underlying', 2], ['dte', 'DTE', 1], ['st', 'Run', null]];
  var table = el('table'), thead = el('thead'), tr = el('tr');
  cols.forEach(function (c) { tr.append(el('th', c[2] == null ? 'l' : null, c[1])); });
  thead.append(tr); table.append(thead);
  var tb = el('tbody');
  pts.forEach(function (p) {
    var r = el('tr');
    cols.forEach(function (c) { var v = p[c[0]]; r.append(el('td', c[2] == null ? 'l' : null, c[2] == null ? (v == null ? '' : String(v)) : fmt(v, c[2]))); });
    tb.append(r);
  });
  table.append(tb);
  host.textContent = '';
  if (pts.length === 2000) host.append(el('div', 'note', 'Newest 2,000 samples shown.'));
  host.append(table);
}

/* ── lifecycle ──────────────────────────────────────────────────────────── */
function renderAll() {
  if (!window.Plotly) { banner('Plotly did not load (it comes from cdnjs) — check this PC\'s internet connection.'); return; }
  computeNewest();
  renderControls();
  if (S.version <= 0) return;
  renderBoard();
  renderCompare();
  renderMultiples();
  renderTabs();
  renderDetail();
}
function banner(msg) { var b = $('empty'); b.hidden = !msg; b.textContent = msg || ''; }
function ago(epoch) { var s = Math.max(0, Math.round(Date.now() / 1000 - epoch)); return s < 60 ? s + 's ago' : dur(s / 60) + ' ago'; }
function renderStatus() {
  var st = S.status || {}, box = $('sync'), cls = 'ok', msg;
  if (st.offline) { cls = 'err'; msg = '⚠ Local server not reachable'; }
  else if (st.syncing) { cls = 'busy'; msg = st.last_ok ? 'Syncing from VM…' : 'First sync: pulling full history from the VM…'; }
  else if (st.last_error) { cls = 'err'; msg = '⚠ Last VM sync failed' + (st.last_ok ? ' · showing data from ' + ago(st.last_ok) : ''); }
  else if (st.last_ok) msg = 'VM synced ' + ago(st.last_ok) + ' · every ' + st.interval + 's';
  else { cls = 'busy'; msg = 'Waiting for first sync'; }
  box.className = 'sync ' + cls;
  $('sync-text').textContent = msg;
  box.title = st.last_error || (st.duration ? 'Last sync took ' + st.duration.toFixed(1) + 's' : '');
  if (S.version <= 0) banner(st.last_error && !st.syncing ? 'Could not reach the VM: ' + st.last_error
    : 'Pulling the IV history from the VM over gcloud ssh. The first sync takes around a minute; later ones only fetch new samples.');
}
var loading = false;
function loadData() {
  if (loading) return Promise.resolve();
  loading = true;
  $('main').classList.add('refetch');
  return fetch('/api/data', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
    prepare(d); S.version = d.version; banner('');
    renderAll();
  }).catch(function (e) { banner('Could not load data: ' + e); })
    .then(function () { loading = false; $('main').classList.remove('refetch'); });
}
var tick = 0;
function poll() {
  return fetch('/api/status', { cache: 'no-store' }).then(function (r) { return r.json(); })
    .catch(function () { return { offline: true }; })
    .then(function (st) {
      S.status = st; renderStatus();
      if (st.version > 0 && st.version !== S.version) return loadData();
      if (S.version > 0 && ++tick % 6 === 0) renderBoard();     /* keep "sampled N min ago" honest */
    });
}

applyTheme();
renderControls();
if (window.matchMedia) window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () { if (S.theme === 'system') renderAll(); });
poll();
setInterval(poll, 5000);
})();
