/* ── Swipe carousel — /control's panels (Home/Markets/Settings) ──────────────
   Panels sit side by side in #swipe (CSS scroll-snap does the touch physics —
   momentum, rubber-banding, snapping — natively, which feels far better on
   iOS Safari than a hand-rolled drag handler). Panels differ in height, so
   JS keeps #swipe's own height pinned to whichever panel is active — on tab
   click, on swipe-end, and via ResizeObserver (covers async content like the
   live positions table changing the Home panel's height after first paint).
   Tab bar links are plain /control#<tab> hrefs (works as a real navigation
   from any other page); this script only intercepts the click when already
   on /control, and restores the last-viewed tab from the URL hash or
   sessionStorage so a toggle's page reload doesn't bounce back to Home. */
(function(){
'use strict';
var swipe=document.getElementById('swipe');if(!swipe)return;
var panels=Array.prototype.slice.call(swipe.children);
var names=panels.map(function(p){return p.id});
var tabs=Array.prototype.slice.call(document.querySelectorAll('.tb-item[data-tab]'));

function idxOf(name){var i=names.indexOf(name);return i<0?0:i}
function activeIdx(){
  return Math.max(0,Math.min(panels.length-1,Math.round(swipe.scrollLeft/swipe.clientWidth)));
}
function setHeight(i){var p=panels[i];if(p)swipe.style.height=p.scrollHeight+'px'}
function markActive(i){
  tabs.forEach(function(t){t.classList.toggle('on',t.getAttribute('data-tab')===names[i])});
}
function persist(i){
  try{sessionStorage.setItem('zb_tab',names[i]);}catch(e){}
  history.replaceState(null,'','#'+names[i]);
}
function syncTo(i){markActive(i);setHeight(i);persist(i)}
function sync(){syncTo(activeIdx())}
function goTo(i){swipe.scrollTo({left:i*swipe.clientWidth,behavior:'smooth'})}

tabs.forEach(function(t){
  t.addEventListener('click',function(e){
    // names.indexOf, not idxOf: idxOf floors a miss to 0, which would have made
    // a tab that is a page of its own (Book) scroll to Home instead of
    // following its href.
    var i=names.indexOf(t.getAttribute('data-tab'));
    if(i<0||!panels[i])return; // not a panel here — let the link navigate
    e.preventDefault();
    // instant feedback — tab/height/persisted-tab update immediately rather
    // than waiting for the scroll-end handler, so a tap always feels snappy
    // even if the scroll animation itself is slow or interrupted
    syncTo(i);
    goTo(i);
  });
});

var scrollTimer=null;
swipe.addEventListener('scroll',function(){
  if(scrollTimer)clearTimeout(scrollTimer);
  scrollTimer=setTimeout(sync,80);
},{passive:true});

// keep the same panel aligned across orientation change / resize
var lastW=swipe.clientWidth;
window.addEventListener('resize',function(){
  var i=activeIdx();
  if(swipe.clientWidth!==lastW){lastW=swipe.clientWidth;swipe.scrollLeft=i*swipe.clientWidth;}
  setHeight(i);
});

if(window.ResizeObserver){
  var ro=new ResizeObserver(function(){setHeight(activeIdx())});
  panels.forEach(function(p){ro.observe(p)});
}

// restore last-viewed tab: URL hash wins, else last session, else Home
var start=(location.hash||'').slice(1);
if(names.indexOf(start)<0){
  try{start=sessionStorage.getItem('zb_tab')||'';}catch(e){start=''}
}
var startIdx=names.indexOf(start)<0?0:idxOf(start);
swipe.scrollLeft=startIdx*swipe.clientWidth;
markActive(startIdx);
setHeight(startIdx);
})();
