/* ── /control live script — shared by Home/Markets/Settings tabs ──────────────
   Summary poll → meters/pills/next-job (30s, also drives the emergency-stop/
   paper/mode watch-and-reload), schedule-rail re-marking, the Today hero, and
   the intraday sparkline. Open positions are book.js's job; this file only
   listens for the payload book.js already fetched, so the hero's MTM and the
   positions card can never show two different books. Every DOM lookup is
   null-guarded, so a tab missing some of these elements just no-ops for that
   piece rather than erroring. The page seeds
   window.__realized/__estop/__paper/__mode/__snaps first. */
(function(){
'use strict';
function $(i){return document.getElementById(i)}
function tok(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
var MTM=null;
function updateHero(){
var nEl=$('hero-net');if(!nEl)return;
var net=window.__realized+(MTM==null?0:MTM);
nEl.innerHTML=inr(net);
nEl.className='hero-pnl '+(net>0?'ok':(net<0?'bd':''))}
function inr(x){if(x==null)return '—';
var s=x>0?'+':(x<0?'−':'');
return s+'₹'+Math.abs(Math.round(x)).toLocaleString('en-IN')}
/* The open book is drawn by book.js — the one renderer both /control and
   /book use. It publishes the payload it already fetched; the Today hero
   subscribes rather than fetching the same JSON a second time. */
window.addEventListener('zb:book',function(e){
var d=e.detail||{};var t=d.totals||{};
MTM=t.open_mtm!=null?t.open_mtm:((d.structures||[]).length?null:0);
var mEl=$('hero-mtm');var tEl=$('hero-theta');
if(tEl)tEl.innerHTML=t.net_theta_per_day!=null?inr(t.net_theta_per_day)+'/day':'₹0/day';
if(mEl&&MTM!=null){mEl.innerHTML=inr(MTM);mEl.className=MTM>=0?'ok':'bd'}
updateHero();
});

/* ── summary poll: meters, kite pill, next job, rail, updated-at ── */
function inru(x){return '₹'+Math.abs(Math.round(x)).toLocaleString('en-IN')}
function barCls(p){return p>=100?'bbd':(p>=60?'bwn':'bok')}
function valCls(p){return p>=100?'bd':(p>=60?'wn':'ok')}
function setMeter(key,cur,max,money){
var b=$('m-'+key+'-b'),v=$('m-'+key+'-v');if(!b||!v)return;
var p=max>0?cur/max*100:0;
b.className='mb '+barCls(p);b.style.width=Math.min(p,100).toFixed(0)+'%';
v.className='mv '+valCls(p);
v.innerHTML=money?(inru(cur)+' / '+inru(max)):(cur+' / '+max)}
function remarkRail(){
var lis=document.querySelectorAll('.rail li[data-t]');
var now=new Date();var nowM=now.getHours()*60+now.getMinutes();
var nextFound=false;
lis.forEach(function(li){
if(li.getAttribute('data-en')!=='1')return;
var t=parseInt(li.getAttribute('data-t'),10);
var rs=li.querySelector('.rs');
if(t<=nowM){li.className='r-done';if(rs)rs.innerHTML='✓'}
else if(!nextFound){nextFound=true;li.className='r-next';if(rs)rs.innerHTML='● next'}
else{li.className='';if(rs)rs.innerHTML='–'}})}
function poll(){
fetch('/api/control/summary').then(function(r){if(!r.ok)throw 0;return r.json()})
.then(function(d){
if(d.emergency_stop!==window.__estop||d.paper!==window.__paper||
d.trade_mode!==window.__mode){location.reload();return}
window.__realized=d.realized;updateHero();
var rl=$('hero-real');if(rl){rl.innerHTML=inr(d.realized);
rl.className=d.realized>0?'ok':(d.realized<0?'bd':'')}
setMeter('loss',Math.round(d.today_loss),Math.round(d.max_loss),true);
setMeter('trades',d.trades_today,d.max_trades,false);
setMeter('pos',d.open_positions,d.max_positions,false);
setMeter('consec',d.consec_losses,d.consec_limit,false);
var k=$('pill-kite');if(k){k.className='pill '+(d.session_valid?'pg':'pr');
k.innerHTML='<span class="sdot"></span>Kite '+(d.session_valid?'OK':'INVALID')}
var nx=$('next-job');if(nx)nx.textContent=d.next_label?('next: '+d.next_label):'';
remarkRail();
var lut=$('lut');if(lut)lut.textContent='Updated '+new Date().toLocaleTimeString();
}).catch(function(){})}

/* commodity intelligence moved into _VOL_GRID_JS — the verdicts now ride on
   the volatility tiles for the same scrips, so this script no longer fetches
   /recommendations or iv-history at all. */

/* ── intraday sparkline (Today card) ── */
function daySpark(){
var box=$('day-spark');var s=window.__snaps||[];
if(!box||s.length<2)return;
var w=460,h=52,vals=s.map(function(p){return p[1]});
var min=Math.min.apply(null,vals.concat([0])),max=Math.max.apply(null,vals.concat([0]));
if(max===min)max=min+1;
var X=function(i){return 4+i*(w-58)/(vals.length-1)};
var Y=function(v){return h-5-(v-min)/(max-min)*(h-10)};
var pp=vals.map(function(v,i){return X(i).toFixed(1)+','+Y(v).toFixed(1)}).join(' ');
var lastV=vals[vals.length-1];
var col=lastV>=0?tok('--gain-b'):tok('--loss-b');
var svg='<svg viewBox="0 0 '+w+' '+h+'" style="width:100%;height:'+h+'px;display:block">';
if(min<0&&max>0)svg+='<line x1="4" y1="'+Y(0).toFixed(1)+'" x2="'+(w-54)+
'" y2="'+Y(0).toFixed(1)+'" stroke="'+tok('--line')+'" stroke-dasharray="3 3"/>';
svg+='<polyline points="'+pp+'" fill="none" stroke="'+col+
'" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
var lx=X(vals.length-1),ly=Y(lastV);
svg+='<circle cx="'+lx.toFixed(1)+'" cy="'+ly.toFixed(1)+'" r="3" fill="'+col+'"/>';
svg+='<text x="'+(lx+7).toFixed(1)+'" y="'+(ly+3.5).toFixed(1)+
'" style="font-size:10px;fill:'+tok('--ink2')+'">'+inr(lastV)+'</text></svg>';
box.innerHTML=svg}

poll();setInterval(poll,30000);
daySpark();remarkRail();setInterval(remarkRail,60000);
if(window.matchMedia)
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',
function(){daySpark()});
})();
