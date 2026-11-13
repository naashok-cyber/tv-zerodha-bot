"""Per-scrip option books for the /payoff page and the tape tiles' live P&L / δ.

Read-only. Source of truth is the broker:

* **Live mode** — `kite.positions()["net"]`, so hedge-ladder legs, futures
  hedges and manual trades are all in the curve (the bot's Position table
  misses them). Grouped with `_matches_underlying` (rule 6). P&L follows Kite's
  own identity `pnl = (sell_value − buy_value) + qty·multiplier·price`, which
  folds today's realised P&L on closed legs into the constant term.
* **Paper mode** — the bot's dry-run Position rows (rule 4); open legs only.

Pricing is Black-76 everywhere, on each leg's *own* forward:

* MCX options settle into a specific future (rule 15) — the leg's forward is
  that future's price, and the x-axis is the future the nearest legs settle
  into. A leg on another month moves with it proportionally (F_i = F_i0·S/S0).
* NFO index options are on spot — the x-axis is the index, and a leg's
  forward is S·e^{(r−q)t}. Black-76 on that forward is BSM, so IVs match
  `greeks.compute_delta`.
* Futures legs scale with the axis: value = P0·S/S0.

Each leg's IV is back-solved from its *mid* (last print if one side is
empty) and held fixed per strike as the price moves — the same sticky-strike
convention Sensibull uses. So the T+0 curve passes exactly through today's
mid-marked P&L at the current price.

The browser runs the same maths (`PAYOFF_ENGINE_JS` in app/tape_ui.py) so the
date / IV sliders are instant; this module is the tested reference.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime
from typing import Any, Optional

from app.config import IST
from app.live_tape import INDEX_SPOT, LABELS, SCRIPS, exchange_of

log = logging.getLogger(__name__)

_PREFIX = "[payoff]"
_SECONDS_PER_YEAR = 31_557_600.0
_CACHE_TTL = 15.0
_IV_LO, _IV_HI = 0.01, 3.0

STEP = 0.0025          # table step: 0.25 %
STEPS = 12             # ±3 %


# ── Black-76 ─────────────────────────────────────────────────────────────────

def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def b76(flag: str, F: float, K: float, t: float, r: float, sigma: float) -> float:
    """Undiscounted intrinsic at t≤0; discounted Black-76 otherwise."""
    if t <= 0 or sigma <= 0 or F <= 0 or K <= 0:
        return max(F - K, 0.0) if flag == "c" else max(K - F, 0.0)
    sd = sigma * math.sqrt(t)
    d1 = (math.log(F / K) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    df = math.exp(-r * t)
    if flag == "c":
        return df * (F * _ncdf(d1) - K * _ncdf(d2))
    return df * (K * _ncdf(-d2) - F * _ncdf(-d1))


def leg_value(leg: dict, S: float, S0: float, tau: float = 0.0,
              div: float = 0.0, r: float = 0.0) -> float:
    """Per-unit value of one leg when the axis is at S, `tau` years from now,
    with every IV shifted by `div` (absolute, 0.01 = 1 vol point)."""
    scale = S / S0 if S0 else 1.0
    if leg["kind"] == "FUT":
        return leg["mark"] * scale
    t = max(leg["t"] - tau, 0.0)
    F = leg["F0"] * scale
    sigma = max((leg["iv"] or 0.0) + div, 0.001)
    return b76("c" if leg["kind"] == "CE" else "p", F, leg["K"], t, r, sigma)


def book_pnl(book: dict, S: float, tau: float = 0.0, div: float = 0.0) -> float:
    S0, r = book["S0"], book["r"]
    return book["const"] + sum(
        leg["units"] * leg_value(leg, S, S0, tau, div, r) for leg in book["legs"]
    )


def book_greeks(book: dict, S: Optional[float] = None) -> dict:
    """Net δ/γ in underlying units, θ per calendar day and vega per vol point, in ₹."""
    S = S or book["S0"]
    h = S * 1e-3
    up, mid, dn = book_pnl(book, S + h), book_pnl(book, S), book_pnl(book, S - h)
    day = 86_400.0 / _SECONDS_PER_YEAR
    return {
        "delta": (up - dn) / (2 * h),
        "gamma": (up - 2 * mid + dn) / (h * h),
        "theta": book_pnl(book, S, tau=day) - mid,
        "vega": book_pnl(book, S, div=0.01) - mid,
        "pnl": mid,
    }


def scenario_table(book: dict, step: float = STEP, n: int = STEPS, tau: float = 0.0,
                   div: float = 0.0) -> list[dict]:
    """±n steps of `step` around S0: P&L at `tau`, at the nearest expiry, and net δ."""
    S0 = book["S0"]
    now_pnl = book_pnl(book, S0, tau, div)
    exp_tau = book.get("nearest_t") or 0.0
    rows = []
    for k in range(-n, n + 1):
        S = S0 * (1 + k * step)
        h = S * 1e-3
        rows.append({
            "pct": round(k * step * 100, 4),
            "S": S,
            "pnl": book_pnl(book, S, tau, div),
            "pnl_exp": book_pnl(book, S, exp_tau, div),
            "chg": book_pnl(book, S, tau, div) - now_pnl,
            "delta": (book_pnl(book, S + h, tau, div) - book_pnl(book, S - h, tau, div)) / (2 * h),
        })
    return rows


# ── book construction ────────────────────────────────────────────────────────

def _mark(q: dict) -> tuple[Optional[float], str]:
    """Mid when both sides quote sensibly, else the last print."""
    depth = q.get("depth") or {}
    buys, sells = depth.get("buy") or [], depth.get("sell") or []
    bid = float(buys[0].get("price") or 0) if buys else 0.0
    ask = float(sells[0].get("price") or 0) if sells else 0.0
    if bid > 0 and ask > 0 and ask >= bid:
        return (bid + ask) / 2.0, "mid"
    ltp = float(q.get("last_price") or 0)
    return (ltp, "ltp") if ltp > 0 else (None, "none")


def _bidask(q: dict) -> tuple[Optional[float], Optional[float]]:
    depth = q.get("depth") or {}
    buys, sells = depth.get("buy") or [], depth.get("sell") or []
    bid = float(buys[0].get("price") or 0) if buys else 0.0
    ask = float(sells[0].get("price") or 0) if sells else 0.0
    return (bid or None), (ask or None)


# ── smile-fair value ─────────────────────────────────────────────────────────
#
# An option's own IV always reprices it to exactly its own price, so "fair"
# has to come from somewhere else: the *neighbouring* strikes. Each strike's
# fair IV is a weighted quadratic in log-moneyness fitted to the nearest
# well-quoted strikes, leaving the strike itself out. A strike whose bid sits
# far under that is one you'd be giving the spread away on.

_SMILE_MAX_SPREAD = 0.30      # (ask−bid)/mid above this → not a usable IV point
_SMILE_NEIGHBOURS = 6


def smile_points(rows: list[dict], F: float) -> list[tuple[float, float, float]]:
    """(K, log-moneyness, iv) per strike from the OTM side's mid-IV (the
    better-quoted side); the ITM side only when the OTM one is unusable."""
    pts = []
    for row in rows:
        K = row["K"]
        order = ("ce", "pe") if K >= F else ("pe", "ce")
        for side in order:
            o = row.get(side)
            if not o or not o.get("mid_iv"):
                continue
            pts.append((K, math.log(K / F), float(o["mid_iv"])))
            break
    return pts


def smile_iv(pts: list[tuple[float, float, float]], K: float, F: float) -> tuple[Optional[float], int]:
    """Leave-one-out smile IV at strike K. Returns (iv, n_points_used)."""
    k0 = math.log(K / F)
    near = sorted((p for p in pts if p[0] != K), key=lambda p: abs(p[1] - k0))[:_SMILE_NEIGHBOURS]
    n = len(near)
    if n == 0:
        return None, 0
    if n == 1:
        return near[0][2], 1
    xs = [p[1] for p in near]
    ys = [p[2] for p in near]
    if n == 2 or max(xs) - min(xs) < 1e-9:
        (x1, y1), (x2, y2) = (xs[0], ys[0]), (xs[1], ys[1])
        iv = y1 if abs(x2 - x1) < 1e-12 else y1 + (y2 - y1) * (k0 - x1) / (x2 - x1)
        return max(iv, _IV_LO), n
    import numpy as np
    w = [1.0 / (1.0 + 20.0 * abs(x - k0)) for x in xs]       # nearer strikes count more
    deg = 2 if n >= 4 else 1
    coef = np.polyfit(xs, ys, deg, w=w)
    iv = float(np.polyval(coef, k0))
    # Extrapolating a quadratic past the quoted wing can run away — clamp to the observed range ±25%.
    iv = min(max(iv, min(ys) * 0.75), max(ys) * 1.25)
    return max(iv, _IV_LO), n


def implied_forward(pairs: list[tuple[float, float, float]], S: float, t: float,
                    r: float, n: int = 3) -> Optional[float]:
    """Median of K + (C − P)·e^{rt} over the `n` strikes nearest S with two-sided
    call and put quotes. None when there aren't any."""
    near = sorted(pairs, key=lambda p: abs(p[0] - S))[:n]
    if not near or t <= 0:
        return None
    vals = sorted(K + (C - P) * math.exp(r * t) for K, C, P in near)
    m = len(vals)
    return vals[m // 2] if m % 2 else (vals[m // 2 - 1] + vals[m // 2]) / 2


def _t_years(exch: str, name: str, expiry: Any, now: datetime) -> float:
    from app.commodity_agents.models import expiry_close_time
    hh, mm = expiry_close_time(exch, name)
    exp_dt = datetime(expiry.year, expiry.month, expiry.day, hh, mm, tzinfo=IST)
    return max((exp_dt - now).total_seconds() / _SECONDS_PER_YEAR, 0.0)


def _raw_legs_live(kite: Any) -> list[dict]:
    """kite.positions()['net'] → normalised rows (all scrips, incl. closed legs)."""
    out = []
    for p in kite.positions().get("net", []) or []:
        out.append({
            "sym": p.get("tradingsymbol") or "",
            "exchange": p.get("exchange") or "",
            "qty": int(p.get("quantity") or 0),
            "mult": float(p.get("multiplier") or 0) or None,
            "avg": float(p.get("average_price") or 0),
            "cash": float(p.get("sell_value") or 0) - float(p.get("buy_value") or 0),
            "pnl_kite": float(p.get("pnl") or 0),
            "m2m_kite": float(p.get("m2m") or 0),
        })
    return out


def _raw_legs_paper(session: Any, settings: Any) -> list[dict]:
    from app.storage import ClosedTrade, Order, Position
    rows = (
        session.query(Position, Order)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(ClosedTrade.id == None, Order.dry_run == True)  # noqa: E711,E712
        .all()
    )
    out = []
    for pos, order in rows:
        sign = 1 if order.transaction_type == "BUY" else -1
        exch = "NFO" if pos.exchange == "NFO" else "MCX"
        mult = settings.MCX_LOT_UNITS.get(pos.underlying, 1) if exch == "MCX" else 1
        avg = float(order.fill_price or pos.entry_premium or 0)
        qty = sign * int(pos.quantity)
        out.append({"sym": pos.tradingsymbol, "exchange": exch, "qty": qty,
                    "mult": float(mult), "avg": avg, "cash": -qty * mult * avg,
                    "pnl_kite": None, "m2m_kite": None})
    return out


def build_books(kite: Any, session: Any, settings: Any, *, paper: bool,
                tape: Any = None, now: Optional[datetime] = None) -> dict:
    """One book per scrip in SCRIPS. Never raises for a single bad leg — it is
    reported in `skipped` and left out of the curve."""
    from app.expiry_resolver import resolve_future_for_legs, resolve_underlying_future
    from app.greeks import implied_volatility_b76
    from app.hedge_core import _matches_underlying
    from app.orders import throttled_quote_call
    from app.storage import Instrument

    now = now or datetime.now(IST)
    r = float(settings.RISK_FREE_RATE)
    raw = _raw_legs_paper(session, settings) if paper else _raw_legs_live(kite)
    stops = _bot_stops(session, paper)

    plan: dict[str, dict] = {}
    for name in SCRIPS:
        exch = exchange_of(name)
        mine = [x for x in raw if x["exchange"] == exch and _matches_underlying(x["sym"], name)]
        open_ = [x for x in mine if x["qty"] != 0]
        insts = {}
        for x in open_:
            inst = session.query(Instrument).filter_by(tradingsymbol=x["sym"], exchange=exch).first()
            if inst is not None:
                insts[x["sym"]] = inst
        opt_syms = [s for s, i in insts.items() if i.instrument_type in ("CE", "PE")]
        if name in INDEX_SPOT:
            axis_key, axis_sym, axis_kind = f"NSE:{INDEX_SPOT[name][0]}", INDEX_SPOT[name][0], "spot"
        else:
            fut = resolve_future_for_legs(session, name, exch, opt_syms) if opt_syms else None
            if fut is None and tape is not None:
                axis_sym = (tape.contracts().get(name) or {}).get("fut")
            else:
                axis_sym = fut.tradingsymbol if fut is not None else None
            axis_key, axis_kind = (f"MCX:{axis_sym}" if axis_sym else None), "fut"
        # Each MCX option's own settlement future (may differ from the axis).
        leg_fut: dict[str, str] = {}
        if exch == "MCX":
            for s in opt_syms:
                f = resolve_underlying_future(session, name, exch, insts[s].expiry)
                if f is not None:
                    leg_fut[s] = f.tradingsymbol
        tick = 0.05
        if axis_kind == "fut" and axis_sym:
            axis_inst = session.query(Instrument).filter_by(tradingsymbol=axis_sym, exchange=exch).first()
            if axis_inst is not None and axis_inst.tick_size:
                tick = float(axis_inst.tick_size)
        plan[name] = {"tick": tick, "exch": exch, "mine": mine, "open": open_, "insts": insts,
                      "axis_key": axis_key, "axis_sym": axis_sym, "axis_kind": axis_kind,
                      "leg_fut": leg_fut}

    keys: set[str] = set()
    for p in plan.values():
        if not p["open"]:
            continue
        if p["axis_key"]:
            keys.add(p["axis_key"])
        keys.update(f"{p['exch']}:{x['sym']}" for x in p["open"])
        keys.update(f"MCX:{s}" for s in p["leg_fut"].values())
    quotes = throttled_quote_call(kite.quote, sorted(keys)) if keys and kite is not None else {}
    quotes = quotes or {}

    books: dict[str, dict] = {}
    for name, p in plan.items():
        exch = p["exch"]
        book: dict[str, Any] = {
            "name": name, "label": LABELS.get(name, name), "exchange": exch,
            "axis": p["axis_sym"], "axis_kind": p["axis_kind"], "r": r,
            "legs": [], "skipped": [], "const": sum(x["cash"] for x in p["mine"]),
            "pnl_kite": (sum(x["pnl_kite"] for x in p["mine"])
                         if p["mine"] and not paper else None),
            # Day M2M = P&L − (Kite pnl − Kite m2m): the bracket is fixed by the
            # entry vs previous-close reference prices, not by the live price,
            # so the page subtracts it from the live book P&L every tick.
            "m2m_kite": (sum(x["m2m_kite"] for x in p["mine"])
                         if p["mine"] and not paper else None),
            "realised": None, "S0": None, "nearest_t": None, "nearest_expiry": None,
            "tick": p["tick"],
            "stops": {x["sym"]: stops[x["sym"]] for x in p["open"] if x["sym"] in stops},
        }
        if not p["open"]:
            book["realised"] = book["const"] if p["mine"] else None
            books[name] = book
            continue
        S0, _ = _mark(quotes.get(p["axis_key"]) or {}) if p["axis_key"] else (None, "none")
        if p["axis_kind"] == "spot":
            S0 = float((quotes.get(p["axis_key"]) or {}).get("last_price") or 0) or None
        if not S0:
            book["error"] = f"no price for {p['axis_sym'] or name}"
            books[name] = book
            continue
        book["S0"] = S0
        q_div = float(settings.DIVIDEND_YIELD_OVERRIDES.get(name, settings.DIVIDEND_YIELD_DEFAULT)) \
            if exch == "NFO" else 0.0
        ivs: list[tuple[float, float]] = []          # (|ln K/F|, iv) for the ATM fallback
        pending_fallback: list[dict] = []
        for x in p["open"]:
            inst = p["insts"].get(x["sym"])
            mult = x["mult"] or (settings.MCX_LOT_UNITS.get(name, 1) if exch == "MCX" else 1)
            q = quotes.get(f"{exch}:{x['sym']}") or {}
            mark, mark_src = _mark(q)
            if inst is None or mark is None:
                book["skipped"].append({"sym": x["sym"], "why": "no instrument" if inst is None else "no quote"})
                book["const"] += x["qty"] * mult * (x["avg"] or 0)   # keep pnl identity: freeze at entry
                continue
            leg: dict[str, Any] = {
                "sym": x["sym"], "kind": inst.instrument_type if inst.instrument_type in ("CE", "PE") else "FUT",
                "K": float(inst.strike or 0), "qty": x["qty"], "mult": mult,
                "units": x["qty"] * mult, "avg": x["avg"], "mark": mark, "mark_src": mark_src,
                "ltp": float(q.get("last_price") or 0) or None,
                "expiry": inst.expiry.isoformat() if inst.expiry else None,
                "t": _t_years(exch, name, inst.expiry, now) if inst.expiry else 0.0,
                "iv": None, "iv_src": None, "F0": None,
            }
            if leg["kind"] != "FUT":
                if exch == "MCX":
                    fsym = p["leg_fut"].get(x["sym"])
                    F0 = None
                    if fsym:
                        F0, _ = _mark(quotes.get(f"MCX:{fsym}") or {})
                    leg["F0"] = F0 or S0
                else:
                    leg["F0"] = S0 * math.exp((r - q_div) * leg["t"])
                iv = None
                if leg["t"] > 0:
                    iv = implied_volatility_b76(mark, leg["F0"], leg["K"], r, leg["t"],
                                                "c" if leg["kind"] == "CE" else "p")
                if iv is not None and _IV_LO <= iv <= _IV_HI:
                    leg["iv"], leg["iv_src"] = float(iv), "solved"
                    ivs.append((abs(math.log(leg["K"] / leg["F0"])), float(iv)))
                else:
                    pending_fallback.append(leg)
                book["nearest_t"] = leg["t"] if book["nearest_t"] is None else min(book["nearest_t"], leg["t"])
                if leg["expiry"] and (book["nearest_expiry"] is None or leg["expiry"] < book["nearest_expiry"]):
                    book["nearest_expiry"] = leg["expiry"]
            book["legs"].append(leg)
        # Deep-ITM / no-time-value legs don't solve — price them at the
        # nearest-the-money IV so the curve still bends sensibly around them.
        atm_iv = min(ivs)[1] if ivs else None
        book["atm_iv"] = atm_iv
        for leg in pending_fallback:
            leg["iv"], leg["iv_src"] = (atm_iv or 0.30), "fallback"
        g = book_greeks(book) if book["legs"] else None
        book["greeks"] = g
        books[name] = book
    for b in books.values():
        b["day_offset"] = (b["pnl_kite"] - b["m2m_kite"]) if b.get("pnl_kite") is not None and b.get("m2m_kite") is not None else None
    # Everything outside the six scrips (stock options, other underlyings): Kite's
    # own day M2M, refreshed with the positions snapshot.
    others_m2m = None
    if not paper:
        mine_ids = {id(x) for p in plan.values() for x in p["mine"]}
        others_m2m = sum(x["m2m_kite"] for x in raw if id(x) not in mine_ids)
    return {"mode": "paper" if paper else "live", "at": now.isoformat(timespec="seconds"),
            "step": STEP, "steps": STEPS, "books": books, "others_m2m": others_m2m}


def _bot_stops(session: Any, paper: bool) -> dict[str, float]:
    """Current SL (option premium) of the bot's own open positions, by symbol —
    the chart converts each to the underlying level where it would trigger."""
    from app.storage import ClosedTrade, Order, Position
    rows = (
        session.query(Position.tradingsymbol, Position.current_sl)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(ClosedTrade.id == None, Order.dry_run == paper,  # noqa: E711
                Position.current_sl != None)  # noqa: E711
        .all()
    )
    return {sym: float(sl) for sym, sl in rows if sl}


# ── option chain (what-if builder, roll ideas) ───────────────────────────────

def b76_delta(flag: str, F: float, K: float, t: float, r: float, sigma: float) -> Optional[float]:
    if t <= 0 or sigma <= 0 or F <= 0 or K <= 0:
        return None
    sd = sigma * math.sqrt(t)
    d1 = (math.log(F / K) + 0.5 * sd * sd) / sd
    df = math.exp(-r * t)
    return df * _ncdf(d1) if flag == "c" else -df * _ncdf(-d1)


def chain(kite: Any, session: Any, settings: Any, scrip: str, expiry: Optional[str] = None,
          n: int = 10, now: Optional[datetime] = None) -> dict:
    """±n strikes around the money for one expiry: mid, IV, Black-76 δ. One
    throttled quote call. `S` is the axis price at fetch time so the client
    can rescale `F0` onto its own snapshot."""
    from datetime import date as _date
    from app.expiry_resolver import resolve_underlying_future
    from app.greeks import implied_volatility_b76
    from app.orders import throttled_quote_call
    from app.storage import Instrument

    scrip = scrip.upper()
    if scrip not in SCRIPS:
        raise ValueError(f"unknown scrip {scrip}")
    now = now or datetime.now(IST)
    exch = exchange_of(scrip)
    r = float(settings.RISK_FREE_RATE)
    exps = [
        e for (e,) in session.query(Instrument.expiry)
        .filter(Instrument.name == scrip, Instrument.exchange == exch,
                Instrument.instrument_type.in_(["CE", "PE"]), Instrument.expiry >= now.date())
        .distinct().order_by(Instrument.expiry.asc()).limit(6).all()
    ]
    if not exps:
        raise ValueError("no option expiries listed")
    exp = _date.fromisoformat(expiry) if expiry else exps[0]
    if exp not in exps:
        raise ValueError("expiry not listed")
    t = _t_years(exch, scrip, exp, now)

    if exch == "MCX":
        fut = resolve_underlying_future(session, scrip, exch, exp)
        if fut is None:
            raise ValueError("no settlement future")
        axis_key = f"MCX:{fut.tradingsymbol}"
        lot = int(settings.MCX_LOT_UNITS.get(scrip, 1))
    else:
        axis_key = f"NSE:{INDEX_SPOT[scrip][0]}"
        lot = None
    head = throttled_quote_call(kite.quote, [axis_key]) or {}
    q0 = head.get(axis_key) or {}
    S = (_mark(q0)[0] if exch == "MCX" else float(q0.get("last_price") or 0)) or None
    if not S:
        raise ValueError("no underlying price")
    q_div = float(settings.DIVIDEND_YIELD_OVERRIDES.get(scrip, settings.DIVIDEND_YIELD_DEFAULT)) \
        if exch == "NFO" else 0.0
    F0 = S if exch == "MCX" else S * math.exp((r - q_div) * t)

    opts = (
        session.query(Instrument)
        .filter(Instrument.name == scrip, Instrument.exchange == exch,
                Instrument.instrument_type.in_(["CE", "PE"]), Instrument.expiry == exp)
        .all()
    )
    strikes = sorted({float(o.strike) for o in opts if o.strike})
    if not strikes:
        raise ValueError("empty chain")
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - F0))
    pick = strikes[max(0, atm - n): atm + n + 1]
    by = {(float(o.strike), o.instrument_type): o for o in opts if o.strike and float(o.strike) in pick}
    if lot is None:
        lot = int(next(iter(by.values())).lot_size or 1)
    keys = [f"{exch}:{o.tradingsymbol}" for o in by.values()]
    quotes = throttled_quote_call(kite.quote, keys) or {}
    fwd_src = "future" if exch == "MCX" else "carry"
    if exch == "NFO":
        # Index options: S·e^{(r−q)t} can sit ~100 pts off the forward the options
        # actually price (basis isn't pure carry). A wrong F makes calls and puts
        # disagree on IV at the same strike, and the OTM-put/OTM-call smile then
        # steps at the money. Put-call parity on the nearest strikes gives the
        # market's own forward.
        pairs = []
        for K in pick:
            c, p_ = by.get((K, "CE")), by.get((K, "PE"))
            if c is None or p_ is None:
                continue
            cb, ca = _bidask(quotes.get(f"{exch}:{c.tradingsymbol}") or {})
            pb, pa = _bidask(quotes.get(f"{exch}:{p_.tradingsymbol}") or {})
            if cb and ca and pb and pa:
                pairs.append((K, (cb + ca) / 2, (pb + pa) / 2))
        Fp = implied_forward(pairs, S, t, r)
        if Fp:
            F0, fwd_src = Fp, "parity"
    rows = []
    for K in pick:
        row: dict[str, Any] = {"K": K}
        for typ in ("CE", "PE"):
            o = by.get((K, typ))
            if o is None:
                continue
            qd = quotes.get(f"{exch}:{o.tradingsymbol}") or {}
            mark, src = _mark(qd)
            bid, ask = _bidask(qd)
            flag = "c" if typ == "CE" else "p"
            iv = implied_volatility_b76(mark, F0, K, r, t, flag) if mark and t > 0 else None
            if iv is not None and not (_IV_LO <= iv <= _IV_HI):
                iv = None
            tight = bool(bid and ask and ask >= bid and (ask - bid) / ((ask + bid) / 2) <= _SMILE_MAX_SPREAD)
            row[typ.lower()] = {
                "sym": o.tradingsymbol, "mark": mark, "mark_src": src, "bid": bid, "ask": ask,
                "tick": float(o.tick_size or 0.05),
                "iv": float(iv) if iv else None,
                "mid_iv": float(iv) if (iv and src == "mid" and tight) else None,
                "delta": b76_delta(flag, F0, K, t, r, iv) if iv else None,
            }
        rows.append(row)
    pts = smile_points(rows, F0)
    for row in rows:
        fiv, npts = smile_iv(pts, row["K"], F0)
        for typ in ("ce", "pe"):
            o = row.get(typ)
            if not o:
                continue
            o["fair_iv"] = fiv
            o["fair_pts"] = npts
            o["fair"] = b76(typ[0], F0, row["K"], t, r, fiv) if fiv and t > 0 else None
    live = sum(1 for row in rows for typ in ("ce", "pe") if row.get(typ) and row[typ]["bid"] and row[typ]["ask"])
    return {"scrip": scrip, "exchange": exch, "expiry": exp.isoformat(),
            "expiries": [e.isoformat() for e in exps], "t": t, "S": S, "F0": F0,
            "forward_src": fwd_src, "quotes_live": live,
            "lot": lot, "axis": axis_key.split(":", 1)[1],
            "at": now.isoformat(timespec="seconds"), "strikes": rows}


def basket_margin(kite: Any, orders: list[dict]) -> dict:
    """Kite's margin for a hypothetical basket, netted against open positions.
    `orders`: [{sym, exchange, side BUY|SELL, quantity}] in Kite's own units —
    NFO quantity is units (lots × lot size), MCX quantity is lots."""
    basket = []
    for o in orders:
        exch = str(o["exchange"]).upper()
        side = str(o["side"]).upper()
        qty = int(o["quantity"])
        if exch not in ("MCX", "NFO") or side not in ("BUY", "SELL") or qty <= 0:
            raise ValueError("bad order")
        basket.append({
            "exchange": exch, "tradingsymbol": str(o["sym"]), "transaction_type": side,
            "variety": "regular", "product": "NRML", "order_type": "MARKET",
            "quantity": qty, "price": 0, "trigger_price": 0,
        })
    if not basket:
        raise ValueError("empty basket")
    data = kite.basket_order_margins(basket, consider_positions=True, mode="compact") or {}
    init = (data.get("initial") or {}).get("total")
    final = (data.get("final") or {}).get("total")
    return {"initial": float(init) if init is not None else None,
            "final": float(final) if final is not None else None}


# ── shared cache (Home tiles + /payoff hit the same snapshot) ────────────────

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, dict]] = {}
_chain_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_CHAIN_TTL = 20.0


def cached_chain(kite: Any, session_factory: Any, settings: Any, scrip: str,
                 expiry: Optional[str]) -> dict:
    key = (scrip.upper(), expiry or "")
    with _cache_lock:
        hit = _chain_cache.get(key)
        if hit and time.monotonic() - hit[0] < _CHAIN_TTL:
            return hit[1]
    with session_factory() as session:
        data = chain(kite, session, settings, scrip, expiry)
    with _cache_lock:
        _chain_cache[key] = (time.monotonic(), data)
    return data


def cached_books(kite: Any, session_factory: Any, settings: Any, *, paper: bool,
                 tape: Any = None, force: bool = False) -> dict:
    key = "paper" if paper else "live"
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not force and time.monotonic() - hit[0] < _CACHE_TTL:
            return hit[1]
    with session_factory() as session:
        data = build_books(kite, session, settings, paper=paper, tape=tape)
    with _cache_lock:
        _cache[key] = (time.monotonic(), data)
    return data
