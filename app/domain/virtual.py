"""Analyze tab what-if (build 26) — virtual boxes and virtual option legs on graph ①. Pure, no I/O.

The admin Analyze tab draws graph ① with what-if additions (core.virtual_box / virtual_leg):
  * a VIRTUAL box — its own legs and Q (Position hedged);
  * additions to a REAL box — virtual legs on top of its real open positions, and an amount added
    to its Position hedged.
A quantity cell / the Q field shows real + virtual and stores what the typed total needs on top of
the real part (virtual_part). Virtual legs "slide" with the current time: drawn from now to their
expiry and valued as if bought / sold now — at the current ask / bid (entry_cash), the mark price
when that side of the book is empty. Their payoff at expiry joins the box's options-only profile
of the future-PnL panel (merge_profile → app.domain.hedge.combine_profiles).
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.domain.hedge import OptionLeg, combine_profiles, hedge_profile

QTY_MAX = 1e6           # BTC — a sanity bound for a typed quantity / Q
EPS = 1e-9


class VirtualInputError(ValueError):
    """A value the Analyze tab can't store — the message is shown to the admin."""


# --------------------------------------------------------------------------- inputs
def parse_box_ref(ref: str | None) -> tuple[str, int]:
    """'v:12' → ('v', 12) a virtual box (core.virtual_box.id); 's:5' → ('s', 5) a real box
    (core.strategy.id)."""
    kind, _, num = (ref or "").partition(":")
    if kind not in ("v", "s") or not num.isdigit():
        raise VirtualInputError(f"'{ref}' is not a box (v:<id> or s:<id>)")
    return kind, int(num)


def _number(raw: Any, what: str) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = raw.strip().replace(" ", "").replace(",", ".").replace("−", "-")
        if raw in ("", "+", "-"):
            return None
    try:
        x = float(raw)
    except (TypeError, ValueError):
        raise VirtualInputError(f"{what}: '{raw}' is not a number") from None
    if not math.isfinite(x) or abs(x) > QTY_MAX:
        raise VirtualInputError(f"{what}: out of range")
    return x


def clean_total(raw: Any, step: float | None) -> float:
    """A quantity cell: signed coin amount (+ bought, − sold), empty = 0; a multiple of `step`
    (the exchange's lot in coin, e.g. 0.01 BTC = 1 contract) when known."""
    x = _number(raw, "Quantity") or 0.0
    if step and not on_step(x, step):
        raise VirtualInputError(f"Quantity must be a multiple of {step:g}")
    return round(x, 10)


def clean_q_total(raw: Any) -> float | None:
    """The Q field: real + virtual Position hedged, ≥ 0; empty = not set (None)."""
    x = _number(raw, "Position hedged")
    if x is not None and x < 0:
        raise VirtualInputError("Position hedged must be ≥ 0")
    return None if x is None else round(x, 10)


def on_step(x: float, step: float) -> bool:
    n = x / step
    return abs(n - round(n)) < 1e-6


def virtual_part(total: float, real: float) -> float:
    """What a cell / the Q field stores on top of the real part (0 = nothing virtual)."""
    v = round(total - real, 10)
    return 0.0 if abs(v) < EPS else v


def q_total(real_q: float | None, add: float | None) -> float | None:
    """A box's Q in the what-if: real Position hedged + the virtual addition (None = not set)."""
    if real_q is None and not add:
        return None
    return round((real_q or 0.0) + (add or 0.0), 10)


# --------------------------------------------------------------------------- valuing virtual legs
def entry_cash(qty: float, bid: float | None, ask: float | None,
               mark: float | None) -> tuple[float | None, str | None]:
    """Premium of a virtual leg opened now, in coin: + received (sold at the bid) / − paid
    (bought at the ask); the mark price when that side of the book is empty; (None, None) without
    any price. Fees are not counted (the account's fee rate is not known here)."""
    px, src = (ask, "ask") if qty > 0 else (bid, "bid")
    if px is None:
        px, src = mark, "mark"
    if px is None:
        return None, None
    return (-qty * px if qty > 0 else abs(qty) * px), src


def merge_profile(real: dict | None, legs: list[OptionLeg], s0: float) -> dict:
    """A box's options-only profile (hedge_profile with Q = 0) with its virtual legs added."""
    virt = hedge_profile(legs, 0.0, s0)
    if real is None:
        return virt
    both = combine_profiles([real, virt], 0.0, s0)
    return {"points": both["points"], "slope_below": both["slope_below"],
            "slope_above": both["slope_above"]}


def split_add(split: dict | None, legs: list[OptionLeg]) -> dict | None:
    """graph ①'s box split (calls / puts × long / short, coin) with virtual legs added; a key
    that is unknown (None) stays unknown."""
    out = dict(split) if split else {"call_long": 0.0, "call_short": 0.0, "put_long": 0.0,
                                     "put_short": 0.0}
    for lg in legs:
        k = ("call" if lg.opt_type == "C" else "put") + ("_long" if lg.size > 0 else "_short")
        if out.get(k) is not None:
            out[k] = out[k] + abs(lg.size)
    return out


# --------------------------------------------------------------------------- the option chain
@dataclass
class ChainExpiry:
    expires_at: datetime
    strikes: list[float] = field(default_factory=list)
    calls: dict[float, Any] = field(default_factory=dict)      # strike → instrument
    puts: dict[float, Any] = field(default_factory=dict)


def chain_expiries(instruments: list, now: datetime) -> list[ChainExpiry]:
    """The listed expiries after `now` (tradable instruments only — state 'live' or unknown),
    ascending, each with its strikes (ascending) and the call / put instrument per strike."""
    by: dict[datetime, ChainExpiry] = {}
    for ins in instruments:
        if ins.expires_at <= now or (ins.state not in (None, "live")):
            continue
        ex = by.setdefault(ins.expires_at, ChainExpiry(ins.expires_at))
        (ex.calls if ins.opt_type == "C" else ex.puts)[ins.strike] = ins
    for ex in by.values():
        ex.strikes = sorted(set(ex.calls) | set(ex.puts))
    return [by[k] for k in sorted(by)]


def contract_coin(ins: Any, ct_coin: float | None = None) -> float | None:
    """A contract's size in coin: the app's own figure (core.contract_size, e.g. 0.01 BTC) when
    given, else OKX ctVal × ctMult (options: 1 × 0.01 — ctVal alone is NOT the coin size)."""
    if ct_coin:
        return ct_coin
    ct_val = getattr(ins, "ct_val", None)
    return ct_val * (getattr(ins, "ct_mult", None) or 1.0) if ct_val else None


def lot_coin(instruments: list, ct_coin: float | None = None) -> float | None:
    """The smallest tradable step in coin: lotSz (contracts) × a contract's size in coin
    (e.g. 1 × 0.01 BTC)."""
    for ins in instruments:
        c = contract_coin(ins, ct_coin)
        if c:
            return round(c * (ins.lot_sz or 1.0), 12)
    return ct_coin


def signed_sizes(rows: list[tuple[str, str | None, float | None]]) -> dict[str, float]:
    """(inst_id, side, size_coin) of open legs → inst_id → Σ signed size (+ long / − short)."""
    out: dict[str, float] = defaultdict(float)
    for inst, side, size in rows:
        if size is None or (side or "").lower() not in ("long", "short"):
            continue
        out[inst] += abs(float(size)) * (1 if side.lower() == "long" else -1)
    return dict(out)
