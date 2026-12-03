"""build 26 — the admin Analyze tab: what-if merged into graph ① (no DB), the OKX cache, access."""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

import app.web.main as main
from app.domain.hedge import OptionLeg, hedge_profile, profile_at
from app.web.admin import analyze as A
from app.web.deps import CurrentUser, get_current_user

NOW = datetime(2026, 11, 29, 13, 0, tzinfo=UTC)
EXP = datetime(2027, 1, 29, 8, 0, tzinfo=UTC)
S0 = 59100.0


def _base():
    """A /price-boxes answer: one real box (key 0, strategy 5) with an open long put."""
    prof = hedge_profile([OptionLeg(52000, "P", 0.5)], 0.0, S0)
    return {
        "underlying": "BTC-USD", "coin": "BTC", "now": NOW.isoformat(),
        "range": [(NOW - timedelta(days=30)).isoformat(), (NOW + timedelta(days=1)).isoformat()],
        "boxes": [{"key": 0, "strategy_id": 5, "subaccount_id": 1, "name": "wing-hedge",
                   "color": "#9b7be0", "is_unassigned": False, "legend": "wing-hedge",
                   "started_at": (NOW - timedelta(days=12)).isoformat(), "ends_at": EXP.isoformat(),
                   "strike_lo": 52000.0, "strike_hi": 52000.0, "n_legs": 1, "n_open_legs": 1,
                   "size_coin": 0.5, "coin": "BTC", "label": "0.5 BTC",
                   "split": {"call_long": 0.0, "call_short": 0.0, "put_long": 0.5,
                             "put_short": 0.0}}],
        "legs": [{"id": 1, "box": 0, "inst_id": "BTC-USD-270129-52000-P", "strike": 52000.0}],
        "hedge": {"ref_px": S0, "legs": [{"id": 1, "box": 0, "strike": 52000.0}],
                  "boxes": {0: {"qty": 1.0, **prof, "open_cash": 120.0, "entry_shift": 120.0,
                                "realized": 0.0, "n_closed": 0, "n_no_cash": 0}}},
    }


def _leg(i, k, ot, qty, exp=EXP):
    return {"id": i, "inst_id": f"BTC-USD-{exp:%y%m%d}-{k}-{ot}", "opt_type": ot,
            "strike": float(k), "expires_at": exp, "qty": qty}


QUOTES = ({"BTC-USD-270129-72000-C": NS(bid=0.0255, ask=0.0275),
           "BTC-USD-270129-48000-P": NS(bid=None, ask=0.02)},
          {"BTC-USD-270129-48000-P": 0.019}, NOW)


def test_virtual_box_is_drawn_from_now_and_added_to_the_pnl_panel():
    items = [{"ref": "v:3", "kind": "v", "strategy_id": None, "subaccount_id": 1, "name": "what-if",
              "color": None, "q": 0.5, "real_q": None,
              "legs": [_leg(10, 72000, "C", -1.0), _leg(11, 48000, "P", -1.0)]}]
    out = A.merge_virtual(_base(), items, QUOTES, 0.01, NOW)
    b = out["boxes"][1]
    assert (b["key"], b["legend"], b["is_virtual"]) == (1, "what-if (virtual)", True)
    assert b["started_at"] == NOW.isoformat()
    assert (b["strike_lo"], b["strike_hi"], b["n_legs"]) == (48000.0, 72000.0, 2)
    assert b["split"] == {"call_long": 0.0, "call_short": 1.0, "put_long": 0.0, "put_short": 1.0}
    vl = [lg for lg in out["legs"] if lg.get("virtual")]
    assert [(lg["side"], lg["size_coin"], lg["opened_at"], lg["box"]) for lg in vl] == \
        [("short", 1.0, NOW.isoformat(), 1)] * 2
    assert vl[0]["cash_coin"] == pytest.approx(0.0255) and vl[0]["cash_src"] == "bid"
    assert vl[1]["cash_src"] == "mark"                  # no bid: the mark price
    h = out["hedge"]["boxes"][1]
    assert h["qty"] == 0.5 and h["n_virtual"] == 2
    assert h["open_cash"] == pytest.approx((0.0255 + 0.019) * S0)
    want = hedge_profile([OptionLeg(72000, "C", -1.0), OptionLeg(48000, "P", -1.0)], 0.0, S0)
    for s in (30000.0, 48000.0, S0, 80000.0):
        assert profile_at(h, s)["hedged"] == pytest.approx(profile_at(want, s)["hedged"])
    assert out["hedge"]["boxes"][0]["qty"] == 1.0       # the real box untouched
    assert out["range"][1] == (EXP + timedelta(days=1)).isoformat()   # room for the virtual legs
    assert out["virtual"]["n_legs"] == 2 and out["virtual"]["quotes_ok"]


def test_additions_to_a_real_box_widen_it_and_add_to_its_q():
    items = [{"ref": "s:5", "kind": "s", "strategy_id": 5, "subaccount_id": 1, "name": "wing-hedge",
              "color": "#9b7be0", "q": 0.5, "real_q": 1.0, "legs": [_leg(12, 72000, "C", -1.0)]}]
    out = A.merge_virtual(_base(), items, QUOTES, 0.01, NOW)
    assert len(out["boxes"]) == 1                       # no new box: the real one grows
    b = out["boxes"][0]
    assert (b["strike_lo"], b["strike_hi"], b["n_legs"], b["n_virtual"]) == (52000.0, 72000.0, 2, 1)
    assert b["size_coin"] == 1.5 and b["split"]["call_short"] == 1.0
    h = out["hedge"]["boxes"][0]
    assert h["qty"] == 1.5                              # real 1 + virtual 0.5
    assert h["open_cash"] == pytest.approx(120.0 + 0.0255 * S0)
    real = hedge_profile([OptionLeg(52000, "P", 0.5)], 0.0, S0)
    virt = hedge_profile([OptionLeg(72000, "C", -1.0)], 0.0, S0)
    for s in (40000.0, 60000.0, 90000.0):
        assert profile_at(h, s)["hedged"] == pytest.approx(profile_at(real, s)["hedged"]
                                                           + profile_at(virt, s)["hedged"])


def test_q_only_and_empty_additions():
    items = [{"ref": "s:9", "kind": "s", "strategy_id": 9, "subaccount_id": 1, "name": "other",
              "color": None, "q": 0.25, "real_q": 2.0, "legs": []},     # not in the period: Q only
             {"ref": "s:7", "kind": "s", "strategy_id": 7, "subaccount_id": 1, "name": "empty",
              "color": None, "q": None, "real_q": None, "legs": []}]    # nothing to show
    out = A.merge_virtual(_base(), items, None, 0.01, NOW)
    assert [b["ref"] for b in out["boxes"]] == ["s:5", "s:9"]          # legend entry for "other"
    other = out["boxes"][1]
    assert other["empty"] and other["legend"] == "other" and other["start_off"]
    assert set(out["hedge"]["boxes"]) == {0, 1}
    assert out["hedge"]["boxes"][1]["qty"] == 2.25
    assert out["range"] == _base()["range"] and not out["virtual"]["quotes_ok"]


def test_every_box_is_in_the_legend_with_a_ref():
    """build 26 rev 2: the legend selects the boxes — a new (empty) virtual box is listed and on,
    the account's real boxes with nothing in the period are listed and start off."""
    items = [{"ref": "v:3", "kind": "v", "strategy_id": None, "subaccount_id": 1, "name": "new",
              "color": "#e2632a", "q": None, "real_q": None, "legs": []}]
    real = [{"id": 5, "subaccount_id": 1, "name": "wing-hedge", "color": None, "real_q": 1.0},
            {"id": 8, "subaccount_id": 1, "name": "old box", "color": None, "real_q": 0.3}]
    out = A.merge_virtual(_base(), items, None, 0.01, NOW, real)
    by = {b["ref"]: b for b in out["boxes"]}
    assert list(by) == ["s:5", "v:3", "s:8"]            # wing-hedge drawn once, not duplicated
    assert not by["s:5"].get("empty")
    assert by["v:3"]["empty"] and not by["v:3"]["start_off"]
    assert by["v:3"]["legend"] == "new (virtual)"
    assert by["s:8"]["empty"] and by["s:8"]["start_off"]
    assert out["hedge"]["boxes"][by["s:8"]["key"]]["qty"] == 0.3       # counted once switched on


def test_no_quotes_counts_legs_without_cash():
    items = [{"ref": "v:3", "kind": "v", "strategy_id": None, "subaccount_id": 1, "name": "w",
              "color": None, "q": None, "real_q": None, "legs": [_leg(10, 72000, "C", 1.0)]}]
    out = A.merge_virtual(_base(), items, None, 0.01, NOW)
    assert out["hedge"]["boxes"][1]["n_no_cash"] == 1 and out["hedge"]["boxes"][1]["qty"] is None


def test_future_room():
    r = [(NOW - timedelta(days=30)).isoformat(), (NOW + timedelta(days=1)).isoformat()]
    assert A.future_room(r, NOW)[1] == (NOW + timedelta(days=30)).isoformat()
    far = [r[0], (NOW + timedelta(days=90)).isoformat()]
    assert A.future_room(far, NOW) == far


def test_market_cache_and_unavailable():
    calls = []

    class Fake:
        def tickers(self, fam):
            calls.append(fam)
            return {}

        def mark_prices(self, fam):
            return {}

        def instruments(self, fam):
            raise RuntimeError("down")

    m = A.OptionMarket(factory=Fake)
    m.quotes("BTC-USD")
    m.quotes("BTC-USD")
    assert calls == ["BTC-USD"]                         # cached for QUOTES_TTL
    with pytest.raises(A.MarketUnavailable):
        m.instruments("BTC-USD")


client = TestClient(main.app)


def test_analyze_api_requires_auth():
    assert client.get("/api/admin/analyze/price-boxes").status_code == 401
    r = client.get("/api/admin/analyze/chain", params={"underlying": "BTC-USD"})
    assert r.status_code == 401
    body = {"subaccount_id": 1, "underlying": "BTC-USD", "box": "v:1", "inst_id": "x", "total": 1}
    assert client.put("/api/admin/analyze/legs", json=body).status_code == 401
    assert client.post("/api/admin/analyze/boxes", json={**body, "name": "x"}).status_code == 401
    assert client.delete("/api/admin/analyze/boxes/1").status_code == 401


def test_analyze_api_is_admin_only():
    main.app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id=2, email="c@x", role="client", subaccount_ids=[1])
    try:
        assert client.get("/api/admin/analyze/boxes",
                          params={"subaccount": 1, "underlying": "BTC-USD"}).status_code == 403
        body = {"subaccount_id": 1, "underlying": "BTC-USD", "box": "v:1", "total": 1}
        assert client.put("/api/admin/analyze/q", json=body).status_code == 403
    finally:
        main.app.dependency_overrides.clear()


def test_analyze_page_is_admin_only(monkeypatch):
    monkeypatch.setattr(main, "get_optional_user",
                        lambda req: CurrentUser(id=2, email="c@x", role="client"))
    r = client.get("/analyze", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_old_analyze_endpoints_are_gone():
    assert client.get("/api/analyze").status_code == 404
    assert client.get("/api/deals").status_code == 404


def test_area_span_is_the_dashboards_rule_and_skips_empty_boxes():
    from app.web.admin.analyze import area_span
    d = {"candles": [{"l": 55000.0, "h": 60000.0}, {"l": 57000.0, "h": 81000.0}],
         "boxes": [{"strike_lo": 56000.0, "strike_hi": 80000.0},
                   {"strike_lo": None, "strike_hi": None, "empty": True}]}   # empty, legend only
    assert area_span(d) == 81000.0 - 55000.0                                  # not 81000 − 0
    one = {"candles": [], "boxes": [{"strike_lo": 70000.0, "strike_hi": 70000.0}]}
    assert area_span(one) == 7000.0
    empty = {"candles": [], "boxes": [{"strike_lo": None, "strike_hi": None, "empty": True}]}
    assert area_span(empty) is None


def test_box_premium_per_day_left_counts_the_virtual_legs():
    """build 27 — the box hover's premium (per day of the days left) includes its virtual legs,
    priced as if opened now; a virtual box gets one from its virtual legs alone."""
    left = (EXP - NOW).total_seconds() / 86400
    n = math.ceil(left)                                  # build 31: ÷ whole days left (60.8 → 61)
    base = _base()
    base["boxes"][0]["premium"] = {"coin": -0.30, "usd": -18000.0, "n_missing": 0,
                                   "start": (NOW - timedelta(days=12)).isoformat(),
                                   "end": EXP.isoformat()}
    items = [{"ref": "s:5", "kind": "s", "strategy_id": 5, "subaccount_id": 1, "name": "wing-hedge",
              "color": None, "q": None, "real_q": 1.0, "legs": [_leg(12, 72000, "C", -1.0)]},
             {"ref": "v:3", "kind": "v", "strategy_id": None, "subaccount_id": 1, "name": "what-if",
              "color": None, "q": None, "real_q": None,
              "legs": [_leg(10, 72000, "C", -1.0), _leg(11, 48000, "P", 2.0)]}]
    out = A.merge_virtual(base, items, QUOTES, 0.01, NOW)
    p = out["boxes"][0]["premium"]                       # real −0.30 + sold call at the bid
    assert p["virtual_coin"] == pytest.approx(0.0255)
    assert p["virtual_usd"] == pytest.approx(0.0255 * S0)
    assert p["coin"] == pytest.approx(-0.30 + 0.0255)
    assert p["usd"] == pytest.approx(-18000.0 + 0.0255 * S0)
    assert p["days_left"] == pytest.approx(left) and p["days_left_whole"] == n
    assert p["coin_per_day_left"] == pytest.approx((-0.30 + 0.0255) / n)
    assert p["usd_per_day_left"] == pytest.approx((-18000.0 + 0.0255 * S0) / n)
    assert p["days"] == pytest.approx(12 + left) and p["n_missing"] == 0
    v = out["boxes"][1]["premium"]                       # virtual box: + 0.0255 − 2 × 0.02 (ask)
    assert v["coin"] == pytest.approx(0.0255 - 0.04) and v["start"] == NOW.isoformat()
    assert v["days_left"] == pytest.approx(left) and v["days"] == pytest.approx(left)
    assert v["coin_per_day_left"] == pytest.approx((0.0255 - 0.04) / n)


def test_box_premium_without_a_price_or_index():
    p = A.merge_premium(None, [(None, None)], NOW, EXP)        # no quote at all
    assert p["coin"] is None and p["n_missing"] == 1 and p["coin_per_day_left"] is None
    p = A.merge_premium({"coin": -0.1, "usd": -6000.0, "start": NOW.isoformat(),
                         "end": EXP.isoformat(), "n_missing": 0}, [(0.02, None)], NOW, EXP)
    assert p["coin"] == pytest.approx(-0.08) and p["usd"] is None     # priced but no index: no USD
    ended = {"coin": -0.1, "usd": -6000.0, "start": NOW.isoformat(),
             "end": (NOW - timedelta(days=1)).isoformat(), "n_missing": 0}
    p = A.merge_premium(ended, [], NOW, NOW)
    assert p["days_left"] == 0.0 and p["coin_per_day_left"] is None   # ended


def test_virtual_legs_add_to_the_open_sums():
    """build 28 — the hover sums the OPEN legs (`split_open`); virtual legs are open."""
    base = _base()
    base["boxes"][0]["split_open"] = {"call_long": 0.0, "call_short": 0.0, "put_long": 0.5,
                                      "put_short": 0.0}
    base["boxes"][0].update(n_closed_legs=3, n_stale_legs=0)
    items = [{"ref": "s:5", "kind": "s", "strategy_id": 5, "subaccount_id": 1, "name": "wing-hedge",
              "color": None, "q": None, "real_q": 1.0, "legs": [_leg(12, 72000, "C", -1.0)]},
             {"ref": "v:3", "kind": "v", "strategy_id": None, "subaccount_id": 1, "name": "what-if",
              "color": None, "q": None, "real_q": None, "legs": [_leg(10, 72000, "C", 2.0)]},
             {"ref": "v:4", "kind": "v", "strategy_id": None, "subaccount_id": 1, "name": "empty",
              "color": None, "q": None, "real_q": None, "legs": []}]
    out = A.merge_virtual(base, items, QUOTES, 0.01, NOW)
    b, v, e = out["boxes"][0], out["boxes"][1], out["boxes"][2]
    assert b["split_open"] == {"call_long": 0.0, "call_short": 1.0, "put_long": 0.5,
                               "put_short": 0.0}
    assert (b["n_open_legs"], b["n_closed_legs"]) == (2, 3)
    assert v["split_open"]["call_long"] == 2.0 and (v["n_open_legs"], v["n_closed_legs"]) == (1, 0)
    assert e["split_open"] is None and e["n_closed_legs"] == 0
