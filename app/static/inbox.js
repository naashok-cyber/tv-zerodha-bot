/* Inbox — the badge, and the two decisions that travel as JSON.

   Loaded on every page because the badge belongs on every page: a hedge
   proposal that expires in ninety seconds is worth nothing if you only learn
   about it by navigating to the one tab that counts them. The button handlers
   below no-op on pages that have no Inbox card.

   Hedge approvals stay plain <form> posts and never reach this file — they
   work with JavaScript off, the way they always have. Voice and agent
   decisions are JSON endpoints, so their buttons carry the body and this
   posts it. */
(function () {
  'use strict';

  function paint(n, expiring) {
    var tab = document.querySelector('.tb-item[data-tab="home"]');
    if (tab) {
      var b = tab.querySelector('.tb-badge');
      if (!n) { if (b) b.remove(); }
      else {
        if (!b) { b = document.createElement('i'); b.className = 'tb-badge'; tab.appendChild(b); }
        b.textContent = n > 9 ? '9+' : String(n);
        b.classList.toggle('urg', !!expiring);
      }
    }
    var strip = document.querySelector('.strip');
    if (strip) {
      var p = strip.querySelector('[data-strip-inbox]');
      if (!n) { if (p) p.remove(); }
      else {
        if (!p) {
          p = document.createElement('a');
          p.className = 'pill'; p.href = '/control#home';
          p.setAttribute('data-strip-inbox', '1');
          p.innerHTML = '<span class="sdot"></span>';
          strip.insertBefore(p, strip.firstChild);
        }
        p.className = 'pill ' + (expiring ? 'pr' : 'pa');
        p.innerHTML = '<span class="sdot"></span>' + n + ' waiting';
      }
    }
  }

  function poll() {
    fetch('/api/inbox', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) paint(d.count, d.expiring > 0); })
      .catch(function () { /* keep whatever the page rendered with */ });
  }

  /* The page's own count, so the badge is right before the first poll lands. */
  if (typeof window.__inbox === 'number') paint(window.__inbox, false);
  poll();
  setInterval(poll, 20000);

  function post(url, body) {
    return fetch(url, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; })
        .then(function (j) { return { ok: r.ok, status: r.status, body: j }; });
    });
  }

  function fail(btn, msg) {
    btn.disabled = false;
    var row = btn.closest('.ibx');
    if (!row) return;
    var e = row.querySelector('.ibx-err');
    if (!e) { e = document.createElement('div'); e.className = 'ibx-err'; row.appendChild(e); }
    e.textContent = msg;
  }

  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest && ev.target.closest('[data-ibx]');
    if (!btn) return;
    ev.preventDefault();
    if (btn.disabled) return;
    var url = btn.getAttribute('data-ibx');
    var body;
    try { body = JSON.parse(btn.getAttribute('data-ibx-body')); }
    catch (e) { return fail(btn, 'malformed request'); }
    btn.disabled = true;
    var label = btn.textContent;
    btn.textContent = 'Sending…';

    /* The agent endpoint answers an untokened POST with the token the real one
       must carry. Both halves go out on this single tap: the second tap the
       agents page asks for is the Inbox row itself, which already states what
       it is about to do. */
    var send = btn.hasAttribute('data-ibx-confirm')
      ? post(url, body).then(function (r) {
          if (!r.ok) return r;
          var t = r.body && r.body.confirm_token;
          if (!t) return r;
          body.confirm_token = t;
          return post(url, body);
        })
      : post(url, body);

    send.then(function (r) {
      if (r.ok) { window.location.reload(); return; }
      btn.textContent = label;
      fail(btn, (r.body && (r.body.detail || r.body.error)) || ('failed (' + r.status + ')'));
    }).catch(function () {
      btn.textContent = label;
      fail(btn, 'network error');
    });
  });
})();
