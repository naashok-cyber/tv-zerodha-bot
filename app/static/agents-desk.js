/* Commodity Agents desk — live portfolio Greeks, trade journal, LLM scorecard.
 *
 * Read-only. Everything on the page is a view of rows the pipeline already
 * wrote; the only outbound action is the CSV export, which is built in the
 * browser from data already fetched.
 */
const API='/commodity-agents';
localStorage.removeItem('ca_token'); // legacy token storage — now cookie-session auth
function esc(s){return (s??'').toString().replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function toast(m){const t=document.getElementById('toast');t.textContent=m;
t.classList.remove('hidden');setTimeout(()=>t.classList.add('hidden'),4000)}
function inr(x){if(x==null)return '&#8212;';
return '<span style="color:var(--'+(x>=0?'green':'red')+')">'+(x>=0?'+':'&#8722;')+
'&#8377;'+Math.abs(Math.round(x)).toLocaleString('en-IN')+'</span>'}
function num(x,d){return x==null?'&#8212;':Number(x).toFixed(d==null?1:d)}
async function api(path){const r=await fetch(API+path);
if(r.status===401){location.href='/login?next='+encodeURIComponent(location.pathname);throw new Error('401')}
if(!r.ok){const d=await r.json().catch(()=>({detail:r.status}));throw new Error(d.detail||r.status)}
return r.json()}

async function loadGreeks(){
const el=document.getElementById('greeks');
let d;try{d=await api('/portfolio-greeks')}catch(e){
el.innerHTML='<span class="dim">'+esc(e.message)+' &#8212; greeks need a live Kite session.</span>';return}
if(!d.positions.length){el.innerHTML='<span class="dim">No open option positions.</span>';return}
/* The legs themselves are drawn in one place — the Book, grouped into
   structures. What the desk needs from this payload is the aggregate the
   agents reason about: per-straddle delta, book greeks, free margin. */
const strc=d.structures||[];
let h='<div>'+strc.map(s=>'<span class="chip">'+esc(s.underlying)+' &#183; '+
esc(s.label)+' &#183; '+inr(s.mtm)+'</span>').join(' ')+'</div>'+
'<div class="dim" style="margin-top:6px">'+d.positions.length+' open leg'+
(d.positions.length>1?'s':'')+' in '+strc.length+' structure'+(strc.length>1?'s':'')+
' &#183; <a href="/book?seg=positions">see the Book &#8250;</a></div>';
const st=Object.entries(d.straddles||{});
if(st.length){h+='<div style="margin-top:8px">'+st.map(([sid,g])=>{
const bad=Math.abs(g.net_delta_per_lot)>=0.2;
return '<span class="chip" style="cursor:pointer;color:var(--'+(bad?'red':'green')+')" '+
'title="Analyze '+esc(g.underlying)+'" onclick="location.href=\'/commodity-agents/analyze?t='+
esc(g.underlying)+'\'">'+esc(g.underlying)+
' straddle &#916; '+(g.net_delta_per_lot>0?'+':'')+g.net_delta_per_lot+'/lot &#8250;</span>'}).join(' ')+'</div>'}
const t=d.totals||{};
h+='<div class="dim" style="margin-top:8px">Book: &#916; '+num(t.net_delta_units)+' units &#183; vega '+
num(t.net_vega)+' &#183; theta '+inr(t.net_theta_per_day)+'/day</div>';
if(d.margins){h+='<div class="dim" style="margin-top:4px">Margin: '+
Object.entries(d.margins).map(([seg,m])=>seg+' &#8377;'+m.net.toLocaleString('en-IN')+
' free / &#8377;'+m.utilised.toLocaleString('en-IN')+' used').join(' &#183; ')+'</div>'}
el.innerHTML=h}

async function loadJournal(){
const el=document.getElementById('journal');
let d;try{d=await api('/journal')}catch(e){el.innerHTML='<span class="dim">'+esc(e.message)+'</span>';return}
let h='';
const exp=Object.entries(d.expectancy_by_regime||{});
if(exp.length){
h+='<table><tr><th>Regime</th><th>Trades</th><th>Win%</th><th>Mean P&amp;L</th><th>Total</th><th>Worst</th></tr>'+
exp.map(([r,s])=>'<tr><td>'+esc(r)+'</td><td>'+s.trades+'</td><td>'+s.win_rate_pct+'%</td><td>'+
inr(s.mean_pnl)+'</td><td>'+inr(s.total_pnl)+'</td><td>'+inr(s.worst)+'</td></tr>').join('')+'</table>'}
else{h+='<div class="dim">No closed live trades yet &#8212; expectancy appears after the first exits.</div>'}
if(d.entries.length){
h+='<div style="margin-top:10px"><table><tr><th>When</th><th>Ticker</th><th>Mode</th><th>Regime</th>'+
'<th>VRP</th><th>Conf</th><th>Slip</th><th>MAE</th><th>P&amp;L</th></tr>'+
d.entries.slice(0,15).map(e=>{const c=e.entry_context||{};
return '<tr><td>'+new Date(e.entered_at).toLocaleDateString('en-IN',{day:'numeric',month:'short'})+
'</td><td>'+esc(e.commodity)+'</td><td>'+esc(e.mode)+'</td><td>'+esc(c.regime||'&#8212;')+'</td><td>'+
(c.vrp_pts==null?'&#8212;':(c.vrp_pts>0?'+':'')+c.vrp_pts)+'</td><td>'+
(c.judge_confidence==null?'&#8212;':Math.round(c.judge_confidence*100)+'%')+'</td><td>'+
(e.slippage_pct==null?'&#8212;':(e.slippage_pct>0?'+':'')+e.slippage_pct.toFixed(1)+'%')+'</td><td>'+
(e.mae_pct==null?'&#8212;':e.mae_pct.toFixed(0)+'%')+'</td><td>'+
(e.realized_pnl==null?'<span class="dim">open</span>':inr(e.realized_pnl))+'</td></tr>'}).join('')+
'</table></div>'}
else{h+='<div class="dim" style="margin-top:6px">No approvals journaled yet.</div>'}
el.innerHTML=h}

async function loadCalib(){
const el=document.getElementById('calib');
let d;try{d=await api('/calibration')}catch(e){el.innerHTML='<span class="dim">'+esc(e.message)+'</span>';return}
const j=d.judge||{};
let h='';
if(!j.actionable_recs&&!(d.no_trade&&(d.no_trade.avoided||d.no_trade.missed))){
h='<div class="dim">No scored recommendations yet &#8212; outcomes are evaluated one session after each run.</div>';
el.innerHTML=h;return}
h+='<div>Judge: <b>'+(j.win_rate_pct==null?'&#8212;':j.win_rate_pct+'% win</b> over '+j.actionable_recs+
' actionable calls')+'</div>';
if(j.avg_confidence_on_wins!=null||j.avg_confidence_on_losses!=null){
h+='<div class="dim">avg confidence on wins '+num(j.avg_confidence_on_wins,2)+' vs losses '+
num(j.avg_confidence_on_losses,2)+' &#8212; wins should be higher for a calibrated judge</div>'}
if(d.no_trade){h+='<div style="margin-top:6px">NO-TRADE calls: '+d.no_trade.avoided+
' avoided real danger &#183; '+d.no_trade.missed+' missed a calm market</div>'}
const rel=d.risk_flag_reliability||{};
const rows=[];
for(const agent of ['trend','event','vol']){
for(const flag of ['low','medium','high']){
const b=(rel[agent]||{})[flag];
if(b)rows.push('<tr><td>'+agent+'</td><td>'+flag+'</td><td>'+b.n+'</td><td>'+b.danger_rate_pct+'%</td></tr>')}}
if(rows.length){
h+='<div style="margin-top:10px"><table><tr><th>Agent</th><th>Flag</th><th>N</th><th>Danger rate</th></tr>'+
rows.join('')+'</table><div class="dim" style="margin-top:4px">A reliable agent: danger rate rises with the flag '+
'(high-flag runs should see danger far more often than low-flag runs).</div></div>'}
el.innerHTML=h}

async function exportJournal(){
let d;try{d=await api('/journal')}catch(e){return}
const cols=['entered_at','commodity','mode','lots','realized_pnl','exit_reason',
'slippage_pct','mae_pct','mfe_pct'];
const ctxCols=['regime','vrp_pts','iv_trend','edge_ratio','judge_confidence'];
const q=v=>v==null?'':(/[",\n]/.test(String(v))?'"'+String(v).replace(/"/g,'""')+'"':String(v));
const lines=[cols.concat(ctxCols).join(',')];
for(const e of d.entries){const c=e.entry_context||{};
lines.push(cols.map(k=>q(e[k])).concat(ctxCols.map(k=>q(c[k]))).join(','))}
const blob=new Blob([lines.join('\n')],{type:'text/csv'});
const a=document.createElement('a');a.href=URL.createObjectURL(blob);
a.download='trade_journal_'+new Date().toISOString().slice(0,10)+'.csv';
a.click();URL.revokeObjectURL(a.href);
toast('Journal exported — '+d.entries.length+' rows')}
function loadAll(){loadGreeks();loadJournal();loadCalib();
const u=document.getElementById('upd');
if(u)u.textContent='Updated '+new Date().toLocaleTimeString('en-IN',
{hour:'2-digit',minute:'2-digit',second:'2-digit'})+' · auto-refreshes every 60s'}
loadAll();
setInterval(loadAll,60000);
