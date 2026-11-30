"""build 26 — Analyze tab what-if: inputs, virtual legs' value now, profiles, the option chain."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from app.domain.hedge import OptionLeg, hedge_profile, profile_at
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

NOW = datetime(2026, 11, 29, 13, 0, tzinfo=UTC)


def test_box_ref():
    assert parse_box_ref("v:12") == ("v", 12) and parse_box_ref("s:5") == ("s", 5)
    for bad in ("", None, "x:1", "v:", "v:a", "5"):
        with pytest.raises(VirtualInputError):
            parse_box_ref(bad)


def test_quantity_cell_input():
    assert clean_total("", 0.01) == 0.0 and clean_total(None, 0.01) == 0.0
    assert clean_total("+1", 0.01) == 1.0 and clean_total("−0.5", 0.01) == -0.5
    assert clean_total("0,25", 0.01) == 0.25 and clean_total(" -1.2 ", None) == -1.2
    assert clean_total("0.01", 0.01) == 0.01 and clean_total("-0.07", 0.01) == -0.07
    with pytest.raises(VirtualInputError, match="multiple of 0.01"):
        clean_total("0.005", 0.01)
    for bad in ("abc", "1e9", "nan"):
        with pytest.raises(VirtualInputError):
            clean_total(bad, 0.01)


def test_q_input():
    assert clean_q_total("") is None and clean_q_total(None) is None
    assert clean_q_total("1.5") == 1.5 and clean_q_total(0) == 0.0
    with pytest.raises(VirtualInputError, match="≥ 0"):
        clean_q_total("-1")


def test_virtual_part_is_total_minus_real():
    assert virtual_part(-1.0, 0.0) == -1.0             # a virtual box: all virtual
    assert virtual_part(0.0, -0.5) == 0.5              # a real short closed virtually
    assert virtual_part(-0.5, -0.5) == 0.0             # back to the real size: nothing stored
    assert virtual_part(0.3, 0.1) == pytest.approx(0.2)
    assert q_total(None, None) is None and q_total(1.0, None) == 1.0
    assert q_total(1.0, 0.5) == 1.5 and q_total(None, 0.5) == 0.5 and q_total(1.0, -1.0) == 0.0


def test_entry_cash_buys_at_ask_sells_at_bid_mark_fallback():
    assert entry_cash(1.0, 0.05, 0.06, 0.055) == (pytest.approx(-0.06), "ask")
    assert entry_cash(-2.0, 0.05, 0.06, 0.055) == (pytest.approx(0.10), "bid")
    assert entry_cash(-1.0, None, 0.06, 0.055) == (pytest.approx(0.055), "mark")
    assert entry_cash(1.0, 0.05, None, None) == (None, None)


def test_merge_profile_adds_virtual_legs_to_the_box():
    s0 = 60000.0
    real = hedge_profile([OptionLeg(52000, "P", 0.5)], 0.0, s0)
    virt = [OptionLeg(72000, "C", -1.0)]
    m = merge_profile(real, virt, s0)
    for s in (40000.0, 52000.0, 60000.0, 72000.0, 90000.0):
        want = profile_at(real, s)["hedged"] + profile_at(hedge_profile(virt, 0.0, s0), s)["hedged"]
        assert profile_at(m, s)["hedged"] == pytest.approx(want)
    assert m["slope_above"]["hedged"] == pytest.approx(-1.0)
    assert merge_profile(None, virt, s0) == hedge_profile(virt, 0.0, s0)   # a box with only virtual


def test_split_add():
    legs = [OptionLeg(72000, "C", -1.0), OptionLeg(58000, "P", 1.0), OptionLeg(48000, "P", -1.0)]
    assert split_add(None, legs) == {"call_long": 0.0, "call_short": 1.0, "put_long": 1.0,
                                     "put_short": 1.0}
    assert split_add({"call_long": 0.5, "call_short": None, "put_long": 0.0, "put_short": 0.0},
                     legs[:1])["call_short"] is None   # unknown stays unknown


def _ins(exp, k, ot, state="live"):
    return NS(inst_id=f"BTC-USD-{exp:%y%m%d}-{k}-{ot}", opt_type=ot, strike=float(k),
              expires_at=exp, ct_val=0.01, lot_sz=1.0, min_sz=1.0, state=state)


def test_chain_expiries_future_live_sorted():
    e1, e2 = NOW + timedelta(days=1), NOW + timedelta(days=30)
    ins = [_ins(e2, 70000, "C"), _ins(e1, 60000, "P"), _ins(e1, 58000, "C"), _ins(e1, 60000, "C"),
           _ins(NOW - timedelta(hours=1), 60000, "C"), _ins(e2, 80000, "P", state="suspend")]
    ex = chain_expiries(ins, NOW)
    assert [e.expires_at for e in ex] == [e1, e2]
    assert ex[0].strikes == [58000.0, 60000.0] and set(ex[0].calls) == {58000.0, 60000.0}
    assert set(ex[0].puts) == {60000.0} and ex[1].strikes == [70000.0]
    assert lot_coin(ins) == pytest.approx(0.01) and lot_coin([]) is None


def test_lot_is_a_contract_in_coin_not_okx_ctval():
    """OKX options: ctVal 1 × ctMult 0.01 — the lot is 0.01 BTC, not 1 (bug of 29 Nov)."""
    okx = NS(ct_val=1.0, ct_mult=0.01, lot_sz=1.0)
    assert contract_coin(okx) == pytest.approx(0.01)
    assert lot_coin([okx]) == pytest.approx(0.01)
    no_mult = NS(ct_val=1.0, ct_mult=None, lot_sz=1.0)        # core.contract_size decides
    assert lot_coin([no_mult], ct_coin=0.01) == pytest.approx(0.01)
    assert lot_coin([], ct_coin=0.01) == 0.01                  # chain unreachable
    assert lot_coin([NS(ct_val=1.0, ct_mult=0.01, lot_sz=2.0)]) == pytest.approx(0.02)


def test_signed_sizes():
    rows = [("A", "short", 0.5), ("A", "long", 0.2), ("B", "long", -0.3), ("C", None, 1.0),
            ("D", "short", None)]
    assert signed_sizes(rows) == {"A": pytest.approx(-0.3), "B": pytest.approx(0.3)}
