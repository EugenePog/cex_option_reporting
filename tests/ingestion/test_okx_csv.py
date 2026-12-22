"""OKX statement CSV → bronze (option positions only): parsing, rebuilding positions, the duplicate
rules and the bronze rows — pure, no database (app/ingestion/okx_csv.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.ingestion.okx_csv import (
    ACTION_CODES,
    Existing,
    StatementError,
    account_check,
    bronze_rows,
    build_positions,
    decide,
    parse_tz,
    read_statement,
)

BOM = "\ufeff"
HEADER = ("id,Order id,Time,Trade Type,Symbol,Action,Amount,Trading Unit,Filled Price,PnL,Fee,"
          "Fee Unit,Position Change,Position Balance,Balance Change,Balance,Balance Unit,"
          "Filled_price-USD,Pnl-USD,Fee-USD,Balance-USD,Balance_change-USD")
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def row(bid, oid, t, typ, sym, action, amt, px, pnl="0", fee="0", unit="BTC"):
    return (f"{bid},{oid},{t},{typ},{sym},{action},{amt},cont,{px},{pnl},{fee},{unit},"
            f"0,0,0,0,{unit},0,0,0,0,0")


# the shapes of the attached sample (times in UTC+8: expiry at 16:00 = 08:00 UTC)
ROWS = [
    # long put, bought, exercised at expiry
    row(101, 9101, "2026-05-17 04:09:15", "Option", "BTC-USD-260518-78250-P", "Buy", 1, "0.007",
        fee="-0.0000025"),
    row(102, 0, "2026-05-18 16:00:29", "Option", "BTC-USD-260518-78250-P", "Exercised", 1,
        "76983.28", pnl="0.00009454"),
    # short call: two sells, one bought back, the rest expired OTM
    row(201, 9201, "2026-06-08 23:29:47", "Option", "BTC-USD-260626-67000-C", "Sell", 1, "0.017",
        fee="-0.000003"),
    row(202, 9202, "2026-06-08 23:50:52", "Option", "BTC-USD-260626-67000-C", "Sell", 1, "0.0165",
        fee="-0.000003"),
    row(203, 9203, "2026-06-14 04:42:40", "Option", "BTC-USD-260626-67000-C", "Buy", 1, "0.0115",
        pnl="0.0000525", fee="-0.000003"),
    row(204, 0, "2026-06-26 16:00:26", "Option", "BTC-USD-260626-67000-C", "Expired OTM", 1,
        "60517.35", pnl="0.0001675"),
    # short put closed by a trade before expiry
    row(301, 9301, "2026-06-14 01:21:30", "Option", "BTC-USD-260626-64000-P", "Sell", 1, "0.028",
        fee="-0.000003"),
    row(302, 9302, "2026-06-20 01:21:30", "Option", "BTC-USD-260626-64000-P", "Buy", 1, "0.01",
        pnl="0.00018", fee="-0.000003"),
    # still open at the end of the file
    row(401, 9401, "2026-12-05 01:18:47", "Option", "BTC-USD-270129-48000-P", "Buy", 2, "0.0765",
        fee="-0.000005"),
    # not options — skipped
    row(501, 0, "2026-12-17 16:00:00", "Swap", "BTC-USDT-SWAP", "Funding fee expense", 2,
        "45202.6", pnl="-0.055", unit="USDT"),
    row(502, 9502, "2026-05-16 03:23:02", "Transfer", "", "Transfer in", 0, "0", unit="USDT"),
]


def write(tmp_path, rows=ROWS, meta="UID:746036860484731745,Account Type:Sub,Time Zone:UTC+8",
          header=HEADER, name="statement.csv"):
    p = tmp_path / name
    p.write_text("\n".join(BOM + line for line in [meta, header, *rows]) + "\n", encoding="utf-8")
    return p


def positions(tmp_path, rows=ROWS):
    st = read_statement(write(tmp_path, rows))
    return st, {p.inst_id: p for p in build_positions(st.options)}


# --------------------------------------------------------------------------- reading
def test_reads_header_options_only_and_converts_time_to_utc(tmp_path):
    st = read_statement(write(tmp_path))
    assert (st.uid, st.account_type, st.tz_text, st.rows) == ("746036860484731745", "Sub",
                                                              "UTC+8", 11)
    assert len(st.options) == 9 and st.skipped == {"Swap": 1, "Transfer": 1}
    expiry = next(r for r in st.options if r.bill_id == "102")
    assert expiry.at == datetime(2026, 5, 18, 8, 0, 29, tzinfo=UTC)      # 16:00 UTC+8 = 08:00 UTC
    assert expiry.order_id == "" and expiry.px == Decimal("76983.28")


@pytest.mark.parametrize("text, hours", [("UTC+8", 8), ("UTC+08:00", 8), ("UTC-5", -5),
                                         ("UTC", 0), ("utc+5:30", 5.5)])
def test_time_zones(text, hours):
    assert parse_tz(text).utcoffset(None) == timedelta(hours=hours)


def test_not_a_statement_is_refused(tmp_path):
    with pytest.raises(StatementError, match="not an OKX statement header"):
        read_statement(write(tmp_path, meta="id,Order id,Time"))
    with pytest.raises(StatementError, match="missing columns: Filled Price"):
        read_statement(write(tmp_path, header=HEADER.replace("Filled Price", "Price")))
    with pytest.raises(StatementError, match="unknown time zone"):
        read_statement(write(tmp_path, meta="UID:1,Account Type:Sub,Time Zone:CET"))


def test_fill_price_spelling_is_accepted(tmp_path):
    st = read_statement(write(tmp_path, header=HEADER.replace("Filled Price", "Fill Price")))
    assert st.options[0].px == Decimal("0.007")


# --------------------------------------------------------------------------- rebuilding
def test_positions_are_rebuilt_from_trades_and_expiries(tmp_path):
    _st, ps = positions(tmp_path)
    put = ps["BTC-USD-260518-78250-P"]
    assert (put.side, put.expired, put.problem) == ("long", True, None)
    assert put.opened_at == datetime(2026, 5, 16, 20, 9, 15, tzinfo=UTC)
    assert put.closed_at == datetime(2026, 5, 18, 8, 0, 29, tzinfo=UTC)
    call = ps["BTC-USD-260626-67000-C"]
    assert (call.side, call.max_qty, call.close_qty) == ("short", 2, 2)
    assert call.open_avg_px == Decimal("0.01675") and call.close_avg_px == Decimal("0.0115")
    assert call.pnl == Decimal("0.00022") and call.fee == Decimal("-0.000009")
    traded = ps["BTC-USD-260626-64000-P"]
    assert not traded.expired and traded.close_avg_px == Decimal("0.01")
    assert ps["BTC-USD-270129-48000-P"].closed_at is None                 # open at the end


@pytest.mark.parametrize("rows, problem", [
    ([row(1, 1, "2026-06-01 10:00:00", "Option", "BTC-USD-260626-64000-P", "Sell", 1, "0.02",
          pnl="0.0001")], "realizes PnL"),                                 # opened before the file
    ([row(1, 1, "2026-06-01 10:00:00", "Option", "BTC-USD-260626-64000-P", "Buy", 1, "0.02"),
      row(2, 2, "2026-06-02 10:00:00", "Option", "BTC-USD-260626-64000-P", "Sell", 3, "0.02",
          pnl="0.0001")], "flips the position"),
    ([row(1, 0, "2026-06-26 16:00:00", "Option", "BTC-USD-260626-64000-P", "Expired OTM", 1,
          "60000")], "without an open position"),
    ([row(1, 1, "2026-06-01 10:00:00", "Option", "BTC-USD-260626-64000-P", "Sell", 1, "0.02"),
      row(2, 0, "2026-06-26 16:00:00", "Option", "BTC-USD-260626-64000-P", "Expired OTM", 2,
          "60000")], "of 2 but the rebuilt position is 1"),
    ([row(1, 1, "2026-06-01 10:00:00", "Option", "BTC-USD-260626-64000-P", "Sell", 1, "0.02"),
      row(2, 0, "2026-06-26 16:00:00", "Option", "BTC-USD-260626-64000-P", "Exercised", 1,
          "60000")], "Exercised on a short position"),
    ([row(1, 1, "2026-06-01 10:00:00", "Option", "BTC-USD-260626-64000-P", "Liquidation", 1,
          "0.02")], "is not supported"),
])
def test_positions_that_cant_be_rebuilt_are_marked(tmp_path, rows, problem):
    _st, ps = positions(tmp_path, rows)
    assert problem in ps["BTC-USD-260626-64000-P"].problem
    assert [d.reason for d in decide(list(ps.values()), Existing(), NOW)] == ["unsupported"]


def test_a_problem_blocks_every_position_of_the_instrument(tmp_path):
    rows = [row(1, 1, "2026-06-01 10:00:00", "Option", "BTC-USD-260626-64000-P", "Sell", 1, "0.02"),
            row(2, 2, "2026-06-02 10:00:00", "Option", "BTC-USD-260626-64000-P", "Buy", 1, "0.01",
                pnl="0.0001"),
            row(3, 3, "2026-06-03 10:00:00", "Option", "BTC-USD-260626-64000-P", "Buy", 1, "0.01",
                pnl="0.0001")]                       # second "opening" realizes PnL
    st = read_statement(write(tmp_path, rows))
    ps = build_positions(st.options)
    assert len(ps) == 2 and all(p.problem for p in ps)


# --------------------------------------------------------------------------- duplicate rules
def _by_inst(ds):
    return {d.position.inst_id: d.reason for d in ds}


def test_without_api_data_closed_old_positions_load(tmp_path):
    _st, ps = positions(tmp_path)
    assert _by_inst(decide(list(ps.values()), Existing(), NOW)) == {
        "BTC-USD-260518-78250-P": "load", "BTC-USD-260626-67000-C": "load",
        "BTC-USD-260626-64000-P": "load", "BTC-USD-270129-48000-P": "open"}


def test_each_duplicate_rule(tmp_path):
    _st, ps = positions(tmp_path)
    call = ps["BTC-USD-260626-67000-C"]
    put = ps["BTC-USD-260518-78250-P"]
    traded = ps["BTC-USD-260626-64000-P"]
    ex = Existing(
        api_closed={call.inst_id: [(call.opened_at + timedelta(seconds=30),
                                    call.closed_at + timedelta(seconds=40))]},
        api_open_seen={put.inst_id: [put.opened_at + timedelta(hours=3)]},
        api_fill_bills={"302"})
    got = _by_inst(decide(list(ps.values()), ex, NOW))
    assert got["BTC-USD-260626-67000-C"] == "api_closed_position"
    assert got["BTC-USD-260518-78250-P"] == "api_open_position"
    assert got["BTC-USD-260626-64000-P"] == "api_fills"
    # same order id instead of the bill id
    ex2 = Existing(api_fill_orders={(traded.inst_id, "9301")})
    assert _by_inst(decide([traded], ex2, NOW))[traded.inst_id] == "api_fills"
    # an API position of the same instrument that doesn't overlap is not a duplicate
    ex3 = Existing(api_closed={call.inst_id: [(call.closed_at + timedelta(days=2),
                                               call.closed_at + timedelta(days=3))]})
    assert _by_inst(decide([call], ex3, NOW))[call.inst_id] == "load"


def test_reimport_is_a_noop_and_recent_positions_are_left_to_the_api(tmp_path):
    _st, ps = positions(tmp_path)
    call = ps["BTC-USD-260626-67000-C"]
    assert call.ext_id == "csv-201"
    assert decide([call], Existing(imported={"csv-201"}), NOW)[0].reason == "already_imported"
    soon = call.closed_at + timedelta(days=30)
    assert decide([call], Existing(), soon)[0].reason == "too_recent"
    assert decide([call], Existing(), soon, min_age_days=10)[0].reason == "load"


def test_account_check():
    assert not account_check(56, 0, {"OKX_K/(main)": 40}).ok
    assert account_check(56, 56, {}).ok
    unknown = account_check(56, 0, {})
    assert unknown.ok and "can't be confirmed" in unknown.message


def test_account_check_points_to_the_one_other_account():
    chk = account_check(56, 0, {"OKX_M_BOX/(main)": 2})
    chk.elsewhere = {"401": ("OKX_M_BOX", "", "history"), "204": ("OKX_M_BOX", "", "backfill")}
    assert chk.suggest == ("OKX_M_BOX", "")
    chk.elsewhere["101"] = ("OKX_K", "", "history")
    assert chk.suggest is None                      # two other accounts: no single suggestion


def test_api_fill_under_another_account_is_still_a_duplicate(tmp_path):
    # OKX bill / order ids are unique across accounts: a forced import under the wrong label
    # must not load a trade the API stored under the right one
    _st, ps = positions(tmp_path)
    traded = ps["BTC-USD-260626-64000-P"]
    ex = Existing(api_fill_bills={"301"}, fill_elsewhere={"301": "OKX_M_BOX/(main)"})
    d = decide([traded], ex, NOW)[0]
    assert d.reason == "api_fills" and d.detail == "bill 301 under OKX_M_BOX/(main)"
    ex2 = Existing(api_fill_orders={(traded.inst_id, "9302")},
                   fill_elsewhere={(traded.inst_id, "9302"): "OKX_M_BOX/(main)"})
    assert decide([traded], ex2, NOW)[0].detail == "order 9302 under OKX_M_BOX/(main)"


def test_report_lists_bills_found_elsewhere_and_a_forced_override(tmp_path):
    from app.ingestion.okx_csv_import import ImportReport, format_report

    st, ps = positions(tmp_path)
    chk = account_check(len(st.options), 0, {"OKX_M_BOX/(main)": 2})
    chk.elsewhere = {"401": ("OKX_M_BOX", "", "backfill"), "204": ("OKX_M_BOX", "", "history")}
    rep = ImportReport(statement=st, label="OKX_K_BOX", subacct="", subaccount_id=5,
                       cex_code="OKX", dry_run=True, min_age_days=90, account=chk,
                       decisions=decide(list(ps.values()), Existing(), NOW))
    lines = format_report(rep).splitlines()
    found = [ln for ln in lines if " bill " in ln]
    assert lines[3].startswith("Account check: STOP — 2 of the file's")
    assert "BTC-USD-260626-67000-C" in found[0]     # oldest first
    assert found[0].endswith("bill 204 → OKX_M_BOX/(main), API history  · its position: LOAD")
    assert found[1].endswith("bill 401 → OKX_M_BOX/(main), API backfill  · its position: skip — "
                             "still open at the end of the file")
    assert any("probably OKX_M_BOX/(main)'s — check with: make import-okx-csv FILE=… "
               "LABEL=OKX_M_BOX DRY=1" in ln for ln in lines)
    rep.forced = True
    assert "Account check: STOP overridden (--force-account)" in format_report(rep)


# --------------------------------------------------------------------------- bronze rows
def test_bronze_rows_look_like_the_api(tmp_path):
    st, ps = positions(tmp_path)
    rows = bronze_rows(ps["BTC-USD-260626-67000-C"], st)
    c = rows.closed
    assert c["ext_id"] == "csv-201"
    assert c["pos_opened_at"] == datetime(2026, 6, 8, 15, 29, 47, tzinfo=UTC)
    assert c["captured_at"] == datetime(2026, 6, 26, 8, 0, 26, tzinfo=UTC)
    p = c["payload"]
    assert (p["posId"], p["direction"], p["openMaxPos"], p["closeTotalPos"]) == (
        "csv-201", "short", "2", "2")
    assert (p["openAvgPx"], p["closeAvgPx"], p["pnl"], p["fee"], p["realizedPnl"]) == (
        "0.01675", "0.0115", "0.00022", "-0.000009", "0.000211")
    assert p["cTime"] == str(int(datetime(2026, 6, 8, 15, 29, 47, tzinfo=UTC).timestamp() * 1000))
    assert p["_import"]["uid"] == "746036860484731745" and p["_import"]["expired"] is True
    assert [f["trade_id"] for f in rows.fills] == ["csv-201", "csv-202", "csv-203"]
    f = rows.fills[2]["payload"]
    assert (f["side"], f["fillSz"], f["fillPx"], f["fillPnl"], f["billId"], f["ordId"]) == (
        "buy", "1", "0.0115", "0.0000525", "203", "9203")
    assert "fillIdxPx" not in f                       # priced at the index candle downstream
    bills = {b["bill_id"]: b["payload"] for b in rows.bills}
    assert set(bills) == {"201", "202", "203", "204"}
    assert (bills["204"]["type"], bills["204"]["subType"], bills["204"]["px"]) == (
        "3", "172", "60517.35")                        # the settlement price
    assert bills["204"]["_import"]["action"] == "Expired OTM"


def test_all_expired_has_no_close_price(tmp_path):
    st, ps = positions(tmp_path)
    p = bronze_rows(ps["BTC-USD-260518-78250-P"], st).closed["payload"]
    assert p["closeAvgPx"] == "" and p["realizedPnl"] == "0.00009204"


def test_action_codes_cover_every_option_action():
    assert set(ACTION_CODES) == {"Buy", "Sell", "Exercised", "Counterparty exercised",
                                 "Expired OTM"}


def test_offset_without_utc_name_is_still_utc_aware(tmp_path):
    st = read_statement(write(tmp_path, meta="UID:1,Account Type:Main,Time Zone:UTC"))
    assert st.options[0].at.tzinfo is not None
    assert st.options[0].at.utcoffset() == UTC.utcoffset(None)
