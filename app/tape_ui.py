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
.lt-day{margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500;color:var(--ink2);font-size:11.5px;font-variant-numeric:tabular-nums}
.lt-day+.lt-conn{margin-left:10px}
.lt-conn{margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500;color:var(--ink3);font-size:11px}

/* ── /payoff ── */
:root{--whatif:#8944AB}
@media (prefers-color-scheme:dark){:root{--whatif:#BF5AF2}}
.pf-status{display:flex;flex-wrap:wrap;gap:6px;padding:2px 18px 12px}
.pf-chipx{font-size:11.5px;font-weight:600;padding:4px 9px;border-radius:100px;background:var(--line-soft);
  color:var(--ink2);white-space:nowrap;font-variant-numeric:tabular-nums}
.pf-chipx.w{background:var(--warn-soft);color:var(--warn)}
.pf-chipx.b{background:var(--loss-soft);color:var(--loss)}
.pf-chipx.g{background:var(--gain-soft);color:var(--gain)}
.pf-sec{border-top:1px solid var(--line-soft)}
.pf-sec>summary{cursor:pointer;padding:11px 18px;font-size:12px;font-weight:650;color:var(--ink2);
  text-transform:uppercase;letter-spacing:.06em;list-style:none}
.pf-sec>summary::-webkit-details-marker{display:none}
.pf-sec>summary::before{content:'▸ ';color:var(--ink3)}
.pf-sec[open]>summary::before{content:'▾ '}
.pf-pad{padding:0 18px 14px;font-size:12.5px}
.pf-note{font-size:11px;color:var(--ink3);margin-top:6px;line-height:1.45}
.pf-tbl td.nt{text-align:left;font-size:11px;white-space:normal;min-width:140px}
.pf-tbl td.nt.w{color:var(--warn)}.pf-tbl td.nt.b{color:var(--loss)}
.pf-tbl td.wi{color:var(--whatif);font-weight:600}
.pf-tag{font-size:9.5px;font-weight:700;padding:1px 6px;border-radius:100px;background:var(--loss-soft);color:var(--loss);margin-left:6px}
.pf-wf{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end}
.pf-wf label{display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--ink3)}
.pf-wf select,.pf-wf input{font-size:16px;padding:6px 8px;border-radius:9px;border:1px solid var(--line);
  background:var(--surface);color:var(--ink);max-width:100%}
.pf-wf input[type=number]{width:72px}
.pf-wl{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}
.pf-wl span{font-size:12px;padding:4px 6px 4px 10px;border-radius:100px;border:1px solid var(--whatif);color:var(--whatif);font-weight:600}
.pf-wl button{background:none;border:0;color:inherit;cursor:pointer;font-size:13px;padding:0 4px}
.pf-cmp{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums;margin-top:6px}
.pf-cmp td,.pf-cmp th{padding:5px 8px;border-top:1px solid var(--line-soft);text-align:right}
.pf-cmp td:first-child,.pf-cmp th:first-child{text-align:left;color:var(--ink3)}
.pf-cmp th{font-size:10.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--ink3);font-weight:600}
.pf-cmp th.wi{color:var(--whatif)}
.pf-lg i.w{border-top:2px solid var(--whatif)}
.pf-lg i.h{border-top:2px dashed var(--warn-b)}
.pf-lg i.s{border-top:2px dashed var(--loss-b)}
.pf-ev{display:flex;gap:10px;align-items:center;padding:7px 0;border-top:1px solid var(--line-soft);font-size:12.5px}
.pf-ev:first-child{border-top:0}
.pf-ev b{font-weight:650}.pf-ev .tm{color:var(--ink3);font-variant-numeric:tabular-nums;min-width:120px}
.pf-ev button{margin-left:auto;background:none;border:0;color:var(--ink3);cursor:pointer;font-size:14px}
.lt-ev{font-size:10.5px;margin-top:3px;color:var(--ink2)}
.lt-ev.w{color:var(--warn);font-weight:600}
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
.pf-lab{display:flex;flex-direction:column;gap:6px;flex:1;min-width:200px}
.pf-lab label{min-width:0}
.pf-steps{display:flex;gap:6px;flex-wrap:wrap}
.pf-steps button{border:1px solid var(--line);background:var(--surface);color:var(--ink2);font-size:12px;font-weight:600;
  padding:5px 10px;border-radius:8px;cursor:pointer;font-variant-numeric:tabular-nums}
.pf-steps button:disabled{opacity:.4;cursor:default}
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
function inr(v,sign){if(v==null||isNaN(v))return'—';var r=Math.round(Math.abs(v)),a=r.toLocaleString('en-IN');
  return(r&&v<0?'−':(sign&&r&&v>0?'+':''))+'₹'+a}
function inrK(v){if(v==null||isNaN(v))return'—';var a=Math.abs(v),s=v<0&&a>=0.5?'−':'';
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
return{b76:b76,legValue:legValue,ncdf:ncdf,pnl:pnl,greeks:greeks,elapsedYears:elapsedYears,inr:inr,inrK:inrK,num:num,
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
        "<div class='lt-ev' data-r='ev' hidden></div>"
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
        "<span class='lt-day' id='lt-day' hidden></span>"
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

// Day M2M = live book P&L − (Kite pnl − Kite m2m); that bracket is fixed by the
// entry vs previous-close reference prices, so it holds while the price moves.
function dayM2M(n,snap){
  var b=books&&books.books&&books.books[n];if(!b||b.day_offset==null)return null;
  if(!b.legs||!b.legs.length||!b.S0)return b.m2m_kite;            // closed out today
  var S=PF.liveAxis(n,b,snap)||b.S0;return PF.pnl(b,S,PF.elapsedYears(books.at),0)-b.day_offset;
}
function bookLine(n,snap){
  var o=tiles[n],b=books&&books.books&&books.books[n],day=dayM2M(n,snap);
  var dayHtml=day!=null?"<span class='"+(day>=0?'lt-g':'lt-l')+"'>Day "+PF.inr(day,true)+"</span>":"";
  if(!b||!b.legs||!b.legs.length||!b.S0){
    if(day!=null&&Math.abs(day)>=1){o.r.bk.innerHTML=dayHtml+"<span class='lt-n'>closed today</span>";o.r.bk.hidden=false}
    else o.r.bk.hidden=true;
    return}
  var S=PF.liveAxis(n,b,snap)||b.S0,tau=PF.elapsedYears(books.at),g=PF.greeks(b,S,tau,0);
  var cls=g.pnl>=0?'lt-g':'lt-l',u=n==='NATURALGAS'?' mmBtu':'';
  o.r.bk.innerHTML="<span class='"+cls+"'><b>Book "+PF.inr(g.pnl,true)+"</b></span>"+dayHtml
   +"<span class='lt-n'>δ "+PF.num(g.delta,Math.abs(g.delta)<10?1:0)+u+"</span>"
   +"<span class='lt-n'>Θ "+PF.inrK(g.theta)+"/d</span>";
  o.r.bk.hidden=false;
}
function dayTotal(snap){
  var el=document.getElementById('lt-day');if(!el)return;
  if(!books||books.others_m2m==null){el.hidden=true;return}
  var t=books.others_m2m;Object.keys(tiles).forEach(function(n){var d=dayM2M(n,snap);if(d!=null)t+=d});
  el.innerHTML="Today, all positions <b class='"+(t>=0?'lt-g':'lt-l')+"'>"+PF.inr(t,true)+"</b>";el.hidden=false;
}

function hedgeLine(n,F){
  var o=tiles[n],h=meta&&meta.hedge&&meta.hedge[n];if(!h){o.r.hg.hidden=true;return}
  var on=Object.keys(h.engines||{}).filter(function(k){return h.engines[k]}),d=dec(n),html='';
  if(!on.length)html="<span class='lt-n'>hedges off</span>";
  else if(h.up!=null&&F!=null&&h.engines.fmove){
    var du=h.up-F,dd=F-h.down,near=Math.min(du,dd)<0.25*h.trigger;
    if(du<0||dd<0)html="<span class='lt-w'>past F-move "+(du<0?'▲':'▼')+" by "+PF.num(-Math.min(du,dd),d)+"</span>";
    else html="<span class='"+(near?'lt-w':'lt-n')+"'>F-move ▲"+PF.num(h.up,d)+" ("+PF.num(du,d)+") ▼"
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
  bookLine(n,snap);hedgeLine(n,f.ltp);eventLine(n);
  if(openKey===n)renderKV(n,snap);
}

function eventLine(n){
  var o=tiles[n],evs=meta&&meta.events&&meta.events[n],e=null;
  if(evs)e=evs.find(function(x){return x.in_min>=-30&&x.in_min<=24*60&&(x.kind!=='pattern'||x.in_min<=180)});
  if(!e){o.r.ev.hidden=true;return}
  var at=new Date(e.at).toLocaleTimeString('en-IN',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit'}),m=e.in_min;
  o.r.ev.textContent='⏱ '+e.title+' '+at+' · '+(m<0?Math.abs(m)+'m ago':m<60?'in '+m+'m':'in '+Math.floor(m/60)+'h '+(m%60)+'m');
  o.r.ev.className='lt-ev'+(m<=120?' w':'');o.r.ev.hidden=false;
}
function days(iso){if(!iso)return null;var t=Date.parse(iso+'T23:59:00+05:30');return Math.ceil((t-Date.now())/864e5)}
function dmy(iso){if(!iso)return'—';var d=new Date(iso+'T12:00:00+05:30');
  return d.toLocaleDateString('en-IN',{timeZone:'Asia/Kolkata',day:'numeric',month:'short'})}
function renderKV(n,snap){
  var o=tiles[n],row=(snap||Tape.last||{scrips:{}}).scrips[n]||{},f=row.fut||{},nx=row.next,c=(meta&&meta.contracts||{})[n]||{},d=dec(n),h=[];
  var oe=c.opt_expiry,od=days(oe),fe=c.fut_expiry,fd=days(fe);
  h.push('<span>Options expire</span><span>'+dmy(oe)+(od!=null?' &middot; '+od+'d':'')+'</span>');
  h.push('<span>Future</span><span>'+(f.symbol||'—')+(fe?' &middot; exp '+dmy(fe)+' ('+fd+'d)':'')+'</span>');
  if(nx&&nx.ltp&&f.ltp){var bs=nx.ltp-f.ltp;h.push('<span>Roll basis</span><span>'+mon(nx.symbol)+' '
    +(bs>=0?'+':'−')+PF.num(Math.abs(bs),d)+' ('+(bs/f.ltp*100).toFixed(2)+'%)</span>')}
  var iv=ivOf(n);if(iv&&f.ltp){var s1=f.ltp*iv/Math.sqrt(252);
    h.push('<span>ATM IV</span><span>'+(iv*100).toFixed(1)+'% &middot; 1σ day ±'+PF.num(s1,d)+' ('+(iv/Math.sqrt(252)*100).toFixed(2)+'%)</span>');
    // F × IV × √(years to the option expiry) — calendar time, the basis the IV was solved on
    var te=oe?Math.max(0,(Date.parse(oe+'T23:30:00+05:30')-Date.now())/1000/PF.SPY):0;
    if(te>0){var em=f.ltp*iv*Math.sqrt(te);h.push('<span>Expected move to expiry</span><span>±'+PF.num(em,d)+' ('+(iv*Math.sqrt(te)*100).toFixed(1)+'%) &middot; '
      +PF.num(f.ltp-em,d)+'–'+PF.num(f.ltp+em,d)+'</span>')}}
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
  dayTotal(snap);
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


def payoff_page_body(band_pct: float = 5.0) -> str:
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
        + f"<span id='pf-cfg' data-band='{band_pct:g}' hidden></span>"
        + "<div class='pf-top'><h1>Payoff</h1><span class='pill pm' id='pf-mode'>&hellip;</span>"
        "<span class='sp'><span id='pf-at'></span><span id='pf-conn'></span>"
        "<button class='btn bn' id='pf-ref' type='button' style='font-size:12px;padding:6px 12px'>Refresh positions</button>"
        "</span></div>"
        "<div id='pf-err'></div>"
        "<div class='card' id='pf-jobs' hidden><div class='ct'>Fair-price orders</div>"
        "<div class='pf-pad' style='padding-top:6px' data-r='list'></div></div>"
        "<nav class='pf-nav' aria-label='Scrips'>" + chips + "</nav>"
        + cards
        + "<div class='card' id='pf-events'><div class='ct'>Market events &middot; next 72 h</div>"
        "<div class='pf-pad' style='padding-top:8px'><div data-r='list'></div>"
        "<form data-r='form' class='pf-wf' style='margin-top:10px' autocomplete='off'>"
        "<label style='flex:1;min-width:150px'>Event<input name='title' required maxlength='60' placeholder='e.g. US CPI, FOMC, RBI policy' style='width:100%'></label>"
        "<label>When (IST)<input name='at' type='datetime-local' required></label>"
        "<label>Scrip<select><option value=''>All scrips</option>"
        + "".join(f"<option value='{s}'>{escape(LABELS.get(s, s))}</option>" for s in SCRIPS)
        + "</select></label><button class='btn bn' type='submit'>Add</button></form>"
        "<div class='err' data-r='err' hidden style='font-size:11px;color:var(--loss);margin-top:4px'></div>"
        "<div class='pf-note'>EIA storage / inventories are added automatically at their usual US time "
        "(holiday weeks shift them). Add one-off releases here &mdash; they show on the tiles and in each card&rsquo;s status line.</div>"
        "</div></div>"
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
var data=null,meta=null,cards={},snap=null,SPY=PF.SPY,DAY=86400/SPY;
document.querySelectorAll('.pf-card').forEach(function(el){
  cards[el.getAttribute('data-s')]={el:el,st:{range:3,hrs:0,div:0,wi:[],side:'SELL'},oddsAt:0,odds:null}});
var chips={};document.querySelectorAll('.pf-chip').forEach(function(el){chips[el.getAttribute('data-s')]=el});
function q(el,r){return el.querySelector("[data-r='"+r+"']")}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return'&#'+c.charCodeAt(0)+';'})}
var conn=document.getElementById('pf-conn');
Tape.onState(function(s){conn.textContent=s==='live'?'● live':s==='polling'?'polling':s==='offline'?'offline':'reconnecting…'});

function dec(b){return PF.decOf(b.tick)}
// Next session open in IST (MCX 09:00, NSE 09:15), weekdays only — exchange holidays aren't modelled.
function nextOpen(exch){
  var hh=9,mm=exch==='NFO'?15:0,ist=new Date(Date.now()+330*60e3),
      d=new Date(Date.UTC(ist.getUTCFullYear(),ist.getUTCMonth(),ist.getUTCDate(),hh,mm)-330*60e3);
  if(d.getTime()<=Date.now())d=new Date(d.getTime()+864e5);
  while(true){var wd=new Date(d.getTime()+330*60e3).getUTCDay();if(wd!==0&&wd!==6)break;d=new Date(d.getTime()+864e5)}
  return d;
}
function axisS(n,b){return PF.liveAxis(n,b,snap)||b.S0}
function tauNow(){return PF.elapsedYears(data.at)}
function tauOf(c){return tauNow()+c.st.hrs*3600/SPY}
function niceStep(span,n){var r=span/n,p=Math.pow(10,Math.floor(Math.log10(r))),m=r/p;return(m<1.5?1:m<3.5?2:m<7.5?5:10)*p}
function cls(v){return v>=0?'lt-g':'lt-l'}
function short(sym){var m=/\d{2}[A-Z]{3}(\d+(?:\.\d+)?)(CE|PE)$/.exec(sym||'');return m?m[1]+m[2]:(/FUT$/.test(sym||'')?'FUT':sym)}
function stat(lbl,val,c){return"<div><small>"+lbl+"</small><b class='"+(c||'')+"'>"+val+"</b></div>"}
function dur(min){if(min<0)return Math.abs(min)+'m ago';if(min<60)return'in '+min+'m';var h=Math.floor(min/60);
  return h<48?'in '+h+'h '+(min%60)+'m':'in '+Math.round(h/24)+'d'}
function ivInfo(n){return meta&&meta.iv&&meta.iv[n]}

// ── what-if book: current legs + hypothetical legs entered at the model price ──
function wiBook(c,b){
  if(!c.st.wi.length)return null;
  var add=0,legs=b.legs.slice();
  c.st.wi.forEach(function(L){legs.push(L);add-=L.units*L.entry});
  return{const:b.const+add,legs:legs,S0:b.S0,r:b.r,atm_iv:b.atm_iv,nearest_t:b.nearest_t};
}
function curveStats(xs,ye){var mx=-Infinity,mn=Infinity,be=[];
  for(var i=0;i<xs.length;i++){mx=Math.max(mx,ye[i]);mn=Math.min(mn,ye[i]);
    if(i&&((ye[i-1]<0)!==(ye[i]<0))){var f=ye[i-1]/(ye[i-1]-ye[i]);be.push(xs[i-1]+f*(xs[i]-xs[i-1]))}}
  return{max:mx,min:mn,be:be}}

// POP / expected P&L at the nearest expiry under a driftless lognormal at ATM IV.
function odds(b,S,div){
  if(!b.atm_iv||!b.nearest_t)return null;var sd=(b.atm_iv+div)*Math.sqrt(b.nearest_t),exT=b.nearest_t;
  if(!(sd>0))return null;var pop=0,ev=0,dz=0.05;
  for(var z=-5;z<=5+1e-9;z+=dz){var w=Math.exp(-z*z/2)/Math.sqrt(2*Math.PI)*dz,ST=S*Math.exp(-sd*sd/2+sd*z),p=PF.pnl(b,ST,exT,div);
    if(p>0)pop+=w;ev+=w*p}
  return{pop:pop,ev:ev,sd:sd}}
function touchP(S,B,sd){return Math.min(1,2*PF.ncdf(-Math.abs(Math.log(B/S))/sd))}

function legDelta(L,S,b,tau,div){var h=S*1e-3;
  return(PF.legValue(L,S+h,b.S0,tau,div,b.r)-PF.legValue(L,S-h,b.S0,tau,div,b.r))/(2*h)}

// ── card skeleton ──
function build(n){
  var c=cards[n],b=data.books[n],body=q(c.el,'body');c.b=b;c.chain=null;
  q(c.el,'ax').textContent=b.axis?(b.axis_kind==='spot'?b.axis+' (spot)':b.axis):'';
  if(b.error){body.innerHTML="<div class='pf-warn'>"+esc(b.error)+"</div>";c.r=null;return}
  if(!b.legs||!b.legs.length){c.r=null;
    body.innerHTML="<div class='pf-status' data-r='status'></div><div class='pf-flat'>Flat &mdash; no open positions"+(b.realised?" &middot; realised today <b class='"
      +cls(b.realised)+"'>"+PF.inr(b.realised,true)+"</b>":"")+"</div>";c.r={status:q(body,'status')};return}
  var maxH=Math.max(0,Math.floor((b.nearest_t||0)*SPY/3600));
  c.st.hrs=Math.min(c.st.hrs,maxH);
  var warn=[];
  if(b.skipped&&b.skipped.length)warn.push('Not priced (frozen at entry): '+b.skipped.map(function(s){return esc(s.sym)+' — '+esc(s.why)}).join(', '));
  var fb=b.legs.filter(function(L){return L.iv_src==='fallback'}).map(function(L){return esc(L.sym)});
  if(fb.length)warn.push('IV did not solve for '+fb.join(', ')+' — priced at ATM IV');
  body.innerHTML="<div class='pf-status' data-r='status'></div>"
   +(warn.length?"<div class='pf-warn'>"+warn.join('<br>')+"</div>":"")
   +"<div class='pf-stats' data-r='stats'></div>"
   +"<div class='pf-ctl'>"
   +"<span class='pf-seg' role='group' aria-label='Chart range'>"+[3,6,10].map(function(r){
      return"<button type='button' data-range='"+r+"'"+(r===c.st.range?" class='on'":"")+">±"+r+"%</button>"}).join('')+"</span>"
   +"<div class='pf-lab'><label><span>Target date <em data-r='tlbl'></em></span><input type='range' data-r='tsl' min='0' max='"+maxH+"' step='1' value='"+Math.round(c.st.hrs)+"'"+(maxH?'':' disabled')+"></label>"
   +"<span class='pf-steps'><button type='button' data-step='-24'"+(maxH?'':' disabled')+">−1 day</button><button type='button' data-step='24'"+(maxH?'':' disabled')+">+1 day</button>"
   +"<button type='button' data-step='open'"+(maxH?'':' disabled')+">Next open</button></span></div>"
   +"<label><span>IV shift <em data-r='vlbl'></em></span><input type='range' data-r='vsl' min='-15' max='15' step='0.5' value='"+(c.st.div*100)+"'></label>"
   +"<button class='btn bn' type='button' data-r='rst' style='font-size:12px;padding:6px 10px'>Reset</button>"
   +"</div>"
   +"<div class='pf-cw'><canvas data-r='cv' role='img' aria-label='Payoff chart'></canvas><div class='pf-tip' data-r='tip'></div></div>"
   +"<div class='pf-lg' data-r='lg'></div>"
   +"<div class='pf-tw'><table class='pf-tbl'><thead data-r='thd'></thead><tbody data-r='tb'></tbody></table></div>"
   +"<details class='pf-sec' data-r='oddsec'><summary>Odds &amp; time decay</summary><div class='pf-pad' data-r='odds'></div></details>"
   +"<details class='pf-sec'><summary>Legs &amp; risk</summary><div class='pf-pad' style='padding-left:0;padding-right:0' data-r='legs'></div></details>"
   +"<details class='pf-sec' data-r='wisec'><summary>What-if builder</summary><div class='pf-pad' data-r='wi'></div></details>";
  c.r={};body.querySelectorAll('[data-r]').forEach(function(x){c.r[x.getAttribute('data-r')]=x});
  body.querySelectorAll('[data-range]').forEach(function(btn){btn.addEventListener('click',function(){
    c.st.range=+btn.getAttribute('data-range');body.querySelectorAll('[data-range]').forEach(function(x){x.classList.toggle('on',x===btn)});render(n,true)})});
  c.r.tsl.addEventListener('input',function(){c.st.hrs=+c.r.tsl.value;render(n,true)});
  // ±1 day jumps keep the slider's hourly steps; "Next open" lands on the session open exactly
  body.querySelectorAll('[data-step]').forEach(function(btn){btn.addEventListener('click',function(){
    var v=btn.getAttribute('data-step'),h=v==='open'?(nextOpen(b.exchange)-Date.now())/3600e3:c.st.hrs+(+v);
    c.st.hrs=Math.max(0,Math.min(maxH,h));c.r.tsl.value=Math.round(c.st.hrs);render(n,true)})});
  c.r.vsl.addEventListener('input',function(){c.st.div=+c.r.vsl.value/100;render(n,true)});
  c.r.rst.addEventListener('click',function(){c.st.hrs=0;c.st.div=0;c.r.tsl.value=0;c.r.vsl.value=0;render(n,true)});
  var cv=c.r.cv;
  cv.addEventListener('pointermove',function(e){c.hover=e.clientX-cv.getBoundingClientRect().left;drawChart(n)});
  cv.addEventListener('pointerdown',function(e){c.hover=e.clientX-cv.getBoundingClientRect().left;drawChart(n)});
  cv.addEventListener('pointerleave',function(){c.hover=null;drawChart(n)});
  c.r.wisec.addEventListener('toggle',function(){if(c.r.wisec.open&&!c.chain)loadChain(n,null)});
  c.r.oddsec.addEventListener('toggle',function(){render(n,true)});
  c.r.legs.addEventListener('click',function(e){
    var cb=e.target.closest('input[data-close]');if(cb){toggleClose(n,cb.getAttribute('data-close'),cb.checked);return}
    var rb=e.target.closest('button[data-roll]');if(rb){rollIdea(n,rb.getAttribute('data-roll'));return}
    var tb=e.target.closest('button[data-tryroll]');if(tb){tryRoll(n);return}
    var fb2=e.target.closest('button[data-legfair]');if(fb2){legFairs(n);return}
  });
  renderLegs(n);renderWi(n);
}

// ── markers: hedge triggers, band breach zones, SL levels, loss cap ──
function markers(n,b,c,xs,yt,S,tau){
  var m={fm:[],band:[],sl:[],cap:null,bandU:null},h=meta&&meta.hedge&&meta.hedge[n];
  if(h&&h.engines&&h.engines.fmove&&h.up!=null){m.fm.push({x:h.up,lbl:'F-move ▲'});m.fm.push({x:h.down,lbl:'F-move ▼'})}
  if(h&&h.engines&&h.engines.band&&h.band&&h.band.units){var B=h.band.units;m.bandU=B;var z=null;
    for(var i=1;i<xs.length-1;i++){var d=(yt[i+1]-yt[i-1])/(xs[i+1]-xs[i-1]),out=Math.abs(d)>B;
      if(out&&z===null)z=xs[i];if(!out&&z!==null){m.band.push([z,xs[i]]);z=null}}
    if(z!==null)m.band.push([z,xs[xs.length-1]])}
  Object.keys(b.stops||{}).forEach(function(sym){var L=b.legs.find(function(x){return x.sym===sym});if(!L)return;
    var sl=b.stops[sym],prev=null;
    for(var i=0;i<xs.length;i++){var v=PF.legValue(L,xs[i],b.S0,tau,c.st.div,b.r)-sl;
      if(prev!==null&&(prev<0)!==(v<0)){m.sl.push({x:xs[i],lbl:'SL '+short(sym)})}prev=v}});
  var rk=data.risk;if(rk&&rk.max_loss>0){m.cap=PF.pnl(b,S,tauNow(),0)-rk.headroom}
  return m;
}

function rowNotes(n,b,rows,m,dl){
  var h=meta&&meta.hedge&&meta.hedge[n],out=rows.map(function(){return{t:[],c:''}});
  function first(fn){for(var i=0;i<rows.length;i++)if(fn(rows[i],i))return i;return -1}
  m.fm.forEach(function(f){if(f.x<rows[0].x||f.x>rows[rows.length-1].x)return;var up=f.x>rows[12].x,i=up?first(function(r){return r.x>=f.x}):(function(){for(var j=rows.length-1;j>=0;j--)if(rows[j].x<=f.x)return j;return -1})();
    if(i<0)return;var d=rows[i].dl,mind=h&&h.fmove_min_delta||0,txt;
    if(mind&&Math.abs(d)<mind)txt=f.lbl+': δ below min '+PF.num(mind,0)+' — anchor moves, no order';
    else txt=f.lbl+' fires: sell ATM '+(d<0?'PE':'CE');
    out[i].t.push(txt);out[i].c=out[i].c||'w'});
  if(m.bandU){[1,-1].forEach(function(dir){var start=12,i=-1;
    for(var j=start;j>=0&&j<rows.length;j+=dir){if(Math.abs(rows[j].dl)>m.bandU){i=j;break}}
    if(i>=0&&!(i===12&&dir<0)){out[i].t.push('band breach: δ '+PF.num(rows[i].dl,0)+' vs ±'+PF.num(m.bandU,0));out[i].c=out[i].c||'w'}})}
  Object.keys(b.stops||{}).forEach(function(sym){var L=b.legs.find(function(x){return x.sym===sym});if(!L)return;
    var sl=b.stops[sym],v0=rows[12].leg[sym]-sl;
    [1,-1].forEach(function(dir){for(var j=12+dir;j>=0&&j<rows.length;j+=dir){if((rows[j].leg[sym]-sl<0)!==(v0<0)){out[j].t.push('SL hit: '+short(sym));out[j].c='b';break}}})});
  if(m.cap!=null){[1,-1].forEach(function(dir){for(var j=12+dir;j>=0&&j<rows.length;j+=dir){if(rows[j].p<=m.cap){out[j].t.push('daily loss cap');out[j].c='b';break}}})}
  return out;
}

// ── status line ──
function status(n,b,c,S,g,stats){
  var ch=[],h=meta&&meta.hedge&&meta.hedge[n],iv=ivInfo(n),ev=meta&&meta.events&&meta.events[n];
  function chip(t,k){ch.push("<span class='pf-chipx "+(k||'')+"'>"+t+"</span>")}
  if(b&&b.legs&&b.legs.length){
    chip(g.gamma<0?'Short γ':'Long γ');
    var dtxt='δ '+PF.num(g.delta,Math.abs(g.delta)<10?1:0),dk='';
    if(h&&h.band&&h.band.units&&h.engines&&h.engines.band){var fr=Math.abs(g.delta)/h.band.units;dtxt+=' / band ±'+PF.num(h.band.units,0);dk=fr>1?'b':fr>0.7?'w':''}
    chip(dtxt,dk);
    var sd=b.atm_iv&&b.nearest_t?b.atm_iv*Math.sqrt(b.nearest_t):null;
    if(stats.be.length&&sd){var bes=stats.be.map(function(B){return{B:B,s:Math.abs(Math.log(B/S))/sd,up:B>S}}).sort(function(a,b2){return a.s-b2.s});
      var nb=bes[0];chip((nb.up?'upper':'lower')+' BE '+PF.num(nb.B,dec(b))+' · '+nb.s.toFixed(1)+'σ',nb.s<0.5?'b':nb.s<1?'w':'')}
    else if(!stats.be.length)chip('no BE within ±'+c.st.range+'%');
    chip('Θ '+PF.inrK(g.theta)+'/d',g.theta>=0?'g':'');
    if(b.nearest_expiry){var dd=Math.ceil((Date.parse(b.nearest_expiry+'T23:59:00+05:30')-Date.now())/864e5);chip(dd+'d to expiry',dd<=2?'w':'')}
    if(stats.cap!=null){var capx=null;for(var i=0;i<c.cache.xs.length;i++){if(c.cache.yt[i]<=stats.cap){var d=c.cache.xs[i]/S-1;if(capx===null||Math.abs(d)<Math.abs(capx))capx=d}}
      if(capx!==null)chip('loss cap at '+(capx>=0?'+':'−')+Math.abs(capx*100).toFixed(1)+'%',Math.abs(capx)<0.01?'b':'w')}
  }
  if(h&&h.engines){var on=Object.keys(h.engines).filter(function(k){return h.engines[k]});
    if(h.up!=null&&h.engines.fmove){var du=h.up-S,dn=S-h.down,nr=Math.min(du,dn),dd2=dec(b||{tick:0.05});
      if(nr<0)chip('past F-move '+(du<0?'▲':'▼')+' by '+PF.num(-nr,dd2)+' (anchor '+esc(h.anchor_date||'')+')','w');
      else chip('F-move '+(du<dn?'▲ ':'▼ ')+PF.num(nr,dd2)+' away',nr<0.25*h.trigger?'w':'')}
    else if(!on.length)chip('hedges off');
    if(h.double)chip('DOUBLE&#8209;HEDGING','w')}
  if(iv&&iv.iv&&iv.rv){var vrp=(iv.iv-iv.rv)*100;chip('IV '+(iv.iv*100).toFixed(0)+' vs RV '+(iv.rv*100).toFixed(0)+(vrp>5?' · rich':vrp<-2?' · cheap':''))}
  if(ev&&ev.length){var e=ev.find(function(x){return x.kind!=='pattern'||x.in_min<=180});
    if(e)chip(esc(e.title)+' '+dur(e.in_min),e.in_min<=120&&e.in_min>=-30?'w':'')}
  return ch.join('');
}

function render(n,force){
  var c=cards[n],b=c.b;if(!b||!c.r)return;
  if(!b.legs||!b.legs.length){if(c.r.status)c.r.status.innerHTML=status(n,b,c,axisS(n,b),{},{be:[]});return}
  var S=axisS(n,b),tau=tauOf(c),div=c.st.div,d=dec(b),wb=wiBook(c,b);
  var tgt=new Date(Date.now()+c.st.hrs*3600e3);
  var tm=Math.round(c.st.hrs*60),td=Math.floor(tm/1440),th=Math.floor(tm%1440/60),tmi=tm%60;
  c.r.tlbl.textContent=c.st.hrs?('+'+(td?td+'d ':'')+th+'h'+(tmi?' '+tmi+'m':'')+' · '+tgt.toLocaleString('en-IN',{timeZone:'Asia/Kolkata',weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})):'Now';
  c.r.vlbl.textContent=(div>=0?'+':'−')+Math.abs(div*100).toFixed(1)+' vol pts';
  var g=PF.greeks(b,S,tau,div),exT=b.nearest_t||0;
  var R=c.st.range/100,N=240,xs=[],ye=[],yt=[],wye=[],wyt=[];
  for(var i=0;i<=N;i++){var x=b.S0*(1-R+2*R*i/N);xs.push(x);ye.push(PF.pnl(b,x,exT,div));yt.push(PF.pnl(b,x,tau,div));
    if(wb){wye.push(PF.pnl(wb,x,exT,div));wyt.push(PF.pnl(wb,x,tau,div))}}
  var st=curveStats(xs,ye),mk=markers(n,b,c,xs,yt,S,tau);st.cap=mk.cap;
  c.cache={xs:xs,ye:ye,yt:yt,wye:wb?wye:null,wyt:wb?wyt:null,S:S,be:st.be,mk:mk};
  c.r.status.innerHTML=status(n,b,c,S,g,st);
  // odds — every 5 s or on demand (sliders, what-if)
  if(force||Date.now()-c.oddsAt>5000){c.oddsAt=Date.now();c.odds=odds(b,S,div);c.wodds=wb?odds(wb,S,div):null;if(c.r.oddsec.open)renderOdds(n,S,tau,div)}
  var o=c.odds;
  c.r.stats.innerHTML=
     stat(c.st.hrs?'P&amp;L at target':'P&amp;L now',PF.inr(g.pnl,true),cls(g.pnl))
    +(b.pnl_kite!=null?stat('Kite P&amp;L',PF.inr(b.pnl_kite,true),cls(b.pnl_kite)):'')
    +(b.day_offset!=null?(function(){var dm=PF.pnl(b,S,tauNow(),0)-b.day_offset;return stat('Day M2M',PF.inr(dm,true),cls(dm))})():'')
    +stat('Net δ',PF.num(g.delta,Math.abs(g.delta)<10?2:0))
    +stat('δ per 1% move',PF.num(g.gamma*S*0.01,Math.abs(g.gamma*S*0.01)<10?2:0))
    +(function(){
       // Ideal-world decay from now: price and IV frozen, only time moves. Capped at the nearest expiry.
       var t0=tauNow(),left=Math.max(0,(b.nearest_t||0)-t0),p0=PF.pnl(b,S,t0,div),no=nextOpen(b.exchange),
           dOpen=Math.min(left,(no-Date.now())/1000/SPY),d24=Math.min(left,DAY),
           vOpen=PF.pnl(b,S,t0+dOpen,div)-p0,v24=PF.pnl(b,S,t0+d24,div)-p0,
           lbl=no.toLocaleString('en-IN',{timeZone:'Asia/Kolkata',weekday:'short',hour:'2-digit',minute:'2-digit'});
       return stat('Decay → next open <span style="text-transform:none;letter-spacing:0">('+lbl+')</span>',PF.inr(vOpen,true),cls(vOpen))
         +stat('Decay next 24 h',PF.inr(v24,true),cls(v24))
         +(c.st.hrs?stat('Θ / day at target',PF.inr(g.theta,true),cls(g.theta)):'')})()
    +stat('Vega / vol pt',PF.inr(g.vega,true),cls(g.vega))
    +stat('ATM IV',b.atm_iv?(b.atm_iv*100).toFixed(1)+'%':'—')
    +(function(){var t=Math.max(0,(b.nearest_t||0)-tauNow());
       if(!b.atm_iv||!t)return'';var em=S*(b.atm_iv+div)*Math.sqrt(t);
       return stat('Expected move to expiry','±'+PF.num(em,d)+' <span style="font-weight:500;color:var(--ink3)">('+((b.atm_iv+div)*Math.sqrt(t)*100).toFixed(1)+'% · '
         +PF.num(S-em,d)+'–'+PF.num(S+em,d)+')</span>')})()
    +stat('Prob. of profit',o?(o.pop*100).toFixed(0)+'%':'—')
    +stat('Best at expiry ±'+c.st.range+'%',PF.inrK(st.max),cls(st.max))
    +stat('Worst at expiry ±'+c.st.range+'%',PF.inrK(st.min),cls(st.min))
    +stat('Breakevens',st.be.length?st.be.map(function(v){return PF.num(v,d)}).join(' · '):'none in range');
  // legend
  var lg="<span><i></i>At expiry ("+esc(b.nearest_expiry||'')+")</span><span><i class='d'></i>"+(c.st.hrs?'Target date':'Today (T+0)')+"</span>"
   +"<span><i class='b'></i>±1σ to expiry</span>";
  if(wb)lg+="<span><i class='w'></i>What-if (expiry · target dashed)</span>";
  if(mk.fm.length||mk.band.length)lg+="<span><i class='h'></i>Hedge trigger / band breach</span>";
  if(mk.sl.length||mk.cap!=null)lg+="<span><i class='s'></i>Stop-loss / daily loss cap</span>";
  c.r.lg.innerHTML=lg;
  // table — centred on the live price
  var rows=[],now=PF.pnl(b,S,tau,div),wnow=wb?PF.pnl(wb,S,tau,div):0,step=data.step||0.0025,K=data.steps||12,html='';
  for(var k=-K;k<=K;k++){var x2=S*(1+k*step),p=PF.pnl(b,x2,tau,div),hh=x2*1e-3,lv={};
    Object.keys(b.stops||{}).forEach(function(sym){var L=b.legs.find(function(z){return z.sym===sym});if(L)lv[sym]=PF.legValue(L,x2,b.S0,tau,div,b.r)});
    rows.push({k:k,x:x2,p:p,pe:PF.pnl(b,x2,exT,div),dl:(PF.pnl(b,x2+hh,tau,div)-PF.pnl(b,x2-hh,tau,div))/(2*hh),leg:lv,
      wp:wb?PF.pnl(wb,x2,tau,div):null})}
  var notes=rowNotes(n,b,rows,mk);
  c.r.thd.innerHTML="<tr><th>Move</th><th>Price</th><th>"+(c.st.hrs?'P&amp;L at target':'P&amp;L today')+"</th><th>P&amp;L at expiry</th><th>vs now</th><th>Net δ</th>"
    +(wb?"<th style='color:var(--whatif)'>What-if</th>":"")+"<th style='text-align:left'>What happens</th></tr>";
  var amax=Math.max.apply(null,rows.map(function(r){return Math.abs(r.p)}))||1,prevSign=null;
  rows.forEach(function(r,i){var sg=r.p>=0,zc=prevSign!==null&&sg!==prevSign;prevSign=sg;
    var a=Math.round(Math.min(1,Math.abs(r.p)/amax)*28);
    var bg='background:color-mix(in srgb,var('+(sg?'--gain-b':'--loss-b')+') '+a+'%,transparent)';
    html+="<tr class='"+(r.k===0?'now ':'')+(zc?'zc':'')+"'><td>"+(r.k>0?'+':r.k<0?'−':'')+Math.abs(r.k*step*100).toFixed(2)+"%</td>"
      +"<td>"+PF.num(r.x,d)+"</td><td style='"+bg+"' class='"+cls(r.p)+"'>"+PF.inr(r.p,true)+"</td>"
      +"<td class='"+cls(r.pe)+"'>"+PF.inr(r.pe,true)+"</td><td class='"+cls(r.p-now)+"'>"+PF.inr(r.p-now,true)+"</td>"
      +"<td>"+PF.num(r.dl,Math.abs(r.dl)<10?2:0)+"</td>"
      +(wb?"<td class='wi'>"+PF.inr(r.wp,true)+"</td>":"")
      +"<td class='nt "+notes[i].c+"'>"+notes[i].t.join('<br>')+"</td></tr>"});
  c.r.tb.innerHTML=html;
  if(wb)renderWiCmp(n,S,tau,div,g,st);
  drawChart(n);
}

function renderOdds(n,S,tau,div){
  var c=cards[n],b=c.b,o=c.odds,d=dec(b),h='';
  if(!o){c.r.odds.innerHTML="<div class='pf-note'>Needs an ATM IV and an expiry in the book.</div>";return}
  var st=curveStats(c.cache.xs,c.cache.ye);
  h+="<div class='lt-kv' style='margin-bottom:10px'><span>Prob. of profit at expiry</span><span><b>"+(o.pop*100).toFixed(0)+"%</b></span>"
    +"<span>Expected P&amp;L at expiry</span><span class='"+cls(o.ev)+"'>"+PF.inr(o.ev,true)+"</span>"
    +"<span>1σ to expiry</span><span>±"+PF.num(S*o.sd,d)+" ("+(o.sd*100).toFixed(1)+"%)</span>";
  st.be.forEach(function(B){h+="<span>Touch "+PF.num(B,d)+" before expiry</span><span>"+(touchP(S,B,o.sd)*100).toFixed(0)+"%</span>"});
  h+="</div>";
  var sdd=(b.atm_iv+div)/Math.sqrt(252),cols=[['Now',0],['+1 day',DAY],['+3 days',3*DAY],['Expiry',b.nearest_t-tauNow()]].filter(function(x){return x[1]<=b.nearest_t-tauNow()+1e-9});
  var base=PF.pnl(b,S,tauNow(),div);
  h+="<table class='pf-cmp'><tr><th>If price is…</th>"+cols.map(function(x){return"<th>"+x[0]+"</th>"}).join('')+"</tr>";
  [[-1,'−1σ day'],[0,'unchanged'],[1,'+1σ day']].forEach(function(rw){var x=S*Math.exp(rw[0]*sdd);
    h+="<tr><td>"+rw[1]+" ("+PF.num(x,d)+")</td>"+cols.map(function(cl){var p=PF.pnl(b,x,tauNow()+cl[1],div);
      return"<td class='"+cls(p-base)+"'>"+PF.inr(p,true)+"</td>"}).join('')+"</tr>"});
  h+="</table><div class='pf-note'>Driftless lognormal at ATM IV"+(div?' ('+(div>0?'+':'')+(div*100).toFixed(1)+' vol pts)':'')
    +". Touch odds use the reflection rule (≈2× the chance of finishing beyond). Colour = change vs now. Real moves have fatter tails than this — NG especially.</div>";
  c.r.odds.innerHTML=h;
}

// ── legs & risk ──
function testedLeg(b,S,tau){var best=null;
  b.legs.forEach(function(L){if(L.kind==='FUT'||L.units>=0)return;var dd=Math.abs(legDelta(L,S,b,tau,0));
    if(dd>0.45&&(!best||dd>best.d))best={L:L,d:dd}});return best}
function renderLegs(n){
  var c=cards[n],b=c.b;if(!c.r||!c.r.legs)return;
  var prevRoll=c.r.roll?c.r.roll.innerHTML:'';
  var S=axisS(n,b),tau=tauNow(),d=dec(b),closing={};c.st.wi.forEach(function(w){if(w.closes)closing[w.closes]=1});
  var tl=testedLeg(b,S,tau),rows=b.legs.map(function(L){
    var dpu=legDelta(L,S,b,tau,0),v0=PF.legValue(L,S,b.S0,tau,0,b.r),
        up=L.units*(PF.legValue(L,S*1.01,b.S0,tau,0,b.r)-v0),dn=L.units*(PF.legValue(L,S*0.99,b.S0,tau,0,b.r)-v0);
    return{L:L,du:L.units*dpu,dpu:dpu,worst:Math.min(up,dn),pl:L.units*(L.mark-L.avg)}});
  rows.sort(function(a,b2){return a.worst-b2.worst});
  var h="<div class='pf-tw'><table class='pf-tbl'><thead><tr><th>Leg</th><th>Qty</th><th>Avg</th><th>Mark</th><th>IV</th><th>Δ/unit</th><th>δ</th><th>Worst ±1%</th><th>P&amp;L</th><th>Close?</th></tr></thead><tbody>"
   +rows.map(function(r){var L=r.L,t=tl&&tl.L.sym===L.sym;
     return"<tr><td>"+esc(L.sym)+(t?"<span class='pf-tag'>TESTED</span>":"")+"</td><td>"+(L.qty>0?'+':'')+L.qty+"</td><td>"+PF.num(L.avg,2)+"</td><td>"+PF.num(L.mark,2)+(L.mark_src==='ltp'?'*':'')
       +"</td><td>"+(L.iv!=null&&L.kind!=='FUT'?(L.iv*100).toFixed(1)+'%'+(L.iv_src==='fallback'?'†':''):'—')+"</td><td>"+PF.num(r.dpu,2)+"</td><td>"+PF.num(r.du,Math.abs(r.du)<10?1:0)
       +"</td><td class='"+cls(r.worst)+"'>"+PF.inr(r.worst,true)+"</td><td class='"+cls(r.pl)+"'>"+PF.inr(r.pl,true)+"</td>"
       +"<td><input type='checkbox' data-close='"+esc(L.sym)+"'"+(closing[L.sym]?' checked':'')+" aria-label='Close "+esc(L.sym)+" in what-if'></td></tr>"}).join('')
   +"</tbody></table></div><div class='pf-pad'><div class='pf-note'>Sorted by the worst P&amp;L hit on a 1% move either way. * last print (no two-sided quote) · † ATM IV fallback. "
   +"Ticking “Close?” adds the closing trade to the what-if builder.</div>";
  h+="<div style='margin-top:10px'><button class='btn bn' type='button' data-legfair='1' style='font-size:12px;padding:5px 10px'>Check fair values</button><div data-r='legfair' style='margin-top:8px'></div></div>";
  if(tl)h+="<div style='margin-top:10px'><b>"+esc(tl.L.sym)+"</b> is the tested short (|Δ| "+tl.d.toFixed(2)+"). <button class='btn bn' type='button' data-roll='"+esc(tl.L.sym)
    +"' style='font-size:12px;padding:5px 10px;margin-left:6px'>Roll ideas</button><div data-r='roll' style='margin-top:8px'></div></div>";
  h+="</div>";c.r.legs.innerHTML=h;c.r.roll=q(c.r.legs,'roll');
  if(c.r.roll&&prevRoll)c.r.roll.innerHTML=prevRoll;
  c.r.legfair=q(c.r.legs,'legfair');if(c.r.legfair&&c.legFairHtml)c.r.legfair.innerHTML=c.legFairHtml;
}

// ── chain + what-if ──
function loadChain(n,expiry,then){
  var c=cards[n],b=c.b;if(c.r&&c.r.wi&&!then)c.r.wi.innerHTML="<div class='pf-note'>Loading option chain…</div>";
  fetch('/api/payoff/chain.json?scrip='+n+(expiry?'&expiry='+expiry:''),{credentials:'same-origin'})
   .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||('HTTP '+r.status);return j})})
   .then(function(ch){
     // rescale the chain's forward onto this page's position snapshot (the axis may have moved since)
     ch.axisAtFetch=ch.axis===b.axis?ch.S:(PF.liveAxis(n,b,snap)||b.S0);
     ch.tShift=(Date.parse(ch.at)-Date.parse(data.at))/1000/SPY;
     c.chain=ch;if(then)then(ch);else renderWi(n)})
   .catch(function(m){if(c.r&&c.r.wi)c.r.wi.innerHTML="<div class='pf-warn' style='margin:0'>"+esc(m)+"</div>"});
}
function lotUnits(b,ch){return ch.lot}
function kiteQty(b,lots,ch){return b.exchange==='NFO'?lots*ch.lot:lots}
function mkOptLeg(n,b,ch,row,typ,side,lots){
  var o=row[typ.toLowerCase()];if(!o)return null;var u=(side==='SELL'?-1:1)*lots*ch.lot,S=axisS(n,b),tau=tauNow();
  var L={sym:o.sym,kind:typ,K:row.K,units:u,mark:o.mark,iv:o.iv||b.atm_iv||0.3,F0:ch.F0*b.S0/ch.axisAtFetch,t:ch.t+ch.tShift,
    side:side,lots:lots,qty:kiteQty(b,lots,ch),label:(side==='SELL'?'Sell ':'Buy ')+lots+'× '+short(o.sym)};
  L.entry=PF.legValue(L,S,b.S0,tau,0,b.r);return L}
function mkFutLeg(n,b,ch,side,lots){
  var S=axisS(n,b),cn=meta&&meta.contracts&&meta.contracts[n],sym,mark;
  if(b.exchange==='MCX'){sym=ch.axis;mark=ch.S*b.S0/ch.axisAtFetch}
  else{var r=snap&&snap.scrips[n];if(!r||!r.fut||!r.fut.ltp||!r.spot||!r.spot.ltp||!cn)return null;sym=cn.fut;mark=r.fut.ltp*b.S0/r.spot.ltp}
  var L={sym:sym,kind:'FUT',K:0,units:(side==='SELL'?-1:1)*lots*ch.lot,mark:mark,iv:null,F0:null,t:0,side:side,lots:lots,
    qty:kiteQty(b,lots,ch),label:(side==='SELL'?'Sell ':'Buy ')+lots+'× FUT'};
  L.entry=PF.legValue(L,S,b.S0,tauNow(),0,b.r);return L}
function toggleClose(n,sym,on){
  var c=cards[n],b=c.b;c.st.wi=c.st.wi.filter(function(w){return w.closes!==sym});
  if(on){var L=b.legs.find(function(x){return x.sym===sym});if(L){var S=axisS(n,b),cl=Object.assign({},L,{units:-L.units,closes:sym,
      side:L.units<0?'BUY':'SELL',qty:Math.abs(L.qty),label:'Close '+short(sym)+' ×'+Math.abs(L.qty)});
    cl.entry=PF.legValue(cl,S,b.S0,tauNow(),0,b.r);c.st.wi.push(cl)}}
  renderWi(n);render(n,true);
}
function rollIdea(n,sym){
  var c=cards[n],b=c.b,L=b.legs.find(function(x){return x.sym===sym});if(!L)return;
  c.r.roll.innerHTML="<div class='pf-note'>Loading chain…</div>";
  loadChain(n,L.expiry,function(ch){
    var S=axisS(n,b),typ=L.kind,best=null;
    ch.strikes.forEach(function(row){var o=row[typ.toLowerCase()];if(!o||o.delta==null)return;
      var otm=typ==='CE'?row.K>S:row.K<S;if(!otm||row.K===L.K)return;var e=Math.abs(Math.abs(o.delta)-0.30);
      if(!best||e<best.e)best={e:e,row:row,o:o}});
    if(!best){c.r.roll.innerHTML="<div class='pf-note'>No ~30Δ strike found on that side.</div>";return}
    var lots=b.exchange==='NFO'?Math.round(Math.abs(L.units)/ch.lot):Math.abs(L.qty);
    c.rollPlan={close:sym,row:best.row,typ:typ,lots:lots,ch:ch};
    var cr=(best.o.mark-L.mark)*Math.abs(L.units);
    c.r.roll.innerHTML="Roll to <b>"+esc(best.o.sym)+"</b> (Δ "+Math.abs(best.o.delta).toFixed(2)+", ₹"+PF.num(best.o.mark,2)+"): "
      +(cr>=0?"credit ":"debit ")+PF.inr(Math.abs(cr))+" for "+lots+" lot"+(lots>1?'s':'')+". "
      +"<button class='btn bn' type='button' data-tryroll='1' style='font-size:12px;padding:5px 10px'>Try in what-if</button>";
  });
}
function tryRoll(n){
  var c=cards[n],p=c.rollPlan,b=c.b;if(!p)return;
  c.st.wi=c.st.wi.filter(function(w){return w.closes!==p.close});
  var L=b.legs.find(function(x){return x.sym===p.close}),S=axisS(n,b);
  var cl=Object.assign({},L,{units:-L.units,closes:p.close,side:'BUY',qty:Math.abs(L.qty),label:'Close '+short(p.close)+' ×'+Math.abs(L.qty)});
  cl.entry=PF.legValue(cl,S,b.S0,tauNow(),0,b.r);c.st.wi.push(cl);
  var nl=mkOptLeg(n,b,p.ch,p.row,p.typ,'SELL',p.lots);if(nl)c.st.wi.push(nl);
  c.chain=c.chain||p.ch;c.r.wisec.open=true;renderLegs(n);renderWi(n);render(n,true);
}
function renderWi(n){
  var c=cards[n],b=c.b;if(!c.r||!c.r.wi)return;var ch=c.chain;
  var list=c.st.wi.length?"<div class='pf-wl'>"+c.st.wi.map(function(w,i){return"<span>"+esc(w.label)+"<button type='button' data-wdel='"+i+"' aria-label='Remove'>✕</button></span>"}).join('')
     +"<button class='btn bn' type='button' data-wclr='1' style='font-size:12px;padding:5px 10px'>Clear</button></div>":"<div class='pf-note'>Add trades below, or tick “Close?” on a leg, to see the new curve and table before trading.</div>";
  var form='';
  if(ch){var typ=c.st.typ||'CE';
    form="<form class='pf-wf' data-r='wform' autocomplete='off'>"
     +"<label>Expiry<select data-r='wexp'>"+ch.expiries.map(function(e){return"<option"+(e===ch.expiry?' selected':'')+">"+e+"</option>"}).join('')+"</select></label>"
     +"<label>Type<select data-r='wtyp'>"+['CE','PE','FUT'].map(function(t){return"<option"+(t===typ?' selected':'')+">"+t+"</option>"}).join('')+"</select></label>"
     +"<label"+(typ==='FUT'?' hidden':'')+">Strike<select data-r='wk'>"+ch.strikes.map(function(row,i){var o=row[typ.toLowerCase()];if(!o)return'';
        return"<option value='"+i+"'"+(Math.abs(row.K-ch.F0)===Math.min.apply(null,ch.strikes.map(function(r){return Math.abs(r.K-ch.F0)}))?' selected':'')+">"
          +row.K+" · ₹"+PF.num(o.mark,2)+(o.fair?" · fair "+PF.num(o.fair,2):'')+(o.delta!=null?" · Δ"+Math.abs(o.delta).toFixed(2):'')+"</option>"}).join('')+"</select></label>"
     +"<label>Side<span class='pf-seg'><button type='button' data-wside='BUY'"+(c.st.side==='BUY'?" class='on'":"")+">Buy</button><button type='button' data-wside='SELL'"+(c.st.side==='SELL'?" class='on'":"")+">Sell</button></span></label>"
     +"<label>Lots<input type='number' min='1' step='1' value='1' data-r='wlots' inputmode='numeric'></label>"
     +"<button class='btn ba' type='submit'>Add</button></form>"
     +"<div class='pf-fair' data-r='wfair'></div>"
     +"<div class='pf-note'>Lot = "+ch.lot+(b.exchange==='MCX'?' units (Kite qty in lots)':' units')+" · prices at chain time "+new Date(ch.at).toLocaleTimeString('en-IN',{timeZone:'Asia/Kolkata'})+". New trades enter at the model price (no spread).</div>";}
  var place=c.st.wi.length?"<div style='margin-top:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap'>"
     +"<button class='btn ba' type='button' data-r='wplace'>Place at fair…</button>"
     +"<span class='pf-note' style='margin:0'>Sells start at fair and step down to fair −"+FAIR_BAND+"%; buys up to +"+FAIR_BAND+"%. Unfilled = cancelled, never chased.</span></div>"
     +"<div data-r='wprev'></div>":"";
  c.r.wi.innerHTML=list+form+"<div data-r='wcmp'></div>"+place;
  c.r.wcmp=q(c.r.wi,'wcmp');
  var pb=q(c.r.wi,'wplace');if(pb)pb.addEventListener('click',function(){fairPreview(n)});
  c.r.wi.querySelectorAll('[data-wdel]').forEach(function(btn){btn.addEventListener('click',function(){c.st.wi.splice(+btn.getAttribute('data-wdel'),1);renderLegs(n);renderWi(n);render(n,true)})});
  var clr=c.r.wi.querySelector('[data-wclr]');if(clr)clr.addEventListener('click',function(){c.st.wi=[];renderLegs(n);renderWi(n);render(n,true)});
  if(!ch)return;
  var f=q(c.r.wi,'wform');
  var wk=q(f,'wk');if(wk)wk.addEventListener('change',function(){fairPanel(n)});fairPanel(n);
  q(f,'wexp').addEventListener('change',function(e){loadChain(n,e.target.value)});
  q(f,'wtyp').addEventListener('change',function(e){c.st.typ=e.target.value;renderWi(n);render(n,true)});
  f.querySelectorAll('[data-wside]').forEach(function(btn){btn.addEventListener('click',function(){c.st.side=btn.getAttribute('data-wside');
    f.querySelectorAll('[data-wside]').forEach(function(x){x.classList.toggle('on',x===btn)})})});
  f.addEventListener('submit',function(e){e.preventDefault();var lots=Math.max(1,parseInt(q(f,'wlots').value||'1',10)),typ=c.st.typ||'CE',L;
    if(typ==='FUT')L=mkFutLeg(n,b,ch,c.st.side,lots);else L=mkOptLeg(n,b,ch,ch.strikes[+q(f,'wk').value],typ,c.st.side,lots);
    if(!L){c.r.wcmp.innerHTML="<div class='pf-warn' style='margin:8px 0 0'>No live price for that contract yet.</div>";return}c.st.wi.push(L);renderWi(n);render(n,true)});
  if(c.st.wi.length)render(n,true);
}
// ── fair value: check + place ──
var FAIR_BAND=+((document.getElementById('pf-cfg')||{dataset:{}}).dataset.band)||5;
function fairHtml(o,lotU){
  if(!o)return'';var f=o.fair,b=FAIR_BAND/100,h="<div class='lt-kv' style='margin-top:10px'>";
  h+="<span>Bid · Ask · Mid</span><span>"+(o.bid?'₹'+PF.num(o.bid,2):'—')+" · "+(o.ask?'₹'+PF.num(o.ask,2):'—')+" · "+(o.mark?'₹'+PF.num(o.mark,2):'—')+"</span>";
  if(!f)return h+"<span>Fair</span><span class='lt-w'>not available — too few well-quoted neighbouring strikes</span></div>";
  h+="<span>Fair (smile)</span><span><b>₹"+PF.num(f,2)+"</b> · IV "+(o.fair_iv*100).toFixed(1)+"% from "+o.fair_pts+" strikes"+(o.fair_pts<3?" <span class='lt-w'>(rough)</span>":"")+"</span>";
  h+="<span>Sell floor / buy cap</span><span>₹"+PF.num(f*(1-b),2)+" / ₹"+PF.num(f*(1+b),2)+"</span>";
  if(o.bid){var g=f-o.bid,pc=g/f*100;h+="<span>Selling at the bid</span><span class='"+(o.bid<f*(1-b)?'lt-l':g>0?'lt-w':'lt-g')+"'>"
    +(g>0?PF.inr(g*lotU)+'/lot below fair ('+pc.toFixed(1)+'%)':PF.inr(-g*lotU)+'/lot above fair')+"</span>"}
  if(o.ask){var g2=o.ask-f,pc2=g2/f*100;h+="<span>Buying at the ask</span><span class='"+(o.ask>f*(1+b)?'lt-l':g2>0?'lt-w':'lt-g')+"'>"
    +(g2>0?PF.inr(g2*lotU)+'/lot over fair ('+pc2.toFixed(1)+'%)':PF.inr(-g2*lotU)+'/lot under fair')+"</span>"}
  return h+"</div>";
}
function fairPanel(n){
  var c=cards[n],ch=c.chain,el=c.r.wi&&q(c.r.wi,'wfair'),f=c.r.wi&&q(c.r.wi,'wform');if(!ch||!el||!f)return;
  var typ=c.st.typ||'CE';if(typ==='FUT'){el.innerHTML='';return}
  if(!ch.quotes_live){el.innerHTML="<div class='pf-warn' style='margin:10px 0 0'>No live bid/ask in this chain (market closed?) — fair value needs two-sided quotes. Option IVs above are from last trades.</div>";return}
  var row=ch.strikes[+q(f,'wk').value];el.innerHTML=fairHtml(row&&row[typ.toLowerCase()],ch.lot);
}
function legFairs(n){
  var c=cards[n],b=c.b,el=c.r.legfair;if(!el)return;el.innerHTML="<div class='pf-note'>Loading chains…</div>";
  var exps={};b.legs.forEach(function(L){if(L.kind!=='FUT'&&L.expiry)exps[L.expiry]=1});
  var out={},noLive=false;
  Promise.all(Object.keys(exps).map(function(e){return fetch('/api/payoff/chain.json?scrip='+n+'&expiry='+e,{credentials:'same-origin'})
    .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||'chain failed';return j})})
    .then(function(ch){if(!ch.quotes_live)noLive=true;ch.strikes.forEach(function(row){['ce','pe'].forEach(function(t){if(row[t])out[row[t].sym]=row[t]})})})}))
   .then(function(){
     if(noLive){el.innerHTML="<div class='pf-warn' style='margin:0'>No live bid/ask (market closed?) — fair values need two-sided quotes.</div>";return}
     var h="<div class='pf-tw'><table class='pf-tbl'><thead><tr><th>Leg</th><th>Bid</th><th>Ask</th><th>Fair</th><th>To close now</th></tr></thead><tbody>";
     b.legs.forEach(function(L){if(L.kind==='FUT')return;var o=out[L.sym];
       if(!o){h+="<tr><td>"+esc(L.sym)+"</td><td colspan='4' class='lt-n'>outside the ±10-strike chain</td></tr>";return}
       var closeTxt='—';
       if(o.fair){if(L.units<0&&o.ask){var d=(o.ask-o.fair)*Math.abs(L.units);closeTxt="buy at ask: "+(d>0?PF.inr(d)+' over fair':PF.inr(-d)+' under fair')}
         else if(L.units>0&&o.bid){var d2=(o.fair-o.bid)*L.units;closeTxt="sell at bid: "+(d2>0?PF.inr(d2)+' under fair':PF.inr(-d2)+' over fair')}}
       h+="<tr><td>"+esc(L.sym)+"</td><td>"+(o.bid?PF.num(o.bid,2):'—')+"</td><td>"+(o.ask?PF.num(o.ask,2):'—')+"</td><td><b>"+(o.fair?PF.num(o.fair,2):'—')+"</b>"
         +(o.fair&&o.fair_pts<3?" <span class='lt-w'>rough</span>":"")+"</td><td>"+closeTxt+"</td></tr>"});
     h+="</tbody></table></div><div class='pf-note'>Fair = Black-76 at the IV of the neighbouring strikes' smile (leave-one-out), latest F and DTE. To act on it, tick “Close?” and use Place at fair in the What-if builder.</div>";
     c.legFairHtml=h;el.innerHTML=h})
   .catch(function(m){el.innerHTML="<div class='pf-warn' style='margin:0'>"+esc(m)+"</div>"});
}
function fairPreview(n){
  var c=cards[n],el=q(c.r.wi,'wprev');
  if(c.st.wi.some(function(w){return w.kind==='FUT'})){el.innerHTML="<div class='pf-warn' style='margin:8px 0 0'>Futures legs aren't fair-priced — remove them first (options only).</div>";return}
  var legs=c.st.wi.map(function(w){return w.closes?{sym:w.sym,side:w.side,qty:w.qty}:{sym:w.sym,side:w.side,lots:w.lots}});
  el.innerHTML="<div class='pf-note'>Pricing at fair…</div>";
  fetch('/api/fair/preview',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({legs:legs})})
   .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||'preview failed';return j})})
   .then(function(p){
     var h="<div style='border:1px solid var(--line);border-radius:12px;margin-top:10px;padding:10px 12px'>"
      +"<div style='display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px'><b>Fair-price order</b>"
      +"<span class='pill "+(p.paper?'pa':'pg')+"'>"+(p.paper?'PAPER':'LIVE')+"</span>"+(p.paired?"<span class='pill pm'>paired — a one-sided fill is evened out at MARKET</span>":"")+"</div>"
      +"<div class='pf-tw'><table class='pf-cmp'><tr><th>Leg</th><th>Bid · Ask</th><th>Fair</th><th>Starts</th><th>Floor / cap</th><th>₹ at fair</th></tr>"
      +p.legs.map(function(L){return"<tr><td>"+L.side+" "+L.lots+"× "+esc(L.sym)+"</td><td>"+(L.bid?PF.num(L.bid,2):'—')+" · "+(L.ask?PF.num(L.ask,2):'—')+"</td><td><b>"
        +(L.fair?PF.num(L.fair,2):'—')+"</b></td><td>"+(L.start!=null?PF.num(L.start,2):'—')+"</td><td>"+(L.bound!=null?PF.num(L.bound,2):'—')+"</td><td>"
        +(L.value_at_fair!=null?PF.inr(L.value_at_fair):'—')+"</td></tr>"}).join('')+"</table></div>"
      +"<div class='pf-note'>Re-priced every "+p.reprice_sec+" s from the latest smile, up to "+p.max_reprices+" times (≈"+(Math.round(p.reprice_sec*(p.max_reprices+1)/6)/10)+" min), never past ±"+p.band_pct+"% of fair; then any unfilled quantity is cancelled.</div>"
      +(p.warnings.length?"<div class='pf-warn' style='margin:8px 0 0'>"+p.warnings.map(esc).join('<br>')+"</div>":"")
      +(p.blocked.length?"<div class='pf-warn' style='margin:8px 0 0'><b>Can't place:</b> "+p.blocked.map(esc).join('; ')+"</div>":"")
      +(p.token?"<div style='margin-top:10px'><button class='btn "+(p.paper?'bn':'br2')+"' type='button' data-r='wgo'>"+(p.paper?'Simulate (paper)':'Confirm &amp; place live orders')+"</button></div>":"")
      +"</div>";
     el.innerHTML=h;var go=q(el,'wgo');
     if(go)go.addEventListener('click',function(){go.disabled=true;go.textContent='Starting…';
       fetch('/api/fair/execute',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:p.token})})
        .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||'failed';return j})})
        .then(function(){el.innerHTML="<div class='pf-note'>Started — progress is in “Fair-price orders” at the top of the page.</div>";loadJobs(true)})
        .catch(function(m){el.innerHTML="<div class='pf-warn' style='margin:8px 0 0'>"+esc(m)+"</div>"})});
   })
   .catch(function(m){el.innerHTML="<div class='pf-warn' style='margin:8px 0 0'>"+esc(m)+"</div>"});
}
var jobsEl=document.getElementById('pf-jobs'),jobsT=null;
function loadJobs(soon){
  clearTimeout(jobsT);if(!jobsEl)return;
  fetch('/api/fair/jobs.json',{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(d){
    var js=d.jobs||[],running=js.some(function(j){return j.status==='RUNNING'});
    jobsEl.hidden=!js.length;
    q(jobsEl,'list').innerHTML=js.slice(0,6).map(function(j){
      var cl=j.status==='FILLED'?'pg':j.status==='RUNNING'?'pm':j.status==='PARTIAL'?'pa':'pr';
      return"<div class='pf-ev' style='flex-wrap:wrap'><span class='pill "+cl+"'>"+(j.paper?'PAPER ':'')+j.status+"</span>"
        +"<span>"+j.legs.map(function(L){return L.side+' '+esc(L.sym)+' '+L.filled+'/'+L.qty+(L.avg?' @ '+L.avg:'')+(L.price&&L.status==='OPEN'?' (working '+L.price+')':'')}).join(' · ')+"</span>"
        +(j.status==='RUNNING'?"<button type='button' data-jcancel='"+j.id+"' aria-label='Cancel'>Cancel</button>":"")
        +"<div class='pf-note' style='width:100%;margin:2px 0 0'>"+esc((j.log||[]).slice(-3).join(' · '))+"</div></div>"}).join('');
    jobsT=setTimeout(loadJobs,(running||soon)?2000:30000);
  }).catch(function(){jobsT=setTimeout(loadJobs,30000)});
}
if(jobsEl)jobsEl.addEventListener('click',function(e){var b=e.target.closest('[data-jcancel]');if(!b)return;
  fetch('/api/fair/jobs/'+b.getAttribute('data-jcancel')+'/cancel',{method:'POST',credentials:'same-origin'}).then(function(){loadJobs(true)})});
loadJobs(false);

function renderWiCmp(n,S,tau,div,g,st){
  var c=cards[n],b=c.b,wb=wiBook(c,b);if(!c.r.wcmp||!wb)return;
  var wg=PF.greeks(wb,S,tau,div),ws=curveStats(c.cache.xs,c.cache.wye),d=dec(b),o=c.odds,wo=c.wodds;
  function rw(l,a,bv,fmt,good){var dlt=bv-a,k=good==null?'':((good?dlt>=0:dlt<=0)?'lt-g':'lt-l');
    return"<tr><td>"+l+"</td><td>"+fmt(a)+"</td><td class='"+k+"'>"+fmt(bv)+"</td></tr>"}
  var fi=function(v){return PF.inr(v,true)},fd=function(v){return PF.num(v,Math.abs(v)<10?1:0)},fp=function(v){return v==null?'—':(v*100).toFixed(0)+'%'};
  var h="<table class='pf-cmp'><tr><th></th><th>Now</th><th class='wi'>What-if</th></tr>"
    +rw('Net δ',g.delta,wg.delta,fd,null)
    +rw('Θ / day',g.theta,wg.theta,fi,true)
    +rw('Vega / vol pt',g.vega,wg.vega,fi,null)
    +rw('Worst at expiry ±'+c.st.range+'%',st.min,ws.min,fi,true)
    +rw('Best at expiry ±'+c.st.range+'%',st.max,ws.max,fi,true)
    +"<tr><td>Breakevens</td><td>"+(st.be.map(function(v){return PF.num(v,d)}).join(' · ')||'—')+"</td><td>"+(ws.be.map(function(v){return PF.num(v,d)}).join(' · ')||'—')+"</td></tr>"
    +"<tr><td>Prob. of profit</td><td>"+fp(o&&o.pop)+"</td><td>"+fp(wo&&wo.pop)+"</td></tr>"
    +(function(){var prem=-c.st.wi.reduce(function(a,w){return a+(w.kind==='FUT'?0:w.units*w.entry)},0);
       return"<tr><td>Premium "+(prem>=0?'received':'paid')+"</td><td>—</td><td class='"+cls(prem)+"'>"+PF.inr(Math.abs(prem))+"</td></tr>"})()
    +"</table><div style='margin-top:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap'>"
    +"<button class='btn bn' type='button' data-r='wmarg' style='font-size:12px;padding:6px 12px'>Check margin with Kite</button><span data-r='wmout' class='pf-note' style='margin:0'></span></div>"
    +"<div class='pf-note'>Read-only — nothing is ordered. Margin is Kite's basket estimate netted against your open positions.</div>";
  if(c.r.wcmp.getAttribute('data-sig')!==JSON.stringify([g.delta.toFixed(0),wg.delta.toFixed(0),c.st.wi.length])){
    var keep=c.r.wcmp.querySelector('[data-r=wmout]');keep=keep?keep.innerHTML:'';
    c.r.wcmp.innerHTML=h;c.r.wcmp.setAttribute('data-sig',JSON.stringify([g.delta.toFixed(0),wg.delta.toFixed(0),c.st.wi.length]));
    q(c.r.wcmp,'wmout').innerHTML=keep;
    q(c.r.wcmp,'wmarg').addEventListener('click',function(){var out=q(c.r.wcmp,'wmout');out.textContent='asking Kite…';
      fetch('/api/payoff/margin',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({orders:c.st.wi.map(function(w){return{sym:w.sym,exchange:b.exchange,side:w.side,quantity:w.qty}})})})
       .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||'failed';return j})})
       .then(function(m){out.innerHTML="Margin for these orders: <b>"+PF.inr(m.final!=null?m.final:m.initial)+"</b>"
         +(m.initial!=null&&m.final!=null&&Math.abs(m.initial-m.final)>1?" (before netting "+PF.inr(m.initial)+")":"")})
       .catch(function(e){out.textContent=String(e)})});
  }
}

// ── chart ──
function drawChart(n){
  var c=cards[n],b=c.b,cv=c.r&&c.r.cv,ch=c.cache;if(!cv||!ch)return;
  var w=cv.clientWidth,h=cv.clientHeight;if(!w||!h)return;var dpr=window.devicePixelRatio||1;
  if(cv.width!==Math.round(w*dpr)||cv.height!==Math.round(h*dpr)){cv.width=Math.round(w*dpr);cv.height=Math.round(h*dpr)}
  var g=cv.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,w,h);
  var L=52,Rr=10,T=16,B=26,pw=w-L-Rr,ph=h-T-B,xs=ch.xs,ye=ch.ye,yt=ch.yt,d=dec(b),mk=ch.mk;
  var all=ye.concat(yt,ch.wye||[],ch.wyt||[]);
  var lo=Math.min(0,Math.min.apply(null,all)),hi=Math.max(0,Math.max.apply(null,all));
  var pad=(hi-lo)*0.08||1;lo-=pad;hi+=pad;
  var x0=xs[0],x1=xs[xs.length-1],X=function(v){return L+(v-x0)/(x1-x0)*pw},Y=function(v){return T+(hi-v)/(hi-lo)*ph};
  var ink=PF.css('--ink'),ink2=PF.css('--ink2'),ink3=PF.css('--ink3'),line=PF.css('--line'),acc=PF.css('--accent'),
      wic=PF.css('--whatif'),wrn=PF.css('--warn-b'),los=PF.css('--loss-b'),surf=PF.css('--surface');
  g.font='10.5px -apple-system,BlinkMacSystemFont,sans-serif';g.textBaseline='middle';
  function tag(txt,x,y,col){var tw=g.measureText(txt).width+8,lx=Math.min(Math.max(x-tw/2,L),L+pw-tw);
    g.fillStyle=surf;g.globalAlpha=.9;g.fillRect(lx,y-7,tw,14);g.globalAlpha=1;g.fillStyle=col;g.textAlign='center';g.fillText(txt,lx+tw/2,y)}
  if(b.atm_iv&&b.nearest_t){var sd=b.atm_iv*Math.sqrt(b.nearest_t),a=b.S0*Math.exp(-sd),z=b.S0*Math.exp(sd);
    g.fillStyle=PF.css('--accent-soft');var xa=Math.max(L,X(a)),xz=Math.min(L+pw,X(z));if(xz>xa)g.fillRect(xa,T,xz-xa,ph);
    g.fillStyle=ink3;g.textAlign='center';if(X(a)>L+12)g.fillText('−1σ',X(a),T-7);if(X(z)<L+pw-12)g.fillText('+1σ',X(z),T-7)}
  // band breach zones: a strip along the bottom of the plot
  g.fillStyle=PF.css('--warn-soft');mk.band.forEach(function(z){var a2=Math.max(L,X(z[0])),b2=Math.min(L+pw,X(z[1]));if(b2>a2)g.fillRect(a2,T+ph-8,b2-a2,8)});
  var ys=niceStep(hi-lo,4);g.strokeStyle=line;g.lineWidth=1;g.textAlign='right';g.fillStyle=ink3;
  for(var v=Math.ceil(lo/ys)*ys;v<=hi;v+=ys){var y=Math.round(Y(v))+.5;g.beginPath();g.moveTo(L,y);g.lineTo(L+pw,y);g.stroke();g.fillText(PF.inrK(v),L-6,y)}
  var R=c.st.range,xstep=R<=3?1:R<=6?2:5,lw=g.measureText(PF.num(b.S0*1.1,b.S0>1000?0:1)).width+14;
  while(xstep<R&&pw/(2*R/xstep)<lw)xstep*=2;
  var ticks=[0];for(var p=xstep;p<=R+1e-9;p+=xstep)ticks.push(p,-p);
  g.textAlign='center';g.textBaseline='top';
  ticks.forEach(function(p){var xv=b.S0*(1+p/100),xx=X(xv);g.fillStyle=ink3;
    g.fillText(PF.num(xv,b.S0>1000?0:1),xx,T+ph+4);g.fillText((p>0?'+':p<0?'−':'')+Math.abs(p)+'%',xx,T+ph+15)});
  g.textBaseline='middle';
  var y0=Y(0);
  function area(top){g.save();g.beginPath();if(top)g.rect(L,T,pw,y0-T);else g.rect(L,y0,pw,T+ph-y0);g.clip();
    g.beginPath();g.moveTo(X(xs[0]),y0);for(var i=0;i<xs.length;i++)g.lineTo(X(xs[i]),Y(ye[i]));g.lineTo(X(xs[xs.length-1]),y0);g.closePath();
    g.fillStyle=PF.css(top?'--gain-soft':'--loss-soft');g.fill();g.restore()}
  area(true);area(false);
  g.strokeStyle=ink2;g.lineWidth=1;g.beginPath();g.moveTo(L,Math.round(y0)+.5);g.lineTo(L+pw,Math.round(y0)+.5);g.stroke();
  // vertical markers: hedge triggers (warn) and stop-losses (loss)
  function vline(x,col,lbl,row){if(x<x0||x>x1)return;var xx=Math.round(X(x))+.5;g.strokeStyle=col;g.setLineDash([4,3]);g.lineWidth=1.5;
    g.beginPath();g.moveTo(xx,T+14);g.lineTo(xx,T+ph);g.stroke();g.setLineDash([]);tag(lbl,xx,T+ph-16-row*15,col)}
  mk.fm.forEach(function(f){vline(f.x,wrn,f.lbl,0)});
  mk.sl.forEach(function(s,i){vline(s.x,los,s.lbl,1+(i%2))});
  if(mk.cap!=null&&mk.cap>=lo&&mk.cap<=hi){var yc=Math.round(Y(mk.cap))+.5;g.strokeStyle=los;g.setLineDash([6,4]);g.lineWidth=1.5;
    g.beginPath();g.moveTo(L,yc);g.lineTo(L+pw,yc);g.stroke();g.setLineDash([]);g.textAlign='left';g.fillStyle=los;g.fillText('daily loss cap',L+4,yc-8)}
  function curve(arr,col,dash,lw2){if(!arr)return;g.strokeStyle=col;g.lineWidth=lw2||2;g.setLineDash(dash||[]);g.lineJoin='round';g.beginPath();
    for(var i=0;i<xs.length;i++){var px=X(xs[i]),py=Y(arr[i]);if(i)g.lineTo(px,py);else g.moveTo(px,py)}g.stroke();g.setLineDash([])}
  curve(ye,ink);curve(yt,acc,[6,4]);curve(ch.wye,wic);curve(ch.wyt,wic,[6,4],1.5);
  ch.be.forEach(function(v){var bx=X(v);g.fillStyle=surf;g.strokeStyle=ink;g.lineWidth=2;g.beginPath();g.arc(bx,y0,4,0,7);g.fill();g.stroke();
    g.fillStyle=ink2;g.textAlign='center';g.fillText(PF.num(v,d),bx,y0+(y0>T+ph-20?-12:12))});
  var S=ch.S;if(S>=x0&&S<=x1){var sx=Math.round(X(S))+.5;g.strokeStyle=ink;g.setLineDash([3,3]);g.lineWidth=1;g.beginPath();g.moveTo(sx,T);g.lineTo(sx,T+ph);g.stroke();g.setLineDash([]);
    var pn=PF.pnl(b,S,tauOf(c),c.st.div);g.fillStyle=acc;g.beginPath();g.arc(sx,Y(pn),4.5,0,7);g.fill();
    g.strokeStyle=surf;g.lineWidth=2;g.stroke();
    var lbl=PF.num(S,d),tw=g.measureText(lbl).width+10,lx=Math.min(Math.max(sx-tw/2,L),L+pw-tw);
    g.fillStyle=ink;g.beginPath();if(g.roundRect)g.roundRect(lx,T-1,tw,15,4);else g.rect(lx,T-1,tw,15);g.fill();
    g.fillStyle=surf;g.textAlign='center';g.fillText(lbl,lx+tw/2,T+6.5)}
  var tip=c.r.tip;
  if(c.hover!=null&&c.hover>=L&&c.hover<=L+pw){var i=Math.round((c.hover-L)/pw*(xs.length-1)),hx=X(xs[i]);
    g.strokeStyle=ink3;g.lineWidth=1;g.beginPath();g.moveTo(Math.round(hx)+.5,T);g.lineTo(Math.round(hx)+.5,T+ph);g.stroke();
    var pts=[[ye[i],ink],[yt[i],acc]];if(ch.wye)pts.push([ch.wye[i],wic]);
    pts.forEach(function(pt){g.fillStyle=pt[1];g.beginPath();g.arc(hx,Y(pt[0]),4,0,7);g.fill();g.strokeStyle=surf;g.lineWidth=2;g.stroke()});
    var pc=(xs[i]/S-1)*100;
    tip.innerHTML="<b>"+PF.num(xs[i],d)+"</b> <span style='color:var(--ink3)'>("+(pc>=0?'+':'−')+Math.abs(pc).toFixed(2)+"%)</span><br>"
      +(c.st.hrs?'Target':'Today')+" <b class='"+cls(yt[i])+"'>"+PF.inr(yt[i],true)+"</b><br>"
      +"Expiry <b class='"+cls(ye[i])+"'>"+PF.inr(ye[i],true)+"</b>"
      +(ch.wye?"<br><span style='color:var(--whatif)'>What-if</span> <b>"+PF.inr(ch.wyt[i],true)+"</b> / exp <b>"+PF.inr(ch.wye[i],true)+"</b>":"");
    tip.style.display='block';var tw2=tip.offsetWidth;var left=hx+12+tw2>w?hx-12-tw2:hx+12;
    tip.style.left=left+10+'px';tip.style.top='18px';
  }else tip.style.display='none';
}

function chipsUpdate(){
  if(!data)return;Object.keys(chips).forEach(function(n){var b=data.books[n],el=chips[n],r=snap&&snap.scrips[n],f=r&&r.fut;
    q(el,'px').textContent=f&&f.ltp!=null?PF.num(f.ltp,b?dec(b):2):'—';
    var pl=q(el,'pl');if(b&&b.legs&&b.legs.length&&b.S0){var v=PF.pnl(b,axisS(n,b),tauNow(),0);
      pl.textContent='Book '+PF.inr(v,true);pl.className=v>=0?'lt-g':'lt-l'}else{pl.textContent='flat';pl.className=''}
    var c=cards[n];if(c){var lp=q(c.el,'lp');var S=b&&b.legs&&b.legs.length?axisS(n,b):(b&&b.axis_kind==='spot'?(r&&r.spot&&r.spot.ltp):(f&&f.ltp));
      lp.textContent=S!=null?PF.num(S,b?dec(b):2):'—'}
  })}

// ── market events card ──
var evWrap=document.getElementById('pf-events');
function renderEvents(){
  if(!evWrap||!meta||!meta.events)return;var seen={},rows=[];
  Object.keys(meta.events).forEach(function(n){meta.events[n].forEach(function(e){var k=e.title+e.at;if(!seen[k]){seen[k]={e:e,s:[]};rows.push(seen[k])}seen[k].s.push(n)})});
  rows.sort(function(a,b2){return a.e.in_min-b2.e.in_min});
  rows=rows.filter(function(r){return r.e.kind!=='pattern'||r.e.in_min<=24*60});
  q(evWrap,'list').innerHTML=rows.length?rows.map(function(r){var e=r.e,at=new Date(e.at);
    return"<div class='pf-ev'><span class='tm'>"+at.toLocaleString('en-IN',{timeZone:'Asia/Kolkata',weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})+"</span>"
      +"<span><b>"+esc(e.title)+"</b> <span class='lt-n'>· "+(r.s.length===6?'all scrips':r.s.join(', '))+" · "+dur(e.in_min)+(e.kind==='pattern'?' · pattern':e.kind==='release'?' · usual time':'')+"</span></span>"
      +(e.id?"<button type='button' data-evdel='"+e.id+"' aria-label='Remove event'>✕</button>":"")+"</div>"}).join(''):"<div class='pf-note'>Nothing in the next 72 h.</div>";
}
if(evWrap){
  evWrap.addEventListener('click',function(e){var b=e.target.closest('[data-evdel]');if(!b)return;
    fetch('/api/events/'+b.getAttribute('data-evdel')+'/delete',{method:'POST',credentials:'same-origin'}).then(loadMeta)});
  q(evWrap,'form').addEventListener('submit',function(e){e.preventDefault();var f=e.target,err=q(evWrap,'err');
    var sc=f.querySelector('select').value;
    fetch('/api/events',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({title:f.querySelector('[name=title]').value,at:f.querySelector('[name=at]').value,scrips:sc?[sc]:[]})})
     .then(function(r){return r.json().then(function(j){if(!r.ok)throw j.detail||'failed';return j})})
     .then(function(){f.reset();err.hidden=true;loadMeta()}).catch(function(m){err.textContent=String(m);err.hidden=false})});
}

function rescaleWi(n,oldS0,newS0){var c=cards[n];if(!oldS0||!newS0||oldS0===newS0)return;var f=newS0/oldS0;
  c.st.wi.forEach(function(L){if(L.closes)return;if(L.kind==='FUT')L.mark*=f;else L.F0*=f})}

function load(force){
  fetch('/api/payoff/books.json'+(force?'?force=1':''),{credentials:'same-origin'})
   .then(function(r){if(r.status===503)throw'No Kite session — log in to see live positions';if(!r.ok)throw'Positions unavailable (HTTP '+r.status+')';return r.json()})
   .then(function(d){var old=data;data=d;document.getElementById('pf-err').innerHTML='';
     var m=document.getElementById('pf-mode');m.textContent=d.mode==='paper'?'PAPER':'LIVE';m.className='pill '+(d.mode==='paper'?'pa':'pg');
     document.getElementById('pf-at').textContent='positions '+new Date(d.at).toLocaleTimeString('en-IN',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit',second:'2-digit'});
     Object.keys(cards).forEach(function(n){try{
       // Rebuild a card only when the book's shape changed — a rebuild would
       // reset a slider mid-drag; otherwise swap the numbers in.
       var b=d.books[n],c=cards[n],sig=b?JSON.stringify([b.error,b.realised,(b.legs||[]).map(function(L){return L.sym+L.qty}),(b.skipped||[]).length,b.nearest_expiry]):'';
       if(sig!==c.sig){c.sig=sig;c.st.wi=c.st.wi.filter(function(w){return!w.closes||(b.legs||[]).some(function(L){return L.sym===w.closes})});
         if(old&&old.books[n])rescaleWi(n,old.books[n].S0,b.S0);build(n)}
       else{if(old&&old.books[n])rescaleWi(n,old.books[n].S0,b.S0);c.b=b;renderLegs(n)}
       render(n,true)}catch(e){console.error(e)}});chipsUpdate()})
   .catch(function(m){document.getElementById('pf-err').innerHTML="<div class='pf-warn' style='margin:0 0 14px'>"+esc(m)+"</div>"});
}
function loadMeta(){return fetch('/api/tape/meta.json',{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.json()})
  .then(function(m){meta=m;renderEvents();if(data)Object.keys(cards).forEach(function(n){try{render(n,true)}catch(e){console.error(e)}})}).catch(function(){})}
document.getElementById('pf-ref').addEventListener('click',function(){load(true)});
Tape.on(function(s){snap=s;if(!data)return;chipsUpdate();Object.keys(cards).forEach(function(n){try{render(n)}catch(e){console.error(e)}})});
loadMeta();load(false);
setInterval(function(){if(!document.hidden)load(false)},60000);
setInterval(function(){if(!document.hidden)loadMeta()},30000);
var rz;window.addEventListener('resize',function(){clearTimeout(rz);rz=setTimeout(function(){Object.keys(cards).forEach(drawChart)},120)});
if(window.matchMedia)window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',function(){Object.keys(cards).forEach(drawChart)});
})();
</script>
"""
