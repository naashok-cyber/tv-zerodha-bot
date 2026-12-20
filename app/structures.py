"""Structures — the read-only grouping layer over open legs.

A book is not a list of option legs. A short straddle is one position that
happens to be made of two, a defined-risk straddle is one position made of
four, and reading them as four independent rows is how a trader ends up
closing half a spread. Every surface that has shown positions so far — the
Home greeks card, the agents Desk, the orders table — has shown legs, and
left the grouping to the reader's memory.

This module does that grouping and nothing else. It performs no I/O: no quote,
no `positions()`, no session. The caller assembles `Leg` records from whatever
it already has in hand and gets back `Structure` records; that is what keeps
the Book tab from adding a single Kite call to a page that is only reading.

Grouping key is (underlying, expiry, program). Underlying and expiry because
legs on different expiries are different positions even when they share a
strike; program because two engines can be short the same expiry at the same
time — the band hedge and a scheduled straddle — and netting them into one row
would hide which one is losing.

Wings are legs the caller has flagged as bought protection (`role="wing"`).
They join their structure like any other leg but are excluded from the shape
classification: a straddle with wings is still a straddle, and calling it a
four-leg something-else every time defense fires would make the row unreadable
exactly when it matters most.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

__all__ = ["Leg", "Structure", "group", "program_of"]

CORE = "core"
WING = "wing"


def program_of(strategy_id: str | None) -> str:
    """Collapse per-trade-unique strategy_ids into the engine that placed them.

    TradingView alert templates commonly stamp {{timenow}}-style unique ids
    ("1780293014253", "2026-05-12T16:02:13Z", "BANKNIFTY-1781511000000"), and
    voice orders carry per-order uuid suffixes. Left alone, every trade would
    be its own program — which means its own structure, its own scorecard row,
    and a Book tab that never groups anything.
    """
    sid = strategy_id or "manual"
    if re.fullmatch(r"voice_[0-9a-f]{6,}", sid):
        return "voice"
    if re.fullmatch(r"straddle_[0-9a-f]{6,}", sid):
        return "voice_straddle"
    if (
        re.fullmatch(r"\d{9,}", sid)
        or re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.Z+-]+", sid)
        or re.fullmatch(r"[A-Z0-9]+-\d{9,}", sid)
    ):
        return "tv_webhook"
    return sid


@dataclass(frozen=True)
class Leg:
    """One open leg, already denominated in underlying units.

    `units` is the position size in the units P&L and delta are quoted in —
    Kite quantity times the MCX contract multiplier, never the raw quantity
    from instruments.csv (which reads 1 for every MCX option). It is always
    positive; direction lives in `side`.

    `delta` is per unit and already signed for the side, matching what
    `compute_portfolio_greeks` emits, so the structure's delta is a plain sum
    of `delta * units` and never has to re-derive which way a short points.
    """

    tradingsymbol: str
    underlying: str
    kind: str                       # CE / PE / FUT / EQ
    side: str                       # BUY / SELL
    units: int
    program: str
    expiry: date | None = None
    strike: float | None = None
    entry_price: float | None = None
    ltp: float | None = None
    pnl: float | None = None
    delta: float | None = None      # per unit, signed for the side
    sl: float | None = None
    role: str = CORE                # core | wing
    paper: bool = False

    @property
    def sign(self) -> int:
        """+1 when the leg was sold, -1 when bought — the sign of its premium."""
        return 1 if self.side == "SELL" else -1

    @property
    def premium(self) -> float | None:
        """Rupees taken in (positive) or paid out (negative) to open the leg."""
        if self.entry_price is None:
            return None
        return self.sign * self.entry_price * self.units

    @property
    def stop_room_pct(self) -> float | None:
        """How far the stop sits from the current price, as a % of that price.

        Direction-free on purpose: a short's stop is above it and a long's is
        below, and what the reader wants at a glance is the smallest number in
        the book, not which side of the price it happens to be on.
        """
        if self.sl is None or not self.ltp:
            return None
        return abs(self.sl - self.ltp) / self.ltp * 100.0


@dataclass(frozen=True)
class Structure:
    """One position, however many legs it is made of."""

    key: str
    underlying: str
    expiry: date | None
    program: str
    label: str
    legs: tuple[Leg, ...] = field(default_factory=tuple)

    @property
    def core(self) -> tuple[Leg, ...]:
        return tuple(l for l in self.legs if l.role != WING)

    @property
    def wings(self) -> tuple[Leg, ...]:
        return tuple(l for l in self.legs if l.role == WING)

    @property
    def paper(self) -> bool:
        """True only when every leg is paper.

        A structure with one live leg carries live risk, so a mixed group has
        to read as live. Mixing is not supposed to happen — modes cannot be
        flipped against an open book — but a row that quietly says PAPER over
        a real short is the one failure mode worth spending a branch on.
        """
        return bool(self.legs) and all(l.paper for l in self.legs)

    @property
    def credit(self) -> float | None:
        """Net premium at entry: positive when the structure was sold.

        Wings count. A defined-risk straddle's credit is what actually stayed
        in the account after paying for protection, which is the number the
        stop and the target are worth comparing against.
        """
        prems = [l.premium for l in self.legs]
        if any(p is None for p in prems):
            return None
        return sum(p for p in prems if p is not None)

    @property
    def mtm(self) -> float | None:
        """Combined open P&L. None only when no leg could be priced."""
        vals = [l.pnl for l in self.legs if l.pnl is not None]
        return sum(vals) if vals else None

    @property
    def delta_units(self) -> float | None:
        """Net delta in underlying units — what a hedge would have to offset."""
        vals = [l.delta * l.units for l in self.legs if l.delta is not None]
        return round(sum(vals), 1) if vals else None

    @property
    def stop_room_pct(self) -> float | None:
        """The tightest stop in the structure — the one that fires first."""
        vals = [r for r in (l.stop_room_pct for l in self.legs) if r is not None]
        return min(vals) if vals else None

    @property
    def stop_leg(self) -> str | None:
        """Which leg owns `stop_room_pct`, so the row can name it."""
        worst: tuple[float, str] | None = None
        for l in self.legs:
            r = l.stop_room_pct
            if r is not None and (worst is None or r < worst[0]):
                worst = (r, l.tradingsymbol)
        return worst[1] if worst else None

    @property
    def unprotected(self) -> tuple[Leg, ...]:
        """Short option legs carrying no stop — the book's real tail risk."""
        return tuple(l for l in self.core
                     if l.side == "SELL" and l.kind in ("CE", "PE") and l.sl is None)


def _label(core: tuple[Leg, ...], wings: tuple[Leg, ...]) -> str:
    """Name the shape from the core legs. Wings only add the risk-defined note.

    Deliberately conservative: anything that is not one of the shapes this desk
    actually trades is reported as a leg count rather than guessed at. A wrong
    name on a position is worse than no name.
    """
    opts = [l for l in core if l.kind in ("CE", "PE")]
    defined = " (wings on)" if wings else ""

    if not core:
        return "Wings only" if wings else "Empty"
    if not opts:
        kinds = {l.kind for l in core}
        if kinds == {"FUT"}:
            side = "Long" if all(l.side == "BUY" for l in core) else (
                "Short" if all(l.side == "SELL" for l in core) else "Mixed")
            return f"{side} futures"
        if kinds == {"EQ"}:
            return "Equity"
        return f"{len(core)}-leg position"

    if len(opts) == 1 and len(core) == 1:
        l = opts[0]
        return f"{'Long' if l.side == 'BUY' else 'Short'} {l.kind}{defined}"

    if len(opts) == 2 and len(core) == 2:
        ce = next((l for l in opts if l.kind == "CE"), None)
        pe = next((l for l in opts if l.kind == "PE"), None)
        if ce is not None and pe is not None and ce.side == pe.side:
            same = (ce.strike is not None and pe.strike is not None
                    and ce.strike == pe.strike)
            shape = "straddle" if same else "strangle"
            return f"{'Short' if ce.side == 'SELL' else 'Long'} {shape}{defined}"

    return f"{len(core)}-leg position{defined}"


def _key(underlying: str, expiry: date | None, program: str) -> str:
    return f"{underlying}|{expiry.isoformat() if expiry else 'none'}|{program}"


def group(legs: list[Leg]) -> list[Structure]:
    """Group legs into structures, biggest exposure first.

    Ordering is by absolute MTM so whatever is moving most sits at the top of
    the Book tab; structures nothing could be priced for sort last rather than
    being treated as flat, because "unknown" and "zero" are not the same row.
    """
    buckets: dict[str, list[Leg]] = {}
    for leg in legs:
        buckets.setdefault(_key(leg.underlying, leg.expiry, leg.program), []).append(leg)

    out: list[Structure] = []
    for key, members in buckets.items():
        core = tuple(l for l in members if l.role != WING)
        wings = tuple(l for l in members if l.role == WING)
        head = members[0]
        out.append(Structure(
            key=key,
            underlying=head.underlying,
            expiry=head.expiry,
            program=head.program,
            label=_label(core, wings),
            legs=tuple(members),
        ))

    out.sort(key=lambda s: (s.mtm is None, -abs(s.mtm or 0.0), s.underlying))
    return out
