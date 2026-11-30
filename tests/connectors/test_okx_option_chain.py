"""build 26 — OKX public option chain (instruments / tickers / mark price / index) — no network."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.connectors.okx.client import OkxError, OkxTransientError
from app.connectors.okx.option_chain import (
    OkxOptionChain,
    map_instruments,
    map_mark_prices,
    map_tickers,
)

EXP_MS = 1798099200000          # 2026-12-24 08:00 UTC


def ok(data):
    return {"code": "0", "msg": "", "data": data}


def test_map_instruments_keeps_options_with_strike_and_expiry():
    rows = map_instruments(ok([
        # as OKX sends BTC-USD options: ctVal 1 × ctMult 0.01 = 0.01 BTC per contract
        {"instId": "BTC-USD-261224-60000-C", "optType": "C", "stk": "60000", "expTime": str(EXP_MS),
         "ctVal": "1", "ctMult": "0.01", "lotSz": "1", "minSz": "1", "state": "live"},
        {"instId": "BTC-USD-261224-60000-P", "optType": "P", "stk": "60000", "expTime": str(EXP_MS),
         "ctVal": "1", "ctMult": "0.01", "lotSz": "1", "minSz": "1", "state": "live"},
        {"instId": "BTC-USD-SWAP", "optType": "", "stk": "", "expTime": ""},
    ]))
    assert [r.inst_id for r in rows] == ["BTC-USD-261224-60000-C", "BTC-USD-261224-60000-P"]
    r = rows[0]
    assert (r.opt_type, r.strike, r.lot_sz, r.state) == ("C", 60000.0, 1.0, "live")
    assert (r.ct_val, r.ct_mult, r.coin_per_contract) == (1.0, 0.01, 0.01)
    assert r.expires_at == datetime(2026, 12, 24, 8, 0, tzinfo=UTC)


def test_map_tickers_empty_side_is_none():
    q = map_tickers(ok([{"instId": "X", "bidPx": "0.0510", "askPx": "", "bidSz": "25", "askSz": "0",
                         "last": "0", "ts": str(EXP_MS)}]))["X"]
    assert (q.bid, q.ask, q.bid_sz, q.last) == (0.051, None, 25.0, None)
    marks = ok([{"instId": "X", "markPx": "0.0533"}, {"instId": "Y", "markPx": ""}])
    assert map_mark_prices(marks) == {"X": 0.0533}


def client(resps):
    calls = []

    def http_get(url, params):
        calls.append((url.rsplit("/api/v5/", 1)[1], dict(params)))
        r = resps.pop(0)
        return r

    return OkxOptionChain(http_get=http_get, min_interval=0, sleep=lambda _s: None), calls


def test_requests_use_the_instrument_family():
    c, calls = client([ok([]), ok([]), ok([]), ok([{"instId": "BTC-USD", "idxPx": "59099.7",
                                                     "ts": str(EXP_MS)}])])
    assert c.instruments("BTC-USD") == [] and c.tickers("BTC-USD") == {}
    assert c.mark_prices("BTC-USD") == {}
    assert c.index_price("BTC-USD")[0] == 59099.7
    assert calls == [("public/instruments", {"instType": "OPTION", "instFamily": "BTC-USD"}),
                     ("market/tickers", {"instType": "OPTION", "instFamily": "BTC-USD"}),
                     ("public/mark-price", {"instType": "OPTION", "instFamily": "BTC-USD"}),
                     ("market/index-tickers", {"instId": "BTC-USD"})]


def test_one_retry_on_transient_then_error():
    busy = {"code": "50011", "msg": "Too Many Requests", "data": []}
    c, calls = client([busy, ok([])])
    assert c.tickers("BTC-USD") == {} and len(calls) == 2
    c, _ = client([busy, busy])
    with pytest.raises(OkxTransientError):
        c.tickers("BTC-USD")
    c, _ = client([{"code": "51001", "msg": "Instrument ID does not exist", "data": []}])
    with pytest.raises(OkxError):
        c.instruments("NOPE-USD")
