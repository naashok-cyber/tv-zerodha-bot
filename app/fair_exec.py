"""Place option orders at the smile-fair price instead of whatever the book offers.

Flow (all user-initiated from /payoff's what-if builder):
  preview(legs)  → fair, start price, floor/cap per leg, gates, warnings, one-time token (120 s)
  start(token)   → one worker thread per basket

Pricing per leg, re-evaluated every FAIR_EXEC_REPRICE_SEC from a fresh chain
quote (latest F, latest smile, DTE ticking down):
  SELL: start at fair, step down linearly to fair × (1 − band) over MAX_REPRICES
  BUY : start at fair, step up   linearly to fair × (1 + band)
Never past the band. Prices are rounded to the tick *inside* the band (sell ↑, buy ↓).

When the reprices run out, unfilled quantity is CANCELLED — never chased at
MARKET. An unfilled *opening* order costs nothing but the missed trade.

The one place we do go to MARKET: a *paired* basket (two short legs, same lots —
a straddle/strangle) that ends up one-sided. A filled short call with no put is a
naked position, so the excess lots on the over-filled leg are bought back at
MARKET until both sides match.

Every order carries the Kite tag `fairexec`, which the OrderWatcher ignores —
otherwise a fill on a symbol the bot also holds would be booked as that
position's GTT exit and square off its straddle partner.

Safety gates: live orders need FAIR_EXEC_LIVE_ENABLED (env-only); paper mode
simulates fills against the live book; refused under emergency stop, invalid
Kite session, or outside market hours. These orders do not create Position rows
(like the hedge ladder's) — the book is read from kite.positions().
"""
from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Callable, Optional

from app.config import IST

log = logging.getLogger(__name__)

_PREFIX = "[fair_exec]"
TAG = "fairexec"
_TOKEN_TTL = 120.0
_POLL_SEC = 2.0
_KEEP_JOBS = 30
_CHAIN_N = 15


def limit_price(side: str, fair: float, band: float, step: int, steps: int,
                tick: float) -> tuple[float, float]:
    """(limit, bound) for reprice `step` of `steps`. SELL walks down from fair to
    fair×(1−band); BUY walks up to fair×(1+band). Rounded to the tick on the
    side that keeps the price inside the band."""
    frac = min(1.0, step / steps) if steps else 1.0
    t = Decimal(str(tick or 0.05))
    if side == "SELL":
        bound = fair * (1 - band)
        raw = max(fair * (1 - band * frac), bound)
        lim = (Decimal(str(raw)) / t).to_integral_value(rounding=ROUND_CEILING) * t
        b = (Decimal(str(bound)) / t).to_integral_value(rounding=ROUND_CEILING) * t
    else:
        bound = fair * (1 + band)
        raw = min(fair * (1 + band * frac), bound)
        lim = (Decimal(str(raw)) / t).to_integral_value(rounding=ROUND_FLOOR) * t
        b = (Decimal(str(bound)) / t).to_integral_value(rounding=ROUND_FLOOR) * t
    return float(lim), float(b)


@dataclass
class Leg:
    sym: str
    exchange: str
    scrip: str
    expiry: str
    kind: str                  # CE / PE
    side: str                  # BUY / SELL
    lots: int
    qty: int                   # Kite quantity: NFO units, MCX lots
    per_lot: int               # Kite quantity per lot (NFO lot size; 1 on MCX)
    tick: float
    fair: Optional[float] = None
    fair_iv: Optional[float] = None
    bound: Optional[float] = None
    price: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    order_id: Optional[str] = None
    filled: int = 0
    avg: Optional[float] = None
    status: str = "PENDING"    # PENDING / OPEN / COMPLETE / CANCELLED / FAILED / NOT_PLACED
    mods: int = 0


@dataclass
class Job:
    id: str
    created_at: str
    legs: list[Leg]
    paired: bool
    paper: bool
    band: float
    status: str = "RUNNING"    # RUNNING / FILLED / PARTIAL / NOT_FILLED / CANCELLED / FAILED
    step: int = 0
    steps: int = 0
    log: list[str] = field(default_factory=list)
    flatten: list[dict] = field(default_factory=list)
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    def note(self, msg: str) -> None:
        self.log.append(datetime.now(IST).strftime("%H:%M:%S ") + msg)
        self.log = self.log[-60:]
        log.info("%s %s %s", _PREFIX, self.id, msg)

    def as_dict(self) -> dict:
        # Not dataclasses.asdict: it deep-copies the cancel Event, whose lock can't be copied.
        return {"id": self.id, "created_at": self.created_at, "paired": self.paired,
                "paper": self.paper, "band": self.band, "status": self.status, "step": self.step,
                "steps": self.steps, "log": list(self.log), "flatten": list(self.flatten),
                "legs": [asdict(L) for L in self.legs]}


def is_paired(legs: list[dict]) -> bool:
    """Two SELL legs, one CE one PE, same lots, same expiry — a short straddle/strangle."""
    if len(legs) != 2:
        return False
    a, b = legs
    return (a["side"] == b["side"] == "SELL" and {a["kind"], b["kind"]} == {"CE", "PE"}
            and int(a["lots"]) == int(b["lots"]) and a.get("expiry") == b.get("expiry"))


class FairExecutor:
    def __init__(self, session_factory: Callable[[], Any], settings_fn: Callable[[], Any],
                 kite_fn: Callable[[], Any], notify_fn: Optional[Callable[[str], None]] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._session_factory = session_factory
        self._settings_fn = settings_fn
        self._kite_fn = kite_fn
        self._notify_fn = notify_fn
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[float, dict]] = {}
        self._jobs: dict[str, Job] = {}

    # ── fair lookup ───────────────────────────────────────────────────────────

    def _chain_rows(self, kite: Any, scrip: str, expiry: str) -> dict[str, dict]:
        from app import payoff
        with self._session_factory() as session:
            ch = payoff.chain(kite, session, self._settings_fn(), scrip, expiry, n=_CHAIN_N)
        out = {}
        for row in ch["strikes"]:
            for side in ("ce", "pe"):
                o = row.get(side)
                if o:
                    out[o["sym"]] = o
        return out

    def _fairs(self, kite: Any, legs: list[Leg]) -> dict[str, dict]:
        groups: dict[tuple[str, str], list[Leg]] = {}
        for L in legs:
            groups.setdefault((L.scrip, L.expiry), []).append(L)
        out: dict[str, dict] = {}
        for (scrip, exp), _ in groups.items():
            out.update(self._chain_rows(kite, scrip, exp))
        return out

    # ── gates ────────────────────────────────────────────────────────────────

    def gates(self, legs: list[dict]) -> dict:
        import app.state as state
        from app.live_tape import market_open
        s = self._settings_fn()
        paper = state.is_paper_mode(s.DRY_RUN)
        exchanges = {L["exchange"] for L in legs}
        now = datetime.now(IST)
        reasons = []
        if state.is_emergency_stop():
            reasons.append("emergency stop is on")
        if state.SESSION_INVALID:
            reasons.append("Kite session invalid")
        closed = [e for e in exchanges if not market_open(e, now)]
        if closed:
            reasons.append("market closed (" + ", ".join(sorted(closed)) + ")")
        if not paper and not s.FAIR_EXEC_LIVE_ENABLED:
            reasons.append("live fair-price orders are off (FAIR_EXEC_LIVE_ENABLED in .env)")
        return {"paper": paper, "live_enabled": bool(s.FAIR_EXEC_LIVE_ENABLED),
                "can_execute": not reasons, "blocked": reasons}

    # ── preview ──────────────────────────────────────────────────────────────

    def preview(self, legs_in: list[dict]) -> dict:
        from app.live_tape import SCRIPS
        from app.storage import Instrument
        s = self._settings_fn()
        band = float(s.FAIR_BAND_PCT) / 100.0
        if not legs_in:
            raise ValueError("no legs")
        legs: list[dict] = []
        with self._session_factory() as session:
            for raw in legs_in:
                sym = str(raw.get("sym") or "")
                side = str(raw.get("side") or "").upper()
                inst = session.query(Instrument).filter(
                    Instrument.tradingsymbol == sym, Instrument.exchange.in_(["MCX", "NFO"])).first()
                if inst is None or inst.instrument_type not in ("CE", "PE"):
                    raise ValueError(f"{sym}: options only (futures and unknown symbols aren't fair-priced)")
                if inst.name not in SCRIPS:
                    raise ValueError(f"{sym}: not one of the tape scrips")
                if side not in ("BUY", "SELL"):
                    raise ValueError(f"{sym}: side must be BUY or SELL")
                per_lot = int(inst.lot_size or 1) if inst.exchange == "NFO" else 1
                # `lots`, or `qty` in Kite units (what a "Close?" leg knows) — NFO qty must be whole lots.
                lots = int(raw.get("lots") or 0)
                if not lots and raw.get("qty"):
                    q = int(raw["qty"])
                    if q % per_lot:
                        raise ValueError(f"{sym}: qty {q} is not a whole number of {per_lot}-unit lots")
                    lots = q // per_lot
                if not 1 <= lots <= int(s.FAIR_EXEC_MAX_LOTS):
                    raise ValueError(f"{sym}: lots must be 1–{s.FAIR_EXEC_MAX_LOTS}")
                legs.append({"sym": sym, "exchange": inst.exchange, "scrip": inst.name,
                             "expiry": inst.expiry.isoformat(), "kind": inst.instrument_type,
                             "side": side, "lots": lots, "qty": lots * per_lot, "per_lot": per_lot,
                             "tick": float(inst.tick_size or 0.05),
                             "units": lots * (int(s.MCX_LOT_UNITS.get(inst.name, 1)) if inst.exchange == "MCX"
                                              else per_lot)})
        kite = self._kite_fn()
        tmp = [Leg(**{k: v for k, v in L.items() if k in Leg.__dataclass_fields__}) for L in legs]
        fairs = self._fairs(kite, tmp)
        today = datetime.now(IST).date().isoformat()
        rows, warnings = [], []
        for L in legs:
            o = fairs.get(L["sym"]) or {}
            fair = o.get("fair")
            row = {**L, "bid": o.get("bid"), "ask": o.get("ask"), "mid": o.get("mark"),
                   "fair": fair, "fair_iv": o.get("fair_iv"), "fair_pts": o.get("fair_pts")}
            if fair:
                start, _ = limit_price(L["side"], fair, band, 0, 1, L["tick"])
                _, bound = limit_price(L["side"], fair, band, 1, 1, L["tick"])
                row.update({"start": start, "bound": bound,
                            "value_at_fair": fair * L["units"], "value_at_bound": bound * L["units"]})
                if L["side"] == "SELL" and o.get("bid") and o["bid"] < bound:
                    warnings.append(f"{L['sym']}: best bid {o['bid']:g} is below the floor {bound:g} — fills only if buyers come up")
                if L["side"] == "BUY" and o.get("ask") and o["ask"] > bound:
                    warnings.append(f"{L['sym']}: best ask {o['ask']:g} is above the cap {bound:g} — fills only if sellers come down")
                if (o.get("fair_pts") or 0) < 3:
                    warnings.append(f"{L['sym']}: fair is from only {o.get('fair_pts') or 0} neighbouring strike(s) — treat it as rough")
            else:
                warnings.append(f"{L['sym']}: no fair value (no usable neighbouring quotes) — can't place")
            if L["side"] == "BUY" and L["expiry"] == today and L["exchange"] == "MCX":
                warnings.append(f"{L['sym']}: expiry day — Kite blocks MCX BUY-to-open (closing a short is fine)")
            rows.append(row)
        paired = is_paired(legs)
        gate = self.gates(legs)
        ok = gate["can_execute"] and all(r.get("fair") for r in rows)
        token = None
        if ok:
            token = uuid.uuid4().hex
            with self._lock:
                now = self._clock()
                self._tokens = {k: v for k, v in self._tokens.items() if now - v[0] < _TOKEN_TTL}
                self._tokens[token] = (now, {"legs": legs, "paired": paired})
        return {"legs": rows, "paired": paired, "band_pct": band * 100,
                "reprice_sec": float(s.FAIR_EXEC_REPRICE_SEC), "max_reprices": int(s.FAIR_EXEC_MAX_REPRICES),
                "warnings": warnings, **gate, "token": token}

    # ── execution ────────────────────────────────────────────────────────────

    def start(self, token: str) -> dict:
        with self._lock:
            hit = self._tokens.pop(token, None)
        if hit is None or self._clock() - hit[0] > _TOKEN_TTL:
            raise ValueError("preview expired — preview again")
        spec = hit[1]
        gate = self.gates(spec["legs"])
        if not gate["can_execute"]:
            raise ValueError("; ".join(gate["blocked"]))
        s = self._settings_fn()
        legs = [Leg(**{k: v for k, v in L.items() if k in Leg.__dataclass_fields__}) for L in spec["legs"]]
        job = Job(id=uuid.uuid4().hex[:8], created_at=datetime.now(IST).isoformat(timespec="seconds"),
                  legs=legs, paired=spec["paired"], paper=gate["paper"],
                  band=float(s.FAIR_BAND_PCT) / 100.0, steps=int(s.FAIR_EXEC_MAX_REPRICES))
        with self._lock:
            self._jobs[job.id] = job
            if len(self._jobs) > _KEEP_JOBS:
                for k in sorted(self._jobs, key=lambda k: self._jobs[k].created_at)[:-_KEEP_JOBS]:
                    if self._jobs[k].status != "RUNNING":
                        self._jobs.pop(k, None)
        job.note(("PAPER " if job.paper else "") + "started: " + ", ".join(
            f"{L.side} {L.lots}× {L.sym}" for L in legs) + (" (paired)" if job.paired else ""))
        threading.Thread(target=self._run_safe, args=(job,), name=f"fairexec-{job.id}", daemon=True).start()
        return job.as_dict()

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None or job.status != "RUNNING":
            return False
        job._cancel.set()
        job.note("cancel requested")
        return True

    def jobs(self) -> list[dict]:
        with self._lock:
            js = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return [j.as_dict() for j in js]

    def _run_safe(self, job: Job) -> None:
        try:
            self._run(job)
        except Exception as exc:
            log.exception("%s %s crashed", _PREFIX, job.id)
            job.note(f"error: {exc}")
            try:
                self._finish(job, self._kite_fn())
            except Exception:
                log.exception("%s %s cleanup failed", _PREFIX, job.id)
            job.status = "FAILED"
        self._summary(job)

    def _run(self, job: Job) -> None:
        s = self._settings_fn()
        kite = self._kite_fn()
        reprice = float(s.FAIR_EXEC_REPRICE_SEC)
        for step in range(job.steps + 1):
            job.step = step
            if job._cancel.is_set():
                break
            open_legs = [L for L in job.legs if L.status in ("PENDING", "OPEN")]
            if not open_legs:
                break
            try:
                fairs = self._fairs(kite, open_legs)
            except Exception as exc:
                job.note(f"fair refresh failed ({exc}) — keeping prices")
                fairs = {}
            for L in open_legs:
                o = fairs.get(L.sym) or {}
                if o.get("fair"):
                    L.fair, L.fair_iv = o["fair"], o.get("fair_iv")
                L.bid, L.ask = o.get("bid", L.bid), o.get("ask", L.ask)
                if not L.fair:
                    job.note(f"{L.sym}: no fair value this round")
                    continue
                lim, bound = limit_price(L.side, L.fair, job.band, step, job.steps, L.tick)
                L.bound = bound
                if job.paper:
                    self._paper_fill(job, L, lim)
                else:
                    self._place_or_modify(job, kite, L, lim)
            if job.paired and any(L.status == "FAILED" for L in job.legs):
                job.note("a paired leg failed to place — stopping")
                break
            if not job.paper:
                deadline = self._clock() + reprice
                while self._clock() < deadline and not job._cancel.is_set():
                    self._sleep(_POLL_SEC)
                    self._poll(kite, job)
                    if all(L.status not in ("PENDING", "OPEN") for L in job.legs):
                        break
            elif step < job.steps and not job._cancel.is_set():
                self._sleep(reprice)
        self._finish(job, kite)

    def _place_or_modify(self, job: Job, kite: Any, L: Leg, lim: float) -> None:
        from app.orders import backoff_call
        try:
            if L.order_id is None:
                from app import gateway
                L.order_id = str(gateway.submit(kite, dict(
                    variety="regular", exchange=L.exchange, tradingsymbol=L.sym,
                    transaction_type=L.side, quantity=L.qty, order_type="LIMIT", product="NRML",
                    price=lim, tag=TAG), source="fair_exec.place"))
                L.status, L.price = "OPEN", lim
                job.note(f"{L.side} {L.sym} ×{L.qty} LIMIT {lim:g} (fair {L.fair:.2f}, bound {L.bound:g}) → {L.order_id}")
            elif L.price is None or abs(lim - L.price) >= L.tick / 2:
                backoff_call(kite.modify_order, variety="regular", order_id=L.order_id,
                             price=lim, order_type="LIMIT")
                L.mods += 1
                job.note(f"{L.sym} → {lim:g} (fair {L.fair:.2f})")
                L.price = lim
        except Exception as exc:
            if L.order_id is None:
                L.status = "FAILED"
                job.note(f"{L.sym}: place failed — {exc}")
            else:
                job.note(f"{L.sym}: modify failed — {exc} (order stays at {L.price:g})")

    def _poll(self, kite: Any, job: Job) -> None:
        from app.orders import backoff_call
        for L in job.legs:
            if L.status != "OPEN" or not L.order_id:
                continue
            try:
                hist = backoff_call(kite.order_history, L.order_id) or []
            except Exception:
                continue
            if not hist:
                continue
            last = hist[-1]
            st = str(last.get("status") or "").upper()
            L.filled = int(last.get("filled_quantity") or 0)
            if last.get("average_price"):
                L.avg = float(last["average_price"])
            if st == "COMPLETE":
                L.status = "COMPLETE"
                job.note(f"{L.sym} filled {L.filled} @ {L.avg}")
            elif st in ("CANCELLED", "REJECTED"):
                L.status = "CANCELLED" if st == "CANCELLED" else "FAILED"
                job.note(f"{L.sym} {st.lower()}: {last.get('status_message') or ''}".strip())

    def _paper_fill(self, job: Job, L: Leg, lim: float) -> None:
        L.price, L.status = lim, "OPEN"
        if L.side == "SELL" and L.bid and L.bid >= lim:
            L.filled, L.avg, L.status = L.qty, L.bid, "COMPLETE"
        elif L.side == "BUY" and L.ask and L.ask <= lim:
            L.filled, L.avg, L.status = L.qty, L.ask, "COMPLETE"
        job.note(f"PAPER {L.sym} limit {lim:g} (bid {L.bid}, ask {L.ask})"
                 + (f" → filled @ {L.avg}" if L.status == "COMPLETE" else ""))

    def _finish(self, job: Job, kite: Any) -> None:
        from app.orders import backoff_call
        if not job.paper:
            for L in job.legs:
                if L.status == "OPEN" and L.order_id:
                    try:
                        backoff_call(kite.cancel_order, variety="regular", order_id=L.order_id)
                        job.note(f"{L.sym}: cancelled the unfilled remainder")
                    except Exception as exc:
                        job.note(f"{L.sym}: cancel failed — {exc}")
            self._sleep(1.0)
            self._poll(kite, job)          # final fill quantities after the cancel lands
            for L in job.legs:
                if L.status == "OPEN":
                    # Cancel not confirmed: the order may still be working at Kite.
                    L.status = "LEFT_OPEN"
                    job.note(f"{L.sym}: cancel not confirmed — check the Kite order book for {L.order_id}")
        else:
            for L in job.legs:
                if L.status == "OPEN":
                    L.status = "CANCELLED"
        if job.paired:
            self._flatten(job, kite)
        filled = [L.filled for L in job.legs]
        if job._cancel.is_set() and not any(filled):
            job.status = "CANCELLED"
        elif all(L.filled >= L.qty for L in job.legs):
            job.status = "FILLED"
        elif any(filled):
            job.status = "PARTIAL"
        else:
            job.status = "NOT_FILLED"
        job.note(f"done: {job.status}")

    def _flatten(self, job: Job, kite: Any) -> None:
        """Paired basket filled unevenly → buy back the excess short lots at MARKET."""
        from app.orders import backoff_call
        lots = [L.filled // L.per_lot for L in job.legs]
        matched = min(lots)
        for L, n in zip(job.legs, lots):
            excess = n - matched
            if excess <= 0:
                continue
            qty = excess * L.per_lot
            side = "BUY" if L.side == "SELL" else "SELL"
            job.note(f"one-sided fill: {L.sym} has {excess} lot(s) more than its pair — {side} {qty} at MARKET")
            if job.paper:
                job.flatten.append({"sym": L.sym, "side": side, "qty": qty, "order_id": "paper"})
                continue
            try:
                from app import gateway
                oid = gateway.submit(kite, dict(variety="regular", exchange=L.exchange,
                                     tradingsymbol=L.sym, transaction_type=side, quantity=qty,
                                     order_type="MARKET", product="NRML", market_protection=-1,
                                     tag=TAG), source="fair_exec.flatten")
                job.flatten.append({"sym": L.sym, "side": side, "qty": qty, "order_id": str(oid)})
            except Exception as exc:
                job.note(f"FLATTEN FAILED for {L.sym}: {exc} — naked {L.kind} short of {excess} lot(s); act manually")
                job.flatten.append({"sym": L.sym, "side": side, "qty": qty, "error": str(exc)})

    def _summary(self, job: Job) -> None:
        if self._notify_fn is None:
            return
        lines = [f"{'🧪 PAPER ' if job.paper else ''}⚖️ <b>Fair-price order {job.status}</b>"]
        for L in job.legs:
            lines.append(f"{L.side} {L.sym}: {L.filled}/{L.qty}" + (f" @ {L.avg:g}" if L.avg else "")
                         + (f" (fair {L.fair:.2f}, bound {L.bound:g})" if L.fair and L.bound else ""))
        for f in job.flatten:
            lines.append(f"⚠️ one-sided — {f['side']} {f['qty']} {f['sym']} at MARKET"
                         + (f" FAILED: {f['error']}" if f.get("error") else ""))
        try:
            self._notify_fn("\n".join(lines))
        except Exception:
            log.exception("%s telegram failed", _PREFIX)


_EXEC: Optional[FairExecutor] = None


def set_executor(e: Optional[FairExecutor]) -> None:
    global _EXEC
    _EXEC = e


def get_executor() -> Optional[FairExecutor]:
    return _EXEC
