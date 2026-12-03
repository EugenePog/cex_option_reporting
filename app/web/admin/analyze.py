"""Analyze tab (Ⓐ, build 26) — admin-only what-if on graph ① "Price with strategy boxes".

The page is graph ① of the Dashboard (same JS, static/pricebox.js) with what-if additions kept in
core.virtual_box / core.virtual_leg (migration 0032) — never read by the pipeline, the Dashboard,
the Box builder or the alerts worker:
  * VIRTUAL boxes (own name, colour, Q) and their virtual option legs;
  * additions to REAL boxes: virtual legs on top of the box's real open positions, and an amount
    added to its Position hedged (Q).
A quantity cell / the Q field shows real + virtual; the server stores what the typed total needs
on top of the real part (app.domain.virtual.virtual_part). Virtual legs "slide" with time: they
are drawn from NOW to their expiry and valued as if opened now (ask when bought, bid when sold,
mark when that side of the book is empty) at every redraw.

The "+" panel reads the OKX option chain on demand (app/connectors/okx/option_chain.py, public,
no key) — expiries / strikes (cached CHAIN_TTL) and quotes + index price (cached QUOTES_TTL).

Endpoints (prefix /api/admin/analyze, admin only):
  GET    /price-boxes   graph ① data (reports.price_boxes) + the virtual additions of the account
                        × underlying merged in: boxes, legs (`virtual: true`, opened = now), the
                        future-PnL profiles (hedge.boxes) and Q
  GET    /boxes         the box selector: virtual boxes + the account's real boxes, with Q
  POST   /boxes         new virtual box            PUT /boxes/{id}   rename / colour
  DELETE /boxes/{id}    delete a virtual box (its legs go with it)
  PUT    /q             a box's Q total (real + virtual)
  PUT    /legs          a quantity cell: total size (real + virtual) of one instrument in a box
  DELETE /virtual       clear a box's virtual legs (a real box: also its Q addition)
  GET    /chain         listed expiries and strikes (the "+" lines)
  GET    /quotes        one expiry: per strike call / put bid / ask / mark (coin + USD now) and the
                        box's real / virtual / total size
"""
from __future__ import annotations

import logging
import threading
import time as _time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select

from app.connectors.okx.option_chain import OkxOptionChain
from app.db.base import SessionLocal
from app.db.contract_sizes import load_contract_sizes
from app.db.models_core import AuditLog, Strategy, Subaccount, VirtualBox, VirtualLeg
from app.db.models_gold import PositionLeg as GoldLeg
from app.db.models_silver import IndexCandle as MinuteCandle
from app.domain.contracts import coin_of
from app.domain.hedge import OptionLeg, hedge_profile
from app.domain.hedge import payoff as leg_payoff
from app.domain.instruments import expires_at as expiry_moment
from app.domain.instruments import parse_inst_id
from app.domain.leg_cash import premium_left, whole_days
from app.domain.virtual import (
    VirtualInputError,
    chain_expiries,
    clean_q_total,
    clean_total,
    contract_coin,
    entry_cash,
    lot_coin,
    merge_profile,
    parse_box_ref,
    q_total,
    signed_sizes,
    split_add,
    virtual_part,
)
from app.web.deps import CurrentUser, require_admin
from app.web.reports import _subs, price_boxes

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/analyze", tags=["admin", "analyze"])

UNASSIGNED = "unassigned"
CHAIN_TTL = 300.0          # s — listed expiries / strikes
QUOTES_TTL = 15.0          # s — bid / ask / mark and the index price
_HEX_OK = set("0123456789abcdefABCDEF")


# --------------------------------------------------------------------------- OKX market (cached)
class OptionMarket:
    """Short-lived cache in front of the OKX public option chain; `factory()` makes the client
    (swapped in tests). Raises MarketUnavailable when OKX can't be reached."""

    def __init__(self, factory=OkxOptionChain) -> None:
        self.factory = factory
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[float, Any]] = {}

    def _get(self, key: tuple, ttl: float, load):
        now = _time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        with self._lock:
            hit = self._cache.get(key)
            if hit and _time.monotonic() - hit[0] < ttl:
                return hit[1]
            try:
                val = load(self.factory())
            except Exception as e:  # noqa: BLE001 — any network / API error = unavailable
                logger.warning("OKX option market %s: %s", key, e)
                raise MarketUnavailable(str(e)) from None
            self._cache[key] = (_time.monotonic(), val)
            return val

    def instruments(self, family: str):
        """(instruments, fetched_at)"""
        return self._get(("instruments", family), CHAIN_TTL,
                         lambda c: (c.instruments(family), datetime.now(UTC)))

    def quotes(self, family: str):
        """(tickers {inst: OptionQuote}, marks {inst: px}, fetched_at)"""
        return self._get(("quotes", family), QUOTES_TTL,
                         lambda c: (c.tickers(family), c.mark_prices(family),
                                    datetime.now(UTC)))

    def index(self, family: str):
        """(price, time) or None"""
        return self._get(("index", family), QUOTES_TTL, lambda c: c.index_price(family))


class MarketUnavailable(RuntimeError):
    pass


MARKET = OptionMarket()


# --------------------------------------------------------------------------- helpers
def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _num(v) -> float | None:
    return float(v) if v is not None else None


def merge_premium(p: dict | None, cash: list[tuple[float | None, float | None]], now: datetime,
                  end: datetime) -> dict:
    """build 27 — a box's premium for graph ①'s hover (`premium` of reports.price_boxes, or None
    for a virtual box) + its virtual legs, priced as if opened now (`cash` = their (coin, USD) at
    the bid sold / ask bought, None = no price): the sums add up, the box runs from min(start, now)
    to max(end, their expiry) and its per day of the days left (premium_left) is recomputed.
    `virtual_coin` / `virtual_usd` = the virtual part, for the hover; a virtual leg without a price
    counts in `n_missing`, and the USD sum is None when a priced one has no USD (no index)."""
    p = dict(p or {})
    have = [(c, u) for c, u in cash if c is not None]
    vc = sum(c for c, _ in have) if have else None
    vu = sum(u for _, u in have) if have and all(u is not None for _, u in have) else None
    rc, ru = p.get("coin"), p.get("usd")
    coin = None if rc is None and vc is None else (rc or 0.0) + (vc or 0.0)
    usd = (None if (ru is None and vu is None) or (vc is not None and vu is None)
           else (ru or 0.0) + (vu or 0.0))
    start = min(t for t in (_parse_iso(p.get("start")), now) if t is not None)
    stop = max(t for t in (_parse_iso(p.get("end")), end) if t is not None)
    days = (stop - start).total_seconds() / 86400 if stop > start else None
    n = whole_days(days) if days else None                    # build 31: ÷ whole days
    out = {**p, "coin": coin, "usd": usd, "start": start, "end": stop, "days": days,
           "per_days": n,
           "coin_per_day": coin / n if coin is not None and n else None,
           "usd_per_day": usd / n if usd is not None and n else None,
           "n_missing": (p.get("n_missing") or 0) + len(cash) - len(have),
           "virtual_coin": vc, "virtual_usd": vu, "n_virtual": len(cash)}
    out.update(premium_left(out, now))
    return {**out, "start": _iso(start), "end": _iso(stop)}


def _parse_iso(v: str | None) -> datetime | None:
    if not v:
        return None
    t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _bad(e: Exception) -> HTTPException:
    return HTTPException(422, str(e))


def _check_sub(user: CurrentUser, sub_id: int) -> None:
    if sub_id not in user.subaccount_ids:
        raise HTTPException(404, "Unknown account")


def _cex(s, sub_id: int) -> str | None:
    return s.execute(select(Subaccount.cex_code).where(Subaccount.id == sub_id)).scalar()


def _real_q(st: Strategy | None, coin: str | None) -> float | None:
    """A real box's Position hedged when it is in the underlying's coin (as graph ①)."""
    if st is None or st.hedged_qty is None or (st.hedged_ccy or "").upper() != (coin or "").upper():
        return None
    return float(st.hedged_qty)


def _real_open(s, sub_id: int, strategy_id: int, now: datetime,
               inst_ids: list[str] | None = None) -> dict[str, float]:
    """inst_id → signed open size (coin) of the real box's open, unexpired legs."""
    q = select(GoldLeg.inst_id, GoldLeg.side, GoldLeg.size_coin).where(
        GoldLeg.subaccount_id == sub_id, GoldLeg.strategy_id == strategy_id,
        GoldLeg.status == "open", GoldLeg.expires_at > now)
    if inst_ids is not None:
        q = q.where(GoldLeg.inst_id.in_(inst_ids))
    return signed_sizes([tuple(r) for r in s.execute(q)])


def _live_legs(s, box_ids: list[int], now: datetime) -> dict[int, list[VirtualLeg]]:
    out: dict[int, list[VirtualLeg]] = {i: [] for i in box_ids}
    if box_ids:
        for lg in s.execute(select(VirtualLeg).where(VirtualLeg.virtual_box_id.in_(box_ids),
                                                     VirtualLeg.expires_at > now)
                            .order_by(VirtualLeg.expires_at, VirtualLeg.strike)).scalars():
            out[lg.virtual_box_id].append(lg)
    return out


def _vboxes(s, sub_id: int, underlying: str) -> list[VirtualBox]:
    return list(s.execute(select(VirtualBox).where(VirtualBox.subaccount_id == sub_id,
                                                   VirtualBox.underlying == underlying)
                          .order_by(VirtualBox.id)).scalars())


def _box_target(s, user: CurrentUser, sub_id: int, underlying: str, ref: str,
                create: bool) -> tuple[str, Strategy | None, VirtualBox | None]:
    """(kind, real box, virtual_box row) for a box ref; a real box's row is created on demand."""
    try:
        kind, oid = parse_box_ref(ref)
    except VirtualInputError as e:
        raise _bad(e) from None
    if kind == "v":
        vb = s.get(VirtualBox, oid)
        if vb is None or vb.strategy_id is not None or vb.subaccount_id != sub_id \
                or vb.underlying != underlying:
            raise HTTPException(404, "Unknown virtual box")
        return kind, None, vb
    st = s.get(Strategy, oid)
    if st is None or st.deleted_at is not None or st.subaccount_id != sub_id \
            or st.name == UNASSIGNED:
        raise HTTPException(404, "Unknown box")
    vb = s.execute(select(VirtualBox).where(VirtualBox.subaccount_id == sub_id,
                                            VirtualBox.underlying == underlying,
                                            VirtualBox.strategy_id == st.id)).scalar_one_or_none()
    if vb is None and create:
        vb = VirtualBox(subaccount_id=sub_id, underlying=underlying, strategy_id=st.id,
                        created_by=user.id)
        s.add(vb)
        s.flush()
    return kind, st, vb


def _drop_if_empty(s, vb: VirtualBox | None) -> None:
    """A real box's addition row with no legs and no Q addition left is removed."""
    if vb is None or vb.strategy_id is None or vb.hedged_qty not in (None, 0):
        return
    n = s.execute(select(func.count()).select_from(VirtualLeg)
                  .where(VirtualLeg.virtual_box_id == vb.id)).scalar()
    if not n:
        s.delete(vb)


def _touch(vb: VirtualBox | None) -> None:
    if vb is not None:
        vb.updated_at = datetime.now(UTC)


def _audit(s, user_id: int, action: str, target: str) -> None:
    s.add(AuditLog(actor_user_id=user_id, action=action, target=target[:255]))


def _ct_coin(family: str, cex: str | None = "OKX") -> float | None:
    """A contract's size in coin from core.contract_size (0.01 BTC for OKX BTC-USD options) — the
    figure the pipeline uses; the chain's ctVal × ctMult only when the row is missing."""
    with SessionLocal() as s:
        return load_contract_sizes(s).ct_val(cex or "OKX", family)


def _lot(family: str, cex: str | None = "OKX") -> float | None:
    """The tradable step in coin: the chain's lotSz × a contract's size in coin."""
    ct = _ct_coin(family, cex)
    try:
        ins, _at = MARKET.instruments(family)
    except MarketUnavailable:
        return ct
    return lot_coin(ins, ct)


# --------------------------------------------------------------------------- graph ① + what-if
def _empty_box(key: int, ref: str, sub_id: int, strategy_id: int | None, name: str,
               color: str | None, virtual: bool, coin: str | None) -> dict:
    """A box with nothing to draw: only its legend entry (graph ① `empty`) — so it can be switched
    on / off and picked as the box to edit."""
    return {"key": key, "ref": ref, "strategy_id": strategy_id, "subaccount_id": sub_id,
            "name": name, "color": color, "is_unassigned": False, "is_virtual": virtual,
            "legend": name + (" (virtual)" if virtual else ""), "empty": True,
            "start_off": not virtual, "n_legs": 0, "n_open_legs": 0, "coin": coin,
            "strike_lo": None, "strike_hi": None, "started_at": None, "ends_at": None,
            "split": None, "label": "", "size_coin": None, "premium": None, "pnl": None,
            "split_open": None, "n_closed_legs": 0, "n_stale_legs": 0,            # build 28
            "net_pnl_usd": None, "n_virtual": 0}


def merge_virtual(base: dict, items: list[dict], quotes: tuple | None, ct_val: float | None,
                  now: datetime, real_boxes: list[dict] | None = None) -> dict:
    """graph ①'s /price-boxes answer with the account's virtual additions merged in (pure).

    items: one per core.virtual_box row of the account × underlying —
      {"ref": "v:1" | "s:5", "kind": "v" | "s", "strategy_id", "subaccount_id", "name", "color",
       "q": the virtual box's Q / the addition to a real box's Q, "real_q": the real box's own Q
       (None when not set or in another coin), "legs": [{id, inst_id, opt_type, strike,
       expires_at (datetime), qty}]}
    quotes: (tickers, marks, fetched_at) or None — the price of the virtual legs opened now.
    real_boxes: the account's real boxes [{id, subaccount_id, name, color, real_q}] (not
      `unassigned`) — those not drawn get a legend-only entry that starts switched off.
    Every box gets `ref` ('s:<strategy id>' / 'v:<virtual_box id>'): the legend is the Analyze
    tab's box selection (several on = sums; exactly one on = the box that is edited)."""
    out = dict(base)
    boxes = [dict(b) for b in base.get("boxes", [])]
    legs = list(base.get("legs", []))
    hedge = dict(base.get("hedge") or {})
    hboxes = dict(hedge.get("boxes") or {})
    hlegs = list(hedge.get("legs") or [])
    s0 = hedge.get("ref_px")
    coin = base.get("coin") or coin_of(base.get("underlying"))
    tickers, marks, q_at = quotes if quotes else ({}, {}, None)
    key_of = {(b["subaccount_id"], b["strategy_id"]): b["key"] for b in boxes
              if b.get("strategy_id") is not None}
    for b in boxes:                                    # build 26: the legend selects boxes
        b["ref"] = f"s:{b['strategy_id']}" if b.get("strategy_id") is not None else None
    next_key = max([len(boxes) - 1, *[int(k) for k in hboxes]], default=-1) + 1
    latest, summary = None, []
    for it in items:
        vls = it["legs"]
        olegs = [OptionLeg(strike=float(lg["strike"]), opt_type=lg["opt_type"],
                           size=float(lg["qty"])) for lg in vls]
        key = key_of.get((it["subaccount_id"], it["strategy_id"])) if it["kind"] == "s" else None
        if key is None and not vls and not it.get("q") and it["kind"] == "s":
            continue                                   # an empty addition: the real box's own entry
        if vls:
            lo = min(lg["strike"] for lg in vls)
            hi = max(lg["strike"] for lg in vls)
            end = max(lg["expires_at"] for lg in vls)
            latest = end if latest is None or end > latest else latest
        if key is None:
            key = next_key
            next_key += 1
            if not vls:                                # nothing to draw: legend entry only
                boxes.append(_empty_box(key, it["ref"], it["subaccount_id"], it["strategy_id"],
                                        it["name"], it.get("color"), it["kind"] == "v", coin))
                if it["kind"] == "s":
                    key_of[(it["subaccount_id"], it["strategy_id"])] = key
            else:
                size = sum(abs(float(lg["qty"])) for lg in vls)
                if it["kind"] == "s":
                    key_of[(it["subaccount_id"], it["strategy_id"])] = key
                boxes.append({
                    "key": key, "strategy_id": it["strategy_id"],
                    "subaccount_id": it["subaccount_id"], "ref": it["ref"],
                    "name": it["name"], "color": it.get("color"), "is_unassigned": False,
                    "is_virtual": it["kind"] == "v",
                    "legend": it["name"] + (" (virtual)" if it["kind"] == "v" else ""),
                    "started_at": _iso(now), "ends_at": _iso(end),
                    "strike_lo": float(lo), "strike_hi": float(hi),
                    "n_legs": len(vls), "n_open_legs": len(vls), "status": "open",
                    "size_coin": size, "size_contracts": None, "coin": coin,
                    "label": f"{size:g} {coin or ''}".strip(),
                    "split": split_add(None, olegs), "net_pnl_usd": None,
                    "split_open": split_add(None, olegs), "n_closed_legs": 0, "n_stale_legs": 0,
                    "premium": None, "pnl": None, "n_virtual": len(vls)})
        elif vls:                                      # a real box in the graph: widen it
            b = next(x for x in boxes if x["key"] == key)
            b["ends_at"] = _iso(max(_parse_iso(b["ends_at"]), end))
            b["strike_lo"] = min(b["strike_lo"], float(lo))
            b["strike_hi"] = max(b["strike_hi"], float(hi))
            b["n_legs"] += len(vls)
            b["n_open_legs"] += len(vls)
            b["split"] = split_add(b.get("split"), olegs)
            b["split_open"] = split_add(b.get("split_open"), olegs)   # build 28: virtual = open
            if b.get("size_coin") is not None:
                b["size_coin"] += sum(abs(float(lg["qty"])) for lg in vls)
                b["label"] = f"{b['size_coin']:g} {b.get('coin') or coin or ''}".strip()
            b["n_virtual"] = len(vls)
        cash_rows = []
        for lg, ol in zip(vls, olegs, strict=True):
            tk, mk = tickers.get(lg["inst_id"]), marks.get(lg["inst_id"])
            c_coin, src = entry_cash(ol.size, tk.bid if tk else None, tk.ask if tk else None, mk)
            c_usd = c_coin * s0 if c_coin is not None and s0 is not None else None
            cash_rows.append((ol, c_usd))
            q = abs(ol.size)
            legs.append({
                "id": f"v{lg['id']}", "box": key, "inst_id": lg["inst_id"],
                "opt_type": lg["opt_type"], "strike": float(lg["strike"]),
                "side": "long" if ol.size > 0 else "short",
                "size": (q / ct_val) if ct_val else None, "size_coin": q, "coin": coin,
                "status": "open", "close_type": None, "closed_early": False,
                "opened_at": _iso(now), "expires_at": _iso(lg["expires_at"]), "closed_at": None,
                "pnl_usd": None, "premium": None, "pnl": None,
                "virtual": True, "qty": ol.size, "box_ref": it["ref"],
                "bid": tk.bid if tk else None, "ask": tk.ask if tk else None, "mark": mk,
                "cash_coin": c_coin, "cash_usd": c_usd, "cash_src": src})
            hlegs.append({"id": f"v{lg['id']}", "box": key, "inst_id": lg["inst_id"],
                          "strike": float(lg["strike"]), "opt_type": lg["opt_type"],
                          "side": "long" if ol.size > 0 else "short", "size_coin": q,
                          "expires_at": _iso(lg["expires_at"]), "open_cash_usd": c_usd,
                          "cash_source": "virtual", "virtual": True})
        if vls:                                        # build 27: hover premium, per day left
            b = next(x for x in boxes if x["key"] == key)
            vcash = [(x["cash_coin"], x["cash_usd"]) for x in legs[-len(vls):]]
            b["premium"] = merge_premium(b.get("premium"), vcash, now, end)
        if s0 is not None:
            cur = hboxes.get(key)
            entry = dict(cur) if cur else {"qty": None, "open_cash": 0.0, "entry_shift": 0.0,
                                           "realized": 0.0, "n_closed": 0, "n_no_cash": 0}
            if olegs or cur is None:
                entry.update(merge_profile(cur, olegs, s0) if olegs else hedge_profile([], 0.0, s0))
            for ol, c_usd in cash_rows:
                entry["open_cash"] = (entry.get("open_cash") or 0.0) + (c_usd or 0.0)
                entry["entry_shift"] = ((entry.get("entry_shift") or 0.0)
                                        + ol.size * leg_payoff(s0, ol) + (c_usd or 0.0))
                if c_usd is None:
                    entry["n_no_cash"] = (entry.get("n_no_cash") or 0) + 1
            if it["kind"] == "v":
                entry["qty"] = it.get("q")
            else:
                own = cur.get("qty") if cur is not None else it.get("real_q")
                entry["qty"] = q_total(own, it.get("q"))
            entry["n_virtual"] = len(vls)
            hboxes[key] = entry
        summary.append({"ref": it["ref"], "key": key, "n_legs": len(vls), "q": it.get("q")})
    for rb in real_boxes or []:                        # the account's other real boxes: off
        if (rb["subaccount_id"], rb["id"]) in key_of:
            continue
        key = next_key
        next_key += 1
        boxes.append(_empty_box(key, f"s:{rb['id']}", rb["subaccount_id"], rb["id"], rb["name"],
                                rb.get("color"), False, coin))
        if s0 is not None and rb.get("real_q") is not None:
            hboxes[key] = {"qty": rb["real_q"], **hedge_profile([], 0.0, s0), "open_cash": 0.0,
                           "entry_shift": 0.0, "realized": 0.0, "n_closed": 0, "n_no_cash": 0,
                           "n_virtual": 0}
    if latest is not None and base.get("range"):
        r1 = _parse_iso(base["range"][1])
        out["range"] = [base["range"][0], _iso(max(r1, latest + timedelta(days=1)))]
    hedge["boxes"], hedge["legs"] = hboxes, hlegs
    out.update(boxes=boxes, legs=legs, hedge=hedge)
    out["virtual"] = {"boxes": summary, "n_legs": sum(x["n_legs"] for x in summary),
                      "quotes_at": _iso(q_at), "quotes_ok": quotes is not None}
    return out


@router.get("/price-boxes")
def what_if_price_boxes(underlying: str | None = None, subaccount: int | None = None,
                        bar: str = "auto", frm: str | None = None, till: str | None = None,
                        user: CurrentUser = Depends(require_admin)) -> dict:
    """graph ① as on the Dashboard (same filters, period, candles) + the virtual additions of the
    chosen account × underlying."""
    base = price_boxes(underlying=underlying, subaccount=subaccount, bar=bar, frm=frm, till=till,
                       user=user)
    chosen, subs = base.get("underlying"), _subs(user, subaccount)
    if not chosen or not subs:
        base["virtual"] = {"boxes": [], "n_legs": 0, "quotes_at": None, "quotes_ok": False}
        return base
    sub_id, now = subs[0], _parse_iso(base["now"])
    coin = base.get("coin") or coin_of(chosen)
    with SessionLocal() as s:
        vbs = _vboxes(s, sub_id, chosen)
        legs = _live_legs(s, [vb.id for vb in vbs], now)
        sts = {st.id: st for st in s.execute(select(Strategy).where(
            Strategy.id.in_({vb.strategy_id for vb in vbs if vb.strategy_id}))).scalars()}
        ct_val = load_contract_sizes(s).ct_val(_cex(s, sub_id) or "OKX", chosen)
        q = (select(Strategy).where(Strategy.subaccount_id == sub_id,
                                    Strategy.deleted_at.is_(None), Strategy.name != UNASSIGNED)
             .order_by(func.lower(Strategy.name)))
        real_boxes = [{"id": st.id, "subaccount_id": st.subaccount_id, "name": st.name,
                       "color": st.color, "real_q": _real_q(st, coin)}
                      for st in s.execute(q).scalars()]
    items = []
    for vb in vbs:
        st = sts.get(vb.strategy_id) if vb.strategy_id else None
        if vb.strategy_id and (st is None or st.deleted_at is not None):
            continue                                   # its real box was deleted since
        items.append({
            "ref": f"v:{vb.id}" if st is None else f"s:{st.id}",
            "kind": "v" if st is None else "s", "strategy_id": vb.strategy_id,
            "subaccount_id": vb.subaccount_id, "name": vb.name if st is None else st.name,
            "color": vb.color if st is None else st.color, "q": _num(vb.hedged_qty),
            "real_q": _real_q(st, coin),
            "legs": [{"id": lg.id, "inst_id": lg.inst_id, "opt_type": lg.opt_type,
                      "strike": float(lg.strike), "expires_at": lg.expires_at,
                      "qty": float(lg.qty)} for lg in legs.get(vb.id, [])]})
    quotes = None
    if any(it["legs"] for it in items):
        try:
            quotes = MARKET.quotes(chosen)
        except MarketUnavailable:
            quotes = None
    span = area_span(base)                     # before the virtual data: as on the Dashboard
    out = merge_virtual(base, items, quotes, ct_val, now, real_boxes)
    out["range"] = future_room(out.get("range"), now)
    out["area_span"] = span
    return out


def area_span(d: dict) -> float | None:
    """The price span graph ① sizes its leg shading by (4 % of it): the candles + the boxes'
    strikes — the same rule as the Dashboard's JS, taken from the real data before the virtual
    additions, so the shading is the Dashboard's size. Empty legend-only boxes (no strikes) and
    virtual legs leave it alone. None when there is nothing (the page then computes it itself)."""
    lo, hi = float("inf"), float("-inf")
    for c in d.get("candles") or []:
        if c.get("l") is not None:
            lo = min(lo, c["l"])
        if c.get("h") is not None:
            hi = max(hi, c["h"])
    for b in d.get("boxes") or []:
        if b.get("strike_lo") is not None:
            lo = min(lo, b["strike_lo"])
        if b.get("strike_hi") is not None:
            hi = max(hi, b["strike_hi"])
    if hi == float("-inf"):
        return None
    return hi - lo if hi > lo else (abs(hi) * 0.1 or 1.0)


def future_room(rng: list | None, now: datetime) -> list | None:
    """The Analyze view starts with as much future as past (the "+" expiries need room): the
    period's end is pushed to now + (now − its start) when it ends earlier."""
    if not rng or not rng[0] or not rng[1]:
        return rng
    r0, r1 = _parse_iso(rng[0]), _parse_iso(rng[1])
    want = now + (now - r0)
    return [rng[0], _iso(want)] if r1 < want else rng


# --------------------------------------------------------------------------- box selector
def _box_list(s, sub_id: int, underlying: str, now: datetime) -> list[dict]:
    coin = coin_of(underlying)
    vbs = _vboxes(s, sub_id, underlying)
    legs = _live_legs(s, [vb.id for vb in vbs], now)
    add = {vb.strategy_id: vb for vb in vbs if vb.strategy_id}
    out = [{"ref": f"v:{vb.id}", "kind": "virtual", "id": vb.id, "name": vb.name,
            "color": vb.color, "q": _num(vb.hedged_qty), "q_real": None, "q_add": None,
            "n_legs": len(legs.get(vb.id, []))}
           for vb in sorted((v for v in vbs if v.strategy_id is None),
                            key=lambda v: (v.name or "").casefold())]
    for st in s.execute(select(Strategy).where(Strategy.subaccount_id == sub_id,
                                               Strategy.deleted_at.is_(None),
                                               Strategy.name != UNASSIGNED)
                        .order_by(func.lower(Strategy.name))).scalars():
        vb = add.get(st.id)
        real_q, q_add = _real_q(st, coin), (_num(vb.hedged_qty) if vb else None)
        out.append({"ref": f"s:{st.id}", "kind": "real", "id": st.id, "name": st.name,
                    "color": st.color, "q": q_total(real_q, q_add), "q_real": real_q,
                    "q_add": q_add, "n_legs": len(legs.get(vb.id, [])) if vb else 0})
    return out


@router.get("/boxes")
def boxes(subaccount: int, underlying: str, user: CurrentUser = Depends(require_admin)) -> dict:
    _check_sub(user, subaccount)
    with SessionLocal() as s:
        rows = _box_list(s, subaccount, underlying, datetime.now(UTC))
    return {"underlying": underlying, "coin": coin_of(underlying), "boxes": rows}


class VBoxIn(BaseModel):
    subaccount_id: int
    underlying: str
    name: str
    color: str | None = None
    hedged_qty: Any = None             # Q of the virtual box, empty = not set


class VBoxEditIn(BaseModel):
    name: str
    color: str | None = None


def _valid_name(raw: str | None) -> str:
    name = (raw or "").strip()
    if not name or len(name) > 64:
        raise HTTPException(422, "Name is required (max 64 characters)")
    return name


def _valid_color(raw: str | None) -> str | None:
    c = (raw or "").strip()
    if not c:
        return None
    if len(c) != 7 or c[0] != "#" or not set(c[1:]) <= _HEX_OK:
        raise HTTPException(422, "Colour must look like #3987e5")
    return c


def _name_taken(s, sub_id: int, underlying: str, name: str, except_id: int | None = None) -> bool:
    q = select(VirtualBox.id).where(VirtualBox.subaccount_id == sub_id,
                                    VirtualBox.underlying == underlying,
                                    VirtualBox.strategy_id.is_(None),
                                    func.lower(VirtualBox.name) == name.lower())
    if except_id is not None:
        q = q.where(VirtualBox.id != except_id)
    return s.execute(q).first() is not None


@router.post("/boxes")
def create_box(body: VBoxIn, user: CurrentUser = Depends(require_admin)) -> dict:
    _check_sub(user, body.subaccount_id)
    name, color = _valid_name(body.name), _valid_color(body.color)
    try:
        q = clean_q_total(body.hedged_qty)
    except VirtualInputError as e:
        raise _bad(e) from None
    with SessionLocal() as s:
        if _name_taken(s, body.subaccount_id, body.underlying, name):
            raise HTTPException(409, f"A virtual box named '{name}' already exists")
        vb = VirtualBox(subaccount_id=body.subaccount_id, underlying=body.underlying, name=name,
                        color=color, hedged_qty=q,
                        hedged_ccy=coin_of(body.underlying) if q is not None else None,
                        created_by=user.id)
        s.add(vb)
        s.flush()
        _audit(s, user.id, "analyze_virtual_box_create", f"virtual_box {vb.id} '{name}' "
               f"(account {body.subaccount_id}, {body.underlying})")
        s.commit()
        return {"ref": f"v:{vb.id}", "id": vb.id}


def _own_vbox(s, user: CurrentUser, box_id: int) -> VirtualBox:
    vb = s.get(VirtualBox, box_id)
    if vb is None or vb.strategy_id is not None:
        raise HTTPException(404, "Unknown virtual box")
    _check_sub(user, vb.subaccount_id)
    return vb


@router.put("/boxes/{box_id}")
def edit_box(box_id: int, body: VBoxEditIn, user: CurrentUser = Depends(require_admin)) -> dict:
    name, color = _valid_name(body.name), _valid_color(body.color)
    with SessionLocal() as s:
        vb = _own_vbox(s, user, box_id)
        if _name_taken(s, vb.subaccount_id, vb.underlying, name, except_id=vb.id):
            raise HTTPException(409, f"A virtual box named '{name}' already exists")
        vb.name, vb.color = name, color
        _touch(vb)
        s.commit()
    return {"ok": True}


@router.delete("/boxes/{box_id}")
def delete_box(box_id: int, user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s:
        vb = _own_vbox(s, user, box_id)
        _audit(s, user.id, "analyze_virtual_box_delete", f"virtual_box {vb.id} '{vb.name}'")
        s.delete(vb)                                   # its legs: ON DELETE CASCADE
        s.commit()
    return {"ok": True}


# --------------------------------------------------------------------------- Q and quantities
class QIn(BaseModel):
    subaccount_id: int
    underlying: str
    box: str                           # 'v:<id>' | 's:<id>'
    total: Any = None                  # real + virtual Q, empty = not set / no addition


@router.put("/q")
def set_q(body: QIn, user: CurrentUser = Depends(require_admin)) -> dict:
    _check_sub(user, body.subaccount_id)
    try:
        total = clean_q_total(body.total)
    except VirtualInputError as e:
        raise _bad(e) from None
    coin = coin_of(body.underlying)
    with SessionLocal() as s:
        kind, st, vb = _box_target(s, user, body.subaccount_id, body.underlying, body.box,
                                   create=True)
        _touch(vb)
        if kind == "v":
            vb.hedged_qty, vb.hedged_ccy = total, (coin if total is not None else None)
            real_q, add = None, None
        else:
            real_q = _real_q(st, coin)
            add = None if total is None else virtual_part(total, real_q or 0.0)
            vb.hedged_qty, vb.hedged_ccy = (add or None), (coin if add else None)
            _drop_if_empty(s, vb)
        s.commit()
    return {"box": body.box, "q": q_total(real_q, add) if kind == "s" else total,
            "q_real": real_q, "q_add": add}


class LegIn(BaseModel):
    subaccount_id: int
    underlying: str
    box: str
    inst_id: str
    total: Any = None                  # real + virtual size in coin, signed; empty = 0


@router.put("/legs")
def set_leg(body: LegIn, user: CurrentUser = Depends(require_admin)) -> dict:
    _check_sub(user, body.subaccount_id)
    now = datetime.now(UTC)
    p = parse_inst_id(body.inst_id)
    if p.underlying != body.underlying or p.opt_type is None or p.strike is None \
            or p.expiry is None:
        raise HTTPException(422, f"'{body.inst_id}' is not an option of {body.underlying}")
    exp = expiry_moment(p.expiry)
    if exp <= now:
        raise HTTPException(422, f"{body.inst_id} has expired")
    try:                                               # listed on the exchange (when reachable)
        listed = {i.inst_id for i in MARKET.instruments(body.underlying)[0]}
    except MarketUnavailable:
        listed = None
    if listed is not None and body.inst_id not in listed:
        raise HTTPException(422, f"{body.inst_id} is not listed on the exchange")
    with SessionLocal() as s:
        cex = _cex(s, body.subaccount_id) or "OKX"
        step = _lot(body.underlying, cex)
        try:
            total = clean_total(body.total, step)
        except VirtualInputError as e:
            raise _bad(e) from None
        kind, st, vb = _box_target(s, user, body.subaccount_id, body.underlying, body.box,
                                   create=True)
        real = (_real_open(s, body.subaccount_id, st.id, now, [body.inst_id]).get(body.inst_id, 0.0)
                if kind == "s" else 0.0)
        part = virtual_part(total, real)
        row = s.execute(select(VirtualLeg).where(VirtualLeg.virtual_box_id == vb.id,
                                                 VirtualLeg.inst_id == body.inst_id)
                        ).scalar_one_or_none()
        if part == 0.0:
            if row is not None:
                s.delete(row)
                s.flush()
        elif row is None:
            s.add(VirtualLeg(virtual_box_id=vb.id, inst_id=body.inst_id, opt_type=p.opt_type,
                             strike=p.strike, expires_at=exp, qty=part, updated_by=user.id))
        else:
            row.qty, row.updated_by, row.updated_at = part, user.id, now
        _touch(vb)
        s.flush()
        _drop_if_empty(s, vb)
        s.commit()
    return {"inst_id": body.inst_id, "real": real, "virtual": part, "total": round(real + part, 10)}


@router.delete("/virtual")
def clear_virtual(subaccount_id: int, underlying: str, box: str,
                  user: CurrentUser = Depends(require_admin)) -> dict:
    """A virtual box: its legs are removed (the box and its Q stay). A real box: all its virtual
    additions (legs and Q addition) are removed."""
    _check_sub(user, subaccount_id)
    with SessionLocal() as s:
        kind, st, vb = _box_target(s, user, subaccount_id, underlying, box, create=False)
        n = 0
        if vb is not None:
            n = s.execute(select(func.count()).select_from(VirtualLeg)
                          .where(VirtualLeg.virtual_box_id == vb.id)).scalar() or 0
            if kind == "s":
                s.delete(vb)
            else:
                for lg in s.execute(select(VirtualLeg).where(
                        VirtualLeg.virtual_box_id == vb.id)).scalars():
                    s.delete(lg)
                _touch(vb)
            _audit(s, user.id, "analyze_virtual_clear", f"{box} ({underlying}): {n} legs")
        s.commit()
    return {"ok": True, "removed_legs": n}


# --------------------------------------------------------------------------- the option chain
def _market_error(e: Exception) -> HTTPException:
    return HTTPException(502, f"OKX option chain unavailable: {e}")


@router.get("/chain")
def chain(underlying: str, user: CurrentUser = Depends(require_admin)) -> dict:
    """Listed expiries (after now) and their strikes — the "+" lines of the graph."""
    now = datetime.now(UTC)
    try:
        ins, at = MARKET.instruments(underlying)
    except MarketUnavailable as e:
        raise _market_error(e) from None
    exps = chain_expiries(ins, now)
    ct = _ct_coin(underlying) or next((contract_coin(i) for i in ins if contract_coin(i)), None)
    return {"underlying": underlying, "now": _iso(now), "fetched_at": _iso(at),
            "lot": lot_coin(ins, ct), "ct_val": ct, "coin": coin_of(underlying),
            "expiries": [{"expires_at": _iso(e.expires_at), "date": e.expires_at.date().isoformat(),
                          "strikes": e.strikes} for e in exps]}


def _index_now(s, sub_id: int, underlying: str) -> tuple[float | None, datetime | None, str]:
    """The index price now: OKX index ticker, else the newest stored 1-minute close."""
    try:
        r = MARKET.index(underlying)
        if r:
            return r[0], r[1], "okx"
    except MarketUnavailable:
        pass
    m = s.execute(select(MinuteCandle.ts, MinuteCandle.close)
                  .where(MinuteCandle.cex_code == (_cex(s, sub_id) or "OKX"),
                         MinuteCandle.inst_id == underlying, MinuteCandle.bar == "1m")
                  .order_by(MinuteCandle.ts.desc()).limit(1)).first()
    if m:
        return float(m[1]), m[0] + timedelta(minutes=1), "candle"
    return None, None, "none"


def _box_sizes(s, sub_id: int, underlying: str, refs: list[str], insts: list[str],
               now: datetime) -> tuple[dict, dict, dict]:
    """Sizes of the selected boxes at these instruments: real (Σ open legs of the real boxes),
    virtual (Σ virtual legs), and per instrument {ref: [real, virtual]}. Unknown refs are
    skipped; the `unassigned` box is read too (it just can't be edited)."""
    real: dict[str, float] = defaultdict(float)
    virt: dict[str, float] = defaultdict(float)
    by: dict[str, dict[str, list[float]]] = defaultdict(dict)
    for ref in refs:
        try:
            kind, oid = parse_box_ref(ref)
        except VirtualInputError:
            continue
        vb = None
        if kind == "s":
            st = s.get(Strategy, oid)
            if st is None or st.subaccount_id != sub_id:
                continue
            for inst, q in _real_open(s, sub_id, oid, now, insts).items():
                real[inst] += q
                by[inst].setdefault(ref, [0.0, 0.0])[0] += q
            vb = s.execute(select(VirtualBox).where(
                VirtualBox.subaccount_id == sub_id, VirtualBox.underlying == underlying,
                VirtualBox.strategy_id == oid)).scalar_one_or_none()
        else:
            vb = s.get(VirtualBox, oid)
            if vb is None or vb.subaccount_id != sub_id or vb.strategy_id is not None:
                continue
        if vb is not None:
            for lg in s.execute(select(VirtualLeg).where(VirtualLeg.virtual_box_id == vb.id,
                                                         VirtualLeg.inst_id.in_(insts))).scalars():
                virt[lg.inst_id] += float(lg.qty)
                by[lg.inst_id].setdefault(ref, [0.0, 0.0])[1] += float(lg.qty)
    return real, virt, by


@router.get("/quotes")
def quotes(underlying: str, expiry: str, subaccount: int, boxes: str | None = None,
           user: CurrentUser = Depends(require_admin)) -> dict:
    """One expiry of the chain: per strike (descending) the call and the put — bid / ask / mark
    in coin and in USD at the index price now, and the size of the boxes switched on in the
    legend (`boxes` = comma-separated refs): real + virtual summed, with the part of each box."""
    _check_sub(user, subaccount)
    now = datetime.now(UTC)
    try:
        ins, _at = MARKET.instruments(underlying)
        tickers, marks, q_at = MARKET.quotes(underlying)
    except MarketUnavailable as e:
        raise _market_error(e) from None
    ex = next((e for e in chain_expiries(ins, now) if e.expires_at.date().isoformat() == expiry),
              None)
    if ex is None:
        raise HTTPException(404, f"No listed expiry {expiry} for {underlying}")
    insts = [i.inst_id for i in [*ex.calls.values(), *ex.puts.values()]]
    ct = _ct_coin(underlying)
    refs = [r for r in (boxes or "").split(",") if r.strip()]
    with SessionLocal() as s:
        idx, idx_at, idx_src = _index_now(s, subaccount, underlying)
        real, virt, by = _box_sizes(s, subaccount, underlying, refs, insts, now)

    def usd(x):
        return x * idx if x is not None and idx is not None else None

    def cell(i):
        if i is None:
            return None
        tk, mk = tickers.get(i.inst_id), marks.get(i.inst_id)
        r, v = real.get(i.inst_id, 0.0), virt.get(i.inst_id, 0.0)

        cc = contract_coin(i, ct)

        def sz(c):                                     # contracts → coin
            return c * cc if c is not None and cc else None
        return {"inst_id": i.inst_id, "bid": tk.bid if tk else None, "ask": tk.ask if tk else None,
                "mark": mk, "bid_usd": usd(tk.bid if tk else None),
                "ask_usd": usd(tk.ask if tk else None), "mark_usd": usd(mk),
                "bid_sz": sz(tk.bid_sz) if tk else None, "ask_sz": sz(tk.ask_sz) if tk else None,
                "real": r, "virtual": v, "total": round(r + v, 10),
                "by_box": [{"ref": k, "real": x[0], "virtual": x[1]}
                           for k, x in by.get(i.inst_id, {}).items() if x[0] or x[1]]}

    rows = [{"strike": k, "pct": ((k / idx - 1) * 100 if idx else None),
             "call": cell(ex.calls.get(k)), "put": cell(ex.puts.get(k))}
            for k in sorted(ex.strikes, reverse=True)]
    return {"underlying": underlying, "expiry": expiry, "expires_at": _iso(ex.expires_at),
            "coin": coin_of(underlying), "lot": lot_coin(ins, ct), "index_px": idx,
            "index_at": _iso(idx_at), "index_source": idx_src, "quotes_at": _iso(q_at),
            "boxes": refs, "rows": rows}
