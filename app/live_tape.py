"""Live futures tape for /control and /payoff (read-only, plus Telegram price alerts).

Folds the WebSocket ticks the OrderWatcher already receives into a latest-quote
cache per scrip, so the browser can show the futures at a 1-s cadence without
spending any REST quota (CLAUDE.md rule 5). The only REST call is a one-off
`kite.quote()` seed for tokens that have never ticked (container restart on a
weekend / after hours), at most once per `_SEED_TTL`.

Which future: the one the scrip's nearest options settle into
(`strikes.pricing_future`, rule 15) — the same F the hedges use — plus the next
month for the roll basis. Index scrips also carry their spot index, which is
what NFO options are priced off.

Tokens are *pinned* on the watcher, so trailing SL unsubscribing a closed
futures trade on the same contract can't silently freeze the tape.

Price alerts are one-shot: crossing the level fires one Telegram and disarms.
They live in their own file (`data/price_alerts.json`), not state_overrides —
they aren't .env overrides.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Callable, Optional

from app.config import IST

log = logging.getLogger(__name__)

_PREFIX = "[tape]"

SCRIPS: tuple[str, ...] = ("NATURALGAS", "CRUDEOILM", "GOLDM", "SILVERM", "NIFTY", "BANKNIFTY")
LABELS: dict[str, str] = {
    "NATURALGAS": "Natural Gas", "CRUDEOILM": "Crude Mini", "GOLDM": "Gold Mini",
    "SILVERM": "Silver Mini", "NIFTY": "Nifty", "BANKNIFTY": "Bank Nifty",
}
INDEX_SPOT: dict[str, tuple[str, int]] = {
    # (tradingsymbol, well-known token — fallback when the Instrument row is missing)
    "NIFTY": ("NIFTY 50", 256265),
    "BANKNIFTY": ("NIFTY BANK", 260105),
}

_RESOLVE_TTL = 15 * 60.0      # re-resolve contracts (DB only) at most this often
_SEED_TTL = 5 * 60.0          # one REST seed per this window, only for never-ticked tokens
_ALERTS_PATH_DEFAULT = "data/price_alerts.json"
_FIRED_KEEP = 20
_BG_INTERVAL = 300.0         # background re-resolve cadence
_RETRY_UNRESOLVED = 30.0     # retry sooner while a scrip has no future (instrument refresh mid-run)
_HIST_SECONDS = 300           # 1-s samples kept per future for the sparklines


def exchange_of(scrip: str) -> str:
    return "NFO" if scrip in INDEX_SPOT else "MCX"


def market_open(exchange: str, now: datetime) -> bool:
    """Coarse session window — weekday hours only; holidays read as 'stale'."""
    now = now.astimezone(IST)
    if now.weekday() >= 5:
        return False
    t = now.time()
    if exchange == "MCX":
        return dtime(9, 0) <= t <= dtime(23, 55)
    return dtime(9, 15) <= t <= dtime(15, 30)


@dataclass
class Quote:
    ltp: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    close: Optional[float] = None     # previous session close
    vwap: Optional[float] = None      # exchange average traded price
    volume: Optional[int] = None
    oi: Optional[float] = None
    at: Optional[float] = None        # wall-clock epoch of the last update
    seeded: bool = False              # value came from the REST seed, not a tick

    def as_dict(self, now: float) -> dict:
        return {
            "ltp": self.ltp, "bid": self.bid, "ask": self.ask,
            "open": self.open, "high": self.high, "low": self.low,
            "close": self.close, "vwap": self.vwap, "volume": self.volume,
            "oi": self.oi,
            "age": round(now - self.at, 1) if self.at else None,
            "seeded": self.seeded,
        }


@dataclass
class _Contract:
    symbol: str
    token: int
    exchange: str
    expiry: Optional[date] = None


@dataclass
class _Scrip:
    name: str
    fut: Optional[_Contract] = None
    nxt: Optional[_Contract] = None
    spot: Optional[_Contract] = None
    opt_expiry: Optional[date] = None
    tick_size: float = 0.05


@dataclass
class Alert:
    id: str
    scrip: str
    level: float
    direction: str                    # "above" | "below" — set from the price at creation
    created_at: str
    note: str = ""
    fired_at: Optional[str] = None
    fired_price: Optional[float] = None


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def apply_tick(q: Quote, tick: dict, at: float) -> None:
    """Fold one KiteTicker tick (quote/full mode, or an index tick) into `q`."""
    ltp = _f(tick.get("last_price"))
    if ltp is not None and ltp > 0:
        q.ltp = ltp
    ohlc = tick.get("ohlc") or {}
    for k in ("open", "high", "low", "close"):
        v = _f(ohlc.get(k))
        if v is not None and v > 0:
            setattr(q, k, v)
    v = _f(tick.get("average_traded_price") or tick.get("average_price"))
    if v:
        q.vwap = v
    vol = tick.get("volume_traded", tick.get("volume"))
    if vol is not None:
        try:
            q.volume = int(vol)
        except (TypeError, ValueError):
            pass
    oi = _f(tick.get("oi"))
    if oi:
        q.oi = oi
    depth = tick.get("depth") or {}
    buys, sells = depth.get("buy") or [], depth.get("sell") or []
    bid = _f(buys[0].get("price")) if buys else None
    ask = _f(sells[0].get("price")) if sells else None
    # Kite pads an empty side with price 0 — treat that as "no quote".
    q.bid = bid if bid else None
    q.ask = ask if ask else None
    q.at = at
    q.seeded = False


class LiveTape:
    def __init__(
        self,
        session_factory: Callable[[], Any],
        settings_fn: Callable[[], Any],
        subscribe_fn: Optional[Callable[[list[int]], None]] = None,
        kite_fn: Optional[Callable[[], Any]] = None,
        notify_fn: Optional[Callable[[str], None]] = None,
        alerts_path: str = _ALERTS_PATH_DEFAULT,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._session_factory = session_factory
        self._settings_fn = settings_fn
        self._subscribe_fn = subscribe_fn
        self._kite_fn = kite_fn
        self._notify_fn = notify_fn
        self._alerts_path = alerts_path
        self._clock = clock
        self._lock = threading.RLock()
        self._scrips: dict[str, _Scrip] = {s: _Scrip(s) for s in SCRIPS}
        self._quotes: dict[int, Quote] = {}
        self._hist: dict[int, deque] = {}
        self._subscribed: set[int] = set()
        self._resolved_at = float("-inf")
        self._seeded_at = float("-inf")
        self._alerts: list[Alert] = self._load_alerts()
        self._fired: list[dict] = []
        self._ticks = 0
        self._bg_started = False

    # ── wiring ────────────────────────────────────────────────────────────────

    def set_subscribe_fn(self, fn: Callable[[list[int]], None]) -> None:
        self._subscribe_fn = fn
        with self._lock:
            self._subscribed.clear()     # re-subscribe everything on next refresh
            self._resolved_at = float("-inf")

    def start_background(self, interval_s: float = _BG_INTERVAL) -> None:
        """Daemon loop: keeps contracts current across rolls and the instrument
        refresh, so alerts work with no browser open. DB-only except the seed."""
        if self._bg_started:
            return
        self._bg_started = True

        def _loop() -> None:
            while True:
                try:
                    self.refresh()
                except Exception:
                    log.exception("%s background refresh failed", _PREFIX)
                time.sleep(interval_s)

        threading.Thread(target=_loop, name="tape-refresh", daemon=True).start()

    # ── contract resolution (DB only) ─────────────────────────────────────────

    def refresh(self, force: bool = False) -> None:
        """Resolve each scrip's contracts; subscribe new tokens; seed cold ones.
        Cheap when fresh — call it from any request path."""
        now = self._clock()
        if not force and now - self._resolved_at < _RESOLVE_TTL:
            self._maybe_seed()
            return
        self._resolved_at = now
        try:
            with self._session_factory() as session:
                resolved = {s: self._resolve_one(session, s) for s in SCRIPS}
        except Exception:
            log.exception("%s contract resolution failed", _PREFIX)
            return
        if any(sc.fut is None for sc in resolved.values()):
            self._resolved_at = now - _RESOLVE_TTL + _RETRY_UNRESOLVED
        new_tokens: list[int] = []
        with self._lock:
            for name, sc in resolved.items():
                self._scrips[name] = sc
                for c in (sc.fut, sc.nxt, sc.spot):
                    if c is None:
                        continue
                    self._quotes.setdefault(c.token, Quote())
                    if c.token not in self._subscribed:
                        new_tokens.append(c.token)
        if new_tokens and self._subscribe_fn is not None:
            try:
                self._subscribe_fn(new_tokens)
                with self._lock:
                    self._subscribed.update(new_tokens)
                log.info("%s subscribed %d token(s)", _PREFIX, len(new_tokens))
            except Exception:
                log.exception("%s subscribe failed", _PREFIX)
        self._maybe_seed()

    def _resolve_one(self, session: Any, name: str) -> _Scrip:
        from app.commodity_agents.strikes import nearest_option_expiry, pricing_future
        from app.storage import Instrument

        today = datetime.now(IST).date()
        exch = exchange_of(name)
        sc = _Scrip(name)
        sc.opt_expiry = nearest_option_expiry(session, name, today)
        fut = pricing_future(session, name, today, sc.opt_expiry)
        if fut is not None:
            sc.fut = _Contract(fut.tradingsymbol, int(fut.instrument_token), exch, fut.expiry)
            sc.tick_size = float(fut.tick_size or 0.05)
            nxt = (
                session.query(Instrument)
                .filter(Instrument.name == name, Instrument.instrument_type == "FUT",
                        Instrument.exchange == exch, Instrument.expiry > fut.expiry)
                .order_by(Instrument.expiry.asc())
                .first()
            )
            if nxt is not None:
                sc.nxt = _Contract(nxt.tradingsymbol, int(nxt.instrument_token), exch, nxt.expiry)
        if name in INDEX_SPOT:
            sym, fallback = INDEX_SPOT[name]
            row = session.query(Instrument).filter_by(tradingsymbol=sym, exchange="NSE").first()
            sc.spot = _Contract(sym, int(row.instrument_token) if row else fallback, "NSE")
        return sc

    def _maybe_seed(self) -> None:
        """One REST quote for tokens that have no data yet (no ticks after a
        restart outside hours). Never repeats inside _SEED_TTL."""
        now = self._clock()
        if self._kite_fn is None or now - self._seeded_at < _SEED_TTL:
            return
        with self._lock:
            cold = [
                c for sc in self._scrips.values() for c in (sc.fut, sc.nxt, sc.spot)
                if c is not None and (self._quotes.get(c.token) or Quote()).ltp is None
            ]
        if not cold:
            return
        self._seeded_at = now
        try:
            from app.orders import throttled_quote_call
            kite = self._kite_fn()
            keys = [f"{c.exchange}:{c.symbol}" for c in cold]
            data = throttled_quote_call(kite.quote, keys)
        except Exception as exc:
            log.info("%s seed quote unavailable: %s", _PREFIX, exc)
            return
        with self._lock:
            for c, key in zip(cold, keys):
                d = (data or {}).get(key)
                if not d:
                    continue
                q = self._quotes.setdefault(c.token, Quote())
                if q.ltp is not None:
                    continue      # a real tick landed meanwhile
                apply_tick(q, d, now)
                ts = d.get("last_trade_time") or d.get("timestamp")
                if isinstance(ts, datetime):
                    tsz = ts if ts.tzinfo else ts.replace(tzinfo=IST)
                    q.at = tsz.timestamp()
                q.seeded = True

    # ── hot path (WebSocket thread) ──────────────────────────────────────────

    def on_ticks(self, ticks: list[dict]) -> None:
        """Never raises; never does I/O on this thread."""
        try:
            self._on_ticks(ticks)
        except Exception:
            log.exception("%s tick handling failed", _PREFIX)

    def _on_ticks(self, ticks: list[dict]) -> None:
        if not ticks:
            return
        now = self._clock()
        fire: list[tuple[Alert, float]] = []
        with self._lock:
            if not self._quotes:
                return
            touched: set[int] = set()
            for t in ticks:
                tok = t.get("instrument_token")
                q = self._quotes.get(tok)
                if q is None:
                    continue
                apply_tick(q, t, now)
                touched.add(tok)
            if not touched:
                return
            self._ticks += 1
            for tok in touched:
                px = self._quotes[tok].ltp
                if px is None:
                    continue
                h = self._hist.setdefault(tok, deque(maxlen=_HIST_SECONDS))
                sec = int(now)
                if h and h[-1][0] == sec:
                    h[-1] = (sec, px)
                else:
                    h.append((sec, px))
            if any(a.fired_at is None for a in self._alerts):
                for sc in self._scrips.values():
                    if sc.fut is None or sc.fut.token not in touched:
                        continue
                    px = self._quotes[sc.fut.token].ltp
                    if px is None:
                        continue
                    for a in self._alerts:
                        if a.fired_at is not None or a.scrip != sc.name:
                            continue
                        if (a.direction == "above" and px >= a.level) or \
                           (a.direction == "below" and px <= a.level):
                            a.fired_at = datetime.now(IST).isoformat(timespec="seconds")
                            a.fired_price = px
                            fire.append((a, px))
        if fire:
            # Persist + Telegram off the WebSocket thread.
            threading.Thread(target=self._dispatch_fired, args=(fire,), daemon=True).start()

    def _dispatch_fired(self, fired: list[tuple[Alert, float]]) -> None:
        with self._lock:
            for a, px in fired:
                self._fired.append({"id": a.id, "scrip": a.scrip, "level": a.level,
                                    "direction": a.direction, "price": px,
                                    "at": a.fired_at})
            self._fired = self._fired[-_FIRED_KEEP:]
        self._save_alerts()
        for a, px in fired:
            sym = self._scrips[a.scrip].fut.symbol if self._scrips[a.scrip].fut else a.scrip
            arrow = "▲" if a.direction == "above" else "▼"
            text = (f"🔔 <b>{LABELS.get(a.scrip, a.scrip)}</b> {arrow} {a.level:g}\n"
                    f"{sym} traded {px:g}" + (f"\n{a.note}" if a.note else ""))
            log.warning("%s ALERT %s %s %g @ %g", _PREFIX, a.scrip, a.direction, a.level, px)
            if self._notify_fn is not None:
                try:
                    self._notify_fn(text)
                except Exception:
                    log.exception("%s alert notify failed", _PREFIX)

    # ── reads ─────────────────────────────────────────────────────────────────

    def snapshot(self) -> dict:
        """Per-scrip latest quotes; cheap enough to call every second."""
        now = self._clock()
        nowdt = datetime.now(IST)
        out: dict[str, Any] = {}
        with self._lock:
            for name in SCRIPS:
                sc = self._scrips[name]
                exch = exchange_of(name)
                row: dict[str, Any] = {"exchange": exch, "open": market_open(exch, nowdt)}
                for key, c in (("fut", sc.fut), ("next", sc.nxt), ("spot", sc.spot)):
                    if c is None:
                        continue
                    q = self._quotes.get(c.token) or Quote()
                    row[key] = {"symbol": c.symbol, **q.as_dict(now)}
                out[name] = row
            fired = list(self._fired)
        return {"t": now, "scrips": out, "fired": fired}

    def history(self) -> dict[str, list]:
        """Last few minutes of 1-s futures prices per scrip, [[epoch, px], ...]."""
        with self._lock:
            return {
                n: [list(x) for x in self._hist.get(sc.fut.token, ())]
                for n, sc in self._scrips.items() if sc.fut is not None
            }

    def contracts(self) -> dict[str, dict]:
        with self._lock:
            return {
                n: {
                    "fut": sc.fut.symbol if sc.fut else None,
                    "fut_expiry": sc.fut.expiry.isoformat() if sc.fut and sc.fut.expiry else None,
                    "next": sc.nxt.symbol if sc.nxt else None,
                    "next_expiry": sc.nxt.expiry.isoformat() if sc.nxt and sc.nxt.expiry else None,
                    "spot": sc.spot.symbol if sc.spot else None,
                    "opt_expiry": sc.opt_expiry.isoformat() if sc.opt_expiry else None,
                    "tick_size": sc.tick_size,
                }
                for n, sc in self._scrips.items()
            }

    def fut_price(self, scrip: str) -> Optional[float]:
        with self._lock:
            sc = self._scrips.get(scrip)
            if sc is None or sc.fut is None:
                return None
            return (self._quotes.get(sc.fut.token) or Quote()).ltp

    # ── alerts ────────────────────────────────────────────────────────────────

    def alerts(self) -> list[dict]:
        with self._lock:
            return [a.__dict__.copy() for a in self._alerts]

    def add_alert(self, scrip: str, level: float, note: str = "") -> dict:
        scrip = scrip.upper()
        if scrip not in SCRIPS:
            raise ValueError(f"unknown scrip {scrip}")
        if not (level > 0):
            raise ValueError("level must be positive")
        px = self.fut_price(scrip)
        if px is None:
            raise ValueError("no live price yet — can't tell which side the level is on")
        if level == px:
            raise ValueError("level equals the current price")
        a = Alert(
            id=uuid.uuid4().hex[:10], scrip=scrip, level=float(level),
            direction="above" if level > px else "below",
            created_at=datetime.now(IST).isoformat(timespec="seconds"),
            note=note[:120],
        )
        with self._lock:
            self._alerts.append(a)
            # Fired alerts are history; keep the file bounded.
            live = [x for x in self._alerts if x.fired_at is None]
            done = [x for x in self._alerts if x.fired_at is not None][-30:]
            self._alerts = done + live
        self._save_alerts()
        return a.__dict__.copy()

    def remove_alert(self, alert_id: str) -> bool:
        with self._lock:
            n = len(self._alerts)
            self._alerts = [a for a in self._alerts if a.id != alert_id]
            changed = len(self._alerts) != n
        if changed:
            self._save_alerts()
        return changed

    def _load_alerts(self) -> list[Alert]:
        try:
            with open(self._alerts_path) as f:
                raw = json.load(f)
            return [Alert(**r) for r in raw if isinstance(r, dict)]
        except FileNotFoundError:
            return []
        except Exception:
            log.exception("%s could not read %s", _PREFIX, self._alerts_path)
            return []

    def _save_alerts(self) -> None:
        with self._lock:
            rows = [a.__dict__.copy() for a in self._alerts]
        tmp = self._alerts_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._alerts_path) or ".", exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(rows, f, indent=2)
            os.replace(tmp, self._alerts_path)
        except Exception:
            log.exception("%s could not write %s", _PREFIX, self._alerts_path)


# ── slow-moving context for the tiles (polled every ~30 s, not per tick) ─────

_ENGINE_FLAGS: dict[str, tuple[tuple[str, str, str], ...]] = {
    # scrip -> ((label, state getter, Settings env attr), ...)
    "NATURALGAS": (("band", "is_ng_hedge_enabled", "NG_DELTA_HEDGE_ENABLED"),
                   ("fmove", "is_ng_fmove_hedge_enabled", "NG_FMOVE_HEDGE_ENABLED")),
    "CRUDEOILM": (("band", "is_crude_hedge_enabled", "CRUDEOILM_HEDGE_ENABLED"),
                  ("fmove", "is_crudeoilm_fmove_hedge_enabled", "CRUDEOILM_FMOVE_HEDGE_ENABLED")),
    "GOLDM": (("fmove", "is_goldm_hedge_enabled", "GOLDM_HEDGE_ENABLED"),),
    "SILVERM": (("fmove", "is_silverm_hedge_enabled", "SILVERM_HEDGE_ENABLED"),),
}


def hedge_context(settings: Any, contracts: dict[str, dict]) -> dict[str, dict]:
    """Per MCX book: which engines are on, and the price-trigger engine's
    anchor ± trigger levels (from its own state file, same source tick_trigger
    reads). An anchor recorded against a different futures month is dropped —
    it would put the levels a whole basis away (rule 15)."""
    import app.state as state
    from app import hedge_tunables
    from app.tick_trigger import BOOKS

    out: dict[str, dict] = {}
    for b in BOOKS:
        flags = {}
        for label, getter, env in _ENGINE_FLAGS.get(b.name, ()):
            try:
                flags[label] = bool(getattr(state, getter)(getattr(settings, env)))
            except Exception:
                flags[label] = None
        row: dict[str, Any] = {"engines": flags,
                               "double": bool(flags.get("band") and flags.get("fmove"))}
        try:
            trig = float(hedge_tunables.all_effective(settings, b.trigger_slug)[b.trigger_key])
        except Exception:
            trig = None
        anchor = anchor_date = None
        try:
            with open(getattr(settings, b.anchor_path_attr)) as f:
                st = json.load(f)
            fut = (contracts.get(b.name) or {}).get("fut")
            if st.get("fut_symbol") in (None, fut):
                a = _f(st.get(b.anchor_key))
                anchor = a if a else None
                anchor_date = st.get("date")
        except Exception:
            pass
        if trig and anchor:
            row.update({"anchor": anchor, "anchor_date": anchor_date, "trigger": trig,
                        "up": anchor + trig, "down": anchor - trig})
        if b.band:
            try:
                fmin = float(hedge_tunables.all_effective(settings, b.trigger_slug).get("min_delta_units", 0))
            except Exception:
                fmin = 0.0
            row["fmove_min_delta"] = fmin
            band = _last_band(settings, b.name, (contracts.get(b.name) or {}).get("fut"))
            if band:
                row["band"] = band
        out[b.name] = row
    return out


def _last_band(settings: Any, name: str, fut: Optional[str]) -> Optional[dict]:
    """The band engine's most recent ± band (hedge_core writes `last_band` each
    tick). Dropped when it was computed on another futures month or > 6 h ago —
    the band scales with F, ADX and book size, so an old one misleads."""
    try:
        with open(settings.NG_HEDGE_STATE_PATH) as f:
            st = json.load(f)
        lb = (st.get(name.lower()) or {}).get("last_band")
        if not lb or (fut and lb.get("fut") not in (None, fut)):
            return None
        at = datetime.fromisoformat(lb["at"])
        if datetime.now(IST) - at > timedelta(hours=6):
            return None
        return lb
    except Exception:
        return None


def orderflow_context(session: Any, settings: Any, now: Optional[datetime] = None) -> dict[str, dict]:
    """Buy-minus-sell volume today and over the last 15 min, for recorded scrips."""
    import app.state as state
    from app.storage import OrderFlowBar

    if not state.is_orderflow_enabled(settings.ORDERFLOW_ENABLED):
        return {}
    now = (now or datetime.now(IST)).astimezone(IST)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    recent = now - timedelta(minutes=15)
    out: dict[str, dict] = {}
    for sym in state.get_orderflow_symbols(settings.ORDERFLOW_SYMBOLS):
        u = str(sym).upper()
        if u not in SCRIPS:
            continue
        rows = (
            session.query(OrderFlowBar.bucket_ts, OrderFlowBar.buy_qty, OrderFlowBar.sell_qty)
            .filter(OrderFlowBar.underlying == u, OrderFlowBar.bucket_ts >= start)
            .all()
        )
        if not rows:
            continue
        buy = sum(r[1] or 0.0 for r in rows)
        sell = sum(r[2] or 0.0 for r in rows)
        rb = rs = 0.0
        for ts, b, s in rows:
            tsz = ts if ts.tzinfo else ts.replace(tzinfo=IST)
            if tsz >= recent:
                rb += b or 0.0
                rs += s or 0.0
        out[u] = {"buy": buy, "sell": sell, "delta": buy - sell,
                  "recent_buy": rb, "recent_sell": rs, "recent_delta": rb - rs}
    return out


def atm_iv_context(session: Any, now: Optional[datetime] = None) -> dict[str, dict]:
    """Latest sampled ATM IV per scrip (commodity-agents IV sampler), ≤ 3 days old."""
    from app.commodity_agents.storage import AgentRun

    now = now or datetime.now(IST)
    cutoff = now - timedelta(days=3)
    out: dict[str, dict] = {}
    for s in SCRIPS:
        r = (
            session.query(AgentRun.atm_iv, AgentRun.started_at, AgentRun.analytics_json)
            .filter(AgentRun.commodity == s, AgentRun.atm_iv != None)  # noqa: E711
            .order_by(AgentRun.started_at.desc())
            .first()
        )
        if r is None or not r[0]:
            continue
        ts = r[1] if r[1].tzinfo else r[1].replace(tzinfo=IST)
        if ts < cutoff:
            continue
        rv = None
        try:
            v = (json.loads(r[2] or "{}").get("vrp") or {}).get("realized_vol_pct")
            rv = float(v) / 100.0 if v else None
        except (TypeError, ValueError):
            pass
        out[s] = {"iv": float(r[0]), "rv": rv, "at": ts.isoformat(timespec="minutes")}
    return out


# ── module singleton ─────────────────────────────────────────────────────────

_TAPE: Optional[LiveTape] = None


def set_tape(t: Optional[LiveTape]) -> None:
    global _TAPE
    _TAPE = t


def get_tape() -> Optional[LiveTape]:
    return _TAPE
