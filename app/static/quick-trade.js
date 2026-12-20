/* Quick Trade — free-text order entry on /control's Home panel.
 *
 * The text goes to /control/voice/proxy/transcribe, which returns a structured
 * order plus a confidence score and a single-use token; nothing reaches the
 * broker until that token comes back to /confirm. Low confidence and any
 * EXIT/square-off parse each raise their own banner first — a misread side is
 * recoverable, a misread exit is not.
 */
(function(){
'use strict';
var st={token:null,transcript:null,expiresAt:null,timer:null,log:[],straddleForce:false};
function el(i){return document.getElementById(i);}

function showErr(msg){var e=el('qt-err');e.textContent=msg;e.style.display='block';}
function hideErr(){el('qt-err').style.display='none';}

el('qt-parse-btn').addEventListener('click',parseTrade);
el('qt-text').addEventListener('keydown',function(e){
  if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();parseTrade();}
});

function parseTrade(){
  var text=el('qt-text').value.trim();
  if(!text){showErr('Please enter a trade command');return;}
  hideErr();
  setParseLoading(true);
  fetch('/control/voice/proxy/transcribe',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({text:text})
  }).then(function(r){
    return r.json().then(function(d){return{ok:r.ok,status:r.status,data:d};});
  }).then(function(res){
    if(res.status===401){window.location='/auth/login';return;}
    if(res.status===403){showErr('Voice channel disabled on server');return;}
    if(!res.ok){showErr((res.data&&res.data.detail)||'Server error — please try again');return;}
    var d=res.data;
    st.token=d.confirmation_token;
    st.transcript=el('qt-text').value.trim();
    st.expiresAt=Date.now()+d.expires_in_seconds*1000;
    showConfirm(d);
  }).catch(function(){
    showErr('Network error — please try again');
  }).finally(function(){setParseLoading(false);});
}

function setParseLoading(on){
  var b=el('qt-parse-btn');
  b.disabled=on;b.textContent=on?'⏳ Parsing…':'Parse Trade';
  el('qt-input-area').style.opacity=on?'0.5':'1';
}

function pausePageRefresh(){
  var m=document.querySelector('meta[http-equiv="refresh"]');
  if(m)m.setAttribute('content','');
}
function resumePageRefresh(){
  var m=document.querySelector('meta[http-equiv="refresh"]');
  if(m)m.setAttribute('content','120');
}

function showConfirm(d){
  pausePageRefresh();
  el('qt-input-area').style.display='none';
  el('qt-summary').textContent=d.summary;
  el('qt-confidence').textContent='Confidence: '+Math.round(d.confidence*100)+'%';
  el('qt-low-conf-warn').style.display=d.low_confidence?'block':'none';
  el('qt-double-warn').style.display=d.double_confirm_required?'block':'none';
  var _li=el('qt-limit-info');
  if(_li){var _lp=d.limit_price;if(_lp){var _ls='₹'+_lp+' limit';if(d.estimated_sl)_ls+=' · Est.SL: ₹'+d.estimated_sl;if(d.estimated_target)_ls+=' · Est.Target: ₹'+d.estimated_target;_li.textContent=_ls;_li.style.display='block';}else{_li.style.display='none';}}
  el('qt-confirm-err').style.display='none';
  var _sr=el('qt-straddle-report'),_sw=el('qt-straddle-warn');
  if(_sr){if(d.straddle_report){_sr.textContent=d.straddle_report;_sr.style.display='block';}else{_sr.style.display='none';}}
  if(_sw){_sw.style.display=(d.straddle_spread_warn?'block':'none');}
  st.straddleForce=false;
  var _execBtn=el('qt-exec-btn');
  if(d.straddle_spread_warn){
    _execBtn.textContent='Force Execute';_execBtn.style.background='#FF9500';
    st.straddleForce=true;
  }else{
    _execBtn.textContent='Execute Trade';_execBtn.style.background='';
  }
  _execBtn.disabled=false;
  el('qt-cancel-btn').disabled=false;
  el('qt-reparse-btn').style.display='none';
  el('qt-confirm').style.display='block';
  el('qt-result').style.display='none';
  startTimer(d.expires_in_seconds);
}

function startTimer(secs){
  clearInterval(st.timer);
  st.timer=setInterval(function(){
    var rem=Math.max(0,Math.ceil((st.expiresAt-Date.now())/1000));
    el('qt-timer').textContent=rem>0?'Expires in '+rem+'s':'Expired — please re-parse';
    if(rem===0){
      clearInterval(st.timer);
      el('qt-exec-btn').disabled=true;el('qt-exec-btn').textContent='Expired';
      el('qt-reparse-btn').style.display='inline-flex';
      resumePageRefresh();
    }
  },500);
}

el('qt-exec-btn').addEventListener('click',function(){
  if(!st.token)return;
  setBothLoading(true);
  fetch('/control/voice/proxy/confirm',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({confirmation_token:st.token,approved:true,force_spread:!!st.straddleForce})
  }).then(function(r){
    return r.json().then(function(d){return{ok:r.ok,status:r.status,data:d};});
  }).then(function(res){
    if(res.status===401){window.location='/auth/login';return;}
    if(!res.ok){
      var e=el('qt-confirm-err');
      e.textContent='⚠ '+((res.data&&res.data.detail)||'Execution failed — try again');
      e.style.display='block';return;
    }
    clearInterval(st.timer);
    showResult('ok',res.data);addLog('Executed',res.data);
    loadPendingOrders();
    setTimeout(resetUI,3000);
  }).catch(function(){
    var e=el('qt-confirm-err');
    e.textContent='⚠ Network error — please try again';e.style.display='block';
  }).finally(function(){setBothLoading(false);});
});

el('qt-cancel-btn').addEventListener('click',function(){
  clearInterval(st.timer);
  if(st.token){
    fetch('/control/voice/proxy/cancel',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({confirmation_token:st.token})
    }).catch(function(){});
  }
  showResult('cancel',null);addLog('Cancelled',null);
  setTimeout(resetUI,2000);
});

el('qt-reparse-btn').addEventListener('click',function(){resetUI();setTimeout(parseTrade,50);});

var _toggleBtn=el('qt-toggle-channel-btn');
if(_toggleBtn)_toggleBtn.addEventListener('click',function(){
  fetch('/control/voice/proxy/toggle',{method:'POST',headers:{'Content-Type':'application/json'}})
    .then(function(r){return r.ok?r.json():null;})
    .then(function(d){if(d)updateChannelStatus(d.voice_channel_enabled);})
    .catch(function(){});
});

function setBothLoading(on){
  el('qt-exec-btn').disabled=on;el('qt-cancel-btn').disabled=on;
  if(on)el('qt-exec-btn').textContent='⏳ Executing…';
}

function showResult(type,data){
  el('qt-confirm').style.display='none';
  var e=el('qt-result');e.style.display='block';
  resumePageRefresh();
  if(type==='ok'){
    var lines=[];
    if(data&&data.status)lines.push(data.status);
    if(data&&data.result){
      var r=data.result;
      if(r.alert_id)lines.push('Alert #'+r.alert_id);
      if(r.order_id)lines.push('Order #'+r.order_id);
      if(r.dry_run!==undefined)lines.push(r.dry_run?'Paper 📝':'Live order');
    }
    e.innerHTML='<div style="background:var(--gain-soft);border-radius:10px;padding:14px;color:var(--gain);font-weight:600">'
      +'✅ Trade Executed'
      +(lines.length?'<div style="font-weight:400;font-size:.82em;margin-top:5px;color:var(--ink2)">'+lines.join(' · ')+'</div>':'')
      +'</div>';
  }else if(type==='cancel'){
    e.innerHTML='<div style="background:var(--line-soft);border-radius:10px;padding:14px;color:var(--ink2);font-weight:500">↩ Trade Cancelled</div>';
  }else{
    e.innerHTML='<div style="background:var(--loss-soft);border-radius:10px;padding:14px;color:var(--loss);font-weight:500">⚠ '+(data||'Error')+'</div>';
  }
}

function resetUI(){
  clearInterval(st.timer);st.token=null;st.expiresAt=null;st.straddleForce=false;
  el('qt-input-area').style.display='block';el('qt-input-area').style.opacity='1';
  el('qt-confirm').style.display='none';el('qt-result').style.display='none';
  var _eb=el('qt-exec-btn');_eb.disabled=false;_eb.textContent='Execute Trade';_eb.style.background='';
  el('qt-cancel-btn').disabled=false;
  el('qt-reparse-btn').style.display='none';
  el('qt-confirm-err').style.display='none';
  var _sr=el('qt-straddle-report');if(_sr)_sr.style.display='none';
  var _sw=el('qt-straddle-warn');if(_sw)_sw.style.display='none';
  hideErr();resumePageRefresh();
}

function addLog(action,data){
  var summary=el('qt-summary').textContent,conf=el('qt-confidence').textContent;
  var result='--';
  if(data&&data.status)result=data.status;
  st.log.unshift({
    ts:new Date().toLocaleTimeString(),
    transcript:(st.transcript||'').slice(0,40),
    summary:summary.slice(0,50)+(summary.length>50?'…':''),
    conf:conf,action:action,result:result.slice(0,30)
  });
  if(st.log.length>10)st.log.pop();
  renderLog();
}

function renderLog(){
  var tb=el('qt-log-tbody');if(!tb)return;
  var card=el('qt-log-card');
  if(card) card.hidden=!st.log.length;
  if(!st.log.length){ tb.innerHTML=''; return; }
  tb.innerHTML=st.log.map(function(e){
    var cls=e.action==='Executed'?'pg':e.action==='Cancelled'?'pm':'pr';
    var esc=function(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');};
    return '<tr>'
      +'<td style="white-space:nowrap">'+esc(e.ts)+'</td>'
      +'<td style="max-width:90px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(e.transcript)+'">'+esc(e.transcript)+'</td>'
      +'<td style="max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(e.summary)+'">'+esc(e.summary)+'</td>'
      +'<td>'+esc(e.conf)+'</td>'
      +'<td><span class="pill '+cls+'">'+e.action+'</span></td>'
      +'<td style="max-width:80px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(e.result)+'</td>'
      +'</tr>';
  }).join('');
}

function updateChannelStatus(enabled){
  var e=el('qt-channel-status'),b=el('qt-toggle-channel-btn');if(!e)return;
  e.textContent='Channel: '+(enabled?'🟢 Enabled':'🔴 Disabled');
  e.style.color=enabled?'#248A3D':'#D70015';
  if(b){b.textContent=enabled?'Disable Channel':'Enable Channel';b.style.display='inline-flex';}
}

function checkChannel(){
  var e=el('qt-channel-status');if(!e)return;
  fetch('/control/voice/proxy/status')
    .then(function(r){return r.ok?r.json():null;})
    .then(function(d){
      if(!d){e.textContent='Channel status: unavailable';e.style.color='#8E8E93';return;}
      updateChannelStatus(d.voice_channel_enabled);
    }).catch(function(){e.textContent='Channel status: unavailable';e.style.color='#8E8E93';});
}

function loadPendingOrders(){
  fetch('/control/voice/proxy/pending-orders')
    .then(function(r){return r.ok?r.json():null;})
    .then(function(d){if(d)renderPendingOrders(d.pending_limit_orders||[]);})
    .catch(function(){});
}
function renderPendingOrders(orders){
  var tb=el('qt-pending-tbody');if(!tb)return;
  var esc=function(s){return String(s===null||s===undefined?'--':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');};
  var card=el('qt-pending-card');
  if(card) card.hidden=!orders.length;
  if(!orders.length){ tb.innerHTML=''; return; }
  tb.innerHTML=orders.map(function(o){
    var side_cls=o.transaction_type==='BUY'?'pg':'pr';
    var btn_lbl=o.dry_run?'Cancel (paper)':'Cancel';
    return '<tr>'
      +'<td style="white-space:nowrap">'+esc(o.placed_at)+'</td>'
      +'<td style="font-weight:600">'+esc(o.tradingsymbol)+'</td>'
      +'<td><span class="pill '+side_cls+'">'+esc(o.transaction_type)+'</span></td>'
      +'<td class="tr">'+esc(o.quantity)+'</td>'
      +'<td class="tr">'+esc(o.price)+'</td>'
      +'<td><button class="btn bm" style="font-size:.72em;padding:4px 10px" onclick="window._qtCancelLimitOrder('+o.id+',this)">'+btn_lbl+'</button></td>'
      +'</tr>';
  }).join('');
}
window._qtCancelLimitOrder=function(orderId,btn){
  btn.disabled=true;btn.textContent='Cancelling…';
  fetch('/control/voice/proxy/cancel-order',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({order_id:orderId})
  }).then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d};});})
  .then(function(res){
    if(res.ok){loadPendingOrders();}
    else{btn.disabled=false;btn.textContent='Error';setTimeout(function(){btn.textContent='Cancel';btn.disabled=false;},2000);}
  }).catch(function(){btn.disabled=false;btn.textContent='Cancel';});
};

checkChannel();renderLog();loadPendingOrders();
})();
