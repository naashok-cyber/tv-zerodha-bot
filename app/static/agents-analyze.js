/* Commodity Agents — manual analysis runner.
 *
 * Pressing Analyze spends real model budget, so the page shows what a run will
 * cost and whether the backend can run at all before enabling the button, then
 * streams stage progress while the agents work.
 */
const API='/commodity-agents';
const TICKERS=['NIFTY','BANKNIFTY','NATURALGAS','CRUDEOILM','GOLDM','SILVERM'];
const ALIASES={NG:'NATURALGAS',NATGAS:'NATURALGAS',CRUDE:'CRUDEOILM',OIL:'CRUDEOILM',
BN:'BANKNIFTY',BNF:'BANKNIFTY',NF:'NIFTY',AU:'GOLDM',AG:'SILVERM',GOLD:'GOLDM',SILVER:'SILVERM',
CRUDEOIL:'CRUDEOILM'};
let sel=null,poller=null,runStartedAt=null;
localStorage.removeItem('ca_token'); // legacy token storage — now cookie-session auth
function hdrs(){return {'Content-Type':'application/json'}}
function toast(m){const t=document.getElementById('toast');t.textContent=m;
t.classList.remove('hidden');setTimeout(()=>t.classList.add('hidden'),4000)}
function esc(s){return (s??'').toString().replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function api(path,opts){const r=await fetch(API+path,Object.assign({headers:hdrs()},opts||{}));
if(r.status===401){location.href='/login?next='+encodeURIComponent(location.pathname);throw new Error('401')}
if(!r.ok){const d=await r.json().catch(()=>({detail:r.status}));toast(d.detail||('HTTP '+r.status));throw new Error(r.status)}
return r.json()}
function renderChips(){const c=document.getElementById('chips');
c.innerHTML=TICKERS.map(t=>'<span class="chip'+(t===sel?' sel':'')+'" onclick="pickAndRestore(\''+t+'\')">'+t+'</span>').join('')}
function pick(t){sel=t;document.getElementById('ticker').value=t;renderChips();
try{localStorage.setItem('ca_last_ticker',t)}catch(e){}}
// Show whatever analysis is already stored for this ticker. Without this the
// only way to see a result is to trigger a fresh (paid) run.
async function restore(t){
if(poller)return;                       // a live run is already driving the view
const el=document.getElementById('result');
el.innerHTML='<div class="card dim">Loading last analysis for '+esc(t)+'&#8230;</div>';
let d;try{d=await api('/'+t+'/runs/latest')}catch(e){el.innerHTML='';return}
if(poller)return;                       // user hit Analyze while this was in flight
if(!d.run){el.innerHTML=capacityNote(d)+'<div class="card dim">No analysis stored for '+esc(t)+
' yet &#8212; tap Analyze to run one.</div>';return}
if(d.run.status==='RUNNING'){           // a scheduled run is mid-flight: follow it
document.getElementById('progress').classList.remove('hidden');
document.getElementById('progTitle').textContent='Running agents on '+t+'&#8230;';
runStartedAt=new Date(d.run.started_at).getTime();
el.innerHTML='';
poller=setInterval(()=>pollRun(t),2500);renderStages(d.run);return}
document.getElementById('progress').classList.add('hidden');
renderResult(d.run,true);
el.insertAdjacentHTML('afterbegin',capacityNote(d))}
function capacityReasons(r){const b=[];
if(r.indexOf('open commodity positions')>=0)b.push('the position limit is reached');
if(r.indexOf('margin')>=0)b.push('there is no free margin');
if(r.indexOf('daily loss')>=0)b.push('the daily loss limit is hit');
return b.length?b.join(' and '):'the account has no room for a new trade'}
// Scheduled runs stop analysing once the book is at the position cap, so the
// result on screen can be older than the usual cadence implies. Say so, rather
// than letting a stale card look current — Analyze still works by hand.
function capacityNote(d){const s=d.capacity_skip;if(!s)return '';
return '<div class="card dim" style="border-left:3px solid var(--amber)">'+
'<b>Scheduled analysis is paused</b> &#8212; '+capacityReasons(s.reason||'')+
', so the automatic runs are skipping this ticker and anything below may be '+
'older than usual. Tap <b>Analyze</b> for a fresh read: a manual run goes '+
'through the position limit, so you can judge whether to rotate.</div>'}
// The gate can also stop a run the user just triggered: a manual press waives
// the position cap, but not the loss breaker or an empty margin account.
function capacityStopped(s){
return '<div class="card" style="border-left:3px solid var(--amber)">'+
'<b>Nothing was analysed</b> &#8212; the run stopped before the agents started '+
'because '+capacityReasons(s.reason||'')+'.</div>'}
function pickAndRestore(t){pick(t);restore(t)}
function ago(sec){if(sec<90)return 'just now';
if(sec<5400)return Math.round(sec/60)+' min ago';
const h=Math.round(sec/3600);return h+' hour'+(h===1?'':'s')+' ago'}
function resolveTicker(){let v=(document.getElementById('ticker').value||'').trim().toUpperCase();
if(!v&&sel)v=sel;v=ALIASES[v]||v;return TICKERS.includes(v)?v:null}
async function analyze(){
const t=resolveTicker();
if(!t){toast('Unknown ticker — pick one of: '+TICKERS.join(', '));return}
pick(t);
document.getElementById('goBtn').disabled=true;
document.getElementById('result').innerHTML='';
document.getElementById('progress').classList.remove('hidden');
document.getElementById('progTitle').textContent='Running agents on '+t+'…';
document.getElementById('stages').innerHTML='<div class="dim">starting…</div>';
runStartedAt=Date.now();
try{await api('/run',{method:'POST',body:JSON.stringify({commodity:t})})}
catch(e){ // 429 = a run is already going; just track it
if(!String(e.message).includes('429')){finishRun();return}}
if(poller)clearInterval(poller);
poller=setInterval(()=>pollRun(t),2500);pollRun(t)}
async function pollRun(t){
let d;try{d=await api('/'+t+'/runs/latest')}catch(e){return}
// A run can end without producing an analysis when the capacity gate stops it
// before the debate. That row is deliberately absent from `run`, so it has to
// be caught here or the poller spins forever on the previous result.
const cs=d.capacity_skip;
if(cs&&new Date(cs.at).getTime()>=runStartedAt-30000){
finishRun();document.getElementById('result').innerHTML=capacityStopped(cs);return}
const run=d.run;if(!run)return;
// only track a run that started at/after our trigger (30s grace for clock skew)
if(new Date(run.started_at).getTime() < runStartedAt-30000)return;
renderStages(run);
if(run.status!=='RUNNING'){finishRun();renderResult(run)}}
function renderStages(run){
let firstPending=run.stages.findIndex(s=>!s.done);
document.getElementById('stages').innerHTML=run.stages.map((s,i)=>{
let cls=s.done?'done':(i===firstPending&&run.status==='RUNNING'?'active':'');
return '<div class="stage"><span class="dot '+cls+'">'+(s.done?'&#10003;':'')+'</span>'+
'<span'+(s.done?'':' class="dim"')+'>'+s.label+'</span></div>'}).join('')}
function finishRun(){if(poller){clearInterval(poller);poller=null}
document.getElementById('goBtn').disabled=false}
function badge(rec){if(rec.risk_vetoed)return '<span class="badge b-veto">RISK VETO — NO TRADE</span>';
if(rec.direction==='SELL')return '<span class="badge b-sell">SELL</span>';
if(rec.direction==='BUY')return '<span class="badge b-buy">BUY</span>';
return '<span class="badge b-none">NO TRADE</span>'}
function renderResult(run,restored){
const el=document.getElementById('result');
if(run.status==='FAILED'){
el.innerHTML='<div class="card"><b>Run failed</b><div class="dim" style="margin-top:6px">'+
esc(run.error||'unknown error')+'</div></div>';return}
const rec=run.recommendation;
if(!rec){el.innerHTML='<div class="card dim">Run finished but produced no recommendation.</div>';return}
const conf=rec.confidence!=null?Math.round(rec.confidence*100)+'%':'—';
let dissent=(rec.dissenting_views||[]).map(v=>'<li>'+esc(v)+'</li>').join('');
let actions='';
if(rec.status==='PROPOSED'&&!rec.risk_vetoed&&rec.direction!=='NO_TRADE'){
actions='<div class="row" style="margin-top:12px">'+
'<a class="approve" style="text-decoration:none" href="/control#home">'+
'Answer in Inbox</a></div>'}
const why=(rec.plain_reasons||[]).map(v=>'<li>'+esc(v)+'</li>').join('');
const stamp=restored?'<div class="asof'+(run.stale?' stale':'')+'">Saved analysis from '+
ago(run.age_seconds||0)+(run.stale?' — over a day old, worth re-running':'')+'</div>':'';
el.innerHTML='<div class="card">'+
'<div class="row" style="justify-content:space-between"><b style="font-size:17px">'+esc(rec.commodity)+'</b>'+badge(rec)+'</div>'+
stamp+
(rec.headline?'<div class="headline">'+esc(rec.headline)+'</div>':'')+
(why?'<ul class="why">'+why+'</ul>':'')+
'<div class="dim" style="margin-top:10px">'+esc(rec.strategy_type)+' · confidence '+conf+
' · '+(run.status==='SKIPPED_REGIME'?'regime-gated (LLM round skipped)':'full debate')+'</div>'+
(rec.suggested_lots!=null?'<div style="margin-top:6px">Suggested size: <b>'+rec.suggested_lots+
' lot'+(rec.suggested_lots===1?'':'s')+'</b><span class="dim"> — from daily loss budget, '+
'worst-case per lot, and margin</span>'+(rec.suggested_lots===0?
' <b style="color:var(--amber)">(worst case exceeds budget — skip or reduce)</b>':'')+'</div>':'')+
(rec.strikes&&rec.strikes.length?'<div style="margin-top:8px"><b>Strikes:</b> '+esc(rec.strikes.join(', '))+'</div>':'')+
(rec.reasoning_summary?'<details><summary>Desk notes (the technical version)</summary>'+
'<div style="margin-top:6px">'+esc(rec.reasoning_summary)+'</div></details>':'')+
(run.analytics?renderAnalytics(run.analytics):'')+
(dissent?'<details><summary>Dissenting views ('+(rec.dissenting_views||[]).length+
')</summary><ul style="margin:6px 0 0 18px">'+dissent+'</ul></details>':'')+
'<details id="trailDet"><summary>Full reasoning trail</summary><pre id="trail">loading…</pre></details>'+
actions+'</div>';
loadIvChart(rec.commodity);
el.querySelector('#trailDet').addEventListener('toggle',async ev=>{
if(ev.target.open){const full=await api('/runs/'+run.run_id);
const t=document.getElementById('trail');
if(t)t.textContent=JSON.stringify({regime:full.regime,events:full.events,
trend_agent:full.trend_agent,event_agent:full.event_agent,vol_agent:full.vol_agent,
judge:full.judge,risk_guard:full.risk_guard},null,1)}},{once:false})}
function inr(x){if(x==null)return '&#8212;';
return '<span style="color:var(--'+(x>=0?'green':'red')+')">'+(x>=0?'+':'&#8722;')+
'&#8377;'+Math.abs(Math.round(x)).toLocaleString('en-IN')+'</span>'}
function renderAnalytics(a){
let h='<div style="margin-top:10px;border-top:1px solid var(--border);padding-top:10px">'+
'<b>Vol analytics</b>';
if(a.vrp){const v=a.vrp,pos=v.vrp_pts>=0;
h+='<div style="margin-top:6px">IV '+v.atm_iv_pct+'% vs realized '+v.realized_vol_pct+
'% &#8594; <b style="color:var(--'+(pos?'green':'red')+')">VRP '+(pos?'+':'')+v.vrp_pts+' pts</b></div>'+
'<div class="dim">'+esc(v.read)+'</div>'}
if(a.iv_trend&&a.iv_trend.direction!=='insufficient-history'){const tr=a.iv_trend;
const col=tr.direction==='expanding'?'var(--red)':(tr.direction==='contracting'?'var(--green)':'var(--fg)');
h+='<div style="margin-top:6px">IV trend: <b style="color:'+col+'">'+tr.direction.toUpperCase()+'</b>'+
(tr.change_pct!=null?' <span class="dim">('+(tr.change_pct>0?'+':'')+tr.change_pct+'% over last runs)</span>':'')+'</div>'}
else if(a.iv_trend){h+='<div class="dim" style="margin-top:6px">IV trend: not enough run history yet ('+
a.iv_trend.samples+' samples, need 6)</div>'}
if(a.term_structure){const ts=a.term_structure;
const tcol=ts.ratio>=1.05?'var(--green)':(ts.ratio<=0.95?'var(--dim)':'var(--fg)');
h+='<div style="margin-top:6px">Term structure: front '+ts.near_iv_pct+'% / next '+ts.next_iv_pct+
'% = <b style="color:'+tcol+'">&#215;'+ts.ratio+'</b></div><div class="dim">'+esc(ts.read)+'</div>'}
if(a.skew){const sk=a.skew;
h+='<div style="margin-top:6px">25&#916; skew: put '+sk.put_iv_pct+'% vs call '+sk.call_iv_pct+
'% = <b>'+(sk.rr_25d_pts>0?'+':'')+sk.rr_25d_pts+' pts</b></div><div class="dim">'+esc(sk.read)+'</div>'}
if(a.positioning&&a.positioning.pcr!=null){const po=a.positioning;
h+='<div style="margin-top:6px">Positioning (&#177;'+(po.band_pct||10)+'% band): PCR '+po.pcr+
(po.max_pain!=null?' &#183; max pain '+po.max_pain:'')+
(po.put_wall!=null?' &#183; put wall '+po.put_wall:'')+
(po.call_wall!=null?' &#183; call wall '+po.call_wall:'')+'</div>'}
if(a.india_vix!=null){h+='<div style="margin-top:6px">India VIX: <b>'+a.india_vix+'</b></div>'}
if(a.expected_move){const e=a.expected_move;
h+='<div style="margin-top:6px">Market-implied move: &#177;'+e.implied_move_pts+' pts ('+
e.implied_move_pct+'%) over '+e.days_to_expiry+'d';
if(e.realized_move_pts!=null)h+=' &#183; realized pace &#177;'+e.realized_move_pts+
' pts &#183; edge &#215;'+e.edge_ratio;
h+='</div><div class="dim">Straddle breakevens: '+e.breakeven_lower+' &#8212; '+e.breakeven_upper+'</div>'}
if(a.stress&&a.stress.rows&&a.stress.rows.length){
h+='<details><summary>Stress test ('+esc(a.stress.basis)+', IV shock +'+a.stress.iv_shock_pts+
' pts)</summary><table style="width:100%;margin-top:6px;font-size:12.5px;border-collapse:collapse">'+
'<tr class="dim" style="text-align:right"><td style="text-align:left">Move</td>'+
'<td>P&amp;L @ expiry</td><td>P&amp;L IV shock</td></tr>'+
a.stress.rows.map(r=>'<tr style="text-align:right"><td style="text-align:left">'+
(r.move_pct>0?'+':'')+r.move_pct+'%</td><td>'+inr(r.pnl_at_expiry)+'</td><td>'+
inr(r.pnl_iv_up5)+'</td></tr>').join('')+'</table></details>'}
h+='<div id="ivwrap" style="margin-top:10px"></div></div>';
return h}
async function loadIvChart(t){
let d;try{d=await api('/'+t+'/iv-history?limit=120')}catch(e){return}
const w=document.getElementById('ivwrap');if(!w)return;
const pts=(d.points||[]).filter(p=>p.iv!=null);
if(pts.length<2){w.innerHTML='<div class="dim">IV history: '+pts.length+
' sample(s) stored so far &#8212; the IV-over-time chart appears after a few runs.</div>';return}
const W=680,H=170,P=26;
const ivs=pts.map(p=>p.iv*100),rvs=pts.map(p=>p.rv!=null?p.rv*100:null);
const all=ivs.concat(rvs.filter(v=>v!=null));
const lo=Math.min.apply(null,all),hi=Math.max.apply(null,all),span=(hi-lo)||1;
const X=i=>P+(W-2*P)*(pts.length<2?0:i/(pts.length-1));
const Y=v=>H-P-(H-2*P)*(v-lo)/span;
const line=arr=>{let s='',pen=false;
for(let i=0;i<arr.length;i++){if(arr[i]==null){pen=false;continue}
s+=(pen?'L':'M')+X(i).toFixed(1)+' '+Y(arr[i]).toFixed(1);pen=true}return s};
const t0=new Date(pts[0].t),t1=new Date(pts[pts.length-1].t);
const fmt=x=>x.toLocaleDateString('en-IN',{day:'numeric',month:'short'});
w.innerHTML='<div class="dim" style="margin-bottom:4px">ATM IV <span style="color:var(--blue)">&#9644;</span>'+
' vs realized vol <span style="color:var(--amber)">&#9644;</span> &#8212; last '+pts.length+
' runs ('+fmt(t0)+' &#8594; '+fmt(t1)+')</div>'+
'<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;background:var(--bg);'+
'border:1px solid var(--border);border-radius:8px">'+
'<text x="3" y="'+(Y(hi)+4)+'" fill="#8b949e" font-size="10">'+hi.toFixed(1)+'%</text>'+
'<text x="3" y="'+(Y(lo)+4)+'" fill="#8b949e" font-size="10">'+lo.toFixed(1)+'%</text>'+
'<line x1="'+P+'" y1="'+Y(lo)+'" x2="'+(W-P)+'" y2="'+Y(lo)+'" stroke="#30363d" stroke-width="1"/>'+
'<path d="'+line(ivs)+'" fill="none" stroke="#58a6ff" stroke-width="2"/>'+
(rvs.some(v=>v!=null)?'<path d="'+line(rvs)+'" fill="none" stroke="#d29922" stroke-width="1.5" stroke-dasharray="4 3"/>':'')+
'</svg>'}
// Say what the next Analyze press will cost before it is pressed. The shim
// runs on the VM host, so "configured" and "reachable" differ — show which.
async function loadBackend(){
const el=document.getElementById('backend');if(!el)return;
let d;try{d=await api('/backend')}catch(e){return}
if(d.effective==='shim'){
el.innerHTML='Runs on this machine&#8217;s Claude Code subscription ('+esc(d.shim_model)+
') &#8212; no API charge.';return}
if(d.manual_backend==='shim'&&d.shim_configured){
el.innerHTML='<span style="color:var(--amber)">Claude Code bridge is down ('+
esc((d.shim||{}).error||'no response')+'). Analyze will fail until it is back &#8212; '+
'it will NOT quietly switch to the paid API. Fix on the VM with: '+
'<code>sudo systemctl restart claude-shim</code></span>';return}
el.innerHTML='Runs on the paid Anthropic API'+(d.api_configured?'.':
' <span style="color:var(--red)">&#8212; but no API key is set, so runs will fail.</span>')}
renderChips();loadBackend();
// deep link: /analyze?t=GOLDM preselects the ticker (from Desk drift chips);
// otherwise fall back to whatever was last looked at, so returning to this
// page shows the stored analysis instead of an empty form.
const _q=(new URLSearchParams(location.search).get('t')||'').toUpperCase();
let _init=ALIASES[_q]||_q;
if(!TICKERS.includes(_init)){try{_init=localStorage.getItem('ca_last_ticker')||''}catch(e){_init=''}}
if(TICKERS.includes(_init))pickAndRestore(_init);
