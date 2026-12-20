from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests.exceptions

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.orm import sessionmaker

from app import state
from app.config import IST, get_settings
from app.kite_session import get_session_manager

log = logging.getLogger(__name__)

# Sub-minute slots for the recurring crons, as (minute, second).
#
# They are offset so they never land on :00 together: each runs in its own
# scheduler thread and hits Kite's quote bucket, which is capped at 1 req/sec.
# Firing together guarantees 429s; 5s apart leaves each job room for its own
# internal calls, with app.orders.throttled_quote_call as the process-wide
# backstop for whatever still overlaps.
#
# This table is the single source: add_job() reads it below, and /control's
# switch subtitles quote it through cron_cadence(), so re-offsetting a job
# cannot leave the UI advertising the slot it used to have.
CRON_SLOTS: dict[str, tuple[str, int]] = {
    "ng_delta_hedge":        ("*", 5),
    "orderflow_flush":       ("*", 10),
    "ema_analyzer":          ("*", 15),
    "paper_monitor":         ("*", 20),
    "crudeoilm_fmove_hedge": ("*", 25),
    "silverm_hedge":         ("*", 30),
    "partial_booking":       ("*", 35),
    "bnf_delta_hedge":       ("*", 40),
    "goldm_delta_hedge":     ("*", 45),
    "straddle_defense":      ("*", 50),
    "ng_fmove_hedge":        ("*", 55),
    # orders()/positions() only — no quote calls, so off the :05-stepped grid
    "ledger_reconcile":      ("*/15", 58),
}


def cron_cadence(job_id: str) -> str:
    """How a job's slot reads on /control, e.g. `every 5 min (:45)`."""
    minute, second = CRON_SLOTS[job_id]
    every = "every 1 min" if minute == "*" else f"every {minute.split('/')[-1]} min"
    return f"{every} (:{second:02d})"


_precise_timers: list["_PreciseTimer"] = []


class _PreciseTimer:
    """Dedicated thread that fires a callback at a fixed HH:MM IST daily.

    Avoids APScheduler's thread-pool scheduling jitter under CPU throttling.
    Wakes 10 s before target to ensure the thread is warm, then busy-waits
    the final window so the job fires within ~100 ms of its target time.
    """

    def __init__(self, name: str, hour: int, minute: int, callback: Callable, *args: Any, **kwargs: Any) -> None:
        self._name = name
        self._hour = hour
        self._minute = minute
        self._callback = callback
        self._args = args
        self._kwargs = kwargs
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"precise-timer-{name}", daemon=True)

    def start(self) -> None:
        self._thread.start()
        log.info("[PreciseTimer] %s scheduled daily at %02d:%02d IST", self._name, self._hour, self._minute)

    def stop(self) -> None:
        self._stop_event.set()

    def _next_fire(self) -> datetime:
        now = datetime.now(IST)
        target = now.replace(hour=self._hour, minute=self._minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    def _run(self) -> None:
        while not self._stop_event.is_set():
            target = self._next_fire()
            # Sleep until 10 s before target — coarse sleep keeps thread in RAM
            coarse_wait = (target - datetime.now(IST)).total_seconds() - 10
            if coarse_wait > 0:
                self._stop_event.wait(timeout=coarse_wait)
            if self._stop_event.is_set():
                break
            # Tight busy-wait for final 10 s so we fire within ~100 ms
            while datetime.now(IST) < target:
                time.sleep(0.05)
            if self._stop_event.is_set():
                break
            now = datetime.now(IST)
            if now.weekday() >= 5:  # markets closed Sat/Sun — skip, sleep to next fire
                log.info("[PreciseTimer] %s skipped (weekend)", self._name)
                continue
            log.info("[PreciseTimer] %s firing at %s", self._name, now.strftime("%H:%M:%S"))
            try:
                self._callback(*self._args, **self._kwargs)
            except Exception as exc:
                log.error("[PreciseTimer] %s callback failed: %s", self._name, exc, exc_info=True)

_last_checked_at: datetime | None = None


def daily_session_check(now: datetime | None = None) -> None:
    """Validate the Kite access token; update SESSION_INVALID flag. Inject now for testability."""
    global _last_checked_at
    if now is None:
        now = datetime.now(IST)
    _last_checked_at = now

    # Only an *authentication* failure invalidates the session. On 2026-11-17 the
    # 08:00 check got a Kite "503 Service Unavailable" HTML page a quarter hour
    # after a successful auto-login, marked the fresh token invalid, and every
    # hedge skipped the whole morning. Outages, error pages and timeouts now
    # leave the state alone; session_recheck_job re-validates while invalid.
    from kiteconnect.exceptions import PermissionException, TokenException
    from app.kite_session import TokenStaleError
    was_invalid = state.SESSION_INVALID
    try:
        kite = get_session_manager().get_kite()
        kite.profile()
        state.set_session_invalid(False)
        log.info("[scheduler] session OK for %s", now.date())
        if was_invalid:
            _session_alert(f"✅ Kite session valid again ({now:%H:%M} IST) — hedges resume on their next tick.")
    except (TokenException, PermissionException, TokenStaleError) as exc:
        state.set_session_invalid(True)
        log.warning("[scheduler] session invalid — manual login required: %s", exc)
        if not was_invalid:
            _session_alert(f"⚠️ Kite session invalid ({now:%H:%M} IST): {str(exc)[:160]}\n"
                           "All hedges and order jobs are skipping until it's restored — "
                           "/control → Kite Session → Re-login.")
    except Exception as exc:
        log.warning("[scheduler] session check inconclusive — Kite error, not an auth failure "
                    "(session state unchanged: %s): %s", "invalid" if was_invalid else "valid",
                    str(exc)[:200])


def _session_alert(text: str) -> None:
    try:
        from app.commodity_agents.notify import send_telegram
        send_telegram(get_settings(), text)
    except Exception:
        log.exception("[scheduler] session alert failed")


def session_recheck_job() -> None:
    """While the session is flagged invalid during market hours, re-validate every
    few minutes — a mistaken flag (or a re-login done outside the bot) then
    clears itself instead of idling every hedge until tomorrow's 08:00 check."""
    if not state.SESSION_INVALID:
        return
    now = datetime.now(IST)
    if now.weekday() >= 5 or not (9 <= now.hour <= 23):
        return
    daily_session_check(now=now)


def get_last_checked_at() -> datetime | None:
    return _last_checked_at


def refresh_instruments_job(session_factory: Any) -> None:
    """Download Kite instruments CSV and reload the instruments table."""
    from app.symbol_mapper import refresh_instruments
    from app.storage import init_db
    try:
        with session_factory() as session:
            n = refresh_instruments(session)
            log.info("[scheduler] instruments refreshed: %d rows", n)
    except Exception as exc:
        log.error("[scheduler] instrument refresh failed: %s", exc)


def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    h, m = hhmm.split(":")
    return int(h), int(m)


def eod_squareoff_job(
    session_factory: Any,
    exchanges: list[str],
    reason: str,
    dry_run: bool = False,
    symbols_filter: set[str] | None = None,
    shorts_first: bool = False,
) -> int:
    """Close open positions for the given exchanges. Returns the count closed.

    symbols_filter: if provided, only close positions whose tradingsymbol is in the set
    (used by expiry_day_squareoff_job to close only today's expiring contracts).

    shorts_first: exit sold legs before bought ones. Off for the EOD crons,
    which run after the close with nothing left to protect against. On for a
    manual flatten, where the book is live: closing a bought wing first would
    leave its short leg naked for as long as the rest of the loop takes.
    """
    from app.storage import ClosedTrade, Gtt, Instrument, Order, Position, trade_meta_for_order
    from app.orders import cancel_gtt, square_off

    if dry_run:
        log.info("[scheduler] %s squareoff DRY_RUN — exchanges=%s", reason, exchanges)
        return 0

    try:
        kite = get_session_manager().get_kite()
    except Exception as exc:
        log.error("[scheduler] %s squareoff: cannot get kite client: %s", reason, exc)
        return 0

    now = datetime.now(IST)
    with session_factory() as session:
        q = (
            session.query(Position)
            .join(Order, Position.order_id == Order.id)
            .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
            .filter(
                Position.exchange.in_(exchanges),
                ClosedTrade.id == None,  # noqa: E711
                # Paper positions have no Kite-side order to square off — the
                # paper monitor closes them at LTP on its own schedule.
                Order.dry_run == False,  # noqa: E712
            )
        )
        if symbols_filter:
            q = q.filter(Position.tradingsymbol.in_(symbols_filter))
        open_positions = q.all()
        if not open_positions:
            log.info("[scheduler] %s squareoff: no open positions for %s", reason, exchanges)
            return 0

        if shorts_first:
            entry_sides = {
                oid: side for oid, side in session.query(Order.id, Order.transaction_type)
                .filter(Order.id.in_([p.order_id for p in open_positions]))
            }
            open_positions.sort(
                key=lambda p: 0 if entry_sides.get(p.order_id) == "SELL" else 1
            )

        closed = 0

        for position in open_positions:
            try:
                gtt = (
                    session.query(Gtt)
                    .filter(Gtt.order_id == position.order_id, Gtt.status == "ACTIVE")
                    .first()
                )
                if gtt and gtt.kite_gtt_id:
                    try:
                        cancel_gtt(kite, gtt.kite_gtt_id)
                    except Exception as exc:
                        log.warning(
                            "[scheduler] %s: cancel GTT %d failed: %s",
                            reason, gtt.kite_gtt_id, exc,
                        )
                    gtt.status = "CANCELLED"
                    gtt.updated_at = now

                entry_order = (
                    session.query(Order).filter(Order.id == position.order_id).first()
                )
                instrument = (
                    session.query(Instrument)
                    .filter(
                        Instrument.tradingsymbol == position.tradingsymbol,
                        Instrument.exchange == position.exchange,
                    )
                    .first()
                )
                if instrument is None:
                    log.error(
                        "[scheduler] %s: instrument not found for %s",
                        reason, position.tradingsymbol,
                    )
                    continue

                product = entry_order.product if entry_order else "NRML"
                entry_side = (
                    entry_order.transaction_type if entry_order else "BUY"
                )

                sq_id = square_off(
                    kite, instrument, position.quantity,
                    product=product, entry_side=entry_side,
                )
                _sq_sid, _sq_dry = trade_meta_for_order(session, entry_order)
                from app.storage import booked_partial_pnl
                ct = ClosedTrade(
                    position_id=position.id,
                    exchange=position.exchange,
                    tradingsymbol=position.tradingsymbol,
                    entry_premium=position.entry_premium,
                    exit_premium=0.0,
                    pnl=booked_partial_pnl(position),
                    exit_reason=reason,
                    opened_at=position.opened_at,
                    closed_at=now,
                    strategy_id=_sq_sid,
                    dry_run=_sq_dry,
                )
                session.add(ct)
                closed += 1
                log.info(
                    "[scheduler] %s squareoff: %s qty=%d sq_order=%s",
                    reason, position.tradingsymbol, position.quantity, sq_id,
                )
            except Exception as exc:
                log.error(
                    "[scheduler] %s squareoff failed for %s: %s",
                    reason, position.tradingsymbol, exc, exc_info=True,
                )

        session.commit()
        return closed


def expiry_day_squareoff_job(session_factory: Any, dry_run: bool = False) -> None:
    """Close NFO options positions that expire today (runs at EXPIRY_DAY_SQUAREOFF_TIME)."""
    from app.storage import Instrument, Position, ClosedTrade
    from datetime import date

    now = datetime.now(IST)
    today = now.date()

    with session_factory() as session:
        expiring_symbols = {
            row[0]
            for row in session.query(Instrument.tradingsymbol).filter(
                Instrument.exchange.in_(["NSE", "NFO"]),
                Instrument.expiry == today,
                Instrument.instrument_type.in_(["CE", "PE"]),
            )
        }
        if not expiring_symbols:
            return

        symbols_with_open_positions = (
            session.query(Position.tradingsymbol)
            .outerjoin(ClosedTrade, Position.id == ClosedTrade.position_id)
            .filter(
                Position.tradingsymbol.in_(expiring_symbols),
                ClosedTrade.id == None,  # noqa: E711
            )
            .distinct()
            .all()
        )
        if not symbols_with_open_positions:
            return

        log.info(
            "[scheduler] expiry-day squareoff: %d positions expiring today",
            len(symbols_with_open_positions),
        )

    eod_squareoff_job(
        session_factory=session_factory,
        exchanges=["NSE", "NFO"],
        reason="EXPIRY_DAY",
        dry_run=dry_run,
        symbols_filter=expiring_symbols,
    )


def auto_login_job(
    watcher_restart_fn: Callable[[str, str], None] | None = None,
) -> None:
    """Run headless Kite login and restart the OrderWatcher with the fresh token."""
    from app.auto_login import auto_kite_login, KiteAutoLoginError
    settings = get_settings()

    if not settings.PYOTP_AUTO_LOGIN:
        log.debug("[scheduler] auto-login skipped (PYOTP_AUTO_LOGIN=false)")
        return

    try:
        auto_kite_login(settings, on_success=watcher_restart_fn)
        # Immediately validate the fresh token so SESSION_INVALID is cleared
        # and the 08:00 session check reflects the actual login time.
        daily_session_check()
    except KiteAutoLoginError as exc:
        state.set_session_invalid(True)
        log.error("[scheduler] auto-login failed: %s", exc)
    except Exception as exc:
        state.set_session_invalid(True)
        log.error("[scheduler] auto-login unexpected error: %s", exc, exc_info=True)


def pnl_snapshot_job(session_factory: Any, settings: Any) -> None:
    """Sample today's realised P&L + open MTM for the /control intraday sparkline.

    open_mtm is null when no Kite session is available; realised is always
    recorded so the sparkline still tracks closed trades. Prunes samples older
    than 60 days on each run.
    """
    from app.storage import ClosedTrade, PnlSnapshot

    now = datetime.now(IST)
    # Sample the active mode's trades so the sparkline matches the /control hero
    # (which also scopes to the current paper/live mode).
    paper = state.is_paper_mode(settings.DRY_RUN)
    try:
        with session_factory() as session:
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            realized = float(sum(
                p for (p,) in session.query(ClosedTrade.pnl)
                .filter(
                    ClosedTrade.closed_at >= today_start,
                    ClosedTrade.dry_run == paper,
                ).all()
                if p is not None
            ))
            mtm = None
            try:
                from app.commodity_agents.portfolio import compute_portfolio_greeks
                kite = get_session_manager().get_kite()
                greeks = compute_portfolio_greeks(session, kite, settings, now=now)
                mtm = greeks.get("totals", {}).get("open_mtm")
            except Exception:
                pass
            session.add(PnlSnapshot(at=now, realized=realized, open_mtm=mtm))
            session.query(PnlSnapshot).filter(
                PnlSnapshot.at < now - timedelta(days=60)
            ).delete(synchronize_session=False)
            session.commit()
    except Exception as exc:
        log.warning("[pnl_snapshot] failed: %s", exc)


def make_scheduler(
    settings: Any = None,
    session_factory: Any = None,
    watcher_restart_fn: Callable[[str, str], None] | None = None,
    watcher_subscribe_full_fn: Callable[[list[int]], None] | None = None,
) -> BackgroundScheduler:
    if settings is None:
        settings = get_settings()
    scheduler = BackgroundScheduler(timezone=ZoneInfo("Asia/Kolkata"))

    if settings.PYOTP_AUTO_LOGIN:
        al_h, al_m = _parse_hhmm(settings.KITE_AUTO_LOGIN_TIME)
        scheduler.add_job(
            auto_login_job,
            trigger="cron",
            # Runs daily incl. weekends — Kite tokens expire ~20h after issue,
            # so a Fri-only login leaves Sunday evening + Monday pre-open
            # without a valid session. Weekend logins burn one Kite API call
            # per day but keep the token continuously fresh.
            hour=al_h,
            minute=al_m,
            kwargs={"watcher_restart_fn": watcher_restart_fn},
            id="auto_kite_login",
            misfire_grace_time=300,  # run even if up to 5 min late (scheduler thread busy)
        )
        log.info(
            "[scheduler] auto-login scheduled at %s IST (daily incl. weekends)",
            settings.KITE_AUTO_LOGIN_TIME,
        )

    scheduler.add_job(
        daily_session_check,
        trigger="cron",
        day_of_week="mon-fri",
        hour=settings.SCHEDULER_HOUR_IST,
        minute=settings.SCHEDULER_MINUTE_IST,
        id="daily_session_check",
    )
    # Self-heal: re-validate every 5 min while flagged invalid (no-op when valid).
    # second=40 stays clear of the 1-min hedge crons (:05/:15/:20/:25/:30/:35/:45/:50/:55).
    scheduler.add_job(
        session_recheck_job,
        trigger="cron",
        day_of_week="mon-fri",
        hour="9-23",
        minute="*/5",
        second="40",
        id="session_recheck",
        max_instances=1,
        coalesce=True,
    )
    if session_factory is not None:
        # Refresh instruments daily at 8:30 AM IST, before market open.
        scheduler.add_job(
            refresh_instruments_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour=8,
            minute=30,
            args=[session_factory],
            id="daily_instrument_refresh",
        )
        settings_obj = settings  # local alias
        nse_h, nse_m = _parse_hhmm(settings_obj.NSE_SQUAREOFF_TIME)
        scheduler.add_job(
            eod_squareoff_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour=nse_h,
            minute=nse_m,
            kwargs={
                "session_factory": session_factory,
                "exchanges": ["NSE", "NFO"],
                "reason": "EOD_NSE",
                "dry_run": settings_obj.DRY_RUN,
            },
            id="nse_eod_squareoff",
            misfire_grace_time=120,
        )
        mcx_h, mcx_m = _parse_hhmm(settings_obj.MCX_SQUAREOFF_TIME)
        scheduler.add_job(
            eod_squareoff_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour=mcx_h,
            minute=mcx_m,
            kwargs={
                "session_factory": session_factory,
                "exchanges": ["MCX", "MCX-OPT"],
                "reason": "EOD_MCX",
                "dry_run": settings_obj.DRY_RUN,
            },
            id="mcx_eod_squareoff",
            misfire_grace_time=120,
        )
        exp_h, exp_m = _parse_hhmm(settings_obj.EXPIRY_DAY_SQUAREOFF_TIME)
        scheduler.add_job(
            expiry_day_squareoff_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour=exp_h,
            minute=exp_m,
            kwargs={
                "session_factory": session_factory,
                "dry_run": settings_obj.DRY_RUN,
            },
            id="expiry_day_squareoff",
            misfire_grace_time=120,
        )

    if session_factory is not None and settings.COMMODITY_AGENTS_ENABLED:
        from app.commodity_agents.orchestrator import register_jobs as _register_ca_jobs
        _register_ca_jobs(scheduler, settings, session_factory)

    if session_factory is not None:
        from app.window_straddle import (
            get_all_entry_jobs, get_all_exit_jobs,
            run_window_straddle_entry, squareoff_window_straddle,
        )
        for _ws_spec in get_all_entry_jobs():
            scheduler.add_job(
                run_window_straddle_entry,
                trigger="cron",
                day_of_week=_ws_spec["day_of_week"],
                hour=_ws_spec["hour"],
                minute=_ws_spec["minute"],
                kwargs={
                    "underlying": _ws_spec["underlying"],
                    "exchange": _ws_spec["exchange"],
                    "qty": _ws_spec["qty"],
                    "monthly_only": _ws_spec["monthly_only"],
                    "entry_hhmm": _ws_spec["entry_hhmm"],
                    "settings": settings,
                    "session_factory": session_factory,
                },
                id=_ws_spec["job_id"],
                misfire_grace_time=120,
            )
            log.info(
                "[scheduler] window straddle entry: %s at %s IST (%s)",
                _ws_spec["underlying"], _ws_spec["entry_hhmm"], _ws_spec["day_of_week"],
            )
        for _ws_und, _ws_exch, _ws_exit_hhmm, _ws_job_id in get_all_exit_jobs():
            _ws_h, _ws_m = _parse_hhmm(_ws_exit_hhmm)
            scheduler.add_job(
                squareoff_window_straddle,
                trigger="cron",
                day_of_week="mon-fri",
                hour=_ws_h,
                minute=_ws_m,
                kwargs={
                    "underlying": _ws_und,
                    "exchange": _ws_exch,
                    "settings": settings,
                    "session_factory": session_factory,
                },
                id=_ws_job_id,
                misfire_grace_time=120,
            )
            log.info(
                "[scheduler] window straddle exit: %s at %s IST",
                _ws_und, _ws_exit_hhmm,
            )

    # Expiry snapshot jobs — run regardless of DRY_RUN; data collection only, never trades
    from app.expiry_snapshot import run_nse_expiry_snapshot_job, run_mcx_expiry_snapshot_job
    scheduler.add_job(
        run_nse_expiry_snapshot_job,
        trigger="cron",
        day_of_week="mon-fri",
        hour=15,
        minute=31,
        id="nse_expiry_snapshot",
        misfire_grace_time=300,
    )
    log.info("[scheduler] NSE expiry snapshot scheduled at 15:31 IST (NIFTY/BANKNIFTY/MIDCPNIFTY)")
    scheduler.add_job(
        run_mcx_expiry_snapshot_job,
        trigger="cron",
        day_of_week="mon-fri",
        hour=22,
        minute=25,
        id="mcx_expiry_snapshot",
        misfire_grace_time=300,
    )
    log.info("[scheduler] MCX expiry snapshot scheduled at 22:25 IST (NATURALGAS/CRUDEOILM)")

    if session_factory is not None:
        # Job is always registered; the dispatcher checks each underlying's
        # enable flag every tick so they can be toggled live from /control.
        #
        # Sub-minute slots come from CRON_SLOTS at the top of this module —
        # see the note there for why they are staggered.
        from app.delta_hedge import run_delta_hedge_job
        scheduler.add_job(
            run_delta_hedge_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["ng_delta_hedge"][0],
            second=CRON_SLOTS["ng_delta_hedge"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="ng_delta_hedge",
            misfire_grace_time=30,
            max_instances=1,  # never overlap if a tick runs long
        )
        scheduler.add_job(
            pnl_snapshot_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute="*/5",
            kwargs={"session_factory": session_factory, "settings": settings},
            id="pnl_snapshot",
            misfire_grace_time=60,
            max_instances=1,
        )
        log.info("[scheduler] P&L snapshot cron: every 5 min, Mon-Fri 09-23 IST")
        # Paper-position exit simulator — cheap no-op when no paper positions
        # are open, so it is always registered (paper mode can be toggled live).
        from app.paper_trading import paper_monitor_job
        scheduler.add_job(
            paper_monitor_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["paper_monitor"][0],
            second=CRON_SLOTS["paper_monitor"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="paper_monitor",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info("[scheduler] paper-trade monitor: every 1 min, Mon-Fri 09-23 IST (simulated GTT exits + EOD close)")
        # Always registered; the job checks state.is_partial_booking_enabled()
        # each tick so it can be started/stopped live from /control.
        from app.partial_booking import partial_booking_job
        scheduler.add_job(
            partial_booking_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["partial_booking"][0],
            second=CRON_SLOTS["partial_booking"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="partial_booking",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info("[scheduler] partial profit booking: every 1 min, Mon-Fri 09-23 IST")
        # Always registered; the job checks state.is_straddle_defense_enabled()
        # each tick so it can be started/stopped live from /control.
        from app.straddle_defense import straddle_defense_job
        scheduler.add_job(
            straddle_defense_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["straddle_defense"][0],
            second=CRON_SLOTS["straddle_defense"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="straddle_defense",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] straddle-defense monitor: every 1 min, Mon-Fri 09-23 IST "
            "(mode=%s; trigger=₹%.0f drawdown + %d rising IV samples, enabled=%s "
            "via .env default, live-controllable at /control)",
            settings.STRADDLE_DEFENSE_MODE,
            settings.STRADDLE_DEFENSE_DRAWDOWN_TRIGGER,
            settings.STRADDLE_DEFENSE_IV_SAMPLES,
            settings.STRADDLE_DEFENSE_ENABLED,
        )
        # Always registered; the job checks state.is_ema_analyzer_enabled() each
        # tick so it can be started/stopped live from /control. second=15 keeps
        # it clear of the paper/partial/defense quote-bucket slots.
        from app.ema_analyzer import run_ema_analyzer_job
        scheduler.add_job(
            run_ema_analyzer_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["ema_analyzer"][0],
            second=CRON_SLOTS["ema_analyzer"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="ema_analyzer",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] EMA analyzer: every 1 min, Mon-Fri 09-23 IST "
            "(EMA%d/%d + slope on %s, underlyings=%s, enabled=%s via .env default, "
            "live-controllable at /control)",
            settings.EMA_ANALYZER_FAST,
            settings.EMA_ANALYZER_SLOW,
            settings.EMA_ANALYZER_CANDLE_INTERVAL,
            settings.EMA_ANALYZER_UNDERLYINGS,
            settings.EMA_ANALYZER_ENABLED,
        )
        log.info(
            "[scheduler] NG delta-hedge cron: every 1 min IST, "
            "Mon-Fri 09-23 (threshold=±%.0f mmBtu, limit_wait=%ds, enabled=%s via .env default, "
            "live-controllable at /control)",
            settings.NG_DELTA_HEDGE_THRESHOLD,
            settings.NG_DELTA_HEDGE_LIMIT_WAIT_SEC,
            settings.NG_DELTA_HEDGE_ENABLED,
        )

        # Order-flow flush — writes the minute's completed footprint bars to
        # SQLite and keeps the WebSocket subscription current. second=10 is one
        # of the two slots nothing else uses; the offset is bookkeeping only,
        # since this job makes no Kite REST calls at all (the data arrives on
        # the streaming socket) and so never touches the quote bucket.
        from app.orderflow import orderflow_flush_job, orderflow_prune_job
        scheduler.add_job(
            orderflow_flush_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["orderflow_flush"][0],
            second=CRON_SLOTS["orderflow_flush"][1],
            kwargs={
                "settings": settings,
                "session_factory": session_factory,
                "subscribe_fn": watcher_subscribe_full_fn,
            },
            id="orderflow_flush",
            misfire_grace_time=30,
            max_instances=1,
        )
        scheduler.add_job(
            orderflow_prune_job,
            trigger="cron",
            hour=2,
            minute=20,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="orderflow_prune",
            misfire_grace_time=3600,
            max_instances=1,
        )

        # F&O IV screener — read-only, no order path. Every 5 min during NSE
        # hours only (the universe is NFO). One tick = 3 batched Kite calls
        # (1 ltp for ~216 futures + 2 quote chunks for the ATM legs), so it is
        # cheap, but second=57 still keeps it clear of every 1-min cron slot,
        # all of which sit on multiples of 5. Always registered; the job checks
        # state.is_iv_scanner_enabled() each tick for live control at /control.
        from app.iv_scanner import iv_hv_baseline_job, iv_prune_job, iv_scan_job
        scheduler.add_job(
            iv_scan_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-15",
            minute="*/5",
            second=57,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="iv_scan",
            misfire_grace_time=60,
            max_instances=1,
        )
        # Pre-open: ~216 historical_data calls at Kite's 3 req/sec takes ~75s.
        # 08:45 is before the 09:15 open, so nothing competes for the bucket and
        # the HV20 denominator is in place before the first scan tick.
        scheduler.add_job(
            iv_hv_baseline_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour=8,
            minute=45,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="iv_hv_baseline",
            misfire_grace_time=1800,
            max_instances=1,
        )
        scheduler.add_job(
            iv_prune_job,
            trigger="cron",
            hour=2,
            minute=25,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="iv_prune",
            misfire_grace_time=3600,
            max_instances=1,
        )
        log.info(
            "[scheduler] IV screener: scan every 5 min Mon-Fri 09-15 IST, HV baseline "
            "08:45 (min DTE=%dd, max spread=%.1f%%, alert at IV>=%.0f%% and >=%.2fx HV20, "
            "enabled=%s via .env default, live-controllable at /control)",
            settings.IV_SCANNER_MIN_DTE_DAYS,
            settings.IV_SCANNER_MAX_SPREAD_PCT,
            settings.IV_SCANNER_ALERT_MIN_IV_PCT,
            settings.IV_SCANNER_ALERT_IV_HV,
            settings.IV_SCANNER_ENABLED,
        )
        log.info(
            "[scheduler] order-flow recorder: flush every 1 min Mon-Fri 09-23 IST "
            "(bar=%ds, row=%d ticks, scrips=%s, retention=%dd, enabled=%s via .env "
            "default, live-controllable at /control)",
            settings.ORDERFLOW_BAR_SECONDS,
            settings.ORDERFLOW_ROW_TICKS,
            settings.ORDERFLOW_SYMBOLS,
            settings.ORDERFLOW_RETENTION_DAYS,
            settings.ORDERFLOW_ENABLED,
        )

        # BANKNIFTY delta hedge — NSE hours only (09:15–15:30). second=40 keeps
        # it off the quote-bucket collisions with hedge :05, paper :20,
        # partial :35, defense :50, EMA :15. Guarded by BNF_HEDGE_ENABLED so it
        # is a cheap no-op when the flag is off.
        from app.bnf_delta_hedge import run_bnf_hedge_job
        scheduler.add_job(
            run_bnf_hedge_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-15",
            minute=CRON_SLOTS["bnf_delta_hedge"][0],
            second=CRON_SLOTS["bnf_delta_hedge"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="bnf_delta_hedge",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            # .env defaults — the job re-resolves these each tick, so a /control
            # edit will not be reflected in this line.
            "[scheduler] BNF delta-hedge cron: every 1 min IST, Mon-Fri 09-15 "
            "(band=±%.0f δ units, cooldown=%dm, min_T=%.1fd, cap=%d/day, enabled=%s "
            "— .env defaults, retunable at /control)",
            settings.BNF_HEDGE_BAND_UNITS,
            settings.BNF_HEDGE_COOLDOWN_MIN,
            settings.BNF_HEDGE_MIN_T_DAYS,
            settings.BNF_HEDGE_MAX_LOTS_PER_DAY,
            settings.BNF_HEDGE_ENABLED,
        )

        # GOLDM delta hedge — MCX hours, 1-min cadence, price-movement trigger.
        # second=45 avoids the other 1-min cron slots (hedge :05, EMA :15, paper
        # :20, partial :35, BNF :40, defense :50). Guarded by GOLDM_HEDGE_ENABLED
        # and the shared session/emergency guards inside the job.
        from app.goldm_delta_hedge import run_goldm_hedge_job
        scheduler.add_job(
            run_goldm_hedge_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["goldm_delta_hedge"][0],
            second=CRON_SLOTS["goldm_delta_hedge"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="goldm_delta_hedge",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] GOLDM delta-hedge cron: every 1 min IST, Mon-Fri 09-23 "
            "(trigger=±₹%.0f F move, min_δ=%.0f, cooldown=%dm, "
            "freeze=%dm before close, cap=%d/day, enabled=%s — .env defaults, "
            "retunable at /control)",
            settings.GOLDM_HEDGE_TRIGGER_INR,
            settings.GOLDM_HEDGE_MIN_DELTA_UNITS,
            settings.GOLDM_HEDGE_COOLDOWN_MIN,
            settings.GOLDM_HEDGE_FREEZE_BEFORE_MIN,
            settings.GOLDM_HEDGE_MAX_HEDGES_PER_DAY,
            settings.GOLDM_HEDGE_ENABLED,
        )

        # SILVERM fast-move guard — 10-sec 3-rule ladder; on breach in AUTO
        # mode, computes book δ and BUYs an OTM wing to bring |δ| ≤ residual.
        # Unlike GOLDM fastmove (closes shorts on breach), this one just
        # δ-neutralizes — same action as the main silverm hedge, just faster.
        from app.silverm_fastmove_guard import run_silverm_fastmove_guard_job
        _sfm_seconds = int(getattr(settings, "SILVERM_FASTMOVE_POLL_SECONDS", 10))
        scheduler.add_job(
            run_silverm_fastmove_guard_job,
            trigger="interval",
            seconds=_sfm_seconds,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="silverm_fastmove_guard",
            misfire_grace_time=5,
            max_instances=1,
        )
        log.info(
            "[scheduler] SILVERM fast-move guard: every %d sec (mode=%s, "
            "5m=±₹%.0f, 10m=±₹%.0f, 15m=±₹%.0f, residual=%.1fkg, max_lots=%d, "
            "cooldown=%dm, max_fires/day=%d, enabled=%s)",
            _sfm_seconds,
            settings.SILVERM_FASTMOVE_MODE,
            settings.SILVERM_FASTMOVE_5MIN_INR,
            settings.SILVERM_FASTMOVE_10MIN_INR,
            settings.SILVERM_FASTMOVE_15MIN_INR,
            settings.SILVERM_FASTMOVE_RESIDUAL_KG,
            settings.SILVERM_FASTMOVE_MAX_LOTS,
            settings.SILVERM_FASTMOVE_COOLDOWN_MIN,
            settings.SILVERM_FASTMOVE_MAX_FIRES_PER_DAY,
            settings.SILVERM_FASTMOVE_ENABLED,
        )

        # GOLDM fast-move guard — 10-sec catastrophic-move circuit-breaker.
        # Independent of the 1-min goldm hedge. Uses IntervalTrigger (not cron)
        # since sub-minute cadence is awkward with cron. Poll seconds are
        # env-configurable but not live-tunable (would require re-registering
        # the job; not worth the plumbing for a rarely-changed knob).
        from app.goldm_fastmove_guard import run_goldm_fastmove_guard_job
        _fastmove_seconds = int(getattr(settings, "GOLDM_FASTMOVE_POLL_SECONDS", 10))
        scheduler.add_job(
            run_goldm_fastmove_guard_job,
            trigger="interval",
            seconds=_fastmove_seconds,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="goldm_fastmove_guard",
            misfire_grace_time=5,
            max_instances=1,
        )
        log.info(
            "[scheduler] GOLDM fast-move guard: every %d sec (mode=%s, "
            "5m=±₹%.0f, 10m=±₹%.0f, 15m=±₹%.0f, hard=₹%.0f/%dmin, enabled=%s "
            "— retunable at /control)",
            _fastmove_seconds,
            settings.GOLDM_FASTMOVE_MODE,
            settings.GOLDM_FASTMOVE_5MIN_INR,
            settings.GOLDM_FASTMOVE_10MIN_INR,
            settings.GOLDM_FASTMOVE_15MIN_INR,
            settings.GOLDM_FASTMOVE_HARD_INR,
            settings.GOLDM_FASTMOVE_HARD_LOOKBACK_MIN,
            settings.GOLDM_FASTMOVE_ENABLED,
        )

        # CRUDEOILM F-move-triggered SELL-options delta hedge. Separate from
        # the band-based ng_delta_hedge dispatcher — this one wakes every minute
        # and only acts when front-month FUT has moved trigger from the last
        # hedge fill AND |δ| is growing. second=25 keeps it clear of the other
        # 1-min crons (hedge :05, EMA :15, paper :20, partial :35, BNF :40,
        # defense :50). Guarded by state.is_crudeoilm_fmove_hedge_enabled so it
        # is a cheap no-op when off; live-toggleable at /control.
        from app.crudeoilm_fmove_hedge import run_crudeoilm_fmove_hedge_job
        scheduler.add_job(
            run_crudeoilm_fmove_hedge_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["crudeoilm_fmove_hedge"][0],
            second=CRON_SLOTS["crudeoilm_fmove_hedge"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="crudeoilm_fmove_hedge",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] CRUDEOILM fmove-hedge cron: every 1 min IST, Mon-Fri 09-23 "
            "(trigger=±₹%.0f F move, min_δ=%.0f, cap=%d/tick, "
            "cooldown=%dm, daily_cap=%d, enabled=%s — .env defaults, retunable at /control)",
            settings.CRUDEOILM_FMOVE_HEDGE_TRIGGER_INR,
            settings.CRUDEOILM_FMOVE_HEDGE_MIN_DELTA_UNITS,
            settings.CRUDEOILM_FMOVE_HEDGE_MAX_LOTS_PER_TICK,
            settings.CRUDEOILM_FMOVE_HEDGE_COOLDOWN_MIN,
            settings.CRUDEOILM_FMOVE_HEDGE_MAX_HEDGES_PER_DAY,
            settings.CRUDEOILM_FMOVE_HEDGE_ENABLED,
        )

        # NATURALGAS F-move-triggered SELL-options delta hedge — NG's SECOND
        # trigger, alongside the band engine on the delta_hedge dispatcher.
        # They share no state, so enabling both hedges the same book twice on
        # different clocks; the /control cards say so. second=55 is the last
        # free slot among the 1-min crons (hedge :05, EMA :15, paper :20,
        # crude fmove :25, SILVERM :30, partial :35, BNF :40, GOLDM :45,
        # defense :50). Guarded by state.is_ng_fmove_hedge_enabled so it is a
        # cheap no-op when off; live-toggleable at /control.
        from app.ng_fmove_hedge import run_ng_fmove_hedge_job
        scheduler.add_job(
            run_ng_fmove_hedge_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["ng_fmove_hedge"][0],
            second=CRON_SLOTS["ng_fmove_hedge"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="ng_fmove_hedge",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] NATURALGAS fmove-hedge cron: every 1 min IST, Mon-Fri 09-23 "
            "(trigger=±₹%.2f/mmBtu F move, min_δ=%.0f, cap=%d/tick, "
            "cooldown=%dm, daily_cap=%d, enabled=%s — .env defaults, retunable at /control)",
            settings.NG_FMOVE_HEDGE_TRIGGER_INR,
            settings.NG_FMOVE_HEDGE_MIN_DELTA_UNITS,
            settings.NG_FMOVE_HEDGE_MAX_LOTS_PER_TICK,
            settings.NG_FMOVE_HEDGE_COOLDOWN_MIN,
            settings.NG_FMOVE_HEDGE_MAX_HEDGES_PER_DAY,
            settings.NG_FMOVE_HEDGE_ENABLED,
        )

        # SILVERM F-move-triggered BUY-wing delta hedge. Wakes every minute,
        # only acts when front-month FUT has moved ±SILVERM_HEDGE_TRIGGER_INR
        # from the last hedge fill. Buys OTM CE/PE wings (never futures — 5-kg
        # granularity is too coarse for silver at ₹2L+/kg). second=30 keeps it
        # clear of the other 1-min crons (hedge :05, EMA :15, paper :20, fmove
        # :25, partial :35, BNF :40, GOLDM :45, defense :50). Guarded by
        # state.is_silverm_hedge_enabled so it is a cheap no-op when off;
        # live-toggleable at /control.
        from app.silverm_delta_hedge import run_silverm_hedge_job
        scheduler.add_job(
            run_silverm_hedge_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute=CRON_SLOTS["silverm_hedge"][0],
            second=CRON_SLOTS["silverm_hedge"][1],
            kwargs={"settings": settings, "session_factory": session_factory},
            id="silverm_hedge",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] SILVERM hedge cron: every 1 min IST, Mon-Fri 09-23 "
            "(trigger=±₹%.0f/kg F move, max_residual=%.2fkg, cap=%d lots/step, "
            "cooldown=%dm, daily_cap=%d, enabled=%s — .env defaults, retunable at /control)",
            settings.SILVERM_HEDGE_TRIGGER_INR,
            settings.SILVERM_HEDGE_MAX_RESIDUAL_KG,
            settings.SILVERM_HEDGE_MAX_LOTS_PER_STEP,
            settings.SILVERM_HEDGE_COOLDOWN_MIN,
            settings.SILVERM_HEDGE_MAX_HEDGES_PER_DAY,
            settings.SILVERM_HEDGE_ENABLED,
        )

        # SILVERM EXPIRY-DAY ladder — companion to silverm_hedge which no-ops
        # when T ≤ 24h. This SELLs 1 lot new-ATM opposite-side per ±TRIGGER
        # move. Hard-gated to a single SILVERM_LADDER_ACTIVE_DATE (empty =
        # never fires) so it cannot silently re-arm on future expiries.
        # second=3 keeps it clear of all round-5 cron slots (5..55).
        from app.silverm_expiry_ladder import run_silverm_ladder_job
        scheduler.add_job(
            run_silverm_ladder_job,
            trigger="cron",
            day_of_week="mon-fri",
            hour="9-23",
            minute="*",
            second=3,
            kwargs={"settings": settings, "session_factory": session_factory},
            id="silverm_ladder",
            misfire_grace_time=30,
            max_instances=1,
        )
        log.info(
            "[scheduler] SILVERM ladder cron: every 1 min IST, Mon-Fri 09-23 "
            "(trigger=±₹%.0f/kg, min_premium=₹%.0f, skew_cap=%.1fkg, "
            "cooldown=%dm, daily_cap=%d, active_date=%r, enabled=%s)",
            settings.SILVERM_LADDER_TRIGGER_INR,
            settings.SILVERM_LADDER_MIN_PREMIUM_PER_KG,
            settings.SILVERM_LADDER_SKIP_IF_BOOK_DELTA_KG,
            settings.SILVERM_LADDER_COOLDOWN_MIN,
            settings.SILVERM_LADDER_MAX_HEDGES_PER_DAY,
            settings.SILVERM_LADDER_ACTIVE_DATE,
            settings.SILVERM_LADDER_ENABLED,
        )

    # Aegis Phase 1 replay check: ledger snapshot + fills vs kite.positions().
    # Read-only (orders()/positions(), no quotes); no-ops when LEDGER_ENABLED=false.
    from app.ledger import run_reconcile_job
    _lr_min, _lr_sec = CRON_SLOTS["ledger_reconcile"]
    scheduler.add_job(
        run_reconcile_job,
        trigger="cron",
        day_of_week="mon-fri",
        hour="9-23",
        minute=_lr_min,
        second=_lr_sec,
        kwargs={"settings": settings},
        id="ledger_reconcile",
        misfire_grace_time=120,
        max_instances=1,
        coalesce=True,
    )

    # Registered unconditionally so the /control switch can arm the straddle
    # without a restart: the timer wakes, run_scheduled_straddle re-reads
    # state.is_scheduled_straddle_enabled and returns immediately when off.
    # The squareoff must register either way — it is what closes a straddle
    # opened while the switch was on, and it no-ops when nothing is open.
    if session_factory is not None:
        from app.scheduled_straddle import run_scheduled_straddle, squareoff_scheduled_straddles

        ng_h, ng_m = _parse_hhmm(settings.NG_STRADDLE_TIME)
        ng_timer = _PreciseTimer(
            "NATURALGAS_straddle", ng_h, ng_m,
            run_scheduled_straddle,
            underlying="NATURALGAS",
            exchange="MCX",
            qty=settings.NG_STRADDLE_QTY,
            settings=settings,
            session_factory=session_factory,
            adx_threshold=settings.NG_STRADDLE_ADX_THRESHOLD,
        )
        ng_timer.start()
        _precise_timers.append(ng_timer)
        log.info(
            "[scheduler] NATURALGAS straddle (PreciseTimer) at %s IST (%d lots, ADX<%s gate, "
            "enabled=%s — .env default, live-controllable at /control)",
            settings.NG_STRADDLE_TIME,
            settings.NG_STRADDLE_QTY,
            settings.NG_STRADDLE_ADX_THRESHOLD,
            settings.SCHEDULED_STRADDLE_ENABLED,
        )

        sq_h, sq_m = _parse_hhmm(settings.STRADDLE_SQUAREOFF_TIME)
        scheduler.add_job(
            squareoff_scheduled_straddles,
            trigger="cron",
            day_of_week="mon-fri",
            hour=sq_h,
            minute=sq_m,
            kwargs={
                "settings"       : settings,
                "session_factory": session_factory,
            },
            id="sched_straddle_squareoff",
            misfire_grace_time=120,
        )
        log.info(
            "[scheduler] scheduled straddle squareoff at %s IST",
            settings.STRADDLE_SQUAREOFF_TIME,
        )

    return scheduler
