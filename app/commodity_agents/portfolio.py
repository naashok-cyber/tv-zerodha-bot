"""Live portfolio Greeks + delta-drift alerts.

A short straddle goes on delta-neutral; the market then pushes it. A pro
watches the position's net delta and adjusts when one side gets tested —
he does not wait for the stop. This module computes per-position and
per-straddle Greeks from live quotes and pushes a Telegram alert when a
straddle's net per-lot delta drifts past the configured threshold.

Read-only: it never places or modifies orders. Suggestions go to the human.
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime
from typing import Any

from app import structures
from app.commodity_agents.models import INDEX_UNDERLYINGS, expiry_close_time
from app.config import IST
from app.greeks import compute_delta
from app.structures import Leg, group, program_of

log = logging.getLogger(__name__)

_SECONDS_PER_YEAR = 31_557_600
_ALERT_COOLDOWN_S = 3600            # one drift alert per straddle per hour
_last_alert: dict[str, float] = {}


def _paper_mode(settings: Any) -> bool:
    """Effective paper/live mode (the /control toggle beats .env DRY_RUN)."""
    import app.state as state
    return state.is_paper_mode(settings.DRY_RUN)


def _vega_theta(exch: str, flag: str, under: float, strike: float,
                t: float, r: float, sigma: float) -> tuple[float | None, float | None]:
    try:
        if exch == "NFO":
            from py_vollib.black_scholes_merton.greeks.analytical import theta, vega
            return vega(flag, under, strike, t, r, sigma, 0.0), \
                   theta(flag, under, strike, t, r, sigma, 0.0)
        from py_vollib.black.greeks.analytical import theta, vega
        return vega(flag, under, strike, t, r, sigma), \
               theta(flag, under, strike, t, r, sigma)
    except Exception:
        return None, None


def _wing_symbols(session: Any, paper: bool) -> set[str]:
    """Tradingsymbols currently held as bought protection.

    Both kinds count: the wings `entry_wings` buys before a short straddle goes
    on (`trigger="entry"`) and the ones `straddle_defense` buys after it is
    tested. A wing is a wing to the reader of a position — rule 8's trigger
    value is about which engine may unwind it, not about how it is displayed.
    """
    from app.storage import HedgeAction

    rows = (
        session.query(HedgeAction.ce_symbol, HedgeAction.pe_symbol)
        .filter(HedgeAction.status == "ACTIVE",
                HedgeAction.dry_run == paper)  # noqa: E712
        .all()
    )
    return {sym for row in rows for sym in row if sym}


def compute_portfolio_greeks(session: Any, kite: Any, settings: Any,
                             now: datetime | None = None) -> dict:
    """Greeks for every open option position on MCX/NFO, grouped into
    structures. Never raises — positions whose inputs are missing are reported
    with nulls.

    Futures legs ride along in the same quote round. They carry no greeks worth
    solving for (a future's delta is 1 per unit by definition), but leaving
    them out meant the delta a hedge is asked to offset was reported without
    the futures that hedge just bought.
    """
    from app.commodity_agents.orchestrator import _underlying_price
    from app.storage import Alert, ClosedTrade, Instrument, Order, Position

    now = now or datetime.now(IST)
    paper = _paper_mode(settings)
    rows = (
        session.query(Position, Order, Alert.strategy_id)
        .join(Order, Position.order_id == Order.id)
        # Outer: an order whose alert row has been pruned still holds real
        # risk, and dropping it here would quietly shrink the book.
        .outerjoin(Alert, Order.alert_id == Alert.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(ClosedTrade.id == None,  # noqa: E711 — open positions only
                Position.exchange.in_(["MCX", "MCX-OPT", "NFO"]),
                Position.instrument_type.in_(["CE", "PE", "FUT"]),
                # Scope to the active mode: in live mode paper positions must
                # never feed greeks/defense (they have no broker-side risk);
                # in paper mode the defense monitors the simulated straddles.
                Order.dry_run == paper)  # noqa: E712
        .all()
    )
    if not rows:
        return {"positions": [], "straddles": {}, "totals": {},
                "structures": [], "margins": _account_margins(kite)}

    wings = _wing_symbols(session, paper)
    legs: list[Leg] = []

    # one quote round for every leg — options and futures together
    keys = [f"{pos.exchange}:{pos.tradingsymbol}" for pos, _, _ in rows]
    try:
        quotes = kite.quote(keys)
    except Exception as exc:
        log.warning("[portfolio] quote fetch failed: %s", exc)
        quotes = {}

    under_cache: dict[str, float | None] = {}
    out_rows: list[dict] = []
    straddles: dict[str, dict] = {}
    tot_delta_units = 0.0
    tot_vega = 0.0
    tot_theta = 0.0
    tot_mtm = 0.0

    for pos, order, strategy_id in rows:
        if pos.underlying not in under_cache:
            try:
                under_cache[pos.underlying] = _underlying_price(kite, session, pos.underlying, now)
            except Exception:
                under_cache[pos.underlying] = None
        under = under_cache[pos.underlying]

        inst = (
            session.query(Instrument)
            .filter(Instrument.tradingsymbol == pos.tradingsymbol,
                    Instrument.exchange == pos.exchange)
            .first()
        )
        q = quotes.get(f"{pos.exchange}:{pos.tradingsymbol}") or {}
        ltp = float(q.get("last_price") or 0.0)

        exch = "NFO" if pos.exchange == "NFO" else "MCX"
        mcx_units = settings.MCX_LOT_UNITS.get(pos.underlying, 1) if exch == "MCX" else 1
        eff_units = pos.quantity * mcx_units
        entry_price = float(order.fill_price or 0.0)
        pnl = None
        if ltp > 0 and entry_price > 0:
            sign_pnl = 1.0 if order.transaction_type == "BUY" else -1.0
            pnl = sign_pnl * (ltp - entry_price) * eff_units
            tot_mtm += pnl

        role = structures.WING if pos.tradingsymbol in wings else structures.CORE
        entry: dict = {
            "tradingsymbol": pos.tradingsymbol,
            "underlying": pos.underlying,
            "kind": pos.instrument_type,
            "role": role,
            "side": order.transaction_type,
            "quantity": pos.quantity,
            "ltp": ltp or None,
            "entry_price": entry_price or None,
            "pnl": round(pnl) if pnl is not None else None,
            "sl": pos.current_sl,
            "delta": None, "vega": None, "theta_per_day": None, "iv": None,
        }
        if pos.instrument_type == "FUT":
            # A future's delta is 1 per unit by definition — no solver, no IV,
            # and nothing to be uncertain about. Counting it is the difference
            # between reporting the book's delta and reporting only the half of
            # it the hedge was meant to neutralise.
            fut_sign = -1.0 if order.transaction_type == "SELL" else 1.0
            entry["delta"] = fut_sign
            tot_delta_units += fut_sign * eff_units
        elif inst is not None and under and ltp > 0 and inst.expiry:
            hh, mm = expiry_close_time(exch, pos.underlying)
            expiry_dt = datetime(inst.expiry.year, inst.expiry.month, inst.expiry.day,
                                 hh, mm, tzinfo=IST)
            t_years = max((expiry_dt - now).total_seconds() / _SECONDS_PER_YEAR, 1.0 / 8760)
            g = compute_delta(inst, ltp, under, t_years)
            if g.delta is not None:
                sign = -1.0 if order.transaction_type == "SELL" else 1.0
                flag = "c" if pos.instrument_type == "CE" else "p"
                vega, theta = _vega_theta(exch, flag, under, float(inst.strike or 0.0),
                                          t_years, settings.RISK_FREE_RATE, g.iv or 0.0)
                entry.update({
                    "delta": round(sign * g.delta, 3),          # per unit, signed
                    "iv": round((g.iv or 0.0) * 100.0, 2),
                    "vega": round(sign * vega * eff_units, 1) if vega is not None else None,
                    "theta_per_day": round(sign * theta * eff_units, 1) if theta is not None else None,
                })
                tot_delta_units += sign * g.delta * eff_units
                if vega is not None:
                    tot_vega += sign * vega * eff_units
                if theta is not None:
                    tot_theta += sign * theta * eff_units

                sid = order.straddle_id
                if sid:
                    grp = straddles.setdefault(sid, {
                        "underlying": pos.underlying, "legs": [],
                        "net_delta_per_lot": 0.0, "mtm": 0.0,
                        "_ivs": [], "_sides": [],
                    })
                    grp["legs"].append(pos.tradingsymbol)
                    grp["net_delta_per_lot"] = round(
                        grp["net_delta_per_lot"] + sign * g.delta, 3)
                    if pnl is not None:
                        grp["mtm"] = round(grp["mtm"] + pnl)
                    if g.iv:
                        grp["_ivs"].append(g.iv)
                    grp["_sides"].append(order.transaction_type)

        out_rows.append(entry)
        legs.append(Leg(
            tradingsymbol=pos.tradingsymbol,
            underlying=pos.underlying,
            kind=pos.instrument_type,
            side=order.transaction_type,
            units=eff_units,
            program=program_of(strategy_id),
            expiry=inst.expiry if inst is not None else None,
            strike=float(inst.strike) if (inst is not None and inst.strike) else None,
            entry_price=entry_price or None,
            ltp=ltp or None,
            pnl=entry["pnl"],
            delta=entry["delta"],
            sl=pos.current_sl,
            role=role,
            paper=bool(order.dry_run),
        ))

    for grp in straddles.values():
        ivs = grp.pop("_ivs", [])
        sides = grp.pop("_sides", [])
        grp["iv_mean_pct"] = round(sum(ivs) / len(ivs) * 100.0, 2) if ivs else None
        grp["short"] = bool(sides) and all(s == "SELL" for s in sides)

    return {
        "positions": out_rows,
        "straddles": straddles,
        "structures": [_structure_dict(s) for s in group(legs)],
        "totals": {
            "net_delta_units": round(tot_delta_units, 1),
            "net_vega": round(tot_vega, 1),
            "net_theta_per_day": round(tot_theta, 1),
            "open_mtm": round(tot_mtm),
        },
        "margins": _account_margins(kite),
    }


def _structure_dict(s: Any) -> dict:
    """One structure, flattened for JSON.

    Every derived number is computed here rather than in the page script, so
    the Home card and the Book tab cannot disagree about what a position's
    credit or stop room is by each doing the arithmetic their own way.
    """
    return {
        "key": s.key,
        "underlying": s.underlying,
        "expiry": s.expiry.isoformat() if s.expiry else None,
        "program": s.program,
        "label": s.label,
        "paper": s.paper,
        "credit": round(s.credit) if s.credit is not None else None,
        "mtm": round(s.mtm) if s.mtm is not None else None,
        "delta_units": s.delta_units,
        "stop_room_pct": round(s.stop_room_pct, 1) if s.stop_room_pct is not None else None,
        "stop_leg": s.stop_leg,
        "unprotected": [l.tradingsymbol for l in s.unprotected],
        "legs": [
            {
                "tradingsymbol": l.tradingsymbol,
                "kind": l.kind,
                "side": l.side,
                "role": l.role,
                "units": l.units,
                "strike": l.strike,
                "entry_price": l.entry_price,
                "ltp": l.ltp,
                "pnl": l.pnl,
                "delta": l.delta,
                "sl": l.sl,
                "stop_room_pct": (round(l.stop_room_pct, 1)
                                  if l.stop_room_pct is not None else None),
            }
            for l in s.legs
        ],
    }


def _account_margins(kite: Any) -> dict | None:
    try:
        m = kite.margins()
        return {
            seg: {"net": round(float(m[seg]["net"])),
                  "utilised": round(float((m[seg].get("utilised") or {}).get("debits") or 0.0))}
            for seg in ("commodity", "equity") if seg in m
        }
    except Exception:
        return None


def check_delta_drift(session_factory: Any, settings: Any) -> None:
    """Scheduler job: alert when a straddle's net per-lot delta drifts past
    COMMODITY_DELTA_ALERT_THRESHOLD. Read-only; throttled per straddle."""
    from app.kite_session import get_session_manager
    try:
        kite = get_session_manager().get_kite()
    except Exception:
        return
    try:
        with session_factory() as session:
            book = compute_portfolio_greeks(session, kite, settings)
    except Exception as exc:
        log.error("[portfolio] greeks computation failed: %s", exc)
        return

    threshold = settings.COMMODITY_DELTA_ALERT_THRESHOLD
    now_mono = time.monotonic()
    for sid, grp in book["straddles"].items():
        net = grp["net_delta_per_lot"]
        if abs(net) < threshold:
            continue
        if now_mono - _last_alert.get(sid, 0.0) < _ALERT_COOLDOWN_S:
            continue
        _last_alert[sid] = now_mono
        tested = "CALL" if net > 0 else "PUT"
        other = "put" if net > 0 else "call"
        roll = _roll_suggestion(session_factory, kite, grp["underlying"],
                                other, grp["legs"])
        from app.commodity_agents.notify import send_telegram
        send_telegram(settings, (
            f"⚠️ <b>{grp['underlying']}</b> straddle delta drift: net "
            f"{net:+.2f}/lot (threshold ±{threshold:.2f})\n"
            f"{tested} side is being tested. Consider rolling the {other} leg "
            f"toward ATM to re-centre, or exiting — do not wait for the stop.\n"
            + (roll + "\n" if roll else "")
            + f"Legs: {', '.join(grp['legs'])}"
        ))
        log.info("[portfolio] delta drift alert %s net=%+.2f", grp["underlying"], net)


def _roll_suggestion(session_factory: Any, kite: Any, underlying: str,
                     side: str, current_legs: list[str]) -> str | None:
    """Concrete adjustment: the ~30-delta strike on the untested side to roll
    into, with its live premium. Best-effort — None on any failure."""
    try:
        from app.commodity_agents import strikes as strikes_mod
        from app.commodity_agents.orchestrator import _underlying_price
        from app.config import IST as _IST
        want = "PE" if side == "put" else "CE"
        now = datetime.now(_IST)
        with session_factory() as session:
            price = _underlying_price(kite, session, underlying, now)
            if not price:
                return None
            cands = strikes_mod.build_strike_candidates(
                session, kite.quote, underlying, price, now=now,
                target_deltas=(0.30,))
        cand = next((c for c in cands if c.instrument_type == want), None)
        if cand is None or cand.tradingsymbol in current_legs:
            return None
        return (f"Suggested roll: move the {side} to <b>{cand.tradingsymbol}</b> "
                f"(~{abs(cand.delta or 0.30):.2f}Δ, ₹{cand.ltp:.2f})")
    except Exception as exc:
        log.debug("[portfolio] roll suggestion unavailable: %s", exc)
        return None
