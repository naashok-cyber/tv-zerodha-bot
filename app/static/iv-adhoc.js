(function(){
var box=document.getElementById('adhoc-result');
if(!box)return;
var key=box.getAttribute('data-key');
if(!key)return;
var t0=Date.now();
function esc(s){var d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML}
function elap(){return Math.round((Date.now()-t0)/1000)+'s'}
function render(j){
  var s=j.stats||{};
  var line='';
  if(s.iv_median_pct!=null){
    line='Expiry <b>'+esc(s.expiry)+'</b> &middot; Spot <b>&#8377;'+esc(s.spot_now)+'</b> &middot; '+
         'ATM strike <b>'+esc(s.atm_strike)+'</b> &middot; '+
         'IV median <b>'+esc(s.iv_median_pct)+'%</b> '+
         '(min '+esc(s.iv_min_pct)+'% / max '+esc(s.iv_max_pct)+'%) &middot; '+
         esc(s.n_iv)+' candles';
  } else {
    line='Expiry <b>'+esc(s.expiry||'?')+'</b> &middot; Spot <b>&#8377;'+esc(s.spot_now||'?')+'</b> &middot; '+
         esc(s.n_candles||0)+' candles &middot; (no valid IVs — chain may be too thin)';
  }
  var png='/control/iv-adhoc/plot.png?key='+encodeURIComponent(key)+'&t='+Date.now();
  var csv='/control/iv-adhoc/data.csv?key='+encodeURIComponent(key);
  box.innerHTML=
    '<div class="ah-stat">'+line+'</div>'+
    (j.has_plot?'<img class="ah-img" src="'+png+'" alt="'+esc(j.symbol)+' IV plot">':'')+
    '<div class="ah-links"><a href="'+csv+'" download>Download CSV</a>'+
    '<a href="'+png+'" target="_blank" rel="noopener">Open plot</a></div>';
}
function tick(){
  fetch('/control/iv-adhoc/status.json?key='+encodeURIComponent(key),{credentials:'same-origin'})
    .then(function(r){return r.ok?r.json():{error:'HTTP '+r.status}})
    .then(function(j){
      if(j.error && !j.status){
        box.innerHTML='<div class="ah-err">'+esc(j.error)+'</div>';return;
      }
      if(j.status==='ok'){render(j);return}
      if(j.status==='error'){
        box.innerHTML='<div class="ah-err">Fetch failed: '+esc(j.error||'unknown')+'</div>';
        return;
      }
      box.innerHTML='<div class="ah-prog">Fetching <b>'+esc(j.symbol)+
        '</b> &mdash; '+esc(j.progress||j.status)+
        '<span class="ah-el">'+elap()+'</span></div>';
      setTimeout(tick,2000);
    })
    .catch(function(){setTimeout(tick,3000)});
}
tick();
})();
