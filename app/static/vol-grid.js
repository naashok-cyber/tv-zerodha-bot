/* Small multiples + detail-on-demand, replacing the old single-chart monitor
   with its scrip dropdown. Every configured scrip is drawn at once as a bare
   trend-coloured sparkline; tapping one expands it in place to the full axed
   chart with drag-zoom, the stats readout, and that scrip's agent verdict.
   
   Data: /commodity-agents/{scrip}/iv-history — the LLM-free IV_SAMPLE run fires
   every COMMODITY_AGENTS_IV_SAMPLE_MIN (5 min default) during market hours,
   plus one richer sample per full debate cycle. Line colour comes from an
   EMA-slope hysteresis: red while IV expands (hurts short straddles), green
   while it contracts.
   
   This script also owns the commodity-agent verdicts that used to live in a
   separate Commodity Intelligence card — same scrips, same ATM IV / VRP
   numbers, so keeping them apart meant fetching iv-history twice per scrip. */
(function(){
'use strict';
var grid=document.getElementById('vg-grid');if(!grid)return;
var CA='/commodity-agents';
var MO=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
var rangeDays=parseInt(localStorage.getItem('vm-range')||'7',10);
var cache={};    /* scrip -> {pts,at,limit} */
var recs={};     /* scrip -> recommendation (or null) */
var tiles=[];
function $(i){return document.getElementById(i)}
function tok(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
function esc(s){return (s==null?'':String(s)).replace(/[&<>"]/g,function(c){
return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function msg(t){var e=$('vg-msg');if(e)e.textContent=t||''}
function flash(t){msg(t);setTimeout(function(){msg('')},6000)}
/* Only pull what the selected range can actually plot. The old single chart
   always asked for 2000 samples; six tiles doing that on a phone is 12k rows
   per load, and 7D of 5-min samples over a 14h MCX session is ~1200. */
function limitFor(d){return d<=1?300:(d<=3?800:(d<=7?1600:2000))}

/* ── data ───────────────────────────────────────────────────────────────── */
function fetchSeries(scrip,cb){
var need=limitFor(rangeDays),c=cache[scrip];
if(c&&c.limit>=need&&Date.now()-c.at<240000){cb(c.pts);return}
fetch(CA+'/'+scrip+'/iv-history?limit='+need)
.then(function(r){if(!r.ok)throw new Error('HTTP '+r.status);return r.json()})
.then(function(d){
var pts=(d.points||[]).map(function(p){return{
t:new Date(p.t),iv:p.iv*100,
rv:p.rv==null?null:p.rv*100,vrp:p.vrp==null?null:p.vrp*100}})
.filter(function(p){return isFinite(p.iv)&&!isNaN(p.t.getTime())});
cache[scrip]={pts:pts,at:Date.now(),limit:need};cb(pts)})
.catch(function(){msg('IV history unavailable');cb((c&&c.pts)||[])})}
function fetchRecs(cb){
fetch(CA+'/recommendations').then(function(r){if(!r.ok)throw 0;return r.json()})
.then(function(d){recs=d.recommendations||{};cb()})
.catch(function(){recs={};cb()})}

/* trend state per point: EMA slope + hysteresis -> clean runs, no flicker */
function trendStates(pts){
var st=new Array(pts.length).fill(0);
if(pts.length<3)return st;
var difs=[];for(var i=1;i<pts.length;i++)difs.push(pts[i].iv-pts[i-1].iv);
var m=0;difs.forEach(function(d){m+=d*d});
var thr=Math.min(.5,Math.max(.015,.45*Math.sqrt(m/difs.length)));
var ema=0,curSt=0;
for(var j=1;j<pts.length;j++){
ema=.25*(pts[j].iv-pts[j-1].iv)+.75*ema;
if(ema>thr)curSt=1;else if(ema<-thr)curSt=-1;
st[j]=curSt}
return st}
function visible(all){
if(rangeDays>=99||!all.length)return all;
var cutoff=all[all.length-1].t.getTime()-rangeDays*86400000;
return all.filter(function(p){return p.t.getTime()>=cutoff})}
function fmtHM(d){var h=d.getHours(),m=d.getMinutes();
return (h<10?'0':'')+h+':'+(m<10?'0':'')+m}

/* ── drawing ────────────────────────────────────────────────────────────── */
/* One renderer, two densities: collapsed tiles drop the axes, grid and date
   labels entirely (at the ~150px a two-up phone grid allows, chrome would eat
   the line), expanded tiles get the full chart the old monitor drew. */
/* draw() = full render + a snapshot of the result, so a drag-to-zoom selection
   repaints only snapshot + highlight per frame instead of re-rendering the
   whole series (and rewriting the stats DOM) on every pointermove. */
function draw(t){
drawCore(t);
if(!t.expanded)return;
if(!t.bg)t.bg=document.createElement('canvas');
t.bg.width=t.cv.width;t.bg.height=t.cv.height;
if(t.bg.width&&t.bg.height)t.bg.getContext('2d').drawImage(t.cv,0,0)}
function drawCore(t){
var all=(cache[t.c]&&cache[t.c].pts)||[];
var canvas=t.cv,ctx=t.ctx,big=t.expanded;
var dpr=window.devicePixelRatio||1;
var W=canvas.parentElement.clientWidth,H=canvas.clientHeight||62;
if(W<=0)return;
canvas.width=W*dpr;canvas.height=H*dpr;
ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,W,H);
/* basePts = range-filtered (trading-hours-only, no calendar gaps to plot);
   pts = basePts further sliced to the active drag-zoom window, if any. The
   stats always read basePts (below) so zooming into an older window never
   makes the "current IV" reading look stale. */
var basePts=visible(all);
var pts=basePts;
if(big&&t.zoom){
var zi0=Math.max(0,Math.min(t.zoom.i0,basePts.length-1));
var zi1=Math.max(zi0,Math.min(t.zoom.i1,basePts.length-1));
pts=basePts.slice(zi0,zi1+1)}
t.view={pts:pts,X:null,Y:null};
if(pts.length<2){
ctx.font='600 '+(big?12:10)+'px -apple-system,sans-serif';ctx.fillStyle=tok('--ink3');
ctx.textAlign='center';ctx.textBaseline='middle';
ctx.fillText(big?'Not enough IV samples yet':'no data',W/2,H/2);
stats(t,all,basePts,[]);return}
var st=trendStates(pts);
var pad=big?{l:46,r:14,t:12,b:24}:{l:2,r:2,t:7,b:5};
var iw=W-pad.l-pad.r,ih=H-pad.t-pad.b;
var lo=Infinity,hi=-Infinity;
pts.forEach(function(p){if(p.iv<lo)lo=p.iv;if(p.iv>hi)hi=p.iv});
var span=Math.max(.6,hi-lo);lo-=span*.1;hi+=span*.1;
/* index-based (not calendar-time-based) x-axis: every point gets equal
   width regardless of the real gap before it, so overnight/weekend gaps
   between trading sessions don't eat most of the chart's width. */
var X=function(i){return pts.length>1?pad.l+i/(pts.length-1)*iw:pad.l+iw/2};
var Y=function(v){return pad.t+(1-(v-lo)/(hi-lo))*ih};
t.view.X=X;t.view.Y=Y;
var cGrid=tok('--line-soft'),cInk3=tok('--ink3');
var cGain=tok('--gain-b'),cLoss=tok('--loss-b'),cNeut=tok('--ink3');
if(big){
/* y grid + % labels */
ctx.font='600 10.5px -apple-system,sans-serif';
ctx.textAlign='right';ctx.textBaseline='middle';
var stp=(hi-lo)>=8?2:((hi-lo)>=3?1:.5);
for(var v=Math.ceil(lo/stp)*stp;v<=hi;v+=stp){
var y=Y(v);
ctx.strokeStyle=cGrid;ctx.lineWidth=1;
ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(W-pad.r,y);ctx.stroke();
ctx.fillStyle=cInk3;
ctx.fillText(v.toFixed(stp<1?1:0)+'%',pad.l-7,y)}
/* x labels: hours for 1D, day starts otherwise */
ctx.textAlign='center';ctx.textBaseline='top';ctx.fillStyle=cInk3;
if(rangeDays<=1){
var step=Math.max(1,Math.floor(pts.length/6));
for(var i2=0;i2<pts.length;i2+=step)
ctx.fillText(fmtHM(pts[i2].t),X(i2),H-pad.b+7);
/* session-break marker: a "1D" window can still straddle two trading
   sessions (e.g. late yesterday + early today) since there's no
   overnight data to separate them visually otherwise */
var lastDay1=pts[0].t.getFullYear()+'-'+pts[0].t.getMonth()+'-'+pts[0].t.getDate();
for(var i5=1;i5<pts.length;i5++){
var dk1=pts[i5].t.getFullYear()+'-'+pts[i5].t.getMonth()+'-'+pts[i5].t.getDate();
if(dk1!==lastDay1){
lastDay1=dk1;
ctx.save();ctx.strokeStyle=cGrid;ctx.setLineDash([3,3]);
ctx.beginPath();ctx.moveTo(X(i5),pad.t);ctx.lineTo(X(i5),H-pad.b);ctx.stroke();
ctx.restore()}}}
else{
var lastDay=null,dayIdx=0;
var skip=rangeDays>=99?2:1;
for(var i3=0;i3<pts.length;i3++){
var dk=pts[i3].t.getFullYear()+'-'+pts[i3].t.getMonth()+'-'+pts[i3].t.getDate();
if(dk!==lastDay){
lastDay=dk;dayIdx++;
if(i3>0){ctx.strokeStyle=cGrid;
ctx.beginPath();ctx.moveTo(X(i3),pad.t);ctx.lineTo(X(i3),H-pad.b);ctx.stroke()}
if(dayIdx%skip===0)
ctx.fillText(pts[i3].t.getDate()+' '+MO[pts[i3].t.getMonth()],X(i3),H-pad.b+7)}}}}
/* one quiet area fill under the whole curve */
ctx.beginPath();ctx.moveTo(X(0),H-pad.b);
for(var j=0;j<pts.length;j++)ctx.lineTo(X(j),Y(pts[j].iv));
ctx.lineTo(X(pts.length-1),H-pad.b);ctx.closePath();
ctx.globalAlpha=.05;ctx.fillStyle=tok('--ink');ctx.fill();ctx.globalAlpha=1;
/* trend-coloured line segments */
function col(i){return st[i]===1?cLoss:(st[i]===-1?cGain:cNeut)}
var i0=0;
for(var k=1;k<=pts.length;k++){
if(k===pts.length||col(k)!==col(i0)){
var end=Math.min(k,pts.length-1);
ctx.beginPath();ctx.moveTo(X(i0),Y(pts[i0].iv));
for(var q=i0+1;q<=end;q++)ctx.lineTo(X(q),Y(pts[q].iv));
ctx.strokeStyle=col(i0);ctx.lineWidth=big?2.2:1.7;
ctx.lineJoin='round';ctx.lineCap='round';ctx.stroke();
i0=k}}
/* endpoint */
var li=pts.length-1,lx=X(li),ly=Y(pts[li].iv),lc=col(li);
ctx.globalAlpha=.22;
ctx.beginPath();ctx.arc(lx,ly,big?8:5,0,Math.PI*2);ctx.fillStyle=lc;ctx.fill();
ctx.globalAlpha=1;
ctx.beginPath();ctx.arc(lx,ly,big?3.5:2.4,0,Math.PI*2);ctx.fillStyle=lc;ctx.fill();
/* stats always reflect the full (unzoomed) range so "current IV" never reads
   as stale just because the chart is zoomed into an older window */
stats(t,all,basePts,trendStates(basePts))}

function stats(t,all,pts,st){
var r=t.r;
function set(k,v){var e=r[k];if(e)e.textContent=v}
if(!pts.length){
if(r.iv)r.iv.innerHTML='&mdash;';
if(r.state){r.state.className='vm-state vm-std';r.state.textContent='no data'}
['open','rangev','rv','vrp'].forEach(function(k){
var e=r[k];if(e)e.innerHTML='&mdash;'});
return}
var last=pts[pts.length-1];
set('iv',last.iv.toFixed(1)+'%');
/* reference = newest sample at least 24h old (MCX sessions span midnight) */
var refT=last.t.getTime()-86400000,d0=0;
for(var i=pts.length-1;i>=0;i--){if(pts[i].t.getTime()<=refT){d0=i;break}}
var open=pts[d0].iv,delta=last.iv-open;
var lo=Infinity,hi=-Infinity;
all.forEach(function(p){if(p.iv<lo)lo=p.iv;if(p.iv>hi)hi=p.iv});
set('open',open.toFixed(1)+'%');
set('rangev',lo.toFixed(1)+' – '+hi.toFixed(1)+'%');
set('rv',last.rv==null?'—':last.rv.toFixed(1)+'%');
set('vrp',last.vrp==null?'—':((last.vrp>=0?'+':'−')+Math.abs(last.vrp).toFixed(1)+' pts'));
var s=st.length?st[st.length-1]:0;
/* A 153px two-up tile can't hold "Contracting · −6.2 pts / 24h" on one line —
   it wraps and shoves the sparkline down. Collapsed tiles show the 24h delta
   alone; the pill's colour already carries the trend, and pairing an arrow
   with a signed number just reads as a double negative. Note the two can
   legitimately disagree (green "−0.0 pts" = EMA turning up on a flat day),
   which is exactly why the word only appears when there's room for it. */
var dTxt=(delta>=0?'+':'−')+Math.abs(delta).toFixed(1)+' pts';
var word=s===1?'Expanding':(s===-1?'Contracting':'Steady');
if(r.state){
r.state.className='vm-state '+(s===1?'vm-exp':(s===-1?'vm-con':'vm-std'));
r.state.textContent=t.expanded?(word+' · '+dTxt+' / 24h'):dTxt}}

/* ── agent verdict, folded into the tile ────────────────────────────────── */
function badge(rec){
if(!rec)return {cls:'pm',txt:'NO DATA'};
if(rec.risk_vetoed)return {cls:'pa',txt:'RISK VETO'};
var cls=rec.direction==='SELL'?'pr':(rec.direction==='BUY'?'pg':'pm');
var txt=rec.direction==='NO_TRADE'?'NO TRADE':rec.direction;
if(rec.status&&rec.status!=='PROPOSED')txt+=' · '+rec.status;
return {cls:cls,txt:txt}}
function applyRec(t){
var rec=recs[t.c],r=t.r,b=badge(rec);
if(r.badge){r.badge.className='pill '+b.cls;r.badge.textContent=b.txt}
function pair(k,vk,show,val){
var ke=r[k],ve=r[vk];if(!ke||!ve)return;
ke.hidden=!show;ve.hidden=!show;if(show)ve.textContent=val}
pair('confk','conf',!!(rec&&rec.confidence!=null),
rec?Math.round(rec.confidence*100)+'%':'');
pair('sizek','size',!!(rec&&rec.suggested_lots!=null),
rec?rec.suggested_lots+' lot'+(rec.suggested_lots===1?'':'s'):'');
if(r.sum)r.sum.innerHTML=(rec&&rec.reasoning_summary)?
esc(rec.reasoning_summary.slice(0,220)):'';
if(r.btns){
var out='';
/* A verdict is answered in one place — the Inbox at the top of Home, where
   every pending decision from every engine queues together. This tile states
   the verdict and points there; it used to carry its own Approve, which meant
   the same recommendation had two buttons and two confirm flows. */
if(rec&&rec.status==='PROPOSED'&&!rec.risk_vetoed&&rec.direction!=='NO_TRADE'){
out+='<a class="btn bg2" style="text-decoration:none" href="/control#home">'+
'Answer in Inbox</a>'}
out+='<button class="btn bn" type="button" data-trade="'+esc(t.c)+'">Trade</button>';
out+='<a class="btn bm" style="text-decoration:none" href="'+CA+'/analyze?t='+
encodeURIComponent(t.c)+'">Analyze</a>';
r.btns.innerHTML=out}}
/* ── expand / collapse ──────────────────────────────────────────────────── */
/* Every tile starts expanded (the full chart is the useful view); a header tap
   collapses just that tile and is remembered in localStorage['vg-closed'].
   Not an accordion any more — all six stack one below the other. */
function closedSet(){try{return JSON.parse(localStorage.getItem('vg-closed')||'[]')}catch(e){return[]}}
function setExpanded(t,on){
if(t.expanded===on)return;
t.expanded=on;t.zoom=null;
t.el.classList.toggle('on',on);
t.el.setAttribute('aria-expanded',on?'true':'false');
/* touch-action:none while expanded — the chart owns the whole gesture and
   decides itself (see bind(): direction lock). pan-y let iOS claim any drag
   that drifted vertically and cancel the selection half-way. Collapsed tiles
   leave touch alone so a horizontal swipe still moves the tab carousel. */
t.cv.style.touchAction=on?'none':'';
t.tip.style.display='none'}
function setOpen(scrip,on){
tiles.forEach(function(t){if(t.c===scrip)setExpanded(t,on)});
var cl=tiles.filter(function(t){return!t.expanded}).map(function(t){return t.c});
try{localStorage.setItem('vg-closed',JSON.stringify(cl))}catch(e){}
syncReset();
/* Redraw synchronously, not via rAF: the .on class change is already applied
   to layout, so reading clientWidth/Height here yields the new box — while a
   rAF callback never fires at all if the page isn't compositing, which leaves
   the expanded tile showing its 62px sparkline bitmap stretched over 190px.
   Panel height changes too; the ResizeObserver in _SWIPE_JS repins the
   carousel off that. */
tiles.forEach(function(t){draw(t)})}
/* "Reset zoom" (and a double-tap on a chart) returns to the full range but
   keeps the tile expanded. */
function syncReset(){var b=$('vg-collapse');if(!b)return;
b.style.display=tiles.some(function(t){return t.zoom})?'inline-flex':'none'}
function resetZoom(t){t.zoom=null;draw(t);syncReset()}

/* ── per-tile pointer handling (tooltip + drag-to-zoom, expanded only) ──── */
var ZOOM_MIN_PX=10,LOCK_PX=8;
/* momentum after a scroll-mode touch, so the page doesn't stop dead */
var glideRaf=null;
function stopGlide(){if(glideRaf){cancelAnimationFrame(glideRaf);glideRaf=null}}
function glide(v){stopGlide();var last=null;
function step(ts){if(last!==null){var dt=ts-last;window.scrollBy(0,v*dt);v*=Math.pow(.995,dt)}
last=ts;if(Math.abs(v)>.02)glideRaf=requestAnimationFrame(step);else glideRaf=null}
if(Math.abs(v)>.05)glideRaf=requestAnimationFrame(step)}
function bind(t){
function nearest(mx){
var best=0,bd=Infinity;
for(var i=0;i<t.view.pts.length;i++){
var d=Math.abs(t.view.X(i)-mx);if(d<bd){bd=d;best=i}}
return best}
function showTip(mx){
if(!t.view.pts.length||!t.view.X)return;
var i=nearest(mx),p=t.view.pts[i];
t.tip.style.display='block';
t.tip.style.left=t.view.X(i)+'px';
t.tip.style.top=t.view.Y(p.iv)+'px';
t.tip.textContent=p.t.getDate()+' '+MO[p.t.getMonth()]+' '+fmtHM(p.t)+
' · '+p.iv.toFixed(1)+'%'}
var bandRaf=null;
function band(x0,x1){
/* one paint per frame, from the snapshot — never a full redraw mid-drag */
if(bandRaf)return;
bandRaf=requestAnimationFrame(function(){bandRaf=null;
if(!t.drag||!t.bg)return;
var c=t.ctx,W=t.cv.clientWidth,H=t.cv.clientHeight||240,lo=Math.min(t.drag.x0,t.drag.x1),hi=Math.max(t.drag.x0,t.drag.x1);
c.save();c.setTransform(1,0,0,1,0,0);c.clearRect(0,0,t.cv.width,t.cv.height);c.drawImage(t.bg,0,0);c.restore();
c.fillStyle=tok('--accent');c.globalAlpha=.14;c.fillRect(lo,0,hi-lo,H);c.globalAlpha=1;
c.strokeStyle=tok('--accent');c.lineWidth=1;c.setLineDash([4,3]);
c.beginPath();c.moveTo(lo,0);c.lineTo(lo,H);c.moveTo(hi,0);c.lineTo(hi,H);c.stroke();
c.setLineDash([]);
/* live label: the window you're about to zoom into */
if(t.view.pts.length){var a=t.view.pts[nearest(lo)].t,b=t.view.pts[nearest(hi)].t,
lab=a.getDate()+' '+MO[a.getMonth()]+' '+fmtHM(a)+' → '+b.getDate()+' '+MO[b.getMonth()]+' '+fmtHM(b);
c.font='600 11px -apple-system,sans-serif';var tw=c.measureText(lab).width+12,lx=Math.min(Math.max((lo+hi)/2-tw/2,2),W-tw-2);
c.fillStyle=tok('--surface');c.globalAlpha=.92;c.fillRect(lx,4,tw,18);c.globalAlpha=1;
c.fillStyle=tok('--accent');c.textAlign='left';c.textBaseline='middle';c.fillText(lab,lx+6,13)}})}
t.cv.addEventListener('pointerdown',function(ev){
if(!t.expanded)return;
var r=t.cv.getBoundingClientRect();
stopGlide();
t.drag={x0:ev.clientX-r.left,x1:ev.clientX-r.left,y0:ev.clientY,lastY:ev.clientY,lastT:ev.timeStamp||Date.now(),
v:0,mode:null,moved:false,touch:ev.pointerType!=='mouse'};
try{t.cv.setPointerCapture(ev.pointerId)}catch(e){}});
t.cv.addEventListener('pointermove',function(ev){
if(!t.expanded)return;
var r=t.cv.getBoundingClientRect(),mx=ev.clientX-r.left;
if(t.drag){
var d=t.drag;
/* Direction lock: the first ~8 px decide select (sideways) or scroll
   (vertical) for the rest of the touch, so a finger drifting off-axis
   can't flip a half-made selection into a scroll or vice versa. */
if(!d.mode){var dx=Math.abs(mx-d.x0),dy=Math.abs(ev.clientY-d.y0);
if(Math.max(dx,dy)>=LOCK_PX)d.mode=dx>=dy?'select':'scroll'}
if(d.mode==='select'){d.x1=mx;d.moved=Math.abs(d.x1-d.x0)>ZOOM_MIN_PX;
t.tip.style.display='none';if(d.moved)band(d.x0,d.x1);return}
if(d.mode==='scroll'){
if(d.touch){var now=ev.timeStamp||Date.now(),dyp=d.lastY-ev.clientY,dt=Math.max(1,now-d.lastT);
window.scrollBy(0,dyp);d.v=.8*(dyp/dt)+.2*d.v;d.lastY=ev.clientY;d.lastT=now}
t.tip.style.display='none';return}
return}
showTip(mx)});
function endDrag(){
if(t.drag&&t.drag.mode==='scroll'){var v=t.drag.v;t.drag=null;glide(v);return}
if(t.drag&&t.drag.moved&&t.view.pts.length>3){
var i0=nearest(Math.min(t.drag.x0,t.drag.x1));
var i1=nearest(Math.max(t.drag.x0,t.drag.x1));
if(i1-i0>=2){var base=t.zoom?t.zoom.i0:0;t.zoom={i0:base+i0,i1:base+i1}}}
t.drag=null;draw(t);syncReset()}
t.cv.addEventListener('dblclick',function(){if(t.expanded&&t.zoom)resetZoom(t)});
t.cv.addEventListener('pointerup',endDrag);
/* pointercancel = the browser took the gesture (scroll, system swipe): drop the
   half-made selection instead of zooming into it */
t.cv.addEventListener('pointercancel',function(){var had=t.drag&&t.drag.moved;t.drag=null;
t.tip.style.display='none';if(had)draw(t)});
t.cv.addEventListener('pointerleave',function(){if(!t.drag)t.tip.style.display='none'});
/* The Trade button sits inside the expanded body, where a tap would otherwise
   bubble to the tile's own expand/collapse handler. */
grid.addEventListener('click',function(ev){
var b=ev.target.closest&&ev.target.closest('[data-trade]');
if(!b)return;
ev.stopPropagation();
if(window.zbTrade)window.zbTrade(b.getAttribute('data-trade'))});

/* Collapsed: the whole tile expands. Expanded: only the header collapses, so
   dragging the chart or reaching for Approve can't fold the tile away. */
t.el.addEventListener('click',function(ev){
if(ev.target.closest('button,a'))return;
if(t.expanded&&!ev.target.closest('.vgt-h'))return;
setOpen(t.c,!t.expanded)});
t.el.addEventListener('keydown',function(ev){
if(ev.key!=='Enter'&&ev.key!==' ')return;
if(ev.target!==t.el)return;
ev.preventDefault();setOpen(t.c,!t.expanded)})}

/* ── wiring ─────────────────────────────────────────────────────────────── */
Array.prototype.forEach.call(grid.querySelectorAll('.vgt'),function(el){
var cv=el.querySelector('[data-r="cv"]');
var t={c:el.getAttribute('data-c'),el:el,cv:cv,ctx:cv.getContext('2d'),
tip:el.querySelector('[data-r="tip"]'),expanded:false,zoom:null,drag:null,
view:{pts:[],X:null,Y:null},r:{}};
['badge','iv','state','open','rangev','rv','vrp','confk','conf','sizek','size',
'sum','btns'].forEach(function(k){t.r[k]=el.querySelector('[data-r="'+k+'"]')});
tiles.push(t);bind(t)});

var seg=$('vg-range');
if(seg){
seg.querySelectorAll('button').forEach(function(b){
b.classList.toggle('on',parseInt(b.getAttribute('data-d'),10)===rangeDays)});
seg.addEventListener('click',function(ev){
var b=ev.target.closest('button');if(!b)return;
seg.querySelectorAll('button').forEach(function(x){x.classList.remove('on')});
b.classList.add('on');
rangeDays=parseInt(b.getAttribute('data-d'),10);
try{localStorage.setItem('vm-range',String(rangeDays))}catch(e){}
tiles.forEach(function(t){t.zoom=null});syncReset();
load()})}
var cb=$('vg-collapse');
if(cb)cb.addEventListener('click',function(){tiles.forEach(function(t){t.zoom=null});tiles.forEach(draw);syncReset()});

function load(){
tiles.forEach(function(t){fetchSeries(t.c,function(){draw(t)})});
fetchRecs(function(){tiles.forEach(applyRec)})}
var raf=null;
function redraw(){if(raf)cancelAnimationFrame(raf);
raf=requestAnimationFrame(function(){tiles.forEach(draw)})}
if(window.ResizeObserver)new ResizeObserver(redraw).observe(grid);
if(window.matchMedia)
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',redraw);

var closed=closedSet();
tiles.forEach(function(t){setExpanded(t,closed.indexOf(t.c)<0)});
tiles.forEach(draw);
load();setInterval(load,300000);
})();
