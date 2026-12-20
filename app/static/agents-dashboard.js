/* Commodity Agents dashboard — the standing recommendation per commodity.
 *
 * Recommendations are answered in the Inbox at the top of /control, where every
 * pending decision from every engine queues together with its deadline. This
 * page states the standing verdict and links there; it used to carry its own
 * two-tap Approve, which made the same recommendation answerable in three
 * places with three different confirm flows.
 */
const API='/commodity-agents';
localStorage.removeItem('ca_token'); // legacy token storage — now cookie-session auth
function hdrs(){return {'Content-Type':'application/json'}}
function toast(m){const t=document.getElementById('toast');t.textContent=m;t.classList.remove('hidden');
setTimeout(()=>t.classList.add('hidden'),3500)}
async function api(path,opts){const r=await fetch(API+path,Object.assign({headers:hdrs()},opts||{}));
if(r.status===401){location.href='/login?next='+encodeURIComponent(location.pathname);throw new Error('401')}
if(!r.ok){const d=await r.json().catch(()=>({detail:r.status}));toast(d.detail||('HTTP '+r.status));throw new Error(r.status)}
return r.json()}
function badge(rec){if(!rec)return '<span class="badge b-none">no data</span>';
if(rec.risk_vetoed)return '<span class="badge b-veto">RISK VETO</span>';
if(rec.direction==='SELL')return '<span class="badge b-sell">SELL</span>';
if(rec.direction==='BUY')return '<span class="badge b-buy">BUY</span>';
return '<span class="badge b-none">NO TRADE</span>'}
function esc(s){return (s??'').toString().replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function load(){
try{const d=await api('/recommendations');const el=document.getElementById('cards');el.innerHTML='';
for(const [com,rec] of Object.entries(d.recommendations)){
const card=document.createElement('div');card.className='card';
if(!rec){
const lr=(d.last_runs||{})[com];
let why='No pipeline run yet — next cycle fires within 30 min during market hours.';
if(lr){const at=lr.started_at.replace('T',' ').slice(5,16);
if(lr.status==='FAILED')why='Last run '+at+' <b style="color:var(--red)">FAILED</b>: '+esc(lr.error||'unknown');
else if(lr.status==='RUNNING')why='Run in progress (started '+at+')…';
else why='Last run '+at+' finished ('+esc(lr.status)+') without a recommendation.'}
card.innerHTML='<div class="row"><b>'+com+'</b>'+badge(null)+'</div>'+
'<div class="dim" style="margin-top:6px">'+why+'</div>';
el.appendChild(card);continue}
const conf=rec.confidence!=null?Math.round(rec.confidence*100)+'%':'—';
let actions='';
if(rec.status==='PROPOSED'&&!rec.risk_vetoed&&rec.direction!=='NO_TRADE'){
actions='<div class="row" style="margin-top:10px"><a class="approve" style="text-decoration:none" href="/control#home">Answer in Inbox</a></div>'}
else if(rec.status!=='PROPOSED'){actions='<div class="dim" style="margin-top:8px">'+rec.status+'</div>'}
card.innerHTML='<div class="row"><b>'+com+'</b>'+badge(rec)+'</div>'+
'<div class="dim">'+esc(rec.created_at.replace('T',' ').slice(0,16))+' · '+esc(rec.strategy_type)+' · conf '+conf+
(rec.suggested_lots!=null?' · size '+rec.suggested_lots+' lot'+(rec.suggested_lots===1?'':'s'):'')+'</div>'+
'<div style="margin:7px 0 3px">'+esc((rec.reasoning_summary||'').slice(0,220))+'</div>'+
(rec.strikes.length?'<div class="dim">Strikes: '+esc(rec.strikes.join(', '))+'</div>':'')+
'<div class="row" style="margin-top:8px"><button onclick="drill(\''+rec.run_id+'\')">Reasoning</button>'+
'<button onclick="showHistory(\''+com+'\')">History</button></div>'+actions;
el.appendChild(card)}
}catch(e){}}
async function drill(runId){const d=await api('/runs/'+runId);
openSheet('<h3>Reasoning trail — '+esc(d.commodity)+'</h3><div class="dim">'+esc(d.status)+
' · '+esc((d.started_at||'').replace('T',' ').slice(0,16))+'</div><pre>'+
esc(JSON.stringify({regime:d.regime,events:d.events,trend_agent:d.trend_agent,
event_agent:d.event_agent,vol_agent:d.vol_agent,judge:d.judge,risk_guard:d.risk_guard},null,1))+'</pre>')}
async function showHistory(com){const d=await api('/'+com+'/history?limit=25');
let rows=d.history.map(r=>'<div class="card"><div class="row"><b>'+
esc(r.created_at.replace('T',' ').slice(0,16))+'</b>'+badge(r)+'</div><div class="dim">'+
esc(r.strategy_type)+' · '+esc(r.status)+'</div></div>').join('');
openSheet('<h3>'+com+' — history</h3>'+(rows||'<div class="dim">empty</div>'))}
async function runNow(){await api('/run',{method:'POST',body:JSON.stringify({})});
toast('Pipeline started for all commodities');setTimeout(load,20000)}
function openSheet(html){document.getElementById('sheetBody').innerHTML=html;
document.getElementById('sheet').classList.remove('hidden')}
function closeSheet(){document.getElementById('sheet').classList.add('hidden')}
load();setInterval(load,60000);
