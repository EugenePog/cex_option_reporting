"""build 24 — expiry by time, and a leg's / box's P&L for graph ①'s hover: premium − fees (opening)
+ closing (settlement / buy-backs / value now), coin and USD."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.pipelines.silver_to_gold import _close_type
from app.web.reports import _leg_pnl, _pnl_sum

EXP = datetime(2026, 11, 19, 8, 0, tzinfo=timezone.utc)


def approx(x):
    return pytest.approx(x, abs=1e-9)


def test_expiry_is_a_close_within_5_minutes_of_the_expiry():
    d = date(2026, 11, 19)
    assert _close_type(EXP + timedelta(seconds=28.9), d) == "expiry"     # the 65000-P of 19 Nov
    assert _close_type(EXP - timedelta(minutes=5), d) == "expiry"
    assert _close_type(EXP + timedelta(minutes=5), d) == "expiry"
    assert _close_type(EXP + timedelta(minutes=5, seconds=1), d) == "close"
    assert _close_type(EXP - timedelta(hours=3), d) == "close"           # bought back that morning
    assert _close_type(None, d) == "close" and _close_type(EXP, None) == "close"


def _leg(**kw):
    base = dict(status="closed", close_type="expiry", side="short", size_coin=0.01,
                entry_px=0.0105, upl=None, premium_net_coin=0.000102, premium_net_usd=6.5,
                close_net_coin=-0.000224, close_net_usd=-14.0,
                premium_fee_coin=None, premium_fee_usd=None,          # build 28: not split yet
                close_fee_coin=None, close_fee_usd=None)
    return SimpleNamespace(**{**base, **kw})


def test_closed_leg_pnl_is_premium_plus_settlement():
    p = _leg_pnl(_leg(), 60_000)
    assert p["coin"] == approx(-0.000122) and p["usd"] == approx(-7.5)
    assert p["close_kind"] == "settlement"
    assert _leg_pnl(_leg(close_type="close"), None)["close_kind"] == "closing"


def test_open_leg_adds_its_value_now_at_the_current_price():
    # short 0.01 sold at avgPx 0.0105, mark 0.004 → upl = (0.0105 − 0.004) × 0.01 = 0.000065;
    # value now = −0.004 × 0.01 = −0.00004 BTC, × 60,000 = −2.4 USD
    p = _leg_pnl(_leg(status="open", close_type=None, upl=0.000065, premium_net_coin=0.000105,
                      premium_net_usd=6.6, close_net_coin=0.0, close_net_usd=0.0), 60_000)
    assert p["close_kind"] == "value now"
    assert p["close_coin"] == approx(-0.00004) and p["close_usd"] == approx(-2.4)
    assert p["coin"] == approx(0.000065) and p["usd"] == approx(4.2)
    assert _leg_pnl(_leg(status="open", upl=None), 60_000) is None
    assert _leg_pnl(_leg(status="stale"), 60_000) is None
    assert _leg_pnl(_leg(premium_net_coin=None), 60_000) is None


def test_box_pnl_sums_its_legs():
    a, b = _leg_pnl(_leg(), 1.0), _leg_pnl(_leg(close_type="close"), 1.0)
    s = _pnl_sum([a, b, None])
    assert s["coin"] == approx(-0.000244) and s["usd"] == approx(-15.0)
    assert s["premium_usd"] == approx(13.0) and s["n_missing"] == 1
    assert s["close_kind"] == "settlement + closing"
    assert _pnl_sum([a, a])["close_kind"] == "settlement"
    assert _pnl_sum([None]) is None


def test_box_hover_shows_fees_on_their_own_line():
    """build 28 — with the fee split (0033): premium and closing without fees + fees; they add up
    to the same P&L. Without it (gold not rebuilt yet) there are no fee keys."""
    fee = dict(premium_fee_coin=-0.000003, premium_fee_usd=-0.2, close_fee_coin=-0.000002,
               close_fee_usd=-0.12)
    p = _leg_pnl(_leg(**fee), 60_000)
    assert p["fees_coin"] == approx(-0.000005) and p["fees_usd"] == approx(-0.32)
    assert p["premium_gross_coin"] == approx(0.000105) and p["premium_gross_usd"] == approx(6.7)
    assert p["close_gross_coin"] == approx(-0.000222) and p["close_gross_usd"] == approx(-13.88)
    assert (p["premium_gross_coin"] + p["close_gross_coin"] + p["fees_coin"]) == approx(p["coin"])
    assert (p["premium_gross_usd"] + p["close_gross_usd"] + p["fees_usd"]) == approx(p["usd"])
    assert "fees_coin" not in _leg_pnl(_leg(), 60_000)
    s = _pnl_sum([p, _leg_pnl(_leg(close_type="close", **fee), 1.0)])
    assert s["fees_coin"] == approx(-0.00001) and s["fees_usd"] == approx(-0.64)
    assert s["premium_gross_coin"] == approx(0.00021)
    assert _pnl_sum([p, _leg_pnl(_leg(), 1.0)])["fees_coin"] is None    # one leg not split yet


def test_box_counts_open_closed_stale():
    from app.web.reports import _leg_counts
    legs = [SimpleNamespace(status=x) for x in ("open", "closed", "closed", "stale", "open")]
    assert _leg_counts(legs) == {"n_closed_legs": 2, "n_stale_legs": 1}
    assert _leg_counts([]) == {"n_closed_legs": 0, "n_stale_legs": 0}


def test_box_hover_closing_and_value_now_apart():
    """build 29 — closing (trades / settlement) and value now (open legs) on their own lines;
    premium + closing + value now + fees = the P&L, coin and USD."""
    fee = dict(premium_fee_coin=-0.000003, premium_fee_usd=-0.2, close_fee_coin=-0.000002,
               close_fee_usd=-0.12)
    settled = _leg_pnl(_leg(**fee), 60_000)                          # closed at the expiry
    assert settled["has_closing"] and not settled["has_value"]
    assert settled["closing_kind"] == "settlement" and settled["value_coin"] == 0
    assert settled["closed_coin"] == approx(-0.000224)
    assert settled["closed_gross_coin"] == approx(-0.000222)
    traded = _leg_pnl(_leg(close_type="close", **fee), 60_000)
    assert traded["closing_kind"] == "closing"
    # open short, partly bought back (closing −0.00005 BTC / −3 USD), value now at 60k
    opened = _leg_pnl(_leg(status="open", close_type=None, upl=0.00002, entry_px=0.0105,
                           close_net_coin=-0.00005, close_net_usd=-3.0, **fee), 60_000)
    assert opened["has_value"] and opened["has_closing"]
    assert opened["value_coin"] == approx(0.00002 - 0.000105)
    assert opened["value_usd"] == approx((0.00002 - 0.000105) * 60_000)
    assert opened["closed_coin"] == approx(-0.00005)
    untouched = _leg_pnl(_leg(status="open", close_type=None, upl=0.0, close_net_coin=0.0,
                              close_net_usd=0.0, **fee), 60_000)
    assert untouched["has_value"] and not untouched["has_closing"]
    box = _pnl_sum([settled, traded, opened, untouched])
    assert box["has_closing"] and box["has_value"]
    assert box["closing_kind"] == "settlement + closing"
    for u in ("coin", "usd"):
        parts = (box[f"premium_gross_{u}"] + box[f"closed_gross_{u}"] + box[f"value_{u}"]
                 + box[f"fees_{u}"])
        assert parts == approx(box[u])
    # no fee split yet: premium − fees + closing (with its fees) + value now = the P&L
    plain = _pnl_sum([_leg_pnl(_leg(), 60_000), _leg_pnl(_leg(status="open", close_type=None,
                                                               upl=0.0), 60_000)])
    assert plain["fees_coin"] is None
    assert (plain["premium_coin"] + plain["closed_coin"] + plain["value_coin"]
            == approx(plain["coin"]))
    only_open = _pnl_sum([untouched])
    assert not only_open["has_closing"] and only_open["closing_kind"] == "closing"
