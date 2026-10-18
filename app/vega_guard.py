"""NG vega guard: buy back shorts as IV rises, and keep δ rebalancing buy-only
until the IV episode ends.

Why it exists: the δ band is blind to a pure vol move. With F flat and IV up,
net δ stays inside the band while the book bleeds vega × ΔIV; when δ does breach,
the band's first rung SELLs an ATM option — the most vega of any strike, sold
into the expansion. Replaying 2026-09-25 21:00-23:00 (F +1.1, IV +2.7pp),
sell-first rebalancing lost the most of every variant and ended 36% shorter vega.

Rules (live-tunable, hedge_tunables slug "ng_vega"):
  * IV = vega-weighted IV of the book's SHORT option legs, from bid/ask mid
    (LTP when the book is one-sided — a stale print must not fake a spike).
  * Reference = the DAY's lowest IV so far, from a `smooth_min` (10) median so
    one bad print can't set it, ignoring the first `open_skip_min` (5) of the
    session. Measuring from the day's low is what catches a slow 1-2pp/hour
    grind that a rolling window keeps resetting under. Every day starts fresh:
    yesterday's levels are not a reference (weekend repricing is normal) and an
    episode still open at the next session is closed.
  * Episode starts when IV − day low ≥ the first rung and stays there for
    `hold_min`. The anchor (that low) is then frozen for the episode.
  * Ladder of up to three rungs (IV rise → % of short vega cut), default
    +2pp → 40%, +3pp → 60%, +4pp → 75%. The level is the highest rung the
    excess has held for `hold_min`. Cuts are VEGA targets relative to the
    book's short vega at episode start (40% cut = keep 60%). Counting
    vega, not lots, is what stops "buy back calls + buy puts for δ" from
    flipping the book long vol (2026-09-24/25 replay: +₹2,100 to +₹2,900/pt).
  * Each step jointly picks buy-backs on the expanding side (preferred) and
    buy-backs / ATM buys on the other side so vega lands on target and δ stays
    near `trend × trend_bias × band`; NATGASMINI takes the residual. The book
    is never left net long vega.
    While a LIVE episode is open the band engine uses the same buy-only fix and
    the F-move engine's sells are blocked.
  * Episode ends when IV ≤ anchor + end_pp — Telegram alert only; re-selling
    the covered lots is the trader's call.

Active window (live-tunable): episodes start and levels step up only between
`active_from` and `active_until` (default 18:00-23:20 IST — NG's expansions
cluster in the US session); `all_day` = 1 opens it from the start of the
session. Outside the window IV is still sampled and an open episode can still
end, so the anchor is right when the window opens.

On/off: the /control `enabled` switch (1/0) turns the guard on or off live.
What "on" means is NG_VEGA_GUARD_MODE in .env — OFF · ALERT (Telegram what it
would do, hedging unchanged) · LIVE — so a click can always switch it off but
never arms live orders by itself. DRY_RUN forces ALERT behaviour.

State is its own file, not the band's daily-reset state, so an open episode and
its coverage survive the date rollover.
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

log = logging.getLogger(__name__)

_PREFIX = "[ng_vega]"
SLUG = "ng_vega"
_TREND_DEADZONE_PCT = 0.002   # |ΔF| under 0.2% of F over the window = no trend
_SAMPLE_KEEP = timedelta(minutes=60)        # raw samples kept for smoothing + the F-trend read


# ── mode / state ─────────────────────────────────────────────────────────────

def _tunables(settings: Any) -> dict:
    from app import hedge_tunables
    return hedge_tunables.all_effective(settings, SLUG)


def mode(settings: Any, tun: dict | None = None) -> str:
    """Effective mode: the .env mode, or OFF while /control has it disabled."""
    tun = tun if tun is not None else _tunables(settings)
    if not int(tun.get("enabled", 1)):
        return "OFF"
    m = str(getattr(settings, "NG_VEGA_GUARD_MODE", "OFF") or "OFF").upper()
    return m if m in ("OFF", "ALERT", "LIVE") else "OFF"


def _orders_allowed(settings: Any, tun: dict | None = None) -> bool:
    return mode(settings, tun) == "LIVE" and not getattr(settings, "DRY_RUN", False)


def _load(settings: Any) -> dict:
    path = getattr(settings, "NG_VEGA_GUARD_STATE_PATH", "")
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as exc:
        log.warning("%s state unreadable (%s) — starting fresh", _PREFIX, exc)
        return {}


def _save(settings: Any, data: dict) -> None:
    path = getattr(settings, "NG_VEGA_GUARD_STATE_PATH", "")
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception as exc:
        log.error("%s failed to save state %s: %s", _PREFIX, path, exc)


def sells_blocked(settings: Any, underlying: str = "NATURALGAS") -> bool:
    """True while a LIVE episode is open — every NG engine must not SELL options."""
    if not _orders_allowed(settings):
        return False
    return bool((_load(settings).get(underlying.lower()) or {}).get("episode"))


# ── pure pieces (unit-tested) ────────────────────────────────────────────────

@dataclass
class LegView:
    sym: str
    inst: Any
    qty: int            # signed lots
    typ: str            # "CE" | "PE"
    strike: float
    delta: float        # per unit
    iv: float | None    # vol points (e.g. 60.2)
    vega: float | None  # ₹ per vol point per unit


def book_iv(legs: list[LegView]) -> tuple[float | None, float | None, float | None]:
    """Vega-weighted IV (vol pts) of short legs: (all, CE only, PE only)."""
    def wavg(xs: list[LegView]) -> float | None:
        w = [(abs(l.qty) * l.vega, l.iv) for l in xs if l.qty < 0 and l.iv and l.vega]
        tot = sum(a for a, _ in w)
        return sum(a * b for a, b in w) / tot if tot > 0 else None
    return (wavg(legs), wavg([l for l in legs if l.typ == "CE"]),
            wavg([l for l in legs if l.typ == "PE"]))


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _hhmm_minutes(v: Any) -> int:
    v = int(v)
    return (v // 100) * 60 + min(v % 100, 59)


def in_window(now: datetime, tun: dict) -> bool:
    """Is the guard allowed to start episodes / step levels right now?

    Default 18:00-23:20 IST — NG's IV expansions cluster in the US session.
    `all_day` = 1 opens it from midnight (i.e. the whole session) up to the
    same end time. Start > end wraps past midnight.
    """
    t = now.hour * 60 + now.minute
    end = _hhmm_minutes(tun.get("active_until", 2320))
    start = 0 if int(tun.get("all_day", 0)) else _hhmm_minutes(tun.get("active_from", 1800))
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end


def _median(xs: list[float]) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def _median_sample(win: list[dict]) -> dict | None:
    if not win:
        return None
    return {k: _median([s.get(k) for s in win]) for k in ("iv", "ce", "pe", "F")}


def ladder(tun: dict) -> list[tuple[float, float]]:
    """[(IV rise in pp, % of short vega to cut)], in order. A rung with pp 0
    ends the ladder, and rungs must rise in both columns — a later rung that
    doesn't is dropped with everything after it (a hand-edited override must
    not produce a ladder that cuts less as IV climbs)."""
    out: list[tuple[float, float]] = []
    for i in (1, 2, 3):
        pp = float(tun.get(f"l{i}_pp", 0) or 0)
        cut = min(100.0, float(tun.get(f"l{i}_cut", 0) or 0))
        if pp <= 0 or cut <= 0:
            break
        if out and (pp <= out[-1][0] or cut <= out[-1][1]):
            log.warning("%s ladder rung %d (%.2fpp/%.0f%%) does not rise — ignored", _PREFIX, i, pp, cut)
            break
        out.append((pp, cut))
    return out


def step(st: dict, now: datetime, iv: float, iv_ce: float | None, iv_pe: float | None,
         F: float, tun: dict, act: bool = True) -> list[dict]:
    """Advance the episode state machine by one sample. Mutates `st`, returns
    events: {"kind": "START"|"LEVEL"|"END", ...}.

    act=False (outside the active window): the sample still counts towards the
    day's low — so a rise that built up during the day is measured correctly
    when the window opens — and an open episode can still END, but nothing
    starts or steps up, and hold timers do not run (a rung must hold for
    `hold_min` inside the window)."""
    rungs = ladder(tun)
    hold = timedelta(minutes=int(tun["hold_min"]))
    smooth = timedelta(minutes=int(tun.get("smooth_min", 10)))
    skip = timedelta(minutes=int(tun.get("open_skip_min", 5)))
    max_level = len(rungs)
    first_pp = rungs[0][0] if rungs else float("inf")
    end_pp = float(tun["end_pp"])
    events: list[dict] = []

    # New trading day: start fresh. Overnight / weekend repricing is normal,
    # so yesterday's levels are not a reference, and an episode still open from
    # yesterday is closed — otherwise its old anchor could keep option selling
    # blocked for days after IV settles at a new level.
    day = now.date().isoformat()
    if st.get("day") != day:
        if st.get("episode"):
            events.append({"kind": "END", "episode": dict(st["episode"]), "iv": iv,
                           "reason": "new session"})
        st.update(day=day, day_open=now.isoformat(), day_low=None,
                  episode=None, pending=None, samples=[])

    sample = {"at": now.isoformat(), "iv": iv, "ce": iv_ce, "pe": iv_pe, "F": F}
    st["samples"] = [s for s in st["samples"] + [sample] if _ts(s["at"]) >= now - _SAMPLE_KEEP]

    # The day's low comes from a `smooth_min` median, never a single print (one
    # stale tick would otherwise set the reference for the whole day), and the
    # first `open_skip_min` of the session are ignored — the open is thin.
    settled_from = _ts(st["day_open"]) + skip
    if now >= settled_from:
        med = _median_sample([s for s in st["samples"]
                              if _ts(s["at"]) >= max(now - smooth, settled_from)])
        if med and (st.get("day_low") is None or med["iv"] < st["day_low"]["iv"]):
            st["day_low"] = {**med, "at": now.isoformat()}
    lo = st.get("day_low")

    def level_of(excess: float) -> int:
        return sum(1 for pp, _ in rungs if excess >= pp - 1e-9)

    ep = st.get("episode")
    if ep is None and (not act or lo is None):
        st["pending"] = None
        return events
    if ep is None:
        pend = st.get("pending")
        if pend is None:
            excess = iv - lo["iv"]
            if excess >= first_pp:
                st["pending"] = pend = {
                    "since": now.isoformat(), "anchor": lo["iv"],
                    "anchor_ce": lo.get("ce"), "anchor_pe": lo.get("pe"),
                    "anchor_F": lo.get("F"), "min_excess": excess,
                }
        else:
            excess = iv - pend["anchor"]
            if excess < first_pp:
                st["pending"] = pend = None
            else:
                pend["min_excess"] = min(pend["min_excess"], excess)
        if pend is not None and now - _ts(pend["since"]) >= hold:
            lvl = level_of(pend["min_excess"])
            st["episode"] = {
                "started_at": now.isoformat(), "anchor": pend["anchor"],
                "anchor_ce": pend["anchor_ce"], "anchor_pe": pend["anchor_pe"],
                "level": lvl, "side": None, "base_vega": None, "covered": 0,
                "bought": [], "pending_up": None,
            }
            st["pending"] = None
            events.append({"kind": "START", "level": lvl, "anchor": pend["anchor"], "iv": iv})
        return events

    excess = iv - ep["anchor"]
    if excess <= end_pp:
        events.append({"kind": "END", "episode": dict(ep), "iv": iv})
        st["episode"] = None
        st["pending"] = None
        return events
    if not act:
        ep["pending_up"] = None
        return events
    if ep["level"] < max_level and excess >= rungs[ep["level"]][0]:
        up = ep.get("pending_up")
        if up is None:
            ep["pending_up"] = up = {"since": now.isoformat(), "min_excess": excess}
        else:
            up["min_excess"] = min(up["min_excess"], excess)
        if now - _ts(up["since"]) >= hold:
            new = level_of(up["min_excess"])
            ep["pending_up"] = None
            if new > ep["level"]:
                ep["level"] = new
                events.append({"kind": "LEVEL", "level": new, "anchor": ep["anchor"], "iv": iv})
    else:
        ep["pending_up"] = None
    return events


def pick_side(legs: list[LegView], ep: dict, iv_ce: float | None, iv_pe: float | None) -> str | None:
    ce = sum(-l.qty for l in legs if l.typ == "CE" and l.qty < 0)
    pe = sum(-l.qty for l in legs if l.typ == "PE" and l.qty < 0)
    if ce and not pe:
        return "CE"
    if pe and not ce:
        return "PE"
    if not ce and not pe:
        return None
    rise_ce = (iv_ce - ep["anchor_ce"]) if (iv_ce is not None and ep.get("anchor_ce") is not None) else 0.0
    rise_pe = (iv_pe - ep["anchor_pe"]) if (iv_pe is not None and ep.get("anchor_pe") is not None) else 0.0
    return "CE" if rise_ce >= rise_pe else "PE"


def vega_target(base_vega: float, cut_pct: float) -> float:
    """Book vega (₹/pt, negative = short) to leave after cutting `cut_pct` % of
    the episode-start short vega (40% cut → keep 60%)."""
    return base_vega * max(0.0, 1.0 - cut_pct / 100.0)


def level_cut(tun: dict, level: int) -> float:
    rungs = ladder(tun)
    return rungs[min(level, len(rungs)) - 1][1] if rungs and level > 0 else 0.0


def plan_step(legs: list[LegView], side: str, F: float, delta: float, vega: float,
              target_v: float, delta_target: float, band: float, units: int,
              atm: dict[str, tuple[float, float]], max_open_lots: int) -> dict:
    """Pick the BUY orders that move book vega to `target_v` while keeping δ
    near `delta_target`. Never leaves the book net long vega.

    Sources, in preference order:
      * primary — buy back shorts on the expanding `side`, nearest ATM first
        (the user's rule: favour the IV-increase direction);
      * offset  — buy back the other side's shorts, then open ATM options of
        the other type. Paired with the primary covers this is close to a
        straddle buy: vega goes up while δ roughly cancels.
    `atm` = {type: (δ per unit, vega per unit)} for the offset opens.
    Returns {"cover": [(leg, lots)], "open": (type, lots) | None,
             "vega_after", "delta_after"}.
    """
    def per_lot(legs_: list[LegView]) -> list[tuple[LegView, float, float]]:
        out = []
        for l in sorted(legs_, key=lambda l: abs(l.strike - F)):
            for _ in range(-l.qty):
                out.append((l, (l.vega or 0.0) * units, l.delta * units))
        return out

    other = "PE" if side == "CE" else "CE"
    primary = per_lot([l for l in legs if l.typ == side and l.qty < 0 and l.vega])
    offset: list[tuple[LegView | None, float, float]] = list(
        per_lot([l for l in legs if l.typ == other and l.qty < 0 and l.vega]))
    if other in atm and atm[other][1] > 0:
        du, vu = atm[other]
        offset += [(None, vu * units, du * units)] * max(0, int(max_open_lots))

    # δ inside the band is free (the mini trims it); only δ beyond the band
    # counts, which is what makes a skewed book buy options rather than mini.
    lot_v = max([v for _, v, _ in primary + offset] or [1.0])
    band = max(band, 1.0)

    def score(v: float, d: float, y: int) -> float:
        return (abs(v - target_v) / lot_v
                + max(0.0, abs(d - delta_target) - band) / band + 0.05 * y)

    best = (score(vega, delta, 0), 0, 0)
    pv = pd = 0.0
    for x in range(len(primary) + 1):
        if x:
            pv += primary[x - 1][1]; pd += primary[x - 1][2]
        ov = od = 0.0
        for y in range(len(offset) + 1):
            if y:
                ov += offset[y - 1][1]; od += offset[y - 1][2]
            v = vega + pv + ov
            if v > 0:
                break
            d = delta + pd + od
            sc = score(v, d, y)
            if sc < best[0] - 1e-9:
                best = (sc, x, y)
    _, x, y = best

    cover: dict[str, list] = {}
    for leg, _, _ in primary[:x] + [o for o in offset[:y] if o[0] is not None]:
        cover.setdefault(leg.sym, [leg, 0])[1] += 1
    n_open = sum(1 for o in offset[:y] if o[0] is None)
    v_after = vega + sum(p[1] for p in primary[:x]) + sum(o[1] for o in offset[:y])
    d_after = delta + sum(p[2] for p in primary[:x]) + sum(o[2] for o in offset[:y])
    return {"cover": [(l, n) for l, n in cover.values()],
            "open": (other, n_open) if n_open else None,
            "vega_after": v_after, "delta_after": d_after}


def mini_lots(delta: float, delta_target: float, mini_units: int, cap: int) -> int:
    """Signed NATGASMINI lots that bring δ to the target (0 inside half a lot)."""
    if not mini_units or cap <= 0:
        return 0
    n = int(round((delta_target - delta) / mini_units))
    return max(-cap, min(cap, n))


def trend_sign(samples: list[dict], F: float) -> int:
    olds = [s["F"] for s in samples if s.get("F")]
    if not olds or not F:
        return 0
    move = F - olds[0]
    if abs(move) < _TREND_DEADZONE_PCT * F:
        return 0
    return 1 if move > 0 else -1


def plan_delta_fix(delta: float, band: float, trend: int, tun: dict, units: int,
                   mini_units: int, atm: dict[str, tuple[float, float]], vega: float) -> dict:
    """Buy-only δ fix toward `trend × trend_bias × band` for a band breach while
    an episode is open.

    |δ| > band → BUY the ATM option that pulls δ back, but only as many lots as
    keep book vega ≤ 0 (buying options for δ must not flip the book long vol);
    the rest, and any small residual, goes to NATGASMINI.
    `atm` = {type: (δ per unit, vega per unit)}.
    Returns {"target", "opt": (type, lots) | None, "mini": signed lots, "after"}.
    """
    target = trend * float(tun["trend_bias"]) * band
    d = delta
    opt = None
    if abs(d) > band:
        typ = "PE" if d > target else "CE"
        if typ in atm:
            du, vu = atm[typ]
            room = int(math.floor(-vega / (vu * units))) if vega < 0 and vu > 0 else 0
            want = int(round(abs(d - target) / (abs(du) * units))) if du else 0
            lots = max(0, min(int(tun["max_opt_lots"]), want, room))
            if lots:
                opt = (typ, lots)
                d += lots * du * units
    mini = mini_lots(d, target, mini_units, int(tun["max_mini_lots"]))
    return {"target": target, "opt": opt, "mini": mini, "after": d + mini * mini_units}


# ── Kite-facing helpers ──────────────────────────────────────────────────────

def _mid(q: dict) -> float | None:
    depth = (q or {}).get("depth") or {}
    buys, sells = depth.get("buy") or [], depth.get("sell") or []
    bid = float(buys[0].get("price") or 0) if buys else 0.0
    ask = float(sells[0].get("price") or 0) if sells else 0.0
    if bid > 0 and ask >= bid:
        return (bid + ask) / 2.0
    lp = float((q or {}).get("last_price") or 0)
    return lp or None


def build_legs(per_leg: list, quotes: dict, exchange: str, F: float, T: float,
               r: float) -> list[LegView]:
    from app.greeks import implied_volatility_b76, vega_b76

    out = []
    for sym, inst, qty, delta_unit, _ in per_leg:
        typ = sym[-2:]
        K = float(inst.strike or 0)
        px = _mid(quotes.get(f"{exchange}:{sym}") or {})
        iv = vega = None
        if px and K:
            s = implied_volatility_b76(px, F, K, r, T, "c" if typ == "CE" else "p")
            if s is not None and 0.001 <= s <= 5.0:
                iv = s * 100.0
                vega = vega_b76(F, K, T, r, s)
        out.append(LegView(sym, inst, int(qty), typ, K, float(delta_unit), iv, vega))
    return out


def _book_vega(legs: list[LegView], units: int) -> float:
    return sum(l.qty * (l.vega or 0) * units for l in legs)


def _atm(session: Any, kite: Any, spec: Any, opt_expiry: Any, F: float, T: float,
         r: float) -> dict:
    """{"CE": (inst, δ_unit, px, vega_unit), "PE": (...)} — one quote call."""
    from app.greeks import compute_delta, vega_b76
    from app.hedge_core import _pick_atm_strike
    from app.orders import throttled_quote_call

    insts = {t: _pick_atm_strike(session, opt_expiry, t, F, spec) for t in ("CE", "PE")}
    keys = {t: f"{spec.exchange}:{i.tradingsymbol}" for t, i in insts.items() if i is not None}
    try:
        q = throttled_quote_call(kite.quote, list(keys.values())) or {}
    except Exception as exc:
        log.warning("%s ATM quote failed: %s", _PREFIX, exc)
        return {}
    out = {}
    for t, key in keys.items():
        px = _mid(q.get(key) or {})
        if not px:
            continue
        g = compute_delta(insts[t], px, F, T)
        if g.delta is None or g.iv is None:
            continue
        out[t] = (insts[t], g.delta, px, vega_b76(F, float(insts[t].strike), T, r, g.iv) or 0.0)
    return out


def _bump_position(session: Any, exchange: str, sym: str, signed_qty: int, now: datetime) -> None:
    """Mirror a fill onto the open live Position row (EOD squareoff reads it)."""
    from app.storage import ClosedTrade, Order, Position

    pos = (
        session.query(Position)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(Position.tradingsymbol == sym, Position.exchange == exchange,
                ClosedTrade.id == None,  # noqa: E711
                Order.dry_run == False)  # noqa: E712 — never touch paper rows
        .first()
    )
    if pos is None:
        log.info("%s no open Position row for %s (broker position only)", _PREFIX, sym)
        return
    pos.quantity = pos.quantity + signed_qty
    pos.last_updated_at = now
    session.commit()


def _place(kite: Any, session: Any, settings: Any, inst: Any, side: str, lots: int,
           now: datetime) -> str | None:
    from app.hedge_core import _limit_then_market

    qty = lots * int(inst.lot_size or 1)
    oid, how = _limit_then_market(kite, inst, side, qty, settings)
    if oid is None:
        log.error("%s %s %d %s failed (%s)", _PREFIX, side, lots, inst.tradingsymbol, how)
        return None
    _bump_position(session, inst.exchange, inst.tradingsymbol, qty if side == "BUY" else -qty, now)
    log.info("%s %s %d %s → %s (%s)", _PREFIX, side, lots, inst.tradingsymbol, oid, how)
    return oid


def _run_orders(orders: list, kite: Any, session: Any, settings: Any, now: datetime,
                ep: dict | None) -> bool:
    """Place (inst, side, lots, kind) in order; stop at the first failure."""
    for inst, side, n, kind in orders:
        if not _place(kite, session, settings, inst, side, n, now):
            return False
        if ep is not None:
            if kind == "cover":
                ep["covered"] = int(ep.get("covered", 0)) + n
            else:
                ep.setdefault("bought", []).append([inst.tradingsymbol, n if side == "BUY" else -n])
    return True


def _describe(orders: list, quotes: dict, exchange: str, units: int) -> tuple[list[str], float]:
    lines, cash = [], 0.0
    for inst, side, n, kind in orders:
        px = _mid(quotes.get(f"{exchange}:{inst.tradingsymbol}") or {})
        verb = "BUY back" if kind == "cover" else side
        lines.append(f"  {verb} {n} {inst.tradingsymbol}" + (f" @~{px:.2f}" if px else ""))
        if kind != "mini" and px:
            cash += n * px * units
    return lines, cash


# ── entry points called from hedge_core.process_underlying ───────────────────

def on_tick(*, spec: Any, settings: Any, session: Any, kite: Any, quotes: dict,
            per_leg: list, F: float, T: float, opt_expiry: Any, total_delta: float,
            band: float, now: datetime, allow_orders: bool) -> tuple[str, bool]:
    """Vega-first step. Returns (result, sells_blocked).

    result: "HEDGED" (orders placed — the band waits for the next tick),
    "DEFERRED" (wanted to act but another underlying held the slot), "IDLE".
    Never raises: a guard bug must not take the band engine down with it.
    """
    try:
        tun = _tunables(settings)
        m = mode(settings, tun)
        if m == "OFF":
            return "IDLE", False
        return _on_tick(spec, settings, session, kite, quotes, per_leg, F, T, opt_expiry,
                        total_delta, band, now, allow_orders, m, tun)
    except Exception:
        log.exception("%s tick failed", _PREFIX)
        return "IDLE", sells_blocked(settings, spec.name)


def _on_tick(spec, settings, session, kite, quotes, per_leg, F, T, opt_expiry,
             total_delta, band, now, allow_orders, m, tun) -> tuple[str, bool]:
    from app.expiry_resolver import resolve_underlying_future
    from app.hedge_core import _telegram_notify

    r = float(getattr(settings, "RISK_FREE_RATE", 0.065))
    live = _orders_allowed(settings, tun)
    units = spec.lot_units

    all_state = _load(settings)
    st = all_state.setdefault(spec.name.lower(), {})

    legs = build_legs(per_leg, quotes, spec.exchange, F, T, r)
    iv, iv_ce, iv_pe = book_iv(legs)
    if iv is None:
        log.debug("%s no short legs with a solvable IV — nothing to track", _PREFIX)
        return "IDLE", live and bool(st.get("episode"))

    # Peek: would this sample fire? If the slot is taken, defer without
    # consuming the sample so the level check re-runs next minute.
    act = in_window(now, tun)
    trial = json.loads(json.dumps(st))
    events = step(trial, now, iv, iv_ce, iv_pe, F, tun, act)
    acting = [e for e in events if e["kind"] in ("START", "LEVEL")]
    if acting and live and not allow_orders:
        log.info("%s level change pending but another underlying holds the slot", _PREFIX)
        return "DEFERRED", True
    all_state[spec.name.lower()] = st = trial

    ep = st.get("episode")
    log.info("%s IV %.2f (CE %s / PE %s) | %s | δ %+.0f band ±%.0f | mode %s%s",
             _PREFIX, iv, f"{iv_ce:.2f}" if iv_ce else "-", f"{iv_pe:.2f}" if iv_pe else "-",
             (f"episode L{ep['level']} anchor {ep['anchor']:.2f} side {ep.get('side')}") if ep
             else (f"pending since {st['pending']['since'][11:16]}" if st.get("pending")
                   else f"quiet, day low {st['day_low']['iv']:.2f}" if st.get("day_low")
                   else "quiet, settling after the open"),
             total_delta, band, m, "" if act else " · outside active window (tracking only)")

    for e in events:
        if e["kind"] == "END":
            old = e["episode"]
            bought = ", ".join(f"{s} {q:+d}" for s, q in old.get("bought", [])) or "none"
            why = ("new trading day — fresh start from today's low"
                   if e.get("reason") == "new session"
                   else f"IV {e['iv']:.2f} back within {tun['end_pp']}pp of anchor {old['anchor']:.2f}")
            _telegram_notify(settings, (
                f"{spec.name} vega guard [{m}]: IV episode ENDED\n"
                f"  {why}\n"
                f"  bought back {old.get('covered', 0)} short lots; guard-opened legs: {bought}\n"
                f"  option selling is re-enabled. Re-selling / closing is manual."
            ))

    if not acting:
        _save(settings, all_state)
        return "IDLE", live and bool(st.get("episode"))

    ev = acting[-1]
    # ALERT never changes the book, so lay its own earlier (shadow) orders over
    # the view before sizing the next level — otherwise every level would
    # re-plan from the untouched book.
    shadow = None if live else ep.setdefault("shadow", {"cov": {}, "dv": 0.0, "dd": 0.0})
    delta_now = total_delta
    if shadow:
        for l in legs:
            n = int(shadow["cov"].get(l.sym, 0))
            if n:
                l.qty += n
                delta_now += n * l.delta * units
        delta_now += shadow["dd"]
    vega_now = _book_vega(legs, units) + (shadow["dv"] if shadow else 0.0)

    if ep.get("side") is None:
        ep["side"] = pick_side(legs, ep, iv_ce, iv_pe)
    if ep.get("base_vega") is None:
        ep["base_vega"] = vega_now
    if not ep["side"] or ep["base_vega"] >= 0:
        _save(settings, all_state)
        return "IDLE", live

    cut = level_cut(tun, int(ep["level"]))
    target_v = vega_target(ep["base_vega"], cut)
    atm = _atm(session, kite, spec, opt_expiry, F, T, r)
    d_target = trend_sign(st["samples"], F) * float(tun["trend_bias"]) * band
    plan = plan_step(legs, ep["side"], F, delta_now, vega_now, target_v, d_target, band, units,
                     {t: (v[1], v[3]) for t, v in atm.items()}, int(tun["max_opt_lots"]))
    mini_inst = (resolve_underlying_future(session, spec.mini_name, spec.exchange, opt_expiry)
                 if spec.mini_name else None)
    mini = mini_lots(plan["delta_after"], d_target, spec.mini_units if mini_inst is not None else 0,
                     int(tun["max_mini_lots"]))

    orders = [(leg.inst, "BUY", n, "cover") for leg, n in plan["cover"]]
    if plan["open"]:
        typ, n = plan["open"]
        orders.append((atm[typ][0], "BUY", n, "open"))
    if mini:
        orders.append((mini_inst, "BUY" if mini > 0 else "SELL", abs(mini), "mini"))

    keep = max(0.0, 100.0 - cut)
    lines = [
        f"{spec.name} vega guard [{m}]: {ev['kind']} level {ep['level']} "
        f"(IV {iv:.2f} vs anchor {ep['anchor']:.2f}, +{iv - ep['anchor']:.2f}pp held {tun['hold_min']}m)",
        f"  vega target: keep {keep:.0f}% of ₹{ep['base_vega']:+,.0f}/pt = ₹{target_v:+,.0f}/pt",
    ]
    desc, cash = _describe(orders, quotes, spec.exchange, units)
    lines += desc or ["  no order needed — book already at the target"]

    ok = True
    if live:
        ok = _run_orders(orders, kite, session, settings, now, ep)
    else:
        for leg, n in plan["cover"]:
            shadow["cov"][leg.sym] = int(shadow["cov"].get(leg.sym, 0)) + n
            ep["covered"] = int(ep.get("covered", 0)) + n
        if plan["open"]:
            typ, n = plan["open"]
            shadow["dv"] += n * atm[typ][3] * units
            shadow["dd"] += n * atm[typ][1] * units
        shadow["dd"] += mini * spec.mini_units

    lines.append(f"  vega ₹{vega_now:+,.0f}/pt → ₹{plan['vega_after']:+,.0f}/pt")
    lines.append(f"  δ {delta_now:+.0f} → {plan['delta_after'] + mini * spec.mini_units:+.0f}"
                 f" (target {d_target:+.0f}, band ±{band:.0f})")
    if cash:
        lines.append(f"  option premium paid ≈ ₹{cash:,.0f}")
    lines.append("  option SELLS " + ("blocked until the episode ends" if live
                                      else "unchanged (ALERT mode — nothing placed)"))
    if not ok:
        lines.append("  ⚠ an order failed — remaining steps skipped, check the book")
    _telegram_notify(settings, "\n".join(lines))
    _save(settings, all_state)
    return ("HEDGED" if live and orders else "IDLE"), live


def long_only_rebalance(*, spec: Any, settings: Any, session: Any, kite: Any, quotes: dict,
                        per_leg: list, F: float, T: float, opt_expiry: Any,
                        total_delta: float, band: float, now: datetime) -> str:
    """Band breach while a LIVE episode is open: buy options (only while book
    vega stays ≤ 0) and trade mini instead of selling. Returns "HEDGED" or "IDLE"."""
    from app import hedge_tunables
    from app.expiry_resolver import resolve_underlying_future
    from app.hedge_core import _telegram_notify

    tun = hedge_tunables.all_effective(settings, SLUG)
    r = float(getattr(settings, "RISK_FREE_RATE", 0.065))
    all_state = _load(settings)
    st = all_state.get(spec.name.lower()) or {}
    ep = st.get("episode")
    vega = _book_vega(build_legs(per_leg, quotes, spec.exchange, F, T, r), spec.lot_units)
    atm = _atm(session, kite, spec, opt_expiry, F, T, r)
    mini_inst = (resolve_underlying_future(session, spec.mini_name, spec.exchange, opt_expiry)
                 if spec.mini_name else None)
    fix = plan_delta_fix(total_delta, band, trend_sign(st.get("samples", []), F), tun,
                         spec.lot_units, spec.mini_units if mini_inst is not None else 0,
                         {t: (v[1], v[3]) for t, v in atm.items()}, vega)
    orders = []
    if fix["opt"]:
        typ, n = fix["opt"]
        orders.append((atm[typ][0], "BUY", n, "open"))
    if fix["mini"]:
        orders.append((mini_inst, "BUY" if fix["mini"] > 0 else "SELL", abs(fix["mini"]), "mini"))
    if not orders:
        return "IDLE"
    desc, cash = _describe(orders, quotes, spec.exchange, spec.lot_units)
    ok = _run_orders(orders, kite, session, settings, now, ep)
    lines = [f"{spec.name} δ rebalance (vega episode open — BUY-only): δ {total_delta:+.0f} vs band ±{band:.0f}",
             *desc, f"  δ → {fix['after']:+.0f} (target {fix['target']:+.0f}) · book vega stays ≤ 0"]
    if not ok:
        lines.append("  ⚠ an order failed — check the book")
    _telegram_notify(settings, "\n".join(lines))
    if ep is not None:
        _save(settings, all_state)
    return "HEDGED" if ok else "IDLE"
