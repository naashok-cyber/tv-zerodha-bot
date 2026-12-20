/* ── Open positions, grouped into structures ──────────────────────────────────
   The single renderer for open risk. It draws into #pos-wrap, so the same file
   serves the Desk card on /control and the Positions segment of /book — before
   this, the two drew the same rows from the same endpoint with two different
   sets of columns, and the agents Desk drew them a third way.

   Grouping is done server-side in app/structures.py and arrives ready on the
   `structures` key; nothing here re-derives a credit or a stop distance, so the
   two surfaces cannot drift apart by each doing the arithmetic its own way.

   After every successful load it dispatches `zb:book` on window with the whole
   payload. control-live.js listens for that to fill the Today hero, which is
   how the hero stays fed without a second fetch of the same JSON. */
(function(){
'use strict';
var wrap=document.getElementById('pos-wrap');if(!wrap)return;
var msg=document.getElementById('pos-msg');
var chipbar=document.getElementById('pos-chips');
var filter='';            /* '' = every underlying */
var last=null;

function esc(s){return (s==null?'':String(s)).replace(/[&<>"]/g,function(c){
return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function inr(x){if(x==null)return '—';
var s=x>0?'+':(x<0?'−':'');
return s+'₹'+Math.abs(Math.round(x)).toLocaleString('en-IN')}
function rup(x){return x==null?'—':'₹'+Math.round(x).toLocaleString('en-IN')}
function num(x,d){return x==null?'—':Number(x).toFixed(d==null?1:d)}
function cls(v){return v==null?'':(v>=0?'ok':'bd')}
function day(iso){
if(!iso)return '';
var p=iso.split('-');if(p.length!==3)return iso;
return p[2]+' '+['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+p[1]-1];
}

/* A stop within a few percent of the live price is about to fire; one within
   ten is worth looking at today. Anything wider is just context. */
function roomCls(p){return p==null?'':(p<5?'bd':(p<10?'wn':''))}

function legRow(l){
var strike=l.strike==null?'':(' '+l.strike);
return '<tr class="'+(l.role==='wing'?'wingleg':'')+'">'+
'<td>'+(l.role==='wing'?'<span class="wingmk">wing</span> ':'')+esc(l.tradingsymbol)+'</td>'+
'<td>'+esc(l.side)+'</td>'+
'<td class="tr">'+l.units+'</td>'+
'<td class="tr">'+num(l.entry_price,2)+'</td>'+
'<td class="tr">'+num(l.ltp,2)+'</td>'+
'<td class="tr '+cls(l.pnl)+'">'+inr(l.pnl)+'</td>'+
'<td class="tr">'+num(l.sl,2)+'</td>'+
'<td class="tr">'+num(l.delta,3)+'</td></tr>';
}

function card(s){
var meta=[];
if(s.expiry)meta.push(day(s.expiry));
meta.push(esc(s.program));
if(s.credit!=null)meta.push((s.credit>=0?'credit ':'debit ')+rup(Math.abs(s.credit)));
if(s.delta_units!=null)meta.push('Δ '+(s.delta_units>0?'+':'')+s.delta_units);

var risk='';
if(s.stop_room_pct!=null){
risk+='<span class="strc-r '+roomCls(s.stop_room_pct)+'">stop '+s.stop_room_pct+
'% away<span class="fdim"> · '+esc(s.stop_leg)+'</span></span>';
}
if(s.unprotected.length){
risk+='<span class="strc-r bd">'+s.unprotected.length+' short leg'+
(s.unprotected.length>1?'s':'')+' with no stop</span>';
}
if(!risk)risk='<span class="strc-r fdim">no stops recorded</span>';

return '<article class="strc">'+
'<div class="strc-h"><b>'+esc(s.underlying)+'</b>'+
'<span class="strc-l">'+esc(s.label)+'</span>'+
(s.paper?'<span class="pill pa">PAPER</span>':'')+
'<span class="strc-m '+cls(s.mtm)+'">'+inr(s.mtm)+'</span></div>'+
'<div class="strc-s">'+meta.join(' · ')+'</div>'+
'<div class="strc-risk">'+risk+'</div>'+
'<details class="strc-d"><summary>'+s.legs.length+' leg'+
(s.legs.length>1?'s':'')+'</summary>'+
'<div class="strc-t"><table><thead><tr><th>Symbol</th><th>Side</th>'+
'<th class="tr">Units</th><th class="tr">Entry</th><th class="tr">LTP</th>'+
'<th class="tr">P&amp;L</th><th class="tr">SL</th><th class="tr">Δ</th>'+
'</tr></thead><tbody>'+s.legs.map(legRow).join('')+'</tbody></table></div>'+
'</details></article>';
}

function chips(list){
if(!chipbar)return;
var us=[];list.forEach(function(s){if(us.indexOf(s.underlying)<0)us.push(s.underlying)});
if(us.length<2){chipbar.innerHTML='';return}
chipbar.innerHTML='<button class="fchip'+(filter?'':' on')+'" data-u="">All</button>'+
us.map(function(u){return '<button class="fchip'+(filter===u?' on':'')+
'" data-u="'+esc(u)+'">'+esc(u)+'</button>'}).join('');
}

function draw(){
if(!last)return;
var list=last.structures||[];
chips(list);
var shown=filter?list.filter(function(s){return s.underlying===filter}):list;
if(!shown.length){
wrap.innerHTML='<div class="strc-e">'+(list.length?
'Nothing open in '+esc(filter)+'.':'No open positions.')+'</div>';
}else{
wrap.innerHTML=shown.map(card).join('');
}
var t=last.totals||{};
var mg='';
if(last.margins){mg=Object.keys(last.margins).map(function(seg){
return seg+' '+rup(last.margins[seg].net)+' free'}).join(' · ')}
wrap.insertAdjacentHTML('beforeend','<div class="strc-f">Book Δ '+
num(t.net_delta_units)+' · vega '+num(t.net_vega)+' · θ '+
inr(t.net_theta_per_day)+'/day'+(mg?' · '+mg:'')+'</div>');
}

if(chipbar){chipbar.addEventListener('click',function(e){
var b=e.target.closest('button[data-u]');if(!b)return;
filter=b.getAttribute('data-u');draw();})}

function load(){
fetch('/commodity-agents/portfolio-greeks').then(function(r){
if(r.status===503)throw new Error('No Kite session — live positions unavailable');
if(!r.ok)throw new Error('Live positions unavailable (HTTP '+r.status+')');
return r.json()}).then(function(d){
last=d;draw();
window.dispatchEvent(new CustomEvent('zb:book',{detail:d}));
}).catch(function(e){
/* Keep whatever is already drawn: a stale book with a warning beats an
   empty panel that reads like a flat account. */
if(msg&&!last)msg.textContent=e.message;
else if(last)wrap.insertAdjacentHTML('beforeend',
'<div class="strc-f bd">'+esc(e.message)+'</div>');
});
}
load();setInterval(load,30000);
})();
