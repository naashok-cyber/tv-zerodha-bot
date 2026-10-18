"""Pipeline orchestrator: deterministic layers → LLM debate → judge → risk guard.

One run per commodity. Every stage's output is persisted to AgentRun as it
completes, so a crash mid-run still leaves an auditable partial trail.

Cost control: the LLM round is skipped entirely (status SKIPPED_REGIME) when
the deterministic regime classifier says high-vol-expansion — there is nothing
to debate about selling premium into a vol blowout.

The deterministic stages (candles/price/strikes/ATM IV/regime/vol analytics)
involve no LLM calls at all, so they're also run standalone on a much faster
cadence (`run_iv_sample`, status IV_SAMPLE) than the full debate pipeline —
the paid-LLM round stays throttled by cost, the IV chart doesn't have to.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from app.commodity_agents import analytics as analytics_mod
from app.commodity_agents import debate, events, regime as regime_mod, risk_guard, strikes
from app.commodity_agents.llm_client import LlmClient, LlmError
from app.commodity_agents.models import (
    COMMODITIES,
    CORRELATION_GROUPS,
    HIGH_VOL_EXPANSION,
    INDEX_UNDERLYINGS,
    TRENDING,
    exchange_for,
    group_for,
)
from app.commodity_agents.storage import AgentRun, CommodityRecommendation
from app.config import IST
from app.delta_hedge import _matches_underlying
from app.orders import throttled_quote_call
from app.storage import ClosedTrade, Order, Position

log = logging.getLogger(__name__)

# 30-minute candles: ~14h MCX session ≈ 28/day; ~6.25h NSE session ≈ 13/day
_CANDLE_INTERVAL = "30minute"
_CANDLE_DAYS = 7
_PERIODS_PER_YEAR = 28 * 252            # MCX (kept name — used by backtest too)
_PERIODS_PER_YEAR_NSE = 13 * 252

# Kite quote keys for index spot
_INDEX_SPOT_KEYS = {"NIFTY": "NSE:NIFTY 50", "BANKNIFTY": "NSE:NIFTY BANK"}

# Entry-relevant market hours (IST) per exchange; runs outside are skipped.
_MARKET_HOURS = {"MCX": ((9, 0), (23, 30)), "NFO": ((9, 15), (15, 30))}


def market_open(underlying: str, now: datetime) -> bool:
    if now.weekday() >= 5:      # Sat/Sun
        return False
    (oh, om), (ch, cm) = _MARKET_HOURS[exchange_for(underlying)]
    minutes = now.hour * 60 + now.minute
    return oh * 60 + om <= minutes <= ch * 60 + cm


def _periods_per_year(underlying: str) -> float:
    return _PERIODS_PER_YEAR_NSE if underlying in INDEX_UNDERLYINGS else _PERIODS_PER_YEAR
# Short-premium worst-case heuristic: assume exit at SL = 100% of collected
# premium (premium doubles). est_max_loss/lot = combined ATM premium × units.
_SL_MULTIPLE = 1.0
# 500 was sized for the old ~2/day debate cadence (≈70 days of history). The
# 5-min IV_SAMPLE job is ~24x denser, so the same row count now covers only a
# few days — raised to keep a multi-week lookback for iv_percentile/IV trend.
_IV_HISTORY_LIMIT = 2000


def _fetch_candles(kite: Any, session: Any, commodity: str, now: datetime) -> list[dict] | None:
    fut = strikes.front_month_future(session, commodity, now.date())
    if fut is None:
        log.warning("[commodity_agents] no front-month future for %s", commodity)
        return None
    from_dt = now - timedelta(days=_CANDLE_DAYS)
    raw = kite.historical_data(fut.instrument_token, from_dt, now, _CANDLE_INTERVAL)
    return raw or None


def _underlying_price(kite: Any, session: Any, commodity: str, now: datetime) -> float | None:
    """Greeks reference price: index spot for NFO; for MCX, the future the
    nearest option expiry settles into (not the nearest future)."""
    if commodity in INDEX_UNDERLYINGS:
        key = _INDEX_SPOT_KEYS[commodity]
    else:
        fut = strikes.pricing_future(session, commodity, now.date())
        if fut is None:
            return None
        key = f"MCX:{fut.tradingsymbol}"
    data = throttled_quote_call(kite.ltp, [key])
    lp = (data.get(key) or {}).get("last_price")
    return float(lp) if lp else None


def _india_vix(kite: Any) -> float | None:
    try:
        data = throttled_quote_call(kite.ltp, ["NSE:INDIA VIX"])
        lp = (data.get("NSE:INDIA VIX") or {}).get("last_price")
        return float(lp) if lp else None
    except Exception:
        return None


def _iv_history(session: Any, commodity: str) -> list[float]:
    rows = (
        session.query(AgentRun.atm_iv)
        .filter(AgentRun.commodity == commodity, AgentRun.atm_iv != None)  # noqa: E711
        .order_by(AgentRun.started_at.desc())
        .limit(_IV_HISTORY_LIMIT)
        .all()
    )
    return [r[0] for r in rows]


def _daily_realized_pnl(session: Any, now: datetime) -> float:
    from sqlalchemy import func
    from app.storage import ClosedTrade
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total = (
        session.query(func.coalesce(func.sum(ClosedTrade.pnl), 0.0))
        .filter(ClosedTrade.closed_at >= day_start)
        .scalar()
    )
    return float(total or 0.0)


def _open_commodity_count(session: Any, kite: Any = None) -> int:
    """Distinct tracked underlyings that currently hold an open leg.

    The broker is the source of truth. The Position table drifts from it in
    both directions — it has held rows for legs the broker no longer has, and
    missed legs the broker does have — so a count taken from the DB can block
    trading on a flat book. The DB path stays as a fallback for when
    positions() is unavailable, and it must exclude rows that already have a
    ClosedTrade: without that filter every underlying ever traded counts as
    open forever and the capacity gate never reopens.
    """
    if kite is not None:
        try:
            legs = kite.positions().get("net", []) or []
        except Exception as exc:
            log.warning("[commodity_agents] positions() unavailable for the "
                        "capacity count, falling back to the DB: %s", exc)
        else:
            return len({
                name for name in COMMODITIES
                if any(p.get("quantity")
                       and _matches_underlying(p.get("tradingsymbol") or "", name)
                       for p in legs)
            })

    rows = (
        session.query(Position.underlying)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(Position.exchange.in_(["MCX", "MCX-OPT", "NFO"]),
                Position.underlying.in_(list(COMMODITIES)),
                ClosedTrade.id == None,      # noqa: E711
                Order.dry_run == False)      # noqa: E712
        .distinct()
        .all()
    )
    return len(rows)


def _open_group_shorts(session: Any, commodity: str, kite: Any = None) -> int:
    """Distinct OTHER underlyings in the same correlation group carrying open
    short option legs.

    Broker-first for the same reason as _open_commodity_count: a short leg the
    DB never marked closed would otherwise veto the whole correlation group
    forever. On the broker side a short is simply a negative net quantity.
    """
    group = group_for(commodity)
    if group is None:
        return 0
    members = [m for m in CORRELATION_GROUPS[group] if m != commodity]
    if not members:
        return 0

    if kite is not None:
        try:
            legs = kite.positions().get("net", []) or []
        except Exception as exc:
            log.warning("[commodity_agents] positions() unavailable for the "
                        "correlation check, falling back to the DB: %s", exc)
        else:
            return len({
                name for name in members
                if any(int(p.get("quantity") or 0) < 0
                       and (p.get("tradingsymbol") or "").endswith(("CE", "PE"))
                       and _matches_underlying(p.get("tradingsymbol") or "", name)
                       for p in legs)
            })

    rows = (
        session.query(Position.underlying)
        .join(Order, Position.order_id == Order.id)
        .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
        .filter(
            Position.underlying.in_(members),
            Position.instrument_type.in_(["CE", "PE"]),
            Order.transaction_type == "SELL",
            ClosedTrade.id == None,      # noqa: E711
            Order.dry_run == False,      # noqa: E712
        )
        .distinct()
        .all()
    )
    return len(rows)


def _segment_in_use(seg: dict) -> bool:
    """True when a margin segment shows any balance or any utilisation."""
    used = float((seg.get("utilised") or {}).get("debits") or 0.0)
    avail = float((seg.get("available") or {}).get("live_balance") or 0.0)
    return bool(used or avail)


def _margin_available(kite: Any, commodity: str) -> float | None:
    """Free margin in the segment this underlying trades against.

    Accounts that have not segregated commodity funds are reported by Kite as
    one pooled ledger under "equity"; their "commodity" segment reads zero
    across balance AND utilisation even while MCX positions are open and
    consuming margin. Reading that zero as "no funds" blocks every MCX trade
    permanently, so a completely idle commodity segment is taken to mean the
    funds live elsewhere and equity is consulted instead. A segregated account
    that genuinely holds commodity funds always trips _segment_in_use, so the
    fallback cannot fire on one.
    """
    segment = "equity" if commodity in INDEX_UNDERLYINGS else "commodity"
    try:
        margins = kite.margins()
        seg = margins[segment] or {}
        net = float(seg["net"])
    except Exception:
        return None
    if segment == "commodity" and net <= 0 and not _segment_in_use(seg):
        try:
            return float(margins["equity"]["net"])
        except Exception:
            return None
    return net


def _margin_required_basket(kite: Any, commodity: str, ce: Any, pe: Any,
                            lots: int = 1) -> float | None:
    """Broker-side combined margin for the two short legs (hedge benefit
    included). None on any failure — the risk guard then skips the check."""
    exch = exchange_for(commodity)
    # NFO order quantity is units (lots × lot_size); MCX option quantity is
    # lots (instrument lot_size=1 — MCX_LOT_UNITS is a PnL multiplier only).
    qty_per_lot = ce.lot_units if exch == "NFO" else 1
    legs = [
        {
            "exchange": exch,
            "tradingsymbol": c.tradingsymbol,
            "transaction_type": "SELL",
            "variety": "regular",
            "product": "NRML",
            "order_type": "MARKET",
            "quantity": lots * qty_per_lot,
            "price": 0,
            "trigger_price": 0,
        }
        for c in (ce, pe)
    ]
    try:
        data = kite.basket_order_margins(legs)
        total = (data.get("final") or {}).get("total")
        return float(total) if total is not None else None
    except Exception as exc:
        log.warning("[commodity_agents] basket margin lookup failed for %s: %s",
                    commodity, exc)
        return None


def run_commodity_pipeline(
    commodity: str,
    session_factory: Any,
    settings: Any,
    kite: Any,
    llm: LlmClient | None,
    now: datetime | None = None,
    manual: bool = False,
) -> int | None:
    """Run the full pipeline for one commodity. Returns AgentRun.id (or None
    if it could not even start). Never raises — failures land in run.error."""
    now = now or datetime.now(IST)
    run = AgentRun(run_id=str(uuid.uuid4()), commodity=commodity,
                   started_at=now, status="RUNNING")

    with session_factory() as session:
        session.add(run)
        session.commit()
        run_id = run.id
        try:
            _run_stages(run, session, settings, kite, llm, commodity, now,
                        manual=manual)
        except Exception as exc:
            log.error("[commodity_agents] %s pipeline failed: %s", commodity, exc, exc_info=True)
            run.status = "FAILED"
            run.error = str(exc)
        run.finished_at = datetime.now(IST)
        session.commit()
    return run_id


def run_iv_sample(
    commodity: str, session_factory: Any, settings: Any, kite: Any,
    now: datetime | None = None,
) -> int | None:
    """LLM-free IV/regime sample — no debate round, no recommendation.

    Feeds the Volatility Monitor chart at a much faster cadence
    (COMMODITY_AGENTS_IV_SAMPLE_MIN) than the full debate pipeline, which
    stays throttled by the paid-LLM cost budget. Never raises — failures land
    in run.error, same contract as run_commodity_pipeline.
    """
    now = now or datetime.now(IST)
    run = AgentRun(run_id=str(uuid.uuid4()), commodity=commodity,
                   started_at=now, status="RUNNING")

    with session_factory() as session:
        session.add(run)
        session.commit()
        run_id = run.id
        try:
            _compute_deterministic_snapshot(run, session, settings, kite, commodity, now)
            run.status = "IV_SAMPLE"
        except Exception as exc:
            log.warning("[commodity_agents] %s IV sample failed: %s", commodity, exc)
            run.status = "FAILED"
            run.error = str(exc)
        run.finished_at = datetime.now(IST)
        session.commit()
    return run_id


def _compute_deterministic_snapshot(
    run: AgentRun, session: Any, settings: Any, kite: Any, commodity: str, now: datetime,
) -> tuple[list, Any, list, float, list, dict, dict]:
    """Stages 1-4b: events/blackout, market data, strikes+ATM IV, regime, vol
    analytics. No LLM calls — shared by the full debate pipeline and the fast
    LLM-free IV sampler (`run_iv_sample`). Raises RuntimeError if candles/price
    can't be fetched; caller marks the run FAILED.

    Returns (events, blackout, candles, future_price, strike_candidates,
    regime_snapshot, vol_analytics) for callers that continue into the debate
    round; the IV sampler only needs atm_iv/regime_snapshot, already persisted
    onto `run` by this function.
    """
    pre_h = settings.COMMODITY_BLACKOUT_PRE_HOURS
    post_h = settings.COMMODITY_BLACKOUT_POST_HOURS

    # 1. Event calendar + blackout
    evs = events.upcoming_events(commodity, now, pre_hours=pre_h, post_hours=post_h)
    blackout = events.active_blackout(commodity, now, pre_hours=pre_h, post_hours=post_h)
    run.events_json = json.dumps([
        {"name": e.name, "time_ist": e.event_time.isoformat(),
         "impact": e.impact, "blackout_active": e == blackout}
        for e in evs
    ])
    session.commit()

    # 2. Market data
    candles = _fetch_candles(kite, session, commodity, now)
    if not candles:
        raise RuntimeError(f"no candles for {commodity}")
    fut_price = _underlying_price(kite, session, commodity, now)
    if not fut_price:
        raise RuntimeError(f"no underlying price for {commodity}")

    # 3. Strike candidates + ATM IV + chain positioning (OI) in one quote round
    cands, positioning = strikes.build_chain_snapshot(
        session, lambda keys: throttled_quote_call(kite.quote, keys), commodity, fut_price, now)
    run.strikes_json = json.dumps([c.to_dict() for c in cands])
    atm_iv = strikes.atm_iv_from_candidates(cands)
    run.atm_iv = atm_iv
    session.commit()

    # 4. Regime
    snap = regime_mod.classify_regime(
        candles=candles,
        periods_per_year=_periods_per_year(commodity),
        atm_iv=atm_iv,
        iv_history=_iv_history(session, commodity),
        in_event_window=blackout is not None,
        adx_period=settings.ADX_PERIOD,
    )
    run.regime_json = json.dumps(snap.to_dict())
    session.commit()

    # 4a. Regime-flip alert: if the market just changed character AGAINST an
    # open short-premium position, the trader hears about it now — not at the
    # stop. Deterministic, Telegram-only, never blocks the pipeline.
    try:
        _regime_flip_alert(session, settings, run, commodity, snap.label)
    except Exception as exc:
        log.warning("[commodity_agents] regime-flip alert failed: %s", exc)

    # 4b. Vol analytics: VRP, IV trend, expected move vs breakevens, stress.
    # _iv_history already includes this run's atm_iv (committed at stage 3),
    # oldest sample last after reversal — exactly what iv_trend expects.
    next_iv = None
    if cands:
        try:
            near_exp = datetime.strptime(cands[0].expiry, "%Y-%m-%d").date()
            next_iv = strikes.next_expiry_atm_iv(
                session, lambda keys: throttled_quote_call(kite.quote, keys),
                commodity, fut_price, near_exp, now=now)
        except Exception as exc:
            log.debug("[commodity_agents] next-expiry IV unavailable for %s: %s",
                      commodity, exc)
    quant = analytics_mod.compute_analytics(
        commodity=commodity,
        candidates=cands,
        atm_iv=atm_iv,
        realized_vol=snap.realized_vol,
        future_price=fut_price,
        now=now,
        iv_history_asc=list(reversed(_iv_history(session, commodity))),
        risk_free_rate=settings.RISK_FREE_RATE,
        next_atm_iv=next_iv,
        positioning=positioning or None,
        india_vix=_india_vix(kite) if commodity in INDEX_UNDERLYINGS else None,
    )
    run.analytics_json = json.dumps(quant)
    session.commit()

    return evs, blackout, candles, fut_price, cands, snap, quant


def _run_stages(
    run: AgentRun, session: Any, settings: Any, kite: Any,
    llm: LlmClient | None, commodity: str, now: datetime,
    manual: bool = False,
) -> None:
    evs, blackout, candles, fut_price, cands, snap, quant = _compute_deterministic_snapshot(
        run, session, settings, kite, commodity, now)

    # 5. Regime gate — skip the (paid) LLM round when there's nothing to debate
    if snap.label == HIGH_VOL_EXPANSION:
        run.status = "SKIPPED_REGIME"
        _persist_recommendation(
            session, run, commodity, now,
            direction="NO_TRADE", strategy_type="none", strikes_syms=[],
            confidence=1.0,
            reasoning="Regime gate: high-vol-expansion — short-premium debate skipped.",
            dissent=[], risk_vetoed=False, settings=settings,
            headline=f"Sitting this one out — {commodity} is moving too violently right now.",
            plain_reasons=[
                "Price is swinging far more than usual, and the options market "
                "agrees things are unsettled.",
                "Selling options into a move like this is how small losses turn "
                "into big ones, so we did not even ask the analysts.",
                "This clears on its own once the market calms down — the next "
                "run will look at it fresh.",
            ],
        )
        return

    # 5b. Capacity gate — some risk-guard checks don't depend on which
    # structure the Judge picks, so if one is already failing, no debate can
    # produce an approved trade. Paying for four LLM calls to reach a veto we
    # can compute for free is the cheapest spend to cut.
    blocked = _capacity_block(session, settings, kite, commodity, now, manual=manual)
    if blocked:
        # No recommendation row: nothing was analysed, so there is no verdict to
        # record. Writing one would also displace the last real analysis, since
        # the UI reads the newest run — a scheduled skip every 30 minutes would
        # permanently bury a result the user asked for by hand.
        run.status = "SKIPPED_CAPACITY"
        run.error = "Capacity gate: " + "; ".join(blocked) + " — debate skipped."
        session.commit()
        log.info("[commodity_agents] %s skipped, no room: %s", commodity, blocked)
        return

    if llm is None:
        raise RuntimeError(
            "LLM client unavailable — set ANTHROPIC_API_KEY, or configure the "
            "Claude Code shim (COMMODITY_AGENT_SHIM_URL/_TOKEN) for manual runs")

    # 6. Debate round
    ctx = debate.build_context(commodity, snap, debate.summarize_candles(candles),
                               cands, evs, analytics=quant)
    if getattr(llm, "single_call", False):
        # Shim backend: one CLI invocation plays all four seats, because each
        # invocation carries ~18.9K tokens of fixed scaffolding. The four stage
        # columns are still written individually, so the UI, the audit trail
        # and every downstream reader cannot tell the backends apart.
        full = llm_stage(run, session, "judge_json",
                         lambda: debate.run_full_debate(llm, ctx))
        trend_out, event_out, vol_out, judge_out = debate.split_full_debate(full)
        run.trend_json = json.dumps(trend_out)
        run.event_debate_json = json.dumps(event_out)
        run.vol_json = json.dumps(vol_out)
    else:
        trend_out = llm_stage(run, session, "trend_json", lambda: debate.run_trend_agent(llm, ctx))
        event_out = llm_stage(run, session, "event_debate_json", lambda: debate.run_event_agent(llm, ctx))
        vol_out = llm_stage(run, session, "vol_json", lambda: debate.run_vol_agent(llm, ctx))

        # 7. Judge + code-level gap-risk gate
        judge_out = debate.run_judge(llm, ctx, trend_out, event_out, vol_out)

    judge_out = debate.enforce_gap_risk_gate(judge_out, event_out)
    judge_out = debate.enforce_trend_gate(judge_out, snap,
                                          settings.COMMODITY_TREND_BLOCK_ADX)
    run.judge_json = json.dumps(judge_out)
    session.commit()

    # 8. Risk Guard (deterministic, final say)
    strategy = judge_out.get("strategy_type", "none")
    est_loss = None
    margin_required = None
    if strategy in risk_guard.SHORT_PREMIUM_STRATEGIES:
        atm = [c for c in cands if c.target_delta == 0.50]
        ce = next((c for c in atm if c.instrument_type == "CE"), None)
        pe = next((c for c in atm if c.instrument_type == "PE"), None)
        if ce is not None and pe is not None:
            est_loss = (ce.ltp + pe.ltp) * ce.lot_units * _SL_MULTIPLE
            if strategy == "iron_fly":
                capped = _iron_fly_max_loss(cands, ce, pe)
                if capped is not None:
                    est_loss = capped
            margin_required = _margin_required_basket(kite, commodity, ce, pe)

    margin_available = _margin_available(kite, commodity)
    verdict = risk_guard.evaluate(
        risk_guard.RiskLimits(
            max_loss_per_lot=settings.COMMODITY_MAX_LOSS_PER_LOT,
            max_daily_loss=settings.MAX_DAILY_LOSS_ABS,
            max_concurrent_commodities=settings.COMMODITY_MAX_CONCURRENT,
            max_margin_util_pct=settings.COMMODITY_MAX_MARGIN_UTIL_PCT,
            max_lots=settings.COMMODITY_AGENT_MAX_LOTS,
        ),
        risk_guard.RiskInput(
            commodity=commodity,
            strategy_type=strategy,
            lots=1,   # advisory sizing; actual lots decided at approval time
            est_max_loss_per_lot=est_loss,
            daily_realized_pnl=_daily_realized_pnl(session, now),
            open_commodity_count=_open_commodity_count(session, kite),
            margin_available=margin_available,
            margin_required=margin_required,
            blackout=blackout,
            open_group_shorts=_open_group_shorts(session, commodity, kite),
            group_name=group_for(commodity),
        ),
    )
    run.risk_json = json.dumps(verdict.to_dict())

    vetoed = not verdict.approved
    _persist_recommendation(
        session, run, commodity, now,
        direction="NO_TRADE" if vetoed else judge_out.get("direction", "NO_TRADE"),
        strategy_type="none" if vetoed else strategy,
        strikes_syms=judge_out.get("strikes", []),
        confidence=judge_out.get("confidence"),
        reasoning=(
            ("RISK GUARD VETO: " + "; ".join(verdict.reasons) + " | Judge said: ")
            if vetoed else ""
        ) + str(judge_out.get("reasoning_summary", "")),
        dissent=judge_out.get("dissenting_views", []),
        risk_vetoed=vetoed, settings=settings,
        suggested_lots=None if vetoed else _suggested_lots(
            settings, est_loss, margin_required, margin_available),
        **_plain_summary(judge_out, verdict if vetoed else None),
    )
    run.status = "COMPLETED"


def _regime_flip_alert(session: Any, settings: Any, run: AgentRun,
                       commodity: str, new_label: str) -> None:
    if new_label not in (TRENDING, HIGH_VOL_EXPANSION):
        return
    prev = (
        session.query(AgentRun)
        .filter(AgentRun.commodity == commodity,
                AgentRun.id != run.id,
                AgentRun.regime_json != None)  # noqa: E711
        .order_by(AgentRun.started_at.desc())
        .first()
    )
    if prev is None:
        return
    prev_label = (json.loads(prev.regime_json or "{}") or {}).get("label")
    if prev_label == new_label or prev_label is None:
        return
    # only alert when there is actually a short option book to protect
    from app.storage import Order
    open_shorts = (
        session.query(Position)
        .join(Order, Position.order_id == Order.id)
        .filter(Position.underlying == commodity,
                Position.instrument_type.in_(["CE", "PE"]),
                Order.transaction_type == "SELL")
        .count()
    )
    if not open_shorts:
        return
    from app.commodity_agents.notify import send_telegram
    send_telegram(settings, (
        f"⚠️ <b>REGIME FLIP — {commodity}</b>\n"
        f"{prev_label} → <b>{new_label}</b> with {open_shorts} open short option "
        f"leg(s).\nThe short-premium thesis may no longer hold — review the "
        f"position now instead of waiting for the stop."
    ))
    log.info("[commodity_agents] regime flip alert %s: %s -> %s",
             commodity, prev_label, new_label)


def _suggested_lots(settings: Any, est_loss_per_lot: float | None,
                    margin_required: float | None,
                    margin_available: float | None) -> int | None:
    """Deterministic size hint: how many lots the daily loss budget and margin
    actually support. 0 is a legitimate answer (worst case exceeds budget)."""
    if not est_loss_per_lot or est_loss_per_lot <= 0:
        return None
    lots = int(settings.MAX_DAILY_LOSS_ABS // est_loss_per_lot)
    if margin_required and margin_available and margin_required > 0:
        margin_cap = settings.COMMODITY_MAX_MARGIN_UTIL_PCT / 100.0
        lots = min(lots, int(margin_available * margin_cap // margin_required))
    return max(0, min(lots, settings.COMMODITY_AGENT_MAX_LOTS))


def _iron_fly_max_loss(cands: list, atm_ce: Any, atm_pe: Any) -> float | None:
    """Defined-risk cap: widest wing distance minus net credit, per lot.
    None when 25-delta wings are missing (caller falls back to the naked
    straddle estimate, which is strictly larger — conservative)."""
    wings = [c for c in cands if c.target_delta == 0.25]
    wing_ce = next((c for c in wings if c.instrument_type == "CE"), None)
    wing_pe = next((c for c in wings if c.instrument_type == "PE"), None)
    if wing_ce is None or wing_pe is None:
        return None
    width_up = wing_ce.strike - atm_ce.strike
    width_down = atm_pe.strike - wing_pe.strike
    if width_up <= 0 or width_down <= 0:
        return None
    net_credit = (atm_ce.ltp + atm_pe.ltp) - (wing_ce.ltp + wing_pe.ltp)
    return max(max(width_up, width_down) - net_credit, 0.0) * atm_ce.lot_units


def llm_stage(run: AgentRun, session: Any, field: str, fn: Any) -> dict:
    try:
        out = fn()
    except LlmError as exc:
        setattr(run, field, json.dumps({"error": str(exc)}))
        session.commit()
        raise
    setattr(run, field, json.dumps(out))
    session.commit()
    return out


# The risk guard's reasons are written for an audit trail, not for a phone
# screen. Map the machine-readable prefix of each to one plain sentence; a
# reason with no mapping falls through verbatim rather than being dropped.
_VETO_PLAIN = (
    ("blackout window active",
     "A scheduled market-moving announcement is too close for comfort."),
    ("daily loss circuit breaker",
     "Today's losses already hit the daily limit, so no new risk goes on."),
    ("est. max loss/lot",
     "The worst case on this trade is bigger than the per-trade loss limit."),
    ("cannot estimate max loss",
     "Option prices were not clean enough to price the worst case, so we passed."),
    ("correlated short-vega exposure",
     "A related commodity already carries the same kind of bet — one shock "
     "would hit both at once."),
    ("open commodity positions",
     "There are already as many commodity positions open as the limit allows."),
    ("no margin available",
     "There is no free margin in the account to fund this trade."),
    ("margin utilization",
     "This trade would use more of the account's margin than the cap allows."),
    ("lots ", "The requested size is above the per-trade lot cap."),
)


def _capacity_block(session: Any, settings: Any, kite: Any, commodity: str,
                    now: datetime, manual: bool = False) -> list[str]:
    """Risk-guard reasons that hold regardless of what the Judge decides.

    Deliberately a subset. Blackout and correlated-short-vega could be hoisted
    here now that the Judge only ever answers SELL or NO_TRADE, but they are
    left downstream on purpose: this gate suppresses the analysis entirely, and
    a run that is going to be blocked is still worth reading for its regime and
    premium read. Only the checks that no amount of analysis could change
    belong here.

    The concurrency cap is the one reason a person can clear on the spot, by
    closing something. On the scheduled cadence it still skips the run — the
    cron cannot rotate the book, so paying for a debate whose answer cannot be
    acted on is waste. A manual Analyze press is the opposite case: the
    question being asked is "is this better than what I am already holding?",
    which needs the analysis to actually run. It stays a hard veto in the
    downstream risk guard either way, so a full book can never auto-approve.
    """
    reasons: list[str] = []

    pnl = _daily_realized_pnl(session, now)
    if -pnl >= settings.MAX_DAILY_LOSS_ABS:
        reasons.append(f"daily loss circuit breaker: realized {pnl:.0f} "
                       f"vs cap -{settings.MAX_DAILY_LOSS_ABS:.0f}")

    open_count = _open_commodity_count(session, kite)
    if open_count >= settings.COMMODITY_MAX_CONCURRENT:
        if manual:
            log.info("[commodity_agents] %s at the concurrency cap (%d >= %d) "
                     "but this run is manual — analysing anyway so the read is "
                     "available for a rotation decision", commodity, open_count,
                     settings.COMMODITY_MAX_CONCURRENT)
        else:
            reasons.append(f"open commodity positions {open_count} >= "
                           f"cap {settings.COMMODITY_MAX_CONCURRENT}")

    margin = _margin_available(kite, commodity)
    if margin is not None and margin <= 0:
        reasons.append("no margin available")

    return reasons


def _plain_summary(judge_out: dict, verdict: Any) -> dict:
    """headline/plain_reasons for a completed debate. When the risk guard
    vetoed, the Judge's own plain summary describes a trade that is not
    happening, so it is replaced with the veto's reasons in plain language."""
    if verdict is None:
        return {
            "headline": judge_out.get("headline"),
            "plain_reasons": judge_out.get("plain_reasons", []),
        }

    plain = []
    for reason in verdict.reasons:
        plain.append(next((text for key, text in _VETO_PLAIN
                           if reason.startswith(key)), reason))
    return {
        "headline": "The analysts liked a trade here, but the safety checks "
                    "blocked it.",
        "plain_reasons": plain,
    }


def _persist_recommendation(
    session: Any, run: AgentRun, commodity: str, now: datetime,
    direction: str, strategy_type: str, strikes_syms: list,
    confidence: float | None, reasoning: str, dissent: list, risk_vetoed: bool,
    settings: Any = None, suggested_lots: int | None = None,
    headline: str | None = None, plain_reasons: list | None = None,
) -> None:
    rec = CommodityRecommendation(
        run_pk=run.id,
        commodity=commodity,
        created_at=now,
        direction=direction,
        strategy_type=strategy_type,
        strikes_json=json.dumps(strikes_syms),
        confidence=confidence,
        reasoning_summary=reasoning,
        headline=headline,
        plain_reasons_json=json.dumps(plain_reasons or []),
        dissent_json=json.dumps(dissent),
        risk_vetoed=risk_vetoed,
        status="PROPOSED",
        suggested_lots=suggested_lots,
    )
    session.add(rec)
    session.commit()

    if settings is not None and not risk_vetoed:
        from app.commodity_agents.notify import notify_recommendation
        notify_recommendation(settings, {
            "id": rec.id, "commodity": commodity, "direction": direction,
            "strategy_type": strategy_type, "strikes": strikes_syms,
            "confidence": confidence, "reasoning_summary": reasoning,
            "headline": headline,
        })


# ── Entry points for scheduler / routes ──────────────────────────────────────

def run_all_commodities(session_factory: Any, settings: Any,
                        manual: bool = False) -> None:
    from app.kite_session import get_session_manager
    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.error("[commodity_agents] no Kite session, skipping cycle: %s", exc)
        return
    llm, backend = make_backend(settings, manual=manual)
    log.info("[commodity_agents] cycle starting on the %s backend (manual=%s)",
             backend, manual)
    now = datetime.now(IST)
    for commodity in settings.COMMODITY_AGENTS_COMMODITIES:
        if not market_open(commodity, now):
            log.debug("[commodity_agents] %s market closed, skipping", commodity)
            continue
        run_commodity_pipeline(commodity, session_factory, settings, kite, llm,
                               manual=manual)


def run_all_iv_samples(session_factory: Any, settings: Any) -> None:
    """Fast, LLM-free companion to run_all_commodities — same per-commodity
    market-hours gating, but samples IV/regime only (no debate, no cost)."""
    from app.kite_session import get_session_manager
    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.debug("[commodity_agents] no Kite session, skipping IV sample cycle: %s", exc)
        return
    now = datetime.now(IST)
    for commodity in settings.COMMODITY_AGENTS_COMMODITIES:
        if not market_open(commodity, now):
            continue
        run_iv_sample(commodity, session_factory, settings, kite, now)


def _make_llm(settings: Any) -> LlmClient | None:
    if not settings.ANTHROPIC_API_KEY:
        return None
    return LlmClient(
        api_key=settings.ANTHROPIC_API_KEY,
        role_models={
            "trend": settings.COMMODITY_AGENT_MODEL_TREND,
            "event": settings.COMMODITY_AGENT_MODEL_EVENT,
            "vol": settings.COMMODITY_AGENT_MODEL_VOL,
            "judge": settings.COMMODITY_AGENT_MODEL_JUDGE,
        },
        enable_web_search=settings.COMMODITY_AGENTS_WEB_SEARCH,
    )


def _make_shim(settings: Any) -> Any:
    """Claude Code CLI backend, or None when it isn't configured."""
    from app.commodity_agents.llm_shim import ShimClient
    if not (settings.COMMODITY_AGENT_SHIM_URL and settings.COMMODITY_AGENT_SHIM_TOKEN):
        return None
    client = ShimClient(
        url=settings.COMMODITY_AGENT_SHIM_URL,
        token=settings.COMMODITY_AGENT_SHIM_TOKEN,
        model=settings.COMMODITY_AGENT_SHIM_MODEL,
        enable_web_search=settings.COMMODITY_AGENTS_WEB_SEARCH,
        timeout=settings.COMMODITY_AGENT_SHIM_TIMEOUT,
    )
    # Consumed by _run_stages: the shim must use the one-call debate path.
    client.single_call = True
    return client


def make_backend(settings: Any, manual: bool) -> tuple[Any, str]:
    """Pick the LLM backend and report which one, so the caller can say so.

    Scheduled runs always use the metered API. Manual runs prefer the shim.

    The fallback is deliberately narrow: it fires only when the shim is
    UNCONFIGURED (no URL/token), which is a fresh-deploy state, never a
    running-system state. A configured-but-unreachable shim does NOT fall
    back — the run fails instead. That asymmetry is the point: the whole
    reason this backend exists is to not spend API money, so a dead service
    must surface as a broken button, not as a silent bill.
    """
    if manual and settings.COMMODITY_AGENT_MANUAL_BACKEND == "shim":
        shim = _make_shim(settings)
        if shim is not None:
            return shim, "shim"
        log.info("[commodity_agents] manual run wanted the shim but it is not "
                 "configured; falling back to the API")
    return _make_llm(settings), "api"


def register_jobs(scheduler: Any, settings: Any, session_factory: Any) -> None:
    """Called from make_scheduler() when COMMODITY_AGENTS_ENABLED=true.

    - regular cadence during MCX hours (09:00–23:30 IST)
    - off-cycle runs a couple of minutes after the weekly EIA releases so a
      fresh read lands right after the number, not at the next 30-min tick
    """
    interval = settings.COMMODITY_AGENTS_INTERVAL_MIN
    # Cron minute fields only span 0-59, so intervals of an hour or more are
    # expressed as an hour step at minute 0 (e.g. 120 -> hour="9-23/2").
    if interval >= 60:
        cadence = {"hour": f"9-23/{max(1, interval // 60)}", "minute": "0"}
    else:
        cadence = {"hour": "9-23", "minute": f"*/{interval}"}
    scheduler.add_job(
        run_all_commodities,
        trigger="cron",
        day_of_week="mon-fri",
        args=[session_factory, settings],
        id="commodity_agents_cycle",
        misfire_grace_time=300,
        **cadence,
    )
    # LLM-free IV/regime sampler — independent of the (cost-throttled) debate
    # cadence above, so the Volatility Monitor chart isn't held to the same
    # cadence as the paid LLM round. second=25 avoids the exact-second
    # collision with the four other 1-min crons on the quote/ltp bucket
    # (hedge :05, paper :20, partial :35, defense :50) — throttled_quote_call
    # is the real protection regardless, this just spreads the load out.
    scheduler.add_job(
        run_all_iv_samples,
        trigger="cron",
        day_of_week="mon-fri",
        args=[session_factory, settings],
        id="commodity_agents_iv_sample",
        misfire_grace_time=120,
        hour="9-23",
        minute=f"*/{settings.COMMODITY_AGENTS_IV_SAMPLE_MIN}",
        second="25",
    )
    scheduler.add_job(
        run_commodity_pipeline_by_name, trigger="cron", day_of_week="thu",
        hour=20, minute=5, args=["NATURALGAS", session_factory, settings],
        id="commodity_agents_eia_ng", misfire_grace_time=300,
    )
    scheduler.add_job(
        run_commodity_pipeline_by_name, trigger="cron", day_of_week="wed",
        hour=20, minute=5, args=["CRUDEOILM", session_factory, settings],
        id="commodity_agents_eia_crude", misfire_grace_time=300,
    )

    # Decision-support periphery: greeks watch, journal, calibration, briefing,
    # calendar verification. All read-only or Telegram-only — no order placement.
    from app.commodity_agents.briefing import briefing_job
    from app.commodity_agents.calendar_refresh import calendar_refresh_job
    from app.commodity_agents.calibration import calibration_job
    from app.commodity_agents.journal import sync_job
    from app.commodity_agents.portfolio import check_delta_drift
    scheduler.add_job(
        check_delta_drift, trigger="cron", day_of_week="mon-fri",
        hour="9-23", minute="*/15",
        args=[session_factory, settings],
        id="commodity_agents_delta_drift", misfire_grace_time=120,
    )
    scheduler.add_job(
        sync_job, trigger="cron", day_of_week="mon-fri",
        hour="9-23", minute=20,
        args=[session_factory],
        id="commodity_agents_journal_sync", misfire_grace_time=300,
    )
    scheduler.add_job(
        calibration_job, trigger="cron", day_of_week="mon-fri",
        hour=8, minute=50,
        args=[session_factory],
        id="commodity_agents_calibration", misfire_grace_time=600,
    )
    scheduler.add_job(
        briefing_job, trigger="cron", day_of_week="mon-fri",
        hour=8, minute=45,
        args=[session_factory, settings],
        id="commodity_agents_briefing", misfire_grace_time=600,
    )
    scheduler.add_job(
        calendar_refresh_job, trigger="cron", day_of_week="sun", hour=10, minute=0,
        args=[settings],
        id="commodity_agents_calendar_refresh", misfire_grace_time=3600,
    )
    from app.commodity_agents.weekly_report import weekly_report_job
    scheduler.add_job(
        weekly_report_job, trigger="cron", day_of_week="sun", hour=18, minute=0,
        args=[session_factory, settings],
        id="commodity_agents_weekly_report", misfire_grace_time=3600,
    )
    log.info("[commodity_agents] jobs registered: pipeline every %d min 09-23 IST, "
             "IV sample every %d min 09-23 IST, EIA off-cycle, delta watch, "
             "journal, calibration, briefing, calendar refresh",
             interval, settings.COMMODITY_AGENTS_IV_SAMPLE_MIN)


def run_commodity_pipeline_by_name(commodity: str, session_factory: Any, settings: Any,
                                   manual: bool = False) -> None:
    from app.kite_session import get_session_manager
    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.error("[commodity_agents] no Kite session for %s run: %s", commodity, exc)
        return
    llm, backend = make_backend(settings, manual=manual)
    log.info("[commodity_agents] %s run starting on the %s backend (manual=%s)",
             commodity, backend, manual)
    run_commodity_pipeline(commodity, session_factory, settings, kite, llm,
                           manual=manual)
