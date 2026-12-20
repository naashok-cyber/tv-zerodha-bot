/* Opening and closing the Quick Trade sheet, and prefilling it from a tile.

   The order flow itself is quick-trade.js; this file only decides when the
   sheet is on screen. It loads first so `window.zbTrade` exists before the
   Markets tiles are drawn.

   Prefill stops at the symbol on purpose. A "Trade" button that pre-composed
   "sell short straddle on CRUDEOILM" would put a direction and a strategy into
   the box on one tap, and the parse step's job is to read what the trader
   meant — not to confirm what a button assumed. */
(function () {
  'use strict';
  var fab = document.getElementById('qt-open'),
      sheet = document.getElementById('qt-sheet'),
      scrim = document.getElementById('qt-scrim'),
      close = document.getElementById('qt-close'),
      text = document.getElementById('qt-text');
  if (!fab || !sheet) return;

  function show(on) {
    sheet.hidden = !on;
    scrim.hidden = !on;
    /* The page behind must not scroll under an open sheet — on iOS a scroll
       started on the scrim otherwise moves the panel, not the sheet. */
    document.body.style.overflow = on ? 'hidden' : '';
    if (on && text) text.focus();
  }

  fab.addEventListener('click', function () { show(true); });
  close.addEventListener('click', function () { show(false); });
  scrim.addEventListener('click', function () { show(false); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !sheet.hidden) show(false);
  });

  /* Called by the Markets tiles. Only fills an empty box: a half-typed order
     is the trader's, and a tile tap must not overwrite it. */
  window.zbTrade = function (symbol) {
    show(true);
    if (!text) return;
    if (!text.value.trim()) text.value = symbol + ' ';
    text.focus();
    text.setSelectionRange(text.value.length, text.value.length);
  };
})();
