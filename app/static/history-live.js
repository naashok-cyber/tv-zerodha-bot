/* ── /history live script — equity curve + activity-feed filters ──────────────
   Split out of _CONTROL_LIVE_JS: these two elements moved to the History tab
   (Performance/Scorecard/Activity review), so Home no longer needs them and
   History doesn't need Home's positions/summary-poll/commodity-agents fetches.
   Page seeds window.__perf first. */
(function(){
'use strict';
function $(i){return document.getElementById(i)}
function tok(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
function inr(x){if(x==null)return '—';
var s=x>0?'+':(x<0?'−':'');
return s+'₹'+Math.abs(Math.round(x)).toLocaleString('en-IN')}

/* ── equity curve (Performance card) ── */
function eqChart(){
var box=$('eq-chart');if(!box)return;
var days=(window.__perf||{}).days||[];
if(days.length<2){box.innerHTML='<div style="padding:0 16px 14px;font-size:.76em;'+
'color:#8E8E93">Not enough closed trades yet — the curve appears after a few sessions.</div>';return}
var cum=[];var c=0;
days.forEach(function(d){c+=d[1];cum.push(c)});
var w=560,h=180,pl=46,pr=14,pt=10,pb=20;
var min=Math.min.apply(null,cum.concat([0])),max=Math.max.apply(null,cum.concat([0]));
if(max===min)max=min+1;
var X=function(i){return pl+i*(w-pl-pr)/(cum.length-1)};
var Y=function(v){return pt+(1-(v-min)/(max-min))*(h-pt-pb)};
var NS='http://www.w3.org/2000/svg';
function mk(n,a){var e=document.createElementNS(NS,n);
for(var k in a)e.setAttribute(k,a[k]);return e}
var svg=mk('svg',{viewBox:'0 0 '+w+' '+h});
svg.style.width='100%';svg.style.display='block';
var ACC=tok('--accent');
for(var i=0;i<=4;i++){
var gv=min+(max-min)*i/4;
svg.appendChild(mk('line',{x1:pl,y1:Y(gv),x2:w-pr,y2:Y(gv),stroke:tok('--line-soft')}));
var t=mk('text',{x:pl-6,y:Y(gv)+3.5,'text-anchor':'end'});
t.style.cssText='font-size:9.5px;fill:'+tok('--ink3');
t.textContent=Math.abs(gv)>=1000?(gv/1000).toFixed(1)+'k':Math.round(gv);
svg.appendChild(t)}
if(min<0&&max>0)svg.appendChild(mk('line',{x1:pl,y1:Y(0),x2:w-pr,y2:Y(0),stroke:tok('--line')}));
var line=cum.map(function(v,i){return X(i).toFixed(1)+','+Y(v).toFixed(1)}).join(' ');
var y0=Y(Math.max(min,0));
svg.appendChild(mk('polygon',{points:pl+','+y0+' '+line+' '+X(cum.length-1)+','+y0,
fill:ACC,'fill-opacity':'.10'}));
svg.appendChild(mk('polyline',{points:line,fill:'none',stroke:ACC,
'stroke-width':2,'stroke-linejoin':'round'}));
var li=cum.length-1;
svg.appendChild(mk('circle',{cx:X(li),cy:Y(cum[li]),r:3.5,fill:ACC}));
var lt=mk('text',{x:X(li)-6,y:Y(cum[li])-8,'text-anchor':'end'});
lt.style.cssText='font-size:10.5px;font-weight:700;fill:'+tok('--ink');
lt.textContent=inr(cum[li]);svg.appendChild(lt);
var MO=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
[0,Math.floor(days.length/2),days.length-1].forEach(function(ix){
var t2=mk('text',{x:X(ix),y:h-5,
'text-anchor':ix===0?'start':(ix===days.length-1?'end':'middle')});
t2.style.cssText='font-size:9.5px;fill:'+tok('--ink3');
var dd=new Date(days[ix][0]);
t2.textContent=dd.getDate()+' '+MO[dd.getMonth()];
svg.appendChild(t2)});
var tip=$('eq-tip');
if(!tip){tip=document.createElement('div');tip.id='eq-tip';
tip.style.cssText='position:fixed;pointer-events:none;background:var(--surface);'+
'border:1px solid var(--line);border-radius:7px;padding:5px 9px;'+
'font-size:12px;color:var(--ink);box-shadow:var(--shadow);'+
'display:none;z-index:50;font-variant-numeric:tabular-nums';
document.body.appendChild(tip)}
var cross=mk('line',{y1:pt,y2:h-pb,stroke:tok('--line'),visibility:'hidden'});
var dot=mk('circle',{r:3.5,fill:ACC,visibility:'hidden'});
svg.appendChild(cross);svg.appendChild(dot);
svg.addEventListener('mousemove',function(ev){
var r=svg.getBoundingClientRect();
var fx=(ev.clientX-r.left)/r.width*w;
var i2=Math.round((fx-pl)/((w-pl-pr)/(cum.length-1)));
i2=Math.max(0,Math.min(cum.length-1,i2));
cross.setAttribute('x1',X(i2));cross.setAttribute('x2',X(i2));
cross.setAttribute('visibility','visible');
dot.setAttribute('cx',X(i2));dot.setAttribute('cy',Y(cum[i2]));
dot.setAttribute('visibility','visible');
tip.style.display='block';tip.style.left=(ev.clientX+12)+'px';
tip.style.top=(ev.clientY-8)+'px';
tip.innerHTML=days[i2][0]+' · day '+inr(days[i2][1])+' · cum '+inr(cum[i2])});
svg.addEventListener('mouseleave',function(){
cross.setAttribute('visibility','hidden');dot.setAttribute('visibility','hidden');
tip.style.display='none'});
box.innerHTML='';box.appendChild(svg)}

/* ── activity-feed filters ── */
document.querySelectorAll('.fchip').forEach(function(ch){
ch.addEventListener('click',function(){
document.querySelectorAll('.fchip').forEach(function(x){x.classList.remove('on')});
ch.classList.add('on');
var f=ch.getAttribute('data-f');
document.querySelectorAll('#feed li').forEach(function(li){
li.style.display=(f==='all'||li.getAttribute('data-k')===f)?'':'none'})})});

eqChart();
if(window.matchMedia)
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',function(){eqChart()});
})();
