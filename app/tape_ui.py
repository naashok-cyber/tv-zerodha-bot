"""Markup, CSS and JS for the live futures tape (Home tab) and the /payoff page.

Kept out of main.py, which is already ~7k lines. Data comes from:

* `/api/tape/stream`   — SSE, one snapshot per second from app/live_tape.py
                         (`/api/tape/snapshot.json` is the polling fallback)
* `/api/tape/meta.json`— slow context every 30 s: contracts, hedge triggers,
                         order flow, ATM IV, price alerts
* `/api/payoff/books.json` — per-scrip option books from app/payoff.py

`PAYOFF_ENGINE_JS` is a line-for-line port of app/payoff.py's Black-76 maths
(tests pin the Python side); it lets the browser reprice every book on each
tick and makes the date / IV sliders instant without another REST call.
"""
from __future__ import annotations

from html import escape

from app.live_tape import LABELS, SCRIPS

TAPE_CSS = r"""
<style>
.ltt [hidden],.pf-card [hidden],#lt-card [hidden]{display:none!important}
.lt-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px;padding:12px}
@media (max-width:420px){.lt-grid{grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px;padding:10px}}
.ltt{background:var(--surface2);border:1px solid var(--line-soft);border-radius:14px;
  padding:10px 12px 9px;cursor:pointer;min-width:0;position:relative;
  -webkit-tap-highlight-color:transparent}
.ltt.on{grid-column:1/-1;cursor:default}
.lt-h{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--ink2);min-width:0}
.lt-h b{color:var(--ink);font-weight:650;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lt-m{font-size:10px;font-weight:600;color:var(--ink3);letter-spacing:.04em}
.lt-dot{width:7px;height:7px;border-radius:50%;margin-left:auto;flex:none;background:var(--ink3)}
.lt-dot.live{background:var(--gain-b)}
.lt-dot.lag{background:var(--warn-b)}
@media (prefers-reduced-motion:no-preference){
 .lt-dot.live{animation:ltpulse 2s ease-in-out infinite}
 @keyframes ltpulse{0%,100%{box-shadow:0 0 0 0 var(--gain-soft)}50%{box-shadow:0 0 0 4px var(--gain-soft)}}}
.lt-st{font-size:10.5px;color:var(--ink3);white-space:nowrap}
.lt-st.lag{color:var(--warn)}
.lt-pr{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;margin-top:3px}
.lt-px{font-size:22px;font-weight:650;letter-spacing:-.02em;font-variant-numeric:tabular-nums;
  border-radius:6px;padding:0 4px;margin-left:-4px;transition:background-color .7s,color .7s}
.lt-px.up{background:var(--gain-soft);color:var(--gain);transition:none}
.lt-px.dn{background:var(--loss-soft);color:var(--loss);transition:none}
.lt-px.stale{color:var(--ink3)}
.lt-ch{font-size:12px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.lt-g{color:var(--gain)}.lt-l{color:var(--loss)}.lt-n{color:var(--ink2)}.lt-w{color:var(--warn)}
canvas.lt-sp{display:block;width:100%;height:34px;margin:6px 0 2px}
.lt-rg{position:relative;height:14px;margin:4px 2px 0}
.lt-rg i{position:absolute;display:block}
.lt-rg .band{top:3px;height:8px;background:var(--accent-soft);border-radius:4px}
.lt-rg .day{top:6px;height:2px;background:var(--ink3);border-radius:1px}
.lt-rg .cl{top:2px;width:1px;height:10px;background:var(--ink2)}
.lt-rg .vw{top:3px;width:2px;height:8px;margin-left:-1px;background:var(--warn-b);border-radius:1px}
.lt-rg .px{top:3px;width:8px;height:8px;margin-left:-4px;border-radius:50%;background:var(--ink);
  box-shadow:0 0 0 2px var(--surface2)}
.lt-ft{display:flex;gap:4px 10px;flex-wrap:wrap;font-size:10.5px;color:var(--ink3);
  font-variant-numeric:tabular-nums;margin-top:3px}
.lt-bk{display:flex;gap:4px 10px;flex-wrap:wrap;font-size:11.5px;margin-top:5px;padding-top:5px;
  border-top:1px solid var(--line-soft);font-variant-numeric:tabular-nums}
.lt-bk span{white-space:nowrap}
.lt-hg{font-size:10.5px;margin-top:3px;font-variant-numeric:tabular-nums;color:var(--ink2)}
.lt-hg .pill{font-size:9.5px;padding:1px 6px}
.lt-x{display:none;margin-top:8px;padding-top:8px;border-top:1px solid var(--line-soft)}
.ltt.on .lt-x{display:block}
.lt-kv{display:grid;grid-template-columns:auto 1fr;gap:5px 12px;font-size:12px;font-variant-numeric:tabular-nums}
.lt-kv>span:nth-child(odd){color:var(--ink3)}
.lt-of{position:relative;height:8px;border-radius:4px;background:var(--line-soft);margin:3px 0 1px;overflow:hidden}
.lt-of i{position:absolute;top:0;bottom:0;display:block}
.lt-of .mid{left:50%;width:1px;background:var(--ink3)}
.lt-al{margin-top:10px}
.lt-al-row{display:flex;align-items:center;gap:8px;font-size:12px;padding:4px 0;font-variant-numeric:tabular-nums}
.lt-al-row button{margin-left:auto;background:none;border:0;color:var(--ink3);font-size:15px;cursor:pointer;padding:2px 6px}
.lt-al-row.fired{color:var(--ink3)}
.lt-al form{display:flex;gap:6px;margin-top:6px}
.lt-al input{flex:1;min-width:0;font-size:16px;padding:7px 10px;border-radius:10px;
  border:1px solid var(--line);background:var(--surface);color:var(--ink);font-variant-numeric:tabular-nums}
.lt-al .err{font-size:11px;color:var(--loss);margin-top:4px}
.lt-lnk{display:inline-block;margin-top:10px;font-size:12px;font-weight:600;color:var(--accent);text-decoration:none}
.lt-hint{font-size:10.5px;color:var(--ink3);padding:0 14px 12px}
.lt-toast{position:fixed;left:50%;transform:translateX(-50%);
  bottom:calc(84px + env(safe-area-inset-bottom,0px));z-index:200;background:var(--ink);color:var(--surface);
  padding:10px 16px;border-radius:12px;font-size:13px;font-weight:600;box-shadow:var(--shadow);max-width:90vw}
.lt-conn{margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500;color:var(--ink3);font-size:11px}

/* ── /payoff ── */
.pf-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.pf-top h1{font-size:20px;font-weight:700;letter-spacing:-.02em;margin-right:4px}
.pf-top .sp{margin-left:auto;display:flex;gap:8px;align-items:center;font-size:11.5px;color:var(--ink3)}
.pf-nav{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}
.pf-chip{display:flex;flex-direction:column;gap:1px;padding:7px 12px;border-radius:12px;min-width:0;
  background:var(--surface);border:1px solid var(--line-soft);text-decoration:none;color:var(--ink);
  font-variant-numeric:tabular-nums;box-shadow:var(--shadow)}
.pf-chip b{font-size:12px;font-weight:650}
.pf-chip span{font-size:11px;color:var(--ink2)}
.pf-card{scroll-margin-top:64px}
.pf-hd{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;padding:14px 18px 6px}
.pf-hd h2{font-size:17px;font-weight:700;letter-spacing:-.01em}
.pf-hd .ax{font-size:11.5px;color:var(--ink3)}
.pf-hd .lp{margin-left:auto;font-size:17px;font-weight:650;font-variant-numeric:tabular-nums}
.pf-stats{display:grid;grid-template-columns:repeat(auto-fill,minmax(118px,1fr));gap:1px;
  background:var(--line-soft);border-top:1px solid var(--line-soft);border-bottom:1px solid var(--line-soft)}
.pf-stats>div{background:var(--surface);padding:8px 14px}
.pf-stats small{display:block;font-size:10.5px;color:var(--ink3);text-transform:uppercase;letter-spacing:.06em}
.pf-stats b{font-size:14.5px;font-weight:650;font-variant-numeric:tabular-nums}
.pf-ctl{display:flex;gap:10px 18px;flex-wrap:wrap;align-items:center;padding:12px 18px 4px;font-size:12px;color:var(--ink2)}
.pf-ctl label{display:flex;flex-direction:column;gap:3px;flex:1;min-width:160px}
.pf-ctl label span{display:flex;justify-content:space-between;gap:8px}
.pf-ctl label em{font-style:normal;color:var(--ink);font-weight:600;font-variant-numeric:tabular-nums}
.pf-ctl input[type=range]{width:100%;accent-color:var(--accent)}
.pf-cw{position:relative;padding:4px 10px 0}
.pf-cw canvas{display:block;width:100%;height:280px;touch-action:pan-y}
@media (max-width:520px){.pf-cw canvas{height:230px}}
.pf-tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--line);
  border-radius:10px;padding:7px 10px;font-size:11.5px;box-shadow:var(--shadow);white-space:nowrap;
  font-variant-numeric:tabular-nums;display:none;z-index:2}
.pf-tip b{font-weight:650}
.pf-lg{display:flex;gap:6px 16px;flex-wrap:wrap;padding:6px 18px 10px;font-size:11px;color:var(--ink2)}
.pf-lg i{display:inline-block;width:18px;height:0;vertical-align:middle;margin-right:6px;border-top:2px solid var(--ink)}
.pf-lg i.d{border-top:2px dashed var(--accent)}
.pf-lg i.b{height:8px;border:0;background:var(--accent-soft);border-radius:2px}
.pf-tw{overflow-x:auto;border-top:1px solid var(--line-soft)}
.pf-tbl{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
.pf-tbl th{font-size:10.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--ink3);font-weight:600;
  text-align:right;padding:8px 12px;position:sticky;top:0;background:var(--surface)}
.pf-tbl th:first-child,.pf-tbl td:first-child{text-align:left}
.pf-tbl td{text-align:right;padding:5px 12px;border-top:1px solid var(--line-soft);white-space:nowrap}
.pf-tbl tr.now td{font-weight:700;box-shadow:inset 0 2px 0 var(--accent),inset 0 -2px 0 var(--accent)}
.pf-tbl tr.zc td{border-top:2px solid var(--ink3)}
.pf-legs summary{cursor:pointer;padding:10px 18px;font-size:12px;font-weight:600;color:var(--ink2)}
.pf-flat{padding:14px 18px;font-size:13px;color:var(--ink2)}
.pf-warn{margin:0 18px 10px;padding:8px 12px;border-radius:10px;background:var(--warn-soft);color:var(--warn);font-size:12px}
.pf-seg{display:inline-flex;border:1px solid var(--line);border-radius:9px;overflow:hidden}
.pf-seg button{border:0;background:none;color:var(--ink2);font-size:12px;font-weight:600;padding:6px 11px;cursor:pointer}
.pf-seg button.on{background:var(--accent-soft);color:var(--accent)}
</style>
"""

# Shared SSE client. One EventSource per page; closes while the page is hidden
# (an iPhone in a pocket shouldn't hold a stream open) and falls back to 1-s
# polling if EventSource keeps failing.
TAPE_CLIENT_JS = r"""
<script>
window.Tape=(function(){
var subs=[],stsubs=[],last=null,hist={},es=null,pollT=null,fails=0,state='connecting';
function setState(s){if(s===state)return;state=s;stsubs.forEach(function(f){try{f(s)}catch(e){}})}
function emit(){subs.forEach(function(f){try{f(last,hist)}catch(e){console.error(e)}})}
function push(d){
  last=d;var t=Math.floor(d.t);
  Object.keys(d.scrips||{}).forEach(function(n){
    var f=d.scrips[n].fut;if(!f||f.ltp==null||f.seeded||f.age==null||f.age>5)return;
    var h=hist[n]||(hist[n]=[]);
    if(h.length&&h[h.length-1][0]===t)h[h.length-1][1]=f.ltp;else h.push([t,f.ltp]);
    if(h.length>300)h.shift();
  });
  emit();
}
function poll(){
  clearTimeout(pollT);
  fetch('/api/tape/snapshot.json',{credentials:'same-origin'})
   .then(function(r){if(!r.ok)throw r.status;return r.json()})
   .then(function(d){setState('polling');push(d)})
   .catch(function(){setState('offline')})
   .then(function(){if(!document.hidden)pollT=setTimeout(poll,1000)});
}
function connect(){
  if(es)return;
  if(!window.EventSource){poll();return}
  es=new EventSource('/api/tape/stream');
  es.addEventListener('hist',function(e){try{var h=JSON.parse(e.data);
    Object.keys(h).forEach(function(k){if(!hist[k]||hist[k].length<h[k].length)hist[k]=h[k]})}catch(_){}});
  es.onmessage=function(e){fails=0;setState('live');try{push(JSON.parse(e.data))}catch(_){}};
  es.onerror=function(){
    fails++;setState('reconnecting');
    if(es&&(es.readyState===2||fails>4)){es.close();es=null;poll()}
  };
}
function stop(){if(es){es.close();es=null}clearTimeout(pollT)}
document.addEventListener('visibilitychange',function(){if(document.hidden)stop();else{fails=0;connect()}});
connect();
return{
  on:function(f){subs.push(f);if(last)f(last,hist)},
  onState:function(f){stsubs.push(f);f(state)},
  get last(){return last},hist:hist
};
})();
</script>
"""

# Port of app/payoff.py. Keep the two in step — tests pin the Python side.
PAYOFF_ENGINE_JS = r"""
<script>
window.PF=(function(){
var SPY=31557600;
function erf(x){var s=x<0?-1:1;x=Math.abs(x);var t=1/(1+0.3275911*x);
 var y=1-(((((1.061405429*t-1.453152027)*t)+1.421413741)*t-0.284496736)*t+0.254829592)*t*Math.exp(-x*x);return s*y}
function ncdf(x){return 0.5*(1+erf(x/Math.SQRT2))}
function b76(flag,F,K,t,r,s){
  if(t<=0||s<=0||F<=0||K<=0)return flag==='c'?Math.max(F-K,0):Math.max(K-F,0);
  var sd=s*Math.sqrt(t),d1=(Math.log(F/K)+0.5*sd*sd)/sd,d2=d1-sd,df=Math.exp(-r*t);
  return flag==='c'?df*(F*ncdf(d1)-K*ncdf(d2)):df*(K*ncdf(-d2)-F*ncdf(-d1));
}
function legValue(L,S,S0,tau,div,r){
  var sc=S0?S/S0:1;
  if(L.kind==='FUT')return L.mark*sc;
  return b76(L.kind==='CE'?'c':'p',L.F0*sc,L.K,Math.max(L.t-tau,0),r,Math.max((L.iv||0)+div,0.001));
}
function pnl(b,S,tau,div){tau=tau||0;div=div||0;var v=b.const;
  for(var i=0;i<b.legs.length;i++){var L=b.legs[i];v+=L.units*legValue(L,S,b.S0,tau,div,b.r)}return v}
function greeks(b,S,tau,div){tau=tau||0;div=div||0;var h=S*1e-3,
  u=pnl(b,S+h,tau,div),m=pnl(b,S,tau,div),d=pnl(b,S-h,tau,div),day=86400/SPY;
  return{delta:(u-d)/(2*h),gamma:(u-2*m+d)/(h*h),theta:pnl(b,S,tau+day,div)-m,vega:pnl(b,S,tau,div+0.01)-m,pnl:m}}
function elapsedYears(atIso){var t=Date.parse(atIso);return isNaN(t)?0:Math.max(0,(Date.now()-t)/1000/SPY)}
function inr(v,sign){if(v==null||isNaN(v))return'—';var a=Math.round(Math.abs(v)).toLocaleString('en-IN');
  return(v<0?'−':(sign&&v>0?'+':''))+'₹'+a}
function inrK(v){if(v==null||isNaN(v))return'—';var a=Math.abs(v),s=v<0?'−':'';
  if(a>=1e7)return s+'₹'+(a/1e7).toFixed(2)+'Cr';if(a>=1e5)return s+'₹'+(a/1e5).toFixed(a>=1e6?1:2)+'L';
  if(a>=1e3)return s+'₹'+(a/1e3).toFixed(a>=1e4?0:1)+'k';return s+'₹'+a.toFixed(0)}
function num(v,d){if(v==null||isNaN(v))return'—';return(v<0?'−':'')+Math.abs(v).toLocaleString('en-IN',{minimumFractionDigits:d,maximumFractionDigits:d})}
function decOf(t){var s=String(t||0.05),i=s.indexOf('.');return i<0?0:Math.min(2,s.length-i-1)}
function liveAxis(name,b,snap){
  var r=snap&&snap.scrips&&snap.scrips[name];if(!r)return null;
  if(b.axis_kind==='spot')return r.spot&&r.spot.ltp||null;
  if(r.fut&&r.fut.symbol===b.axis)return r.fut.ltp;
  if(r.next&&r.next.symbol===b.axis)return r.next.ltp;
  return null;
}
function css(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
return{b76:b76,pnl:pnl,greeks:greeks,elapsedYears:elapsedYears,inr:inr,inrK:inrK,num:num,
  decOf:decOf,liveAxis:liveAxis,css:css,SPY:SPY};
})();
</script>
"""


def home_tape_card() -> str:
    """Live Futures card for the Home panel; JS fills the [data-r] hooks."""
    tiles = "".join(
        "<article class='ltt' data-s='{s}' tabindex='0' aria-expanded='false' aria-label='{n} live price'>"
        "<div class='lt-h'><b>{n}</b><span class='lt-m' data-r='mon'></span>"
        "<span class='lt-st' data-r='st'></span><i class='lt-dot' data-r='dot'></i></div>"
        "<div class='lt-pr'><span class='lt-px stale' data-r='px'>&mdash;</span>"
        "<span class='lt-ch lt-n' data-r='ch'></span></div>"
        "<canvas class='lt-sp' data-r='sp' aria-hidden='true'></canvas>"
        "<div class='lt-rg' data-r='rg' title='Day range · shaded ±1σ day move from prev close · orange = VWAP'>"
        "<i class='band'></i><i class='day'></i><i class='cl'></i><i class='vw' hidden></i><i class='px' hidden></i></div>"
        "<div class='lt-ft' data-r='ft'></div>"
        "<div class='lt-bk' data-r='bk' hidden></div>"
        "<div class='lt-hg' data-r='hg' hidden></div>"
        "<div class='lt-x'>"
        "<div class='lt-kv' data-r='kv'></div>"
        "<div data-r='of'></div>"
        "<div class='lt-al'><div style='font-size:11px;font-weight:650;color:var(--ink2);"
        "text-transform:uppercase;letter-spacing:.06em'>Price alerts &middot; Telegram</div>"
        "<div data-r='al'></div>"
        "<form data-r='alf' autocomplete='off'><input type='number' step='any' inputmode='decimal' "
        "placeholder='Alert level' aria-label='Alert level' required>"
        "<button class='btn bn' type='submit'>Add</button></form>"
        "<div class='err' data-r='ale' hidden></div></div>"
        "<a class='lt-lnk' href='/payoff#pf-{s}'>Payoff &amp; P&amp;L table &rarr;</a>"
        "</div></article>".format(s=s, n=escape(LABELS.get(s, s)))
        for s in SCRIPS
    )
    return (
        TAPE_CSS
        + "<div class='card' id='lt-card'><div class='ct'>Live Futures"
        "<a href='/payoff' style='margin-left:10px;text-transform:none;letter-spacing:0;"
        "color:var(--accent);text-decoration:none;font-weight:600'>Payoff &rarr;</a>"
        "<span class='lt-conn' id='lt-conn'>connecting&hellip;</span></div>"
        "<div class='lt-grid' id='lt-grid'>" + tiles + "</div>"
        "<div class='lt-hint'>Tap a tile for roll, IV, order flow and price alerts. "
        "Prices stream from the Kite WebSocket — no REST quota used.</div></div>"
    )


HOME_TAPE_JS = r"""
<script>
(function(){
var grid=document.getElementById('lt-grid');if(!grid)return;
var tiles={},meta=null,books=null,prev={},seenFired={},firstSnap=true,openKey=null;
grid.querySelectorAll('.ltt').forEach(function(el){
  var o={el:el,r:{}};el.querySelectorAll('[data-r]').forEach(function(x){o.r[x.getAttribute('data-r')]=x});
  tiles[el.getAttribute('data-s')]=o;
});
try{openKey=localStorage.getItem('lt-open')}catch(_){}
function setOpen(k){
  Object.keys(tiles).forEach(function(n){var on=n===k;tiles[n].el.classList.toggle('on',on);
    tiles[n].el.setAttribute('aria-expanded',on?'true':'false')});
  openKey=k;try{if(k)localStorage.setItem('lt-open',k);else localStorage.removeItem('lt-open')}catch(_){}
  if(k)renderX(k);
}
grid.addEventListener('click',function(e){
  var el=e.target.closest('.ltt');if(!el)return;var k=el.getAttribute('data-s');
  if(!el.classList.contains('on')){setOpen(k);return}
  if(e.target.closest('.lt-h'))setOpen(null);
});
grid.addEventListener('keydown',function(e){if(e.key!=='Enter')return;var el=e.target.closest('.ltt');
  if(el&&e.target===el)setOpen(el.classList.contains('on')?null:el.getAttribute('data-s'))});
if(openKey&&tiles[openKey])setOpen(openKey);

var connEl=document.getElementById('lt-conn');
Tape.onState(function(s){if(connEl)connEl.textContent=
  s==='live'?'● streaming · 1s':s==='polling'?'polling · 1s':s==='offline'?'offline':'reconnecting…'});

function dec(n){var c=meta&&meta.contracts&&meta.contracts[n];return PF.decOf(c&&c.tick_size)}
function ivOf(n){var b=books&&books.books&&books.books[n];
  if(b&&b.atm_iv)return b.atm_iv;var m=meta&&meta.iv&&meta.iv[n];return m?m.iv:null}
function mon(sym){var m=/(\d{2})([A-Z]{3})FUT$/.exec(sym||'');return m?m[2]:''}

function draw(cv,h,vwap){
  var w=cv.clientWidth,ht=cv.clientHeight;if(!w||!ht)return;var dpr=window.devicePixelRatio||1;
  if(cv.width!==Math.round(w*dpr)){cv.width=Math.round(w*dpr);cv.height=Math.round(ht*dpr)}
  var c=cv.getContext('2d');c.setTransform(dpr,0,0,dpr,0,0);c.clearRect(0,0,w,ht);
  if(!h||h.length<2){c.fillStyle=PF.css('--ink3');c.font='10px -apple-system,sans-serif';
    c.fillText('waiting for ticks',0,ht/2+3);return}
  var t0=h[0][0],t1=h[h.length-1][0],lo=Infinity,hi=-Infinity;
  h.forEach(function(p){lo=Math.min(lo,p[1]);hi=Math.max(hi,p[1])});
  if(vwap&&vwap>lo-(hi-lo)&&vwap<hi+(hi-lo)){lo=Math.min(lo,vwap);hi=Math.max(hi,vwap)}
  if(hi===lo){hi+=1;lo-=1}
  var X=function(t){return(t-t0)/Math.max(1,t1-t0)*(w-4)+2},Y=function(v){return ht-3-(v-lo)/(hi-lo)*(ht-6)};
  if(vwap&&vwap>=lo&&vwap<=hi){c.strokeStyle=PF.css('--warn-b');c.globalAlpha=.6;c.setLineDash([2,3]);c.lineWidth=1;
    c.beginPath();c.moveTo(0,Y(vwap));c.lineTo(w,Y(vwap));c.stroke();c.setLineDash([]);c.globalAlpha=1}
  var up=h[h.length-1][1]>=h[0][1];c.strokeStyle=PF.css(up?'--gain-b':'--loss-b');c.lineWidth=1.6;c.lineJoin='round';
  c.beginPath();h.forEach(function(p,i){var x=X(p[0]),y=Y(p[1]);if(i)c.lineTo(x,y);else c.moveTo(x,y)});c.stroke();
  var lp=h[h.length-1];c.fillStyle=c.strokeStyle;c.beginPath();c.arc(X(lp[0]),Y(lp[1]),2.4,0,7);c.fill();
}

function range(o,f,sig){
  var rg=o.r.rg,band=rg.querySelector('.band'),day=rg.querySelector('.day'),cl=rg.querySelector('.cl'),
      vw=rg.querySelector('.vw'),px=rg.querySelector('.px');
  if(!f||f.ltp==null||f.low==null||f.high==null){px.hidden=true;return}
  var lo=Math.min(f.low,f.ltp),hi=Math.max(f.high,f.ltp);
  if(f.close&&sig){lo=Math.min(lo,f.close-sig);hi=Math.max(hi,f.close+sig)}
  if(f.close){lo=Math.min(lo,f.close);hi=Math.max(hi,f.close)}
  if(hi<=lo)hi=lo+1;var P=function(v){return((v-lo)/(hi-lo)*100).toFixed(2)+'%'};
  if(f.close&&sig){band.style.left=P(f.close-sig);band.style.width=((2*sig)/(hi-lo)*100).toFixed(2)+'%';band.hidden=false}
  else band.hidden=true;
  day.style.left=P(f.low);day.style.width=((f.high-f.low)/(hi-lo)*100).toFixed(2)+'%';
  if(f.close){cl.style.left=P(f.close);cl.hidden=false}else cl.hidden=true;
  if(f.vwap&&f.vwap>=lo&&f.vwap<=hi){vw.style.left=P(f.vwap);vw.hidden=false}else vw.hidden=true;
  px.style.left=P(f.ltp);px.hidden=false;
}

function bookLine(n,snap){
  var o=tiles[n],b=books&&books.books&&books.books[n];
  if(!b||!b.legs||!b.legs.length||!b.S0){o.r.bk.hidden=true;return}
  var S=PF.liveAxis(n,b,snap)||b.S0,tau=PF.elapsedYears(books.at),g=PF.greeks(b,S,tau,0);
  var cls=g.pnl>=0?'lt-g':'lt-l',u=n==='NATURALGAS'?' mmBtu':'';
  o.r.bk.innerHTML="<span class='"+cls+"'><b>Book "+PF.inr(g.pnl,true)+"</b></span>"
   +"<span class='lt-n'>δ "+PF.num(g.delta,Math.abs(g.delta)<10?1:0)+u+"</span>"
   +"<span class='lt-n'>Θ "+PF.inrK(g.theta)+"/d</span>";
  o.r.bk.hidden=false;
}

function hedgeLine(n,F){
  var o=tiles[n],h=meta&&meta.hedge&&meta.hedge[n];if(!h){o.r.hg.hidden=true;return}
  var on=Object.keys(h.engines||{}).filter(function(k){return h.engines[k]}),d=dec(n),html='';
  if(!on.length)html="<span class='lt-n'>hedges off</span>";
  else if(h.up!=null&&F!=null&&h.engines.fmove){
    var du=h.up-F,dd=F-h.down,near=Math.min(du,dd)<0.25*h.trigger;
    html="<span class='"+(near?'lt-w':'lt-n')+"'>F-move ▲"+PF.num(h.up,d)+" ("+PF.num(du,d)+") ▼"
      +PF.num(h.down,d)+" ("+PF.num(dd,d)+")</span>";
  }else html="<span class='lt-n'>"+on.join(' + ')+" on</span>";
  // &#8209; = non-breaking hyphen: keeps the pill on one line in a narrow tile
  if(h.double)html+=" <span class='pill pa'>DOUBLE&#8209;HEDGING</span>";
  o.r.hg.innerHTML=html;o.r.hg.hidden=false;
}

function renderTile(n,snap,hist){
  var o=tiles[n],row=snap.scrips[n]||{},f=row.fut,d=dec(n);
  if(!f||f.ltp==null){o.r.px.textContent='—';o.r.st.textContent=f?'no data':'no contract';return}
  var live=row.open&&!f.seeded&&f.age!=null&&f.age<10,lag=row.open&&!live;
  o.r.dot.className='lt-dot'+(live?' live':lag?' lag':'');
  o.r.st.className='lt-st'+(lag?' lag':'');
  o.r.st.textContent=live?'':lag?(f.age!=null?'no tick '+Math.round(f.age)+'s':'no tick'):'closed';
  o.r.mon.textContent=mon(f.symbol);
  var p=prev[n];o.r.px.textContent=PF.num(f.ltp,d);
  o.r.px.classList.toggle('stale',!live);
  if(p!=null&&f.ltp!==p&&!firstSnap){var cls=f.ltp>p?'up':'dn';o.r.px.classList.remove('up','dn');
    void o.r.px.offsetWidth;o.r.px.classList.add(cls);setTimeout(function(){o.r.px.classList.remove(cls)},350)}
  prev[n]=f.ltp;
  if(f.close){var ch=f.ltp-f.close,pc=ch/f.close*100;
    o.r.ch.className='lt-ch '+(ch>0?'lt-g':ch<0?'lt-l':'lt-n');
    o.r.ch.textContent=(ch>0?'▲ +':ch<0?'▼ −':'')+PF.num(Math.abs(ch),d)+'  '+(pc>=0?'+':'−')+Math.abs(pc).toFixed(2)+'%'}
  var iv=ivOf(n),sig=iv&&f.close?f.close*iv/Math.sqrt(252):null;
  draw(o.r.sp,hist[n],f.vwap);range(o,f,sig);
  var ft=[];
  if(f.bid&&f.ask)ft.push('spr '+PF.num(f.ask-f.bid,d));
  if(f.vwap)ft.push('VWAP '+PF.num(f.vwap,d));
  if(sig&&f.close)ft.push(((f.ltp-f.close)/sig).toFixed(1)+'σ');
  if(row.spot&&row.spot.ltp)ft.push('spot '+PF.num(row.spot.ltp,2));
  o.r.ft.textContent=ft.join(' · ');
  bookLine(n,snap);hedgeLine(n,f.ltp);
  if(openKey===n)renderKV(n,snap);
}

function days(iso){if(!iso)return null;var t=Date.parse(iso+'T23:59:00+05:30');return Math.ceil((t-Date.now())/864e5)}
function dmy(iso){if(!iso)return'—';var d=new Date(iso+'T12:00:00+05:30');
  return d.toLocaleDateString('en-IN',{day:'numeric',month:'short'})}
function renderKV(n,snap){
  var o=tiles[n],row=(snap||Tape.last||{scrips:{}}).scrips[n]||{},f=row.fut||{},nx=row.next,c=(meta&&meta.contracts||{})[n]||{},d=dec(n),h=[];
  var oe=c.opt_expiry,od=days(oe),fe=c.fut_expiry,fd=days(fe);
  h.push('<span>Options expire</span><span>'+dmy(oe)+(od!=null?' &middot; '+od+'d':'')+'</span>');
  h.push('<span>Future</span><span>'+(f.symbol||'—')+(fe?' &middot; exp '+dmy(fe)+' ('+fd+'d)':'')+'</span>');
  if(nx&&nx.ltp&&f.ltp){var bs=nx.ltp-f.ltp;h.push('<span>Roll basis</span><span>'+mon(nx.symbol)+' '
    +(bs>=0?'+':'−')+PF.num(Math.abs(bs),d)+' ('+(bs/f.ltp*100).toFixed(2)+'%)</span>')}
  var iv=ivOf(n);if(iv&&f.ltp){var s1=f.ltp*iv/Math.sqrt(252);
    h.push('<span>ATM IV</span><span>'+(iv*100).toFixed(1)+'% &middot; 1σ day ±'+PF.num(s1,d)+' ('+(iv/Math.sqrt(252)*100).toFixed(2)+'%)</span>')}
  if(f.oi)h.push('<span>Open interest</span><span>'+PF.num(f.oi,0)+'</span>');
  if(f.volume)h.push('<span>Volume</span><span>'+PF.num(f.volume,0)+'</span>');
  var hm=meta&&meta.hedge&&meta.hedge[n];
  if(hm&&hm.anchor!=null)h.push('<span>F-move anchor</span><span>'+PF.num(hm.anchor,d)+' ± '+PF.num(hm.trigger,d)
    +(hm.anchor_date?' &middot; set '+hm.anchor_date:'')+'</span>');
  o.r.kv.innerHTML=h.join('');
  var of=meta&&meta.orderflow&&meta.orderflow[n];
  if(of&&(of.buy+of.sell)>0){var tot=of.buy+of.sell,sh=of.delta/tot,w=Math.min(50,Math.abs(sh)*50*4);
    o.r.of.innerHTML="<div style='font-size:11px;color:var(--ink3);margin-top:8px'>Order flow today &middot; buy−sell <b class='"
      +(of.delta>=0?'lt-g':'lt-l')+"'>"+(of.delta>=0?'+':'−')+PF.num(Math.abs(of.delta),0)+"</b> ("+(of.buy/tot*100).toFixed(0)+"% buy) &middot; last 15m "
      +"<b class='"+(of.recent_delta>=0?'lt-g':'lt-l')+"'>"+(of.recent_delta>=0?'+':'−')+PF.num(Math.abs(of.recent_delta),0)+"</b></div>"
      +"<div class='lt-of'><i class='mid'></i><i style='"+(sh>=0?'left:50%;':'right:50%;')+"width:"+w.toFixed(1)
      +"%;background:var("+(sh>=0?'--gain-b':'--loss-b')+")'></i></div>";
  }else o.r.of.innerHTML='';
}
function renderAlerts(n){
  var o=tiles[n],al=(meta&&meta.alerts||[]).filter(function(a){return a.scrip===n}),d=dec(n);
  al.sort(function(a,b){return(a.fired_at?1:0)-(b.fired_at?1:0)||a.level-b.level});
  o.r.al.innerHTML=al.length?al.map(function(a){
    return"<div class='lt-al-row"+(a.fired_at?' fired':'')+"'>"+(a.direction==='above'?'▲':'▼')+' '+PF.num(a.level,d)
      +(a.fired_at?' · fired '+a.fired_at.slice(11,16)+' @ '+PF.num(a.fired_price,d):'')
      +"<button type='button' data-del='"+a.id+"' aria-label='Remove alert'>✕</button></div>"}).join('')
    :"<div class='lt-al-row lt-n'>none set</div>";
}
function renderX(n){renderKV(n);renderAlerts(n)}

grid.addEventListener('submit',function(e){
  var f=e.target.closest('form[data-r=alf]');if(!f)return;e.preventDefault();
  var n=f.closest('.ltt').getAttribute('data-s'),inp=f.querySelector('input'),err=tiles[n].r.ale;
  fetch('/api/tape/alerts',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({scrip:n,level:parseFloat(inp.value)})})
   .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||'failed';return j})})
   .then(function(){inp.value='';err.hidden=true;loadMeta()})
   .catch(function(m){err.textContent=String(m);err.hidden=false});
});
grid.addEventListener('click',function(e){
  var b=e.target.closest('button[data-del]');if(!b)return;e.stopPropagation();
  fetch('/api/tape/alerts/'+b.getAttribute('data-del')+'/delete',{method:'POST',credentials:'same-origin'})
   .then(loadMeta);
});

function toast(msg){var t=document.createElement('div');t.className='lt-toast';t.textContent=msg;
  document.body.appendChild(t);setTimeout(function(){t.remove()},6000)}

Tape.on(function(snap,hist){
  Object.keys(tiles).forEach(function(n){try{renderTile(n,snap,hist)}catch(e){console.error(e)}});
  (snap.fired||[]).forEach(function(a){if(seenFired[a.id])return;seenFired[a.id]=1;
    if(!firstSnap){toast('🔔 '+a.scrip+' '+(a.direction==='above'?'▲ ':'▼ ')+a.level+' — traded '+a.price);loadMeta()}});
  firstSnap=false;
});

function loadMeta(){return fetch('/api/tape/meta.json',{credentials:'same-origin'})
  .then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(m){meta=m;
    Object.keys(tiles).forEach(function(n){renderAlerts(n)});if(openKey)renderKV(openKey)}).catch(function(){})}
function loadBooks(){return fetch('/api/payoff/books.json',{credentials:'same-origin'})
  .then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(b){books=b}).catch(function(){})}
loadMeta();loadBooks();
setInterval(function(){if(!document.hidden)loadMeta()},30000);
setInterval(function(){if(!document.hidden)loadBooks()},60000);
var rz;window.addEventListener('resize',function(){clearTimeout(rz);rz=setTimeout(function(){
  if(Tape.last)Object.keys(tiles).forEach(function(n){var o=tiles[n],f=(Tape.last.scrips[n]||{}).fut;
    o.r.sp.width=0;draw(o.r.sp,Tape.hist[n],f&&f.vwap)})},150)});
})();
</script>
"""


def payoff_page_body() -> str:
    chips = "".join(
        f"<a class='pf-chip' href='#pf-{s}' data-s='{s}'><b>{escape(LABELS.get(s, s))}</b>"
        f"<span data-r='px'>&mdash;</span><span data-r='pl'></span></a>"
        for s in SCRIPS
    )
    cards = "".join(
        f"<div class='card pf-card' id='pf-{s}' data-s='{s}'>"
        f"<div class='pf-hd'><h2>{escape(LABELS.get(s, s))}</h2><span class='ax' data-r='ax'></span>"
        f"<span class='lp' data-r='lp'>&mdash;</span></div>"
        f"<div data-r='body'><div class='pf-flat'>Loading&hellip;</div></div></div>"
        for s in SCRIPS
    )
    return (
        TAPE_CSS
        + "<div class='pf-top'><h1>Payoff</h1><span class='pill pm' id='pf-mode'>&hellip;</span>"
        "<span class='sp'><span id='pf-at'></span><span id='pf-conn'></span>"
        "<button class='btn bn' id='pf-ref' type='button' style='font-size:12px;padding:6px 12px'>Refresh positions</button>"
        "</span></div>"
        "<div id='pf-err'></div>"
        "<nav class='pf-nav' aria-label='Scrips'>" + chips + "</nav>"
        + cards
        + "<p style='font-size:11px;color:var(--ink3);margin:4px 2px 20px;line-height:1.5'>"
        "Black-76 on each leg&rsquo;s own forward; IVs back-solved from the mid (last print when a side is empty) "
        "and held per strike as the price moves. &ldquo;At expiry&rdquo; is the nearest expiry in the book &mdash; "
        "later legs keep their time value. Live mode reads Kite net positions (hedge legs, futures and manual "
        "trades included) and folds today&rsquo;s realised P&amp;L into the curve. Positions refresh every 60 s; "
        "prices every second.</p>"
    )


PAYOFF_PAGE_JS = r"""
<script>
(function(){
var data=null,cards={},snap=null;
document.querySelectorAll('.pf-card').forEach(function(el){cards[el.getAttribute('data-s')]={el:el,st:{range:3,hrs:0,div:0}}});
var chips={};document.querySelectorAll('.pf-chip').forEach(function(el){chips[el.getAttribute('data-s')]=el});
function q(el,r){return el.querySelector("[data-r='"+r+"']")}
var conn=document.getElementById('pf-conn');
Tape.onState(function(s){conn.textContent=s==='live'?'● live':s==='polling'?'polling':s==='offline'?'offline':'reconnecting…'});

function dec(b){return PF.decOf(b.tick)}
function axisS(n,b){return PF.liveAxis(n,b,snap)||b.S0}
function tauOf(c,b){return PF.elapsedYears(data.at)+c.st.hrs*3600/PF.SPY}
function niceStep(span,n){var r=span/n,p=Math.pow(10,Math.floor(Math.log10(r))),m=r/p;return(m<1.5?1:m<3.5?2:m<7.5?5:10)*p}

function stat(lbl,val,cls){return"<div><small>"+lbl+"</small><b class='"+(cls||'')+"'>"+val+"</b></div>"}

function build(n){
  var c=cards[n],b=data.books[n],body=q(c.el,'body');c.b=b;
  q(c.el,'ax').textContent=b.axis?(b.axis_kind==='spot'?b.axis+' (spot)':b.axis):'';
  if(b.error){body.innerHTML="<div class='pf-warn'>"+b.error+"</div>";return}
  if(!b.legs||!b.legs.length){
    body.innerHTML="<div class='pf-flat'>Flat &mdash; no open positions"+(b.realised?" &middot; realised today <b class='"
      +(b.realised>=0?'lt-g':'lt-l')+"'>"+PF.inr(b.realised,true)+"</b>":"")+"</div>";return}
  var maxH=Math.max(0,Math.floor((b.nearest_t||0)*PF.SPY/3600));
  c.st.hrs=Math.min(c.st.hrs,maxH);
  var warn=[];
  if(b.skipped&&b.skipped.length)warn.push('Not priced (frozen at entry): '+b.skipped.map(function(s){return s.sym+' — '+s.why}).join(', '));
  var fb=b.legs.filter(function(L){return L.iv_src==='fallback'}).map(function(L){return L.sym});
  if(fb.length)warn.push('IV did not solve for '+fb.join(', ')+' — priced at ATM IV');
  body.innerHTML=(warn.length?"<div class='pf-warn'>"+warn.join('<br>')+"</div>":"")
   +"<div class='pf-stats' data-r='stats'></div>"
   +"<div class='pf-ctl'>"
   +"<span class='pf-seg' role='group' aria-label='Chart range'>"+[3,6,10].map(function(r){
      return"<button type='button' data-range='"+r+"'"+(r===c.st.range?" class='on'":"")+">±"+r+"%</button>"}).join('')+"</span>"
   +"<label><span>Target date <em data-r='tlbl'></em></span><input type='range' data-r='tsl' min='0' max='"+maxH+"' step='1' value='"+c.st.hrs+"'"+(maxH?'':' disabled')+"></label>"
   +"<label><span>IV shift <em data-r='vlbl'></em></span><input type='range' data-r='vsl' min='-15' max='15' step='0.5' value='"+(c.st.div*100)+"'></label>"
   +"<button class='btn bn' type='button' data-r='rst' style='font-size:12px;padding:6px 10px'>Reset</button>"
   +"</div>"
   +"<div class='pf-cw'><canvas data-r='cv' role='img' aria-label='Payoff chart'></canvas><div class='pf-tip' data-r='tip'></div></div>"
   +"<div class='pf-lg'><span><i></i>At expiry ("+(b.nearest_expiry||'')+")</span><span><i class='d'></i><span data-r='tgl'>Target date</span></span>"
   +"<span><i class='b'></i>±1σ to expiry</span><span>│ current price</span></div>"
   +"<div class='pf-tw'><table class='pf-tbl'><thead><tr><th>Move</th><th>Price</th><th data-r='th'>P&amp;L today</th>"
   +"<th>P&amp;L at expiry</th><th>vs now</th><th>Net δ</th></tr></thead><tbody data-r='tb'></tbody></table></div>"
   +"<details class='pf-legs'><summary>"+b.legs.length+" legs</summary><div class='pf-tw'><table class='pf-tbl'><thead><tr>"
   +"<th>Leg</th><th>Qty</th><th>Avg</th><th>Mark</th><th>IV</th><th>P&amp;L</th></tr></thead><tbody>"
   +b.legs.map(function(L){var pl=L.units*(L.mark-L.avg);return"<tr><td>"+L.sym+"</td><td>"+(L.qty>0?'+':'')+L.qty
     +"</td><td>"+PF.num(L.avg,2)+"</td><td>"+PF.num(L.mark,2)+(L.mark_src==='ltp'?'*':'')+"</td><td>"
     +(L.iv!=null&&L.kind!=='FUT'?(L.iv*100).toFixed(1)+'%'+(L.iv_src==='fallback'?'†':''):'—')+"</td><td class='"+(pl>=0?'lt-g':'lt-l')+"'>"+PF.inr(pl,true)+"</td></tr>"}).join('')
   +"</tbody></table></div><div style='font-size:10.5px;color:var(--ink3);padding:6px 18px 12px'>* last print (no two-sided quote) &middot; † ATM IV fallback</div></details>";
  c.r={};body.querySelectorAll('[data-r]').forEach(function(x){c.r[x.getAttribute('data-r')]=x});
  body.querySelectorAll('[data-range]').forEach(function(btn){btn.addEventListener('click',function(){
    c.st.range=+btn.getAttribute('data-range');body.querySelectorAll('[data-range]').forEach(function(x){x.classList.toggle('on',x===btn)});render(n)})});
  c.r.tsl.addEventListener('input',function(){c.st.hrs=+c.r.tsl.value;render(n)});
  c.r.vsl.addEventListener('input',function(){c.st.div=+c.r.vsl.value/100;render(n)});
  c.r.rst.addEventListener('click',function(){c.st.hrs=0;c.st.div=0;c.r.tsl.value=0;c.r.vsl.value=0;render(n)});
  var cv=c.r.cv;
  cv.addEventListener('pointermove',function(e){c.hover=e.clientX-cv.getBoundingClientRect().left;drawChart(n)});
  cv.addEventListener('pointerdown',function(e){c.hover=e.clientX-cv.getBoundingClientRect().left;drawChart(n)});
  cv.addEventListener('pointerleave',function(){c.hover=null;drawChart(n)});
}

function render(n){
  var c=cards[n],b=c.b;if(!b||!b.legs||!b.legs.length||!c.r)return;
  var S=axisS(n,b),tau=tauOf(c,b),div=c.st.div,d=dec(b);
  var tgt=new Date(Date.now()+c.st.hrs*3600e3);
  c.r.tlbl.textContent=c.st.hrs?('+'+Math.floor(c.st.hrs/24)+'d '+(c.st.hrs%24)+'h · '+tgt.toLocaleString('en-IN',{weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})):'Now';
  c.r.vlbl.textContent=(div>=0?'+':'−')+Math.abs(div*100).toFixed(1)+' vol pts';
  c.r.tgl.textContent=c.st.hrs?'Target date':'Today (T+0)';
  c.r.th.innerHTML=c.st.hrs?'P&amp;L at target':'P&amp;L today';
  // stats
  var g=PF.greeks(b,S,tau,div),pnlNow=g.pnl,exT=b.nearest_t||0;
  var R=c.st.range/100,N=240,xs=[],ye=[],yt=[];
  for(var i=0;i<=N;i++){var x=b.S0*(1-R+2*R*i/N);xs.push(x);ye.push(PF.pnl(b,x,exT,div));yt.push(PF.pnl(b,x,tau,div))}
  var mx=Math.max.apply(null,ye),mn=Math.min.apply(null,ye);
  var be=[];for(i=1;i<=N;i++){if((ye[i-1]<0)!==(ye[i]<0)){var f=ye[i-1]/(ye[i-1]-ye[i]);be.push(xs[i-1]+f*(xs[i]-xs[i-1]))}}
  c.cache={xs:xs,ye:ye,yt:yt,S:S,be:be};
  var cls=function(v){return v>=0?'lt-g':'lt-l'},u=b.exchange==='NFO'?' u':'';
  c.r.stats.innerHTML=
     stat(c.st.hrs?'P&amp;L at target':'P&amp;L now',PF.inr(pnlNow,true),cls(pnlNow))
    +(b.pnl_kite!=null?stat('Kite P&amp;L',PF.inr(b.pnl_kite,true),cls(b.pnl_kite)):'')
    +stat('Net δ',PF.num(g.delta,Math.abs(g.delta)<10?2:0))
    +stat('δ per 1% move',PF.num(g.gamma*S*0.01,Math.abs(g.gamma*S*0.01)<10?2:0))
    +stat('Θ / day',PF.inr(g.theta,true),cls(g.theta))
    +stat('Vega / vol pt',PF.inr(g.vega,true),cls(g.vega))
    +stat('ATM IV',b.atm_iv?(b.atm_iv*100).toFixed(1)+'%':'—')
    +stat('Max profit ±'+c.st.range+'%',PF.inrK(mx),cls(mx))
    +stat('Max loss ±'+c.st.range+'%',PF.inrK(mn),cls(mn))
    +stat('Breakevens',be.length?be.map(function(v){return PF.num(v,d)}).join(' · '):'none in range');
  // table — centred on the live price
  var rows=[],now=PF.pnl(b,S,tau,div),step=data.step||0.0025,K=data.steps||12,prevSign=null,html='';
  for(var k=-K;k<=K;k++){var x2=S*(1+k*step),p=PF.pnl(b,x2,tau,div),h=x2*1e-3;
    rows.push({k:k,x:x2,p:p,pe:PF.pnl(b,x2,exT,div),dl:(PF.pnl(b,x2+h,tau,div)-PF.pnl(b,x2-h,tau,div))/(2*h)})}
  var amax=Math.max.apply(null,rows.map(function(r){return Math.abs(r.p)}))||1;
  rows.forEach(function(r){var sg=r.p>=0,zc=prevSign!==null&&sg!==prevSign;prevSign=sg;
    var a=Math.round(Math.min(1,Math.abs(r.p)/amax)*28);
    var bg='background:color-mix(in srgb,var('+(sg?'--gain-b':'--loss-b')+') '+a+'%,transparent)';
    html+="<tr class='"+(r.k===0?'now ':'')+(zc?'zc':'')+"'><td>"+(r.k>0?'+':r.k<0?'−':'')+Math.abs(r.k*step*100).toFixed(2)+"%</td>"
      +"<td>"+PF.num(r.x,d)+"</td><td style='"+bg+"' class='"+cls(r.p)+"'>"+PF.inr(r.p,true)+"</td>"
      +"<td class='"+cls(r.pe)+"'>"+PF.inr(r.pe,true)+"</td><td class='"+cls(r.p-now)+"'>"+PF.inr(r.p-now,true)+"</td>"
      +"<td>"+PF.num(r.dl,Math.abs(r.dl)<10?2:0)+"</td></tr>"});
  c.r.tb.innerHTML=html;
  drawChart(n);
}

function drawChart(n){
  var c=cards[n],b=c.b,cv=c.r&&c.r.cv,ch=c.cache;if(!cv||!ch)return;
  var w=cv.clientWidth,h=cv.clientHeight;if(!w||!h)return;var dpr=window.devicePixelRatio||1;
  if(cv.width!==Math.round(w*dpr)||cv.height!==Math.round(h*dpr)){cv.width=Math.round(w*dpr);cv.height=Math.round(h*dpr)}
  var g=cv.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,w,h);
  var L=52,Rr=10,T=16,B=26,pw=w-L-Rr,ph=h-T-B,xs=ch.xs,ye=ch.ye,yt=ch.yt,d=dec(b);
  var lo=Math.min(0,Math.min.apply(null,ye),Math.min.apply(null,yt)),hi=Math.max(0,Math.max.apply(null,ye),Math.max.apply(null,yt));
  var pad=(hi-lo)*0.08||1;lo-=pad;hi+=pad;
  var x0=xs[0],x1=xs[xs.length-1],X=function(v){return L+(v-x0)/(x1-x0)*pw},Y=function(v){return T+(hi-v)/(hi-lo)*ph};
  var ink=PF.css('--ink'),ink2=PF.css('--ink2'),ink3=PF.css('--ink3'),line=PF.css('--line'),acc=PF.css('--accent');
  g.font='10.5px -apple-system,BlinkMacSystemFont,sans-serif';g.textBaseline='middle';
  // ±1σ band to expiry (behind everything)
  if(b.atm_iv&&b.nearest_t){var sd=b.atm_iv*Math.sqrt(b.nearest_t),a=b.S0*Math.exp(-sd),z=b.S0*Math.exp(sd);
    g.fillStyle=PF.css('--accent-soft');var xa=Math.max(L,X(a)),xz=Math.min(L+pw,X(z));if(xz>xa)g.fillRect(xa,T,xz-xa,ph);
    g.fillStyle=ink3;g.textAlign='center';if(X(a)>L+12)g.fillText('−1σ',X(a),T-7);if(X(z)<L+pw-12)g.fillText('+1σ',X(z),T-7)}
  // y grid
  var ys=niceStep(hi-lo,4);g.strokeStyle=line;g.lineWidth=1;g.textAlign='right';g.fillStyle=ink3;
  for(var v=Math.ceil(lo/ys)*ys;v<=hi;v+=ys){var y=Math.round(Y(v))+.5;g.beginPath();g.moveTo(L,y);g.lineTo(L+pw,y);g.stroke();g.fillText(PF.inrK(v),L-6,y)}
  // x labels at % steps
  var R=c.st.range,xstep=R<=3?1:R<=6?2:5,lw=g.measureText(PF.num(b.S0*1.1,b.S0>1000?0:1)).width+14;
  while(xstep<R&&pw/(2*R/xstep)<lw)xstep*=2;
  var ticks=[0];for(var p=xstep;p<=R+1e-9;p+=xstep)ticks.push(p,-p);
  g.textAlign='center';g.textBaseline='top';
  ticks.forEach(function(p){var xv=b.S0*(1+p/100),xx=X(xv);g.fillStyle=ink3;
    g.fillText(PF.num(xv,b.S0>1000?0:1),xx,T+ph+4);g.fillText((p>0?'+':p<0?'−':'')+Math.abs(p)+'%',xx,T+ph+15)});
  g.textBaseline='middle';
  // fills: expiry curve vs zero
  var y0=Y(0);
  function area(clipTop){g.save();g.beginPath();if(clipTop)g.rect(L,T,pw,y0-T);else g.rect(L,y0,pw,T+ph-y0);g.clip();
    g.beginPath();g.moveTo(X(xs[0]),y0);for(var i=0;i<xs.length;i++)g.lineTo(X(xs[i]),Y(ye[i]));g.lineTo(X(xs[xs.length-1]),y0);g.closePath();
    g.fillStyle=PF.css(clipTop?'--gain-soft':'--loss-soft');g.fill();g.restore()}
  area(true);area(false);
  g.strokeStyle=ink2;g.lineWidth=1;g.beginPath();g.moveTo(L,Math.round(y0)+.5);g.lineTo(L+pw,Math.round(y0)+.5);g.stroke();
  // curves
  function curve(arr,col,dash){g.strokeStyle=col;g.lineWidth=2;g.setLineDash(dash||[]);g.lineJoin='round';g.beginPath();
    for(var i=0;i<xs.length;i++){var px=X(xs[i]),py=Y(arr[i]);if(i)g.lineTo(px,py);else g.moveTo(px,py)}g.stroke();g.setLineDash([])}
  curve(ye,ink);curve(yt,acc,[6,4]);
  // breakevens
  ch.be.forEach(function(v){var bx=X(v);g.fillStyle=PF.css('--surface');g.strokeStyle=ink;g.lineWidth=2;g.beginPath();g.arc(bx,y0,4,0,7);g.fill();g.stroke();
    g.fillStyle=ink2;g.textAlign='center';g.fillText(PF.num(v,d),bx,y0+(y0>T+ph-20?-12:12))});
  // current price
  var S=ch.S;if(S>=x0&&S<=x1){var sx=Math.round(X(S))+.5;g.strokeStyle=ink;g.setLineDash([3,3]);g.lineWidth=1;g.beginPath();g.moveTo(sx,T);g.lineTo(sx,T+ph);g.stroke();g.setLineDash([]);
    var pn=PF.pnl(b,S,tauOf(c,b),c.st.div);g.fillStyle=acc;g.beginPath();g.arc(sx,Y(pn),4.5,0,7);g.fill();
    g.strokeStyle=PF.css('--surface');g.lineWidth=2;g.stroke();
    var lbl=PF.num(S,d),tw=g.measureText(lbl).width+10,lx=Math.min(Math.max(sx-tw/2,L),L+pw-tw);
    g.fillStyle=ink;g.beginPath();if(g.roundRect)g.roundRect(lx,T-1,tw,15,4);else g.rect(lx,T-1,tw,15);g.fill();
    g.fillStyle=PF.css('--surface');g.textAlign='center';g.fillText(lbl,lx+tw/2,T+6.5)}
  // hover
  var tip=c.r.tip;
  if(c.hover!=null&&c.hover>=L&&c.hover<=L+pw){var i=Math.round((c.hover-L)/pw*(xs.length-1)),hx=X(xs[i]);
    g.strokeStyle=ink3;g.lineWidth=1;g.beginPath();g.moveTo(Math.round(hx)+.5,T);g.lineTo(Math.round(hx)+.5,T+ph);g.stroke();
    [[ye[i],ink],[yt[i],acc]].forEach(function(pt){g.fillStyle=pt[1];g.beginPath();g.arc(hx,Y(pt[0]),4,0,7);g.fill();
      g.strokeStyle=PF.css('--surface');g.lineWidth=2;g.stroke()});
    var pc=(xs[i]/S-1)*100;
    tip.innerHTML="<b>"+PF.num(xs[i],d)+"</b> <span style='color:var(--ink3)'>("+(pc>=0?'+':'−')+Math.abs(pc).toFixed(2)+"%)</span><br>"
      +(c.st.hrs?'Target':'Today')+" <b class='"+(yt[i]>=0?'lt-g':'lt-l')+"'>"+PF.inr(yt[i],true)+"</b><br>"
      +"Expiry <b class='"+(ye[i]>=0?'lt-g':'lt-l')+"'>"+PF.inr(ye[i],true)+"</b>";
    tip.style.display='block';var tw2=tip.offsetWidth;var left=hx+12+tw2>w?hx-12-tw2:hx+12;
    tip.style.left=left+10+'px';tip.style.top='18px';
  }else tip.style.display='none';
}

function chipsUpdate(){
  if(!data)return;Object.keys(chips).forEach(function(n){var b=data.books[n],el=chips[n],r=snap&&snap.scrips[n],f=r&&r.fut;
    q(el,'px').textContent=f&&f.ltp!=null?PF.num(f.ltp,b?dec(b):2):'—';
    var pl=q(el,'pl');if(b&&b.legs&&b.legs.length&&b.S0){var v=PF.pnl(b,axisS(n,b),PF.elapsedYears(data.at),0);
      pl.textContent='Book '+PF.inr(v,true);pl.className=v>=0?'lt-g':'lt-l'}else{pl.textContent='flat';pl.className=''}
    var c=cards[n];if(c){var lp=q(c.el,'lp');var S=b&&b.legs&&b.legs.length?axisS(n,b):(b&&b.axis_kind==='spot'?(r&&r.spot&&r.spot.ltp):(f&&f.ltp));
      lp.textContent=S!=null?PF.num(S,b?dec(b):2):'—'}
  })}

function load(force){
  fetch('/api/payoff/books.json'+(force?'?force=1':''),{credentials:'same-origin'})
   .then(function(r){if(r.status===503)throw'No Kite session — log in to see live positions';if(!r.ok)throw'Positions unavailable (HTTP '+r.status+')';return r.json()})
   .then(function(d){data=d;document.getElementById('pf-err').innerHTML='';
     var m=document.getElementById('pf-mode');m.textContent=d.mode==='paper'?'PAPER':'LIVE';m.className='pill '+(d.mode==='paper'?'pa':'pg');
     document.getElementById('pf-at').textContent='positions '+new Date(d.at).toLocaleTimeString('en-IN',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
     Object.keys(cards).forEach(function(n){try{
       // Rebuild the card only when the book's shape changed — a rebuild
       // would reset a slider mid-drag; otherwise just swap the numbers in.
       var b=d.books[n],sig=b?JSON.stringify([b.error,b.realised,(b.legs||[]).map(function(L){return L.sym+L.qty}),(b.skipped||[]).length,b.nearest_expiry]):'';
       if(sig!==cards[n].sig){cards[n].sig=sig;build(n)}else cards[n].b=b;
       render(n)}catch(e){console.error(e)}});chipsUpdate()})
   .catch(function(m){document.getElementById('pf-err').innerHTML="<div class='pf-warn' style='margin:0 0 14px'>"+m+"</div>"});
}
document.getElementById('pf-ref').addEventListener('click',function(){load(true)});
Tape.on(function(s){snap=s;if(!data)return;chipsUpdate();Object.keys(cards).forEach(function(n){try{render(n)}catch(e){console.error(e)}})});
load(false);setInterval(function(){if(!document.hidden)load(false)},60000);
var rz;window.addEventListener('resize',function(){clearTimeout(rz);rz=setTimeout(function(){Object.keys(cards).forEach(drawChart)},120)});
if(window.matchMedia)window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',function(){Object.keys(cards).forEach(drawChart)});
})();
</script>
"""
