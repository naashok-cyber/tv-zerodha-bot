/* Progressive enhancement: the forms above POST normally without this, so a
   failed script leaves working (if reloading) toggles rather than dead buttons. */
(function(){
  function toast(msg, bad){
    var t=document.createElement('div');
    t.textContent=msg;
    t.style.cssText='position:fixed;left:50%;transform:translateX(-50%);bottom:78px;'+
      'z-index:99;padding:10px 16px;border-radius:10px;font-size:.82em;'+
      'background:'+(bad?'#c0392b':'#1f2d3a')+';color:#fff;box-shadow:0 4px 18px rgba(0,0,0,.35)';
    document.body.appendChild(t);
    setTimeout(function(){t.remove();},2600);
  }
  document.addEventListener('submit', function(ev){
    var f=ev.target;
    if(!f.classList.contains('swform')) return;
    ev.preventDefault();
    var row=f.closest('[data-switch]'), btn=f.querySelector('[data-sw-btn]');
    var input=f.querySelector('input[name=on]'), want=input.value==='true';
    // Only the money-moving switches render "Stop"; those get a second tap,
    // because turning a hedge off leaves a live book unmanaged.
    if(!want && row.getAttribute('data-confirmed')!=='1' && btn.textContent==='Stop'){
      row.setAttribute('data-confirmed','1');
      var prev=btn.textContent; btn.textContent='Sure?';
      setTimeout(function(){
        if(row.getAttribute('data-confirmed')==='1'){
          row.removeAttribute('data-confirmed'); btn.textContent=prev;
        }
      },4000);
      return;
    }
    row.removeAttribute('data-confirmed');
    btn.disabled=true; var label=btn.textContent; btn.textContent='...';
    var body=new FormData(); body.append('on', want?'true':'false');
    fetch(f.action,{method:'POST',body:body,credentials:'same-origin'})
      .then(function(r){ if(!r.ok) throw new Error('HTTP '+r.status); return r.json(); })
      .then(function(d){
        var pill=row.querySelector('[data-sw-pill]'), sub=row.querySelector('[data-sw-sub]');
        pill.textContent=d.word;
        pill.className='pill '+(d.on?'pg':(d.danger?'pr':'pm'));
        if(sub) sub.innerHTML='&ensp;'+d.subtitle;
        btn.textContent=d.danger?(d.on?'Stop':'Start'):(d.on?'Disable':'Enable');
        btn.className='btn '+(d.danger?(d.on?'br2':'bg2'):(d.on?'ba':'bg2'));
        input.value=d.on?'false':'true';
        btn.disabled=false;
        document.querySelectorAll("[data-strip='"+d.key+"']").forEach(function(p){
          p.className='pill '+(d.on?'pg':'pm');
          p.innerHTML="<span class='sdot'></span>"+p.getAttribute('data-strip-label')+
                      ' '+(d.on?'ON':'OFF');
        });
        toast(d.label+' '+(d.on?'ON':'OFF')+(d.conflicts.length?' — double-hedging':''),
              d.conflicts.length>0);
      })
      .catch(function(e){
        btn.disabled=false; btn.textContent=label;
        toast('Could not apply — '+e.message, true);
      });
  });

  // Paper/Live. Two taps, and the server still refuses against an open book —
  // the second tap names the destination back so a stray double-tap elsewhere
  // can never carry a mode change.
  var pb=document.getElementById('paper-btn');
  if(pb){
    var armed=false, plabel=pb.textContent, ptimer=null;
    pb.addEventListener('click', function(){
      if(!armed){
        armed=true; pb.textContent='Confirm '+pb.getAttribute('data-want');
        ptimer=setTimeout(function(){armed=false; pb.textContent=plabel;},5000);
        return;
      }
      clearTimeout(ptimer); armed=false; pb.disabled=true; pb.textContent='...';
      var body=new FormData(); body.append('confirm', pb.getAttribute('data-want'));
      fetch('/control/paper-mode/toggle',
            {method:'POST',body:body,credentials:'same-origin'})
        .then(function(r){ return r.json().then(function(d){ d._s=r.status; return d; }); })
        .then(function(d){
          if(d.ok){ toast('Now '+(d.paper?'PAPER':'LIVE')+' — reloading'); location.reload(); return; }
          pb.disabled=false; pb.textContent=plabel;
          if(d.reason==='not_flat'){ toast('Refused — '+d.open+' open leg(s): '+d.symbols, true); }
          else if(d.reason==='broker_unreadable'){ toast('Refused — cannot read the broker book', true); }
          else { toast('Refused — '+(d.reason||d._s), true); }
        })
        .catch(function(e){
          pb.disabled=false; pb.textContent=plabel;
          toast('Could not apply — '+e.message, true);
        });
    });
  }
})();
