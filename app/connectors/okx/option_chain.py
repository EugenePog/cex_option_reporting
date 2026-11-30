"""OKX public option chain — listed expiries / strikes and live quotes (build 26, Analyze tab).

No API key needed (public market data, limited per IP). Read on demand by the admin Analyze tab's
"+" panel (app/web/admin/analyze.py, which caches the answers for a short time) — nothing is
stored: the what-if needs today's chain and prices, not their history.

GET /api/v5/public/instruments?instType=OPTION&instFamily=BTC-USD
    every listed option of the family: instId, optType ('C' / 'P'), stk (strike), expTime (ms,
    08:00 UTC on the expiry day), listTime, ctVal × ctMult (a contract's size in coin — options
    come as ctVal 1 × ctMult 0.01 BTC; the app's own figure is core.contract_size), lotSz / minSz
    (contracts), tickSz, state ('live' = tradable).
GET /api/v5/market/tickers?instType=OPTION&instFamily=BTC-USD
    one call, every option of the family: bidPx / askPx / bidSz / askSz / last / ts — prices in
    the coin (BTC per 1 BTC of underlying); "" when that side of the book is empty.
GET /api/v5/public/mark-price?instType=OPTION&instFamily=BTC-USD
    markPx per option (coin) — the fallback when a side of the book is empty.
The current index price (USD values of the quotes) is OkxMarketClient.index_ticker (market.py).
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.connectors.okx.client import _BASE_URL, OkxTransientError, _raise_on_error
from app.connectors.okx.market import (
    INDEX_TICKERS,
    MIN_REQUEST_INTERVAL,
    OkxMarketClient,
    _httpx_get,
)

logger = logging.getLogger(__name__)

INSTRUMENTS = "/api/v5/public/instruments"
TICKERS = "/api/v5/market/tickers"
MARK_PRICE = "/api/v5/public/mark-price"


@dataclass(frozen=True)
class OptionInstrument:
    inst_id: str
    opt_type: str                  # 'C' | 'P'
    strike: float
    expires_at: datetime           # UTC
    ct_val: float | None           # OKX ctVal (options: 1) — × ct_mult = coin per contract
    lot_sz: float | None           # contracts
    min_sz: float | None
    state: str | None
    ct_mult: float | None = None   # OKX ctMult (BTC-USD options: 0.01)

    @property
    def coin_per_contract(self) -> float | None:
        return self.ct_val * (self.ct_mult or 1.0) if self.ct_val else None


@dataclass(frozen=True)
class OptionQuote:
    inst_id: str
    bid: float | None              # coin; None = empty side of the book
    ask: float | None
    bid_sz: float | None           # contracts
    ask_sz: float | None
    last: float | None
    ts: datetime | None


def _num(v: Any) -> float | None:
    """OKX numbers come as strings; "" / None / unparsable → None."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ts(v: Any) -> datetime | None:
    ms = _num(v)
    return datetime.fromtimestamp(ms / 1000, tz=UTC) if ms else None


def map_instruments(resp: dict[str, Any]) -> list[OptionInstrument]:
    """Options of the answer with a type, a strike and an expiry (others are skipped)."""
    out = []
    for r in resp.get("data") or []:
        ot = (r.get("optType") or "").upper()
        k, exp = _num(r.get("stk")), _ts(r.get("expTime"))
        if ot not in ("C", "P") or k is None or exp is None or not r.get("instId"):
            continue
        out.append(OptionInstrument(inst_id=r["instId"], opt_type=ot, strike=k, expires_at=exp,
                                    ct_val=_num(r.get("ctVal")), lot_sz=_num(r.get("lotSz")),
                                    min_sz=_num(r.get("minSz")), state=r.get("state"),
                                    ct_mult=_num(r.get("ctMult"))))
    return out


def map_tickers(resp: dict[str, Any]) -> dict[str, OptionQuote]:
    """instId → quote; a price of 0 counts as an empty side (OKX sends "0" / "" for no orders)."""
    def px(v):
        x = _num(v)
        return x if x is not None and x > 0 else None
    out = {}
    for r in resp.get("data") or []:
        if not r.get("instId"):
            continue
        out[r["instId"]] = OptionQuote(inst_id=r["instId"], bid=px(r.get("bidPx")),
                                       ask=px(r.get("askPx")), bid_sz=_num(r.get("bidSz")),
                                       ask_sz=_num(r.get("askSz")), last=px(r.get("last")),
                                       ts=_ts(r.get("ts")))
    return out


def map_mark_prices(resp: dict[str, Any]) -> dict[str, float]:
    out = {}
    for r in resp.get("data") or []:
        x = _num(r.get("markPx"))
        if r.get("instId") and x is not None and x > 0:
            out[r["instId"]] = x
    return out


class OkxOptionChain(OkxMarketClient):
    """Public REST for the option chain; `http_get(url, params) -> dict` is injectable for tests.
    Fails fast (one retry after `retry_wait` on a transient error): it answers a page request."""

    def __init__(self, http_get: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
                 min_interval: float = MIN_REQUEST_INTERVAL,
                 sleep: Callable[[float], None] = time.sleep, retry_wait: float = 0.4) -> None:
        super().__init__(http_get=http_get or _httpx_get, min_interval=min_interval, sleep=sleep)
        self._retry_wait = retry_wait

    def _get(self, path: str, params: dict[str, str], what: str) -> dict[str, Any]:
        for attempt in (1, 2):
            self._throttle()
            self.requests += 1
            try:
                resp = self._http_get(_BASE_URL + path, params)
                _raise_on_error(resp, what)
                return resp
            except OkxTransientError:
                if attempt == 2:
                    raise
                logger.info("%s: transient error, one retry", what)
                self._sleep(self._retry_wait)
        raise AssertionError("unreachable")

    def instruments(self, inst_family: str) -> list[OptionInstrument]:
        return map_instruments(self._get(INSTRUMENTS, {"instType": "OPTION",
                                                       "instFamily": inst_family}, "instruments"))

    def tickers(self, inst_family: str) -> dict[str, OptionQuote]:
        return map_tickers(self._get(TICKERS, {"instType": "OPTION", "instFamily": inst_family},
                                     "tickers"))

    def mark_prices(self, inst_family: str) -> dict[str, float]:
        return map_mark_prices(self._get(MARK_PRICE, {"instType": "OPTION",
                                                      "instFamily": inst_family}, "mark-price"))

    def index_price(self, inst_id: str) -> tuple[float, datetime] | None:
        """Current index price and its time (as OkxMarketClient.index_ticker, without its long
        backoff — this answers a page request)."""
        resp = self._get(INDEX_TICKERS, {"instId": inst_id}, "index-tickers")
        for r in resp.get("data") or []:
            if r.get("instId") == inst_id and _num(r.get("idxPx")) is not None:
                return float(r["idxPx"]), _ts(r.get("ts")) or datetime.now(UTC)
        return None
