(function(){
  var openBtn=document.getElementById('safety-open'),
      sheet=document.getElementById('safety-sheet'),
      scrim=document.getElementById('safety-scrim'),
      closeBtn=document.getElementById('safety-close'),
      flat=document.getElementById('flatten-btn');
  if(!openBtn||!sheet) return;
  function show(v){ sheet.hidden=!v; scrim.hidden=!v; if(!v) disarm(); }
  function disarm(){
    if(!flat) return;
    flat.setAttribute('data-armed','0');
    flat.innerHTML='\u{1F6D1} Flatten everything';
    flat.className='btn bfull br2';
  }
  openBtn.addEventListener('click',function(){show(true);});
  closeBtn.addEventListener('click',function(){show(false);});
  scrim.addEventListener('click',function(){show(false);});
  document.addEventListener('keydown',function(e){ if(e.key==='Escape') show(false); });
  if(flat) flat.addEventListener('click',function(){
    if(flat.getAttribute('data-armed')!=='1'){
      flat.setAttribute('data-armed','1');
      flat.textContent='Tap again to liquidate';
      // Disarm on its own, so a sheet left open on a pocketed phone cannot be
      // completed by a stray touch minutes later.
      setTimeout(disarm,5000);
      return;
    }
    flat.disabled=true; flat.textContent='Flattening...';
    var body=new FormData(); body.append('confirm','FLATTEN');
    fetch('/api/flatten',{method:'POST',body:body,credentials:'same-origin'})
      .then(function(r){ return r.json().then(function(d){
        if(!r.ok) throw new Error(d.detail||('HTTP '+r.status)); return d; }); })
      .then(function(d){
        flat.className='btn bfull bg2';
        flat.textContent=d.closed+' leg(s) closed'+(d.errors.length?' — '+d.errors.length+' failed':'');
        setTimeout(function(){ location.reload(); },1800);
      })
      .catch(function(e){
        flat.disabled=false; flat.className='btn bfull br2';
        flat.textContent='Failed — '+e.message;
        setTimeout(disarm,4000);
      });
  });
})();
