"""Build 36 — silver → gold speed-ups, without a database: numeric values written by COPY exactly as
the old ORM inserts stored them, the bulk insert's no-op, the end-of-day unrealized sums and the
per-day SQL lookups (latest row per key and day).
"""
from __future__ import annotations

from collections import namedtuple
from datetime import UTC, date, datetime
from decimal import Decimal

from app.db.models_gold import PnlDaily
from app.pipelines import silver_to_gold as s2g


def test_num_text_float_as_postgres_float8_to_numeric():
    # the ORM sent floats as float8 and Postgres cast them to numeric with 15 significant digits
    assert s2g._num_text(0.1) == "0.1"
    assert s2g._num_text(1 / 3) == "0.333333333333333"
    assert s2g._num_text(123456789.123456789) == "123456789.123457"
    assert s2g._num_text(-2.5e-20) == "-2.5e-20"
    assert s2g._num_text(1e16) == "1e+16"
    assert s2g._num_text(0.0) == "0"
    assert s2g._num_text(float("nan")) == "NaN"
    assert s2g._num_text(float("inf")) == "Infinity"
    assert s2g._num_text(float("-inf")) == "-Infinity"


def test_num_text_decimal_and_int_exact():
    # values copied from silver (Decimal) or counts (int) went in exactly, scale included
    assert s2g._num_text(Decimal("0.10")) == "0.10"
    assert s2g._num_text(Decimal("0.000123456789012345678901")) == "0.000123456789012345678901"
    assert s2g._num_text(Decimal("65000")) == "65000"
    assert s2g._num_text(7) == "7"
    assert s2g._num_text(None) is None


def test_bulk_insert_no_rows_no_statement():
    assert s2g._bulk_insert(object(), PnlDaily, []) == 0      # session never used


Row = namedtuple("Row", "subaccount_id key d upl idx_px underlying captured_at")


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, _stmt):
        return iter(self.rows)


class _Rates:
    def rate(self, sub, ccy, d):
        return {"BTC": 50_000.0}.get(ccy, 1.0)


def test_eod_upl_sums_the_rows_of_each_key():
    at = datetime(2026, 12, 5, 23, 59, tzinfo=UTC)
    d = date(2026, 12, 5)
    rows = [
        Row(1, 7, d, Decimal("0.001"), Decimal("60000"), "BTC-USD", at),   # USD at its idx_px
        Row(1, 7, d, Decimal("-0.0004"), None, "BTC-USD", at),             # no idx_px: day rate
        Row(1, None, d, None, Decimal("60000"), "BTC-USD", at),            # NULL strategy, no upl
        Row(2, 7, d, Decimal("0.5"), None, None, at),                      # no underlying: rate 1
    ]
    level = s2g._eod_upl(_Session(rows), "sql", _Rates())
    assert level[(1, 7, d)] == (0.001 + -0.0004, 0.001 * 60000 + -0.0004 * 50_000.0)
    assert level[(1, None, d)] == (0.0, 0.0)
    assert level[(2, 7, d)] == (0.5, 0.5)


def test_day_lookups_take_the_last_row_of_each_key_and_day():
    for sql in (s2g._DAY_RATE_SQL, s2g._DAY_INDEX_SQL, s2g._EOD_EQUITY_SQL):
        assert "DISTINCT ON" in sql and "captured_at DESC" in sql
    assert s2g._DAY_INDEX_SQL.rstrip().endswith("id")             # same captured_at: lowest id
    for sql in (s2g._EOD_UPL_BY_COIN_SQL, s2g._EOD_UPL_BY_STRATEGY_SQL):
        assert "max(captured_at)" in sql and sql.rstrip().endswith("ORDER BY p.id")
    assert "IS NOT DISTINCT FROM k.strategy_id" in s2g._EOD_UPL_BY_STRATEGY_SQL   # NULL box


def test_rebuild_writes_no_orm_rows():
    import inspect
    src = inspect.getsource(s2g)
    assert "s.add(" not in src.replace("`s.add(", "")          # only the docstrings mention it
