"""Runs ON THE VM (host python3, stdlib only) — piped over `gcloud compute ssh`
by server.py. Reads bot.db read-only and prints one base64(gzip(json)) blob
between markers, so SSH banners and warnings on the same stream are ignored.

argv[1] = base64(json({"since": {SCRIP: raw started_at string}})) — only rows
newer than that are returned, so after the first full pull each sync is a few
kilobytes. Nothing here writes to the database or calls Kite.
"""
import base64
import gzip
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

# started_at is stored as naive IST wall-clock; the VM host itself runs on UTC.
IST = timezone(timedelta(hours=5, minutes=30))
DB = "/opt/tv-zerodha-bot/data/bot.db"
SCRIPS = ("NATURALGAS", "CRUDEOILM", "GOLDM", "SILVERM", "NIFTY", "BANKNIFTY")
COLS = ["t", "iv", "rv", "ivp", "adx", "bbw", "regime", "rr25", "put_iv", "call_iv",
        "near_iv", "next_iv", "term", "pcr", "max_pain", "call_wall", "put_wall",
        "vix", "px", "em_pct", "em_pts", "edge", "dte", "trend", "st"]
# Capacity skips and IV samples carry no market verdict (same rule as the
# /recommendations route).
NON_ANALYSIS = ("IV_SAMPLE", "SKIPPED_CAPACITY")


def num(v, n=4):
    try:
        return None if v is None else round(float(v), n)
    except (TypeError, ValueError):
        return None


def loads(s):
    try:
        return json.loads(s) if s else {}
    except ValueError:
        return {}


def row_for(started_at, status, atm_iv, regime_s, analytics_s):
    g = loads(regime_s)
    a = loads(analytics_s)
    sk = a.get("skew") or {}
    ts = a.get("term_structure") or {}
    po = a.get("positioning") or {}
    em = a.get("expected_move") or {}
    rv = g.get("realized_vol")
    return [
        started_at[:19].replace("T", " "),
        num(atm_iv * 100, 3),
        num(rv * 100, 3) if isinstance(rv, (int, float)) else None,
        num(g.get("iv_percentile"), 1), num(g.get("adx"), 2), num(g.get("bb_width_pct"), 3),
        g.get("label"),
        num(sk.get("rr_25d_pts"), 2), num(sk.get("put_iv_pct"), 2), num(sk.get("call_iv_pct"), 2),
        num(ts.get("near_iv_pct"), 2), num(ts.get("next_iv_pct"), 2), num(ts.get("ratio"), 3),
        num(po.get("pcr"), 3), num(po.get("max_pain"), 2), num(po.get("call_wall"), 2),
        num(po.get("put_wall"), 2),
        num(a.get("india_vix"), 2),
        num(em.get("underlying_price"), 2), num(em.get("implied_move_pct"), 3),
        num(em.get("implied_move_pts"), 2), num(em.get("edge_ratio"), 3),
        num(em.get("days_to_expiry"), 2),
        (a.get("iv_trend") or {}).get("direction"),
        status,
    ]


def latest_detail(con, scrip):
    r = con.execute(
        "select started_at,status,strikes_json,analytics_json,regime_json,events_json "
        "from commodity_agent_runs where commodity=? and analytics_json is not null "
        "order by started_at desc limit 1", (scrip,)).fetchone()
    if not r:
        return None
    a, g = loads(r[3]), loads(r[4])
    strikes = []
    for c in (loads(r[2]) or []):
        if not isinstance(c, dict):
            continue
        strikes.append({"sym": c.get("tradingsymbol"), "type": c.get("instrument_type"),
                        "strike": num(c.get("strike"), 2), "expiry": c.get("expiry"),
                        "ltp": num(c.get("ltp"), 2),
                        "iv": num((c.get("iv") or 0) * 100, 2) if c.get("iv") else None,
                        "delta": num(c.get("delta"), 3), "target": num(c.get("target_delta"), 2),
                        "lot_units": c.get("lot_units")})
    last_analysis = con.execute(
        "select started_at,status from commodity_agent_runs where commodity=? and status "
        "not in (?,?) order by started_at desc limit 1", (scrip,) + NON_ANALYSIS).fetchone()
    return {
        "t": r[0][:19].replace("T", " "), "status": r[1], "strikes": strikes,
        "stress": a.get("stress"), "expected_move": a.get("expected_move"),
        "positioning": a.get("positioning"), "skew": a.get("skew"),
        "term": a.get("term_structure"), "vrp": a.get("vrp"), "iv_trend": a.get("iv_trend"),
        "india_vix": a.get("india_vix"),
        "regime": {k: g.get(k) for k in ("label", "adx", "bb_width_pct", "iv_percentile",
                                         "iv_rv_ratio", "notes")},
        "events": loads(r[5]) or [],
        "last_analysis": ({"t": last_analysis[0][:19].replace("T", " "),
                           "status": last_analysis[1]} if last_analysis else None),
    }


def recs_for(con, scrip):
    base = ("r.created_at,r.direction,r.strategy_type,r.confidence,r.reasoning_summary,"
            "r.risk_vetoed,r.status,r.suggested_lots")
    extra = ",r.headline,r.plain_reasons_json,r.outcome,r.realized_move_pct"
    sql = ("select {} from commodity_recommendations r join commodity_agent_runs a "
           "on a.id=r.run_pk where r.commodity=? and a.status not in (?,?) "
           "order by r.created_at desc limit 120")
    try:
        rows, rich = con.execute(sql.format(base + extra), (scrip,) + NON_ANALYSIS).fetchall(), True
    except sqlite3.OperationalError:     # older schema without the plain-language columns
        rows, rich = con.execute(sql.format(base), (scrip,) + NON_ANALYSIS).fetchall(), False
    out = []
    for x in rows:
        d = {"t": x[0][:19].replace("T", " "), "direction": x[1], "strategy": x[2],
             "confidence": num(x[3], 3), "summary": x[4], "risk_vetoed": bool(x[5]),
             "status": x[6], "lots": x[7]}
        if rich:
            d.update(headline=x[8], reasons=loads(x[9]) or [], outcome=x[10],
                     realized_move_pct=num(x[11], 3))
        out.append(d)
    return out


def main():
    args = json.loads(base64.b64decode(sys.argv[1]).decode()) if len(sys.argv) > 1 else {}
    since = args.get("since") or {}
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=30)
    out = {"cols": COLS, "vm_time": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
           "series": {}, "latest": {}, "recs": {}}
    for s in SCRIPS:
        cur = con.execute(
            "select started_at,status,atm_iv,regime_json,analytics_json "
            "from commodity_agent_runs where commodity=? and atm_iv is not null "
            "and started_at>? order by started_at", (s, since.get(s, "")))
        rows, last_raw = [], since.get(s, "")
        for rec in cur:
            rows.append(row_for(*rec))
            last_raw = rec[0]
        out["series"][s] = {"rows": rows, "last_raw": last_raw}
        out["latest"][s] = latest_detail(con, s)
        out["recs"][s] = recs_for(con, s)
    blob = base64.b64encode(gzip.compress(json.dumps(out, separators=(",", ":")).encode()))
    sys.stdout.write("@@VOLDESK-BEGIN@@\n")
    for i in range(0, len(blob), 76):
        sys.stdout.write(blob[i:i + 76].decode() + "\n")
    sys.stdout.write("@@VOLDESK-END@@\n")


if __name__ == "__main__":
    main()
