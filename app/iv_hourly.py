"""Hour-by-hour ATM IV change per scrip over the last N trading sessions (/iv-hourly).

Read-only. Built from the IV samples the commodity-agents sampler already stores
every 5 minutes (`AgentRun.atm_iv`), so it costs no quote quota. Optional extras:
the pricing future's hourly move (one `historical_data` call per scrip, cached)
and scheduled events from `app.market_events` falling in each hour.

An hour's change runs from the previous hour's last sample to this hour's last
sample (the first hour of a session uses its own first sample), so the hours of
a day add up exactly to the day's change. Colour bins use the change *relative
to the IV level* — 0.5 vol pts is noise on NG at 70 % but a real move on NIFTY
at 18 % — while the cell text shows vol points, which is how traders quote it.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Optional

from app.config import IST
from app.live_tape import INDEX_SPOT, LABELS, SCRIPS

log = logging.getLogger(__name__)

HOURS = {"MCX": list(range(9, 24)), "NFO": list(range(9, 16))}
# Relative-change bins (% of the IV level) → colour step, symmetric around 0.
BINS = (0.75, 2.0, 4.0)
_FUT_TTL = 900.0
_fut_cache: dict[str, tuple[float, dict]] = {}
_fut_lock = threading.Lock()


def bin_of(rel_pct: Optional[float]) -> int:
    """-3..+3: sign = expanding (+) / contracting (−), magnitude = BINS step; 0 = flat."""
    if rel_pct is None:
        return 0
    a = abs(rel_pct)
    step = 0 if a < BINS[0] else 1 if a < BINS[1] else 2 if a < BINS[2] else 3
    return step if rel_pct > 0 else -step


def build(samples: list[tuple[datetime, float]], exchange: str, days: int = 7,
          live_hours: Optional[set[str]] = None) -> dict:
    """samples: (time IST, iv as a fraction) sorted ascending. Returns the grid.

    live_hours: 'YYYY-MM-DD HH' keys of hours the market actually traded (from
    the future's hourly candles). Hours outside it are closed and left blank.
    Without it, an hour whose IV never changes is treated as closed — weaker,
    since frozen prices with a shrinking time-to-expiry still drift the IV."""
    hours = HOURS[exchange]
    by_day: dict[date, list[tuple[datetime, float]]] = defaultdict(list)
    for t, iv in samples:
        tt = t if t.tzinfo else t.replace(tzinfo=IST)
        if tt.hour in hours:
            by_day[tt.date()].append((tt, iv * 100.0))
    # A closed market still gets sampled (holidays, MCX's holiday mornings) but
    # every sample repeats the last price, so the IV never moves: those hours are
    # "closed", and a day with no live hour is not a trading session at all.
    def live(vals: list[float]) -> bool:
        return max(vals) - min(vals) > 1e-6

    def hour_live(d: date, h: int, vals: list[float]) -> bool:
        if live_hours is not None:
            return f"{d.isoformat()} {h:02d}" in live_hours
        return len(vals) >= 2 and live(vals)

    def is_session(d: date) -> bool:
        hp: dict[int, list[float]] = defaultdict(list)
        for t, v in by_day[d]:
            hp[t.hour].append(v)
        return len(by_day[d]) >= 6 and any(hour_live(d, h, v) for h, v in hp.items())

    sessions = [d for d in sorted(by_day) if is_session(d)][-days:]
    rows = []
    for d in sessions:
        pts = by_day[d]
        hourly: dict[int, list[tuple[datetime, float]]] = defaultdict(list)
        for t, v in pts:
            hourly[t.hour].append((t, v))
        cells: dict[int, dict] = {}
        prev_last: Optional[float] = None
        for h in hours:
            hp = hourly.get(h)
            if not hp:
                continue
            if not hour_live(d, h, [v for _, v in hp]):
                prev_last = hp[-1][1]                     # market closed this hour
                continue
            base = prev_last if prev_last is not None else hp[0][1]
            last = hp[-1][1]
            ch = last - base
            rel = ch / base * 100.0 if base else None
            vals = [v for _, v in hp]
            cells[h] = {"from": round(base, 2), "to": round(last, 2), "chg": round(ch, 2),
                        "rel": round(rel, 2) if rel is not None else None, "bin": bin_of(rel),
                        "hi": round(max(vals), 2), "lo": round(min(vals), 2), "n": len(hp),
                        "t0": hp[0][0].strftime("%H:%M"), "t1": hp[-1][0].strftime("%H:%M")}
            prev_last = last
        if not cells:
            continue
        first = cells[min(cells)]["from"]
        last = cells[max(cells)]["to"]
        rows.append({"date": d.isoformat(), "label": d.strftime("%a %d %b"), "cells": cells,
                     "open": round(first, 2), "close": round(last, 2),
                     "close_t": cells[max(cells)]["t1"],
                     "chg": round(last - first, 2),
                     "rel": round((last - first) / first * 100, 2) if first else None,
                     "bin": bin_of((last - first) / first * 100 if first else None)})
    typical: dict[int, dict] = {}
    for h in hours:
        cs = [r["cells"][h] for r in rows if h in r["cells"]]
        if not cs:
            continue
        avg = sum(c["chg"] for c in cs) / len(cs)
        avg_rel = sum(c["rel"] or 0 for c in cs) / len(cs)
        typical[h] = {"avg": round(avg, 2), "rel": round(avg_rel, 2), "bin": bin_of(avg_rel),
                      "up": sum(1 for c in cs if c["bin"] > 0),
                      "down": sum(1 for c in cs if c["bin"] < 0), "n": len(cs)}
    return {"hours": hours, "rows": rows, "typical": typical}


def _events(scrip: str, start: datetime, end: datetime) -> dict[str, list[str]]:
    """'YYYY-MM-DD HH' → event titles (weekly releases + custom; patterns skipped)."""
    from app import market_events
    out: dict[str, list[str]] = defaultdict(list)
    for e in market_events._weekly_instances(start, end):
        if e["kind"] == "pattern" or scrip not in e["scrips"]:
            continue
        out[e["at"].strftime("%Y-%m-%d %H")].append(e["title"])
    for r in market_events.load_custom():
        at = market_events._parse(r.get("at"))
        sc = r.get("scrips") or ["ALL"]
        if at and start <= at <= end and ("ALL" in sc or scrip in sc):
            out[at.strftime("%Y-%m-%d %H")].append(r.get("title", ""))
    return dict(out)


def _futures_moves(kite: Any, session: Any, scrip: str, start: datetime, end: datetime) -> dict[str, float]:
    """'YYYY-MM-DD HH' → % move of the scrip's pricing future in that hour (Kite
    60-minute candles). Cached; any failure just leaves the column empty."""
    key = f"{scrip}:{start.date().isoformat()}"
    with _fut_lock:
        hit = _fut_cache.get(key)
        if hit and time.monotonic() - hit[0] < _FUT_TTL:
            return hit[1]
    out: dict[str, float] = {}
    try:
        from app.commodity_agents.strikes import pricing_future
        fut = pricing_future(session, scrip, end.date())
        if fut is not None and kite is not None:
            candles = kite.historical_data(int(fut.instrument_token), start.replace(tzinfo=None),
                                           end.replace(tzinfo=None), "60minute")
            for c in candles or []:
                t = c["date"]
                t = t if t.tzinfo else t.replace(tzinfo=IST)
                o, cl = float(c["open"] or 0), float(c["close"] or 0)
                if o > 0:
                    out[t.astimezone(IST).strftime("%Y-%m-%d %H")] = round((cl - o) / o * 100, 2)
    except Exception as exc:
        log.info("[iv_hourly] futures candles unavailable for %s: %s", scrip, exc)
    with _fut_lock:
        _fut_cache[key] = (time.monotonic(), out)
    return out


def grid_for(session: Any, scrip: str, days: int = 7, kite: Any = None,
             now: Optional[datetime] = None) -> dict:
    from app.commodity_agents.storage import AgentRun
    scrip = scrip.upper()
    if scrip not in SCRIPS:
        raise ValueError(f"unknown scrip {scrip}")
    now = now or datetime.now(IST)
    since = now - timedelta(days=days * 2 + 7)          # weekends/holidays head-room
    rows = (
        session.query(AgentRun.started_at, AgentRun.atm_iv)
        .filter(AgentRun.commodity == scrip, AgentRun.atm_iv != None,  # noqa: E711
                AgentRun.started_at >= since.replace(tzinfo=None))
        .order_by(AgentRun.started_at.asc())
        .all()
    )
    exch = "NFO" if scrip in INDEX_SPOT else "MCX"
    win_start = since.replace(hour=0, minute=0, second=0, microsecond=0)
    fut = _futures_moves(kite, session, scrip, win_start, now)
    g = build([(t, iv) for t, iv in rows], exch, days, live_hours=set(fut) if fut else None)
    g["fut"] = fut
    if g["rows"]:
        start = datetime.fromisoformat(g["rows"][0]["date"]).replace(tzinfo=IST)
        end = datetime.fromisoformat(g["rows"][-1]["date"]).replace(hour=23, minute=59, tzinfo=IST)
        g["events"] = _events(scrip, start, end)
    else:
        g["events"] = {}
    for r in g["rows"]:
        r["today"] = r["date"] == now.date().isoformat()
    # Latest sample overall (even a closed-hour one is the last IV the sampler saw).
    g["latest"] = ({"iv": round(rows[-1][1] * 100, 2),
                    "at": (rows[-1][0] if rows[-1][0].tzinfo else rows[-1][0].replace(tzinfo=IST)).isoformat()}
                   if rows else None)
    g.update({"scrip": scrip, "label": LABELS.get(scrip, scrip), "exchange": exch, "days": days,
              "bins": list(BINS), "at": now.isoformat(timespec="seconds")})
    return g


# ── page ─────────────────────────────────────────────────────────────────────

PAGE_CSS = r"""
<style>
.ivh [hidden]{display:none!important}
.ivh-top{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px}
.ivh-top h1{font-size:20px;font-weight:700;letter-spacing:-.02em;margin-right:4px}
.ivh-seg{display:inline-flex;border:1px solid var(--line);border-radius:9px;overflow:hidden;flex-wrap:wrap}
.ivh-seg button{border:0;background:none;color:var(--ink2);font-size:12.5px;font-weight:600;padding:7px 11px;cursor:pointer}
.ivh-seg button.on{background:var(--accent-soft);color:var(--accent)}
.ivh-lg{display:flex;align-items:center;gap:4px;flex-wrap:wrap;font-size:11px;color:var(--ink2);padding:10px 18px 4px}
.ivh-lg .sw{display:inline-flex;align-items:center;justify-content:center;min-width:46px;height:22px;border-radius:5px;
  font-variant-numeric:tabular-nums;color:var(--ink);font-size:10.5px;padding:0 4px}
.ivh-lg .cap{margin:0 6px;font-weight:600}
.ivh-tw{overflow-x:auto;padding:6px 0 4px}
.ivh-t{border-collapse:separate;border-spacing:2px;font-size:11.5px;font-variant-numeric:tabular-nums;margin:0 12px}
.ivh-t th{font-size:10.5px;color:var(--ink3);font-weight:600;padding:4px 2px;text-align:center;white-space:nowrap}
.ivh-t th.d,.ivh-t td.d{position:sticky;left:0;z-index:1;background:var(--surface);text-align:left;padding:4px 8px 4px 2px;
  color:var(--ink2);font-weight:600;white-space:nowrap}
.ivh-t td.c{min-width:44px;height:32px;text-align:center;border-radius:5px;cursor:pointer;position:relative;color:var(--ink)}
.ivh-t td.c.na{background:transparent;color:var(--ink3);cursor:default}
.ivh-t td.c.sel{outline:2px solid var(--accent);outline-offset:-2px}
.ivh-t td.c .ev{position:absolute;top:2px;right:3px;width:5px;height:5px;border-radius:50%;background:var(--warn-b)}
.ivh-t td.tot{min-width:54px;text-align:center;border-radius:5px;font-weight:700}
.ivh-t td.iv{min-width:62px;text-align:center;font-weight:700;padding:2px 4px;border-left:2px solid var(--line)}
.ivh-t td.iv small{display:block;font-weight:500;font-size:9.5px;color:var(--ink3)}
.ivh-latest{padding:12px 18px 0;font-size:13px;color:var(--ink2);font-variant-numeric:tabular-nums}
.ivh-latest b{font-size:17px;color:var(--ink);font-weight:700}
.ivh-t tr.typ td{border-top:2px solid var(--line)}
.ivh-t tr.typ td.c{font-weight:700;height:40px}
.ivh-t tr.typ td.c small{display:block;font-weight:500;font-size:9.5px;color:var(--ink2)}
.ivh-det{margin:10px 18px 14px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;font-size:12.5px;line-height:1.5}
.ivh-det b{font-variant-numeric:tabular-nums}
.ivh-note{font-size:11px;color:var(--ink3);padding:0 18px 12px;line-height:1.45}
</style>
"""

# Expanding = red (hurts a short-vol book), contracting = green (theta wins) —
# same convention as the Markets IV charts. Three steps each side + flat.
_SHADES = (18, 34, 54)

PAGE_JS = r"""
<script>
(function(){
var SC=__SCRIPS__,L=__LABELS__,SH=__SHADES__,BINS=__BINS__;
var st={scrip:'NATURALGAS',days:7,sel:null};
try{var s=JSON.parse(localStorage.getItem('ivh')||'{}');if(s.scrip)st.scrip=s.scrip;if(s.days)st.days=s.days}catch(_){}
var $=function(id){return document.getElementById(id)},data=null;
function bg(b){if(!b)return'background:var(--line-soft)';var c=b>0?'--loss-b':'--gain-b';return'background:color-mix(in srgb,var('+c+') '+SH[Math.abs(b)-1]+'%,transparent)'}
function sg(v,d){if(v==null)return'—';return(v>0?'+':v<0?'−':'±')+Math.abs(v).toFixed(d==null?1:d)}
function seg(el,items,cur,fn){el.innerHTML=items.map(function(x){return"<button type='button' data-v='"+x[0]+"'"+(String(x[0])===String(cur)?" class='on'":"")+">"+x[1]+"</button>"}).join('');
  el.onclick=function(e){var b=e.target.closest('button');if(b)fn(b.getAttribute('data-v'))}}
function legend(){
  var b=BINS,h="<span class='cap'>Contracting</span>";
  [[-3,'≥'+b[2]+'%'],[-2,b[1]+'–'+b[2]+'%'],[-1,b[0]+'–'+b[1]+'%']].forEach(function(x){h+="<span class='sw' style='"+bg(x[0])+"'>"+x[1]+"</span>"});
  h+="<span class='sw' style='"+bg(0)+"'>&lt;"+b[0]+"%</span>";
  [[1,b[0]+'–'+b[1]+'%'],[2,b[1]+'–'+b[2]+'%'],[3,'≥'+b[2]+'%']].forEach(function(x){h+="<span class='sw' style='"+bg(x[0])+"'>"+x[1]+"</span>"});
  h+="<span class='cap'>Expanding</span>";$('ivh-lg').innerHTML=h;
}
function render(){
  var g=data;if(!g)return;var H=g.hours,rows=g.rows.slice().reverse();
  if(!rows.length){$('ivh-tw').innerHTML="<div class='ivh-note' style='padding-top:12px'>No IV samples for "+L[g.scrip]+" in this window yet.</div>";$('ivh-det').hidden=true;return}
  var h="<table class='ivh-t'><thead><tr><th class='d'>Session</th>"+H.map(function(x){return'<th>'+(x<10?'0':'')+x+'</th>'}).join('')+"<th>Day</th><th>Close IV</th></tr></thead><tbody>";
  rows.forEach(function(r){
    h+="<tr><td class='d'>"+r.label+"</td>";
    H.forEach(function(x){var c=r.cells[x];var key=r.date+' '+(x<10?'0':'')+x;
      if(!c){h+="<td class='c na'>·</td>";return}
      var ev=(g.events||{})[key];
      h+="<td class='c' data-d='"+r.date+"' data-h='"+x+"' style='"+bg(c.bin)+"'>"+sg(c.chg)+(ev?"<i class='ev' title='"+ev.join(', ')+"'></i>":"")+"</td>"});
    h+="<td class='tot' style='"+bg(r.bin)+"'>"+sg(r.chg)+"</td>"
      +"<td class='iv'>"+r.close.toFixed(1)+"%<small>"+(r.today?'now · ':'')+r.close_t+"</small></td></tr>"});
  h+="<tr class='typ'><td class='d'>Typical hour<br><span style='font-weight:500;font-size:10px;color:var(--ink3)'>avg · ▲exp ▼con</span></td>";
  H.forEach(function(x){var t=g.typical[x];if(!t){h+="<td class='c na'>·</td>";return}
    h+="<td class='c' data-typ='"+x+"' style='"+bg(t.bin)+"'>"+sg(t.avg)+"<small>▲"+t.up+" ▼"+t.down+"</small></td>"});
  h+="<td></td><td></td></tr></tbody></table>";
  $('ivh-tw').innerHTML=h;
  $('ivh-at').textContent=rows.length+' sessions · IV in vol points · updated '+new Date(g.at).toLocaleTimeString('en-IN',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit'});
  var lt=$('ivh-latest');
  if(g.latest){lt.innerHTML="Latest ATM IV <b>"+g.latest.iv.toFixed(1)+"%</b> · "+new Date(g.latest.at).toLocaleString('en-IN',{timeZone:'Asia/Kolkata',weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});lt.hidden=false}
  else lt.hidden=true;
  if(st.sel)detail(st.sel.d,st.sel.h,st.sel.typ);else $('ivh-det').hidden=true;
}
function detail(d,hr,typ){
  var g=data,el=$('ivh-det');document.querySelectorAll('.ivh-t td.sel').forEach(function(x){x.classList.remove('sel')});
  var hh=(hr<10?'0':'')+hr,lab=hh+':00–'+((+hr+1)<10?'0':'')+(+hr+1)+':00';
  if(typ){var t=g.typical[hr];if(!t){el.hidden=true;return}
    var td=document.querySelector("td[data-typ='"+hr+"']");if(td)td.classList.add('sel');
    el.innerHTML="<b>"+L[g.scrip]+" · "+lab+" · typical over "+t.n+" sessions</b><br>Average change <b>"+sg(t.avg,2)+" pts</b> ("+sg(t.rel,2)+"% of IV) · expanded on <b>"+t.up+"</b>, contracted on <b>"+t.down+"</b>, flat on "+(t.n-t.up-t.down)+".";
    el.hidden=false;return}
  var r=g.rows.find(function(x){return x.date===d}),c=r&&r.cells[hr];if(!c){el.hidden=true;return}
  var td=document.querySelector("td[data-d='"+d+"'][data-h='"+hr+"']");if(td)td.classList.add('sel');
  var key=d+' '+hh,fut=(g.fut||{})[key],ev=(g.events||{})[key];
  el.innerHTML="<b>"+L[g.scrip]+" · "+r.label+" · "+lab+"</b><br>"
    +"IV <b>"+c.from.toFixed(1)+" → "+c.to.toFixed(1)+"%</b> · <b>"+sg(c.chg,2)+" pts</b> ("+sg(c.rel,2)+"% of IV) — "+(c.bin>0?'expanding':c.bin<0?'contracting':'flat')
    +"<br>Hour range "+c.lo.toFixed(1)+"–"+c.hi.toFixed(1)+"% · "+c.n+" samples "+c.t0+"–"+c.t1
    +(fut!=null?"<br>Future moved <b>"+sg(fut,2)+"%</b> in the hour":"")
    +(ev?"<br>Event: <b>"+ev.join(', ')+"</b>":"");
  el.hidden=false;
}
function load(){
  try{localStorage.setItem('ivh',JSON.stringify({scrip:st.scrip,days:st.days}))}catch(_){}
  seg($('ivh-sc'),SC.map(function(s){return[s,L[s]]}),st.scrip,function(v){st.scrip=v;st.sel=null;load()});
  seg($('ivh-dy'),[[5,'5d'],[7,'7d'],[10,'10d']],st.days,function(v){st.days=+v;st.sel=null;load()});
  $('ivh-at').textContent='loading…';
  (window.__IVH_FETCH__||fetch)('/api/iv-hourly.json?scrip='+st.scrip+'&days='+st.days,{credentials:'same-origin'})
   .then(function(r){if(!r.ok)throw r.status;return r.json()}).then(function(g){data=g;render()})
   .catch(function(e){$('ivh-at').textContent='could not load ('+e+')'});
}
$('ivh-tw').addEventListener('click',function(e){var td=e.target.closest('td.c');if(!td||td.classList.contains('na'))return;
  if(td.hasAttribute('data-typ')){st.sel={h:+td.getAttribute('data-typ'),typ:true};detail(null,st.sel.h,true)}
  else{st.sel={d:td.getAttribute('data-d'),h:+td.getAttribute('data-h')};detail(st.sel.d,st.sel.h,false)}});
legend();load();
})();
</script>
"""


def page_body() -> str:
    import json
    js = (PAGE_JS.replace("__SCRIPS__", json.dumps(list(SCRIPS)))
          .replace("__LABELS__", json.dumps(LABELS))
          .replace("__SHADES__", json.dumps(list(_SHADES)))
          .replace("__BINS__", json.dumps(list(BINS))))
    return (
        PAGE_CSS
        + "<div class='ivh'>"
        "<div class='ivh-top'><h1>IV by hour</h1><span class='ivh-seg' id='ivh-dy'></span></div>"
        "<div style='margin-bottom:12px'><span class='ivh-seg' id='ivh-sc'></span></div>"
        "<div class='card'><div class='ct'>ATM IV change per trading hour"
        "<span id='ivh-at' style='margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500;color:var(--ink3)'></span></div>"
        "<div class='ivh-latest' id='ivh-latest' hidden></div>"
        "<div class='ivh-lg' id='ivh-lg'></div>"
        "<div class='ivh-tw' id='ivh-tw'></div>"
        "<div class='ivh-det' id='ivh-det' hidden></div>"
        "<div class='ivh-note'>Each cell is the ATM IV change over that hour in vol points (previous hour's last 5-min "
        "sample → this hour's last), so a day's hours add up to the Day column. Close IV is the session's last measured ATM IV (for today, the latest sample when the page loaded). Colour is the change relative to the "
        "IV level, so NIFTY at 18% and NG at 70% read on the same scale. Red = IV expanding (hurts a short-vol book), "
        "green = contracting (theta wins). An orange dot marks a scheduled event in that hour. Tap a cell for details; "
        "the Typical row averages each hour and counts how often it expanded (▲) or contracted (▼).</div>"
        "</div></div>"
        + js
    )
