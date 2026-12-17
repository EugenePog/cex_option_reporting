"""Bronze -> Silver transform.

Reads raw bronze rows, resolves each to a core.subaccount (via cex_code + account_label +
subacct_name), parses inst_ids, joins greeks onto positions and upserts typed rows into the silver
tables. Idempotent: safe to re-run.

Strategy tagging is per POSITION LEG (one OKX position lifecycle, key = posId + cTime):
  1. legs are collected from bronze.raw_position (open side, latest snapshot) and
     bronze.raw_closed_position (closed side) and upserted into silver.position_leg;
  2. each leg's strategy is resolved ONCE — manual pin (core.strategy_link) > strategy_rule >
     unassigned (domain/strategy_rules.resolve_strategy);
  3. position_snapshot / closed_position rows inherit the leg's strategy_id + strategy_source;
     trade_fill rows only link to their leg (position_leg_id), matched by subaccount + inst_id +
     fill time inside the leg's [cTime, uTime] window (domain/legs.match_fill_to_leg).

Index candles (market data) are copied set-based and incrementally: only bronze.raw_index_candle
rows with an id above the highest silver.index_candle.bronze_id (see _transform_index_candles).

Build 15 (speed; same results):
  * every bronze table is read ONCE, in id order, and only the payload fields the transform uses
    are sent from Postgres (payload->>'field'); greeks (raw_opt_summary) are loaded only for the
    snapshot runs that have positions;
  * rows are written in bulk instead of one statement per row: per table, all rows are streamed
    with COPY into a temporary staging table and merged with ONE INSERT … SELECT … ON CONFLICT
    (measured: ~10× faster than multi-row VALUES batches of 1,000 rows, which spent most of their
    time building the huge statements in Python). Duplicate keys inside a table are collapsed
    first: the newest bronze row (highest id) wins;
  * ON CONFLICT … DO UPDATE … WHERE (columns) IS DISTINCT FROM (new values): an unchanged row is
    not rewritten (no dead tuples, no index / WAL churn). position_leg is the exception — it is
    small and its updated_at is the Box builder's "as of" time, so it is refreshed every run;
  * source_fingerprint() lets the pipeline loop skip the whole stage when nothing it reads has
    changed (see app/pipelines/runner.py).

Build 17 (alerts): a snapshot run that is STILL BEING WRITTEN (bronze.ingest_run status RUNNING,
started less than IN_PROGRESS_MAX ago) is left out of raw_position and of "the newest snapshot
run". The collector writes positions, then balances, then margin, then greeks, each in its own
transaction; before, a pipeline run that came between them saw the new positions but the previous
balance run as the newest one, marked every leg "stale", the box looked closed to the alerts worker
for one pipeline cycle — its price alerts were not checked and got re-armed (repeated messages).
Now such a run is picked up by the next pipeline run, once it has finished (its finish changes the
source fingerprint). A run still RUNNING after IN_PROGRESS_MAX (a crashed collector) counts as
finished again, so it can never freeze the legs; a run that ended in ERROR counts, as before.

Build 37 — two modes, same silver:
  * full (`run()`): everything above, unchanged — every bronze row read and merged again. Runs on
    `pipeline --mode full`, after every history collection (app.pipelines.runner
    .run_full_after_history), and whenever the incremental run cannot vouch for its state.
  * incremental (`run_incremental()`, the pm2 loop and the Box builder): processes only the bronze
    ingest runs it has not processed yet (silver.ingest_run_done). The unit is a FINISHED run — its
    finish_run is written after all its rows are committed, so a finished run is complete; a run
    still RUNNING after IN_PROGRESS_MAX counts as finished as in full mode, and is processed again
    if it finishes later. Per table only those runs' rows are read and merged.
  A position leg is merged from two halves kept in silver.position_leg.src — its latest position
  row (newest captured_at, then highest bronze id) and its positions-history row — by the same
  rules as the full run (`_apply_position`, `_apply_closed`, `_merge_leg`), so it can be updated
  from new rows alone. Every incremental run also:
    - re-resolves every leg's box (pin > rule > unassigned) and copies a changed box onto the leg's
      position_snapshot / closed_position rows (Box builder moves, new / deleted boxes, rules);
      rows without a leg are re-resolved when the boxes / rules fingerprint changed;
    - re-matches fills whose instrument got a new leg or a newly closed one, and the fills that have
      no leg yet; n_fills is recounted from silver.trade_fill, n_snapshots of legs touched by a run
      processed again from silver.position_snapshot (never added twice);
    - recomputes open / stale for every leg from the newest snapshot run per sub-account (state).
  It falls back to a full rebuild (logged with the reason) when it has no state yet, when
  SILVER_VERSION changed, when accounts / sub-accounts changed (rows skipped before may resolve now)
  or when a leg has no src. Nothing new and no core change → silver is skipped (candles still run).
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from functools import cache
from typing import Any, cast

from sqlalchemy import Float, Numeric, Table, func, select, text

from app.db.base import session_scope
from app.db.models import (
    IngestRun,
    RawBalance,
    RawBill,
    RawClosedPosition,
    RawIndexCandle,
    RawMargin,
    RawOptSummary,
    RawPosition,
    RawTradeFill,
)
from app.db.models_core import CexAccount, Strategy, StrategyLink, StrategyRule, Subaccount
from app.db.models_silver import (
    BalanceSnapshot,
    Bill,
    ClosedPosition,
    MarginSnapshot,
    PositionLeg,
    PositionSnapshot,
    TradeFill,
)
from app.domain.instruments import ParsedInstrument, parse_inst_id
from app.domain.legs import LegWindow, match_fill_to_leg
from app.domain.strategy_rules import Resolution, Rule, TagRecord, resolve_strategy

logger = logging.getLogger(__name__)

LegKey = tuple[str, int, str, datetime]   # (cex_code, subaccount_id, posId, cTime)

# build 37: bump when a change in this module changes what silver holds — the next incremental run
# then rebuilds silver in full instead of trusting rows built by the older code.
SILVER_VERSION = 1

# A RUNNING snapshot run younger than this is "still being written" and left out (build 17). A run
# takes seconds; one still RUNNING after this is a crashed collector and counts as finished.
IN_PROGRESS_MAX_MINUTES = 10
_IN_PROGRESS_SQL = (f"SELECT ingest_id FROM bronze.ingest_run WHERE status = 'RUNNING' "
                    f"AND started_at > now() - interval '{IN_PROGRESS_MAX_MINUTES} minutes'")



def _q(name: str) -> str:
    """Quote an identifier (silver column / constraint names are plain lower-case words)."""
    return '"' + name.replace('"', '""') + '"'


def _f(val: Any) -> float | None:
    try:
        return float(val) if val not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _ts(ms: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc) if ms else None
    except (TypeError, ValueError):
        return None


def _or(val: Any, default: Any) -> Any:
    """`payload.get(key, default)` for a field read with ->> (a missing key arrives as None)."""
    return default if val is None else val


@cache
def _parse(inst_id: str) -> ParsedInstrument:
    """parse_inst_id, cached — the same few instruments repeat in every snapshot."""
    return parse_inst_id(inst_id)


# --------------------------------------------------------------------------- #
# Lookups
# --------------------------------------------------------------------------- #
class _Lookups:
    """Resolves bronze rows to subaccounts, and legs to strategies (pins, rules, unassigned)."""

    def __init__(self, session) -> None:
        # (cex_code, account_label, subacct_name) -> subaccount_id
        self.subaccount: dict[tuple[str, str, str], int] = {}
        rows = session.execute(
            select(CexAccount.cex_code, CexAccount.label, Subaccount.subacct_name, Subaccount.id)
            .join(Subaccount, Subaccount.cex_account_id == CexAccount.id)
        ).all()
        for cex_code, label, subacct_name, sub_id in rows:
            self.subaccount[(cex_code, label, subacct_name or "")] = sub_id

        # subaccount_id -> [Rule], and subaccount_id -> unassigned strategy_id
        # rules of deleted boxes (core.strategy.deleted_at, 0018) no longer apply
        self.rules: dict[int, list[Rule]] = {}
        for r in session.execute(
            select(StrategyRule).join(Strategy, Strategy.id == StrategyRule.strategy_id)
            .where(Strategy.deleted_at.is_(None))
        ).scalars():
            self.rules.setdefault(r.subaccount_id, []).append(
                Rule(strategy_id=r.strategy_id, priority=r.priority, match_json=r.match_json or {})
            )
        self.unassigned: dict[int, int] = {}
        for s in session.execute(
            select(Strategy).where(Strategy.name == "unassigned", Strategy.deleted_at.is_(None))
        ).scalars():
            self.unassigned[s.subaccount_id] = s.id

        # current manual pins: leg key -> (strategy_link.id, strategy_id). Highest precedence.
        self.pins: dict[LegKey, tuple[int, int]] = {}
        # (a pin to a deleted box is ignored → rules decide; deleting a box re-pins its legs first)
        for link in session.execute(
            select(StrategyLink).join(Strategy, Strategy.id == StrategyLink.strategy_id)
            .where(StrategyLink.superseded_at.is_(None), StrategyLink.action == "pin",
                   Strategy.deleted_at.is_(None))
        ).scalars():
            key = (link.cex_code, link.subaccount_id, link.pos_id, link.pos_opened_at)
            self.pins[key] = (link.id, link.strategy_id)

    def resolve_subaccount(self, cex_code: str, account_label: str, subacct_name: str) -> int | None:
        return self.subaccount.get((cex_code, account_label, subacct_name or ""))

    def resolve_leg(self, key: LegKey, rec: TagRecord) -> tuple[Resolution, int | None]:
        """(Resolution, strategy_link_id) for a leg: pin > rule > unassigned."""
        sub_id = key[1]
        pin = self.pins.get(key)
        res = resolve_strategy(self.rules.get(sub_id, []), rec, self.unassigned.get(sub_id),
                               pinned_strategy_id=pin[1] if pin else None)
        return res, (pin[0] if pin else None)

    def resolve_unkeyed(self, subaccount_id: int, rec: TagRecord) -> Resolution:
        """Rows that can't be tied to a leg (no posId/cTime in the payload): rules only."""
        return resolve_strategy(self.rules.get(subaccount_id, []), rec,
                                self.unassigned.get(subaccount_id))


# --------------------------------------------------------------------------- #
# Reading bronze (build 15: each table once, only the payload fields used)
# --------------------------------------------------------------------------- #
def _read(session, model, fields: Sequence[str] = (), *, json_fields: Sequence[str] = (),
          extra: Sequence = (), where=None) -> list:
    """Rows of a bronze table in id order: the common columns, `extra` columns, and each payload
    field as text (`p_<field>`, = payload->>'<field>') or as JSON (`j_<field>`)."""
    cols = [model.id, model.cex_code, model.account_label, model.subacct_name, model.ingest_id,
            model.captured_at, *extra]
    cols += [model.payload[f].astext.label(f"p_{f}") for f in fields]
    cols += [model.payload[f].label(f"j_{f}") for f in json_fields]
    q = select(*cols).order_by(model.id)
    if where is not None:
        q = q.where(where)
    return session.execute(q).all()


_POS_FIELDS = ("posId", "cTime", "instId", "pos", "upl", "fee", "idxPx", "avgPx", "ccy", "markPx",
               "notionalUsd", "optVal", "deltaBS", "gammaBS", "thetaBS", "vegaBS",
               "pnl", "realizedPnl")                 # build 21: realized PnL of open positions
_GREEK_FIELDS = ("instId", "markPx", "fwdPx", "delta", "gamma", "theta", "vega", "markVol")
_CLOSED_FIELDS = ("cTime", "instId", "direction", "openMaxPos", "closeTotalPos", "openAvgPx",
                  "closeAvgPx", "uTime", "type", "realizedPnl", "pnl", "fee", "ccy")
_FILL_FIELDS = ("ts", "fillTime", "instId", "side", "fillSz", "fillPx", "fee", "feeCcy", "fillPnl",
                "fillIdxPx")                         # build 21: index price at the trade
_BILL_FIELDS = ("instId", "type", "subType", "px", "pnl", "fee", "ccy", "ts")
_BAL_FIELDS = ("ccy", "eq", "availEq", "availBal", "eqUsd")
_MARGIN_FIELDS = ("imr", "mmr", "mgnRatio", "totalEq", "ccy", "eqUsd")


@dataclass
class _Bronze:
    positions: list
    closed: list
    fills: list
    in_progress: frozenset[str] = frozenset()     # ingest_ids of runs still being written


def _in_progress_runs(session) -> frozenset[str]:
    return frozenset(session.execute(text(_IN_PROGRESS_SQL)).scalars())


# build 37: the incremental run reads only the rows of the runs it processes — their ingest_ids are
# put in this temporary table (`_stage_runs`), every bronze read then filters on it (ingest_id is
# indexed on every raw_* table)
_RUNS_TABLE = "_silver_runs"


def _runs_filter():
    return text(f"ingest_id IN (SELECT ingest_id FROM {_RUNS_TABLE})")


def _read_bronze(session, where=None) -> _Bronze:
    """raw_position / raw_closed_position / raw_trade_fill, each read once — all rows (full run) or
    only the rows `where` selects (incremental: the runs being processed)."""
    running = _in_progress_runs(session)     # same snapshot as the reads below (run())
    return _Bronze(
        positions=[r for r in _read(session, RawPosition, _POS_FIELDS, where=where)
                   if r.ingest_id not in running],
        in_progress=running,
        closed=_read(session, RawClosedPosition, _CLOSED_FIELDS, where=where,
                     extra=(RawClosedPosition.ext_id, RawClosedPosition.pos_opened_at)),
        fills=_read(session, RawTradeFill, _FILL_FIELDS, where=where,
                    extra=(RawTradeFill.inst_id, RawTradeFill.trade_id)),
    )


# --------------------------------------------------------------------------- #
# Writing silver (build 15: bulk COPY + one merge per table, unchanged rows untouched)
# --------------------------------------------------------------------------- #
def _dedupe(rows: list[dict], key: Sequence[str], nulls_conflict: bool = False) -> list[dict]:
    """Collapse rows sharing a conflict key; the LAST one wins (Postgres refuses to update one row
    twice in a statement). Rows come in bronze-id order, so the newest bronze row wins — before
    build 15 rows were upserted one by one in the table's physical order, which is the id order in
    practice but not guaranteed. A key holding NULL never conflicts in Postgres unless the
    constraint is NULLS NOT DISTINCT (`nulls_conflict`), so such rows are all kept."""
    uniq: dict[tuple, dict] = {}
    loose: list[dict] = []
    for r in rows:
        k = tuple(r[c] for c in key)
        if not nulls_conflict and any(v is None for v in k):
            loose.append(r)
        else:
            uniq.pop(k, None)          # re-insert so the dict order follows the last occurrence
            uniq[k] = r
    return loose + list(uniq.values())


@dataclass
class _MergeSql:
    stage: str          # temp staging table
    create: str         # CREATE TEMP TABLE … (same columns; numeric staged as double precision)
    copy: str           # COPY … FROM STDIN
    merge: str          # INSERT … SELECT … ON CONFLICT … DO UPDATE … [WHERE … IS DISTINCT FROM …]


def _merge_sql(table, cols: Sequence[str], key: Sequence[str], constraint: str | None = None,
               compare: bool = True) -> _MergeSql:
    """SQL for one bulk upsert of `cols` into `table` through a staging table."""
    upd = [c for c in cols if c not in key and c != "id"]
    # Numeric columns are staged as double precision: the values are Python floats, and float8 →
    # numeric is exactly the conversion the row-by-row upserts (float parameters) went through.
    as_float = {c.name for c in table.columns
                if isinstance(c.type, Numeric) and not isinstance(c.type, Float)}
    stage = f"_stage_{table.name}"
    col_list = ", ".join(_q(c) for c in cols)
    stage_cols = ", ".join(f"{_q(c)}::double precision AS {_q(c)}" if c in as_float else _q(c)
                           for c in cols)
    target = f"ON CONSTRAINT {_q(constraint)}" if constraint else f"({', '.join(map(_q, key))})"
    merge = (f"INSERT INTO {table.fullname} AS t ({col_list}) SELECT {col_list} FROM {stage} "
             f"ON CONFLICT {target} DO UPDATE SET "
             + ", ".join(f"{_q(c)} = EXCLUDED.{_q(c)}" for c in upd))
    if compare and upd:
        merge += (f" WHERE ({', '.join('t.' + _q(c) for c in upd)}) IS DISTINCT FROM "
                  f"({', '.join('EXCLUDED.' + _q(c) for c in upd)})")
    return _MergeSql(
        stage=stage,
        create=(f"CREATE TEMP TABLE {stage} ON COMMIT DROP AS "
                f"SELECT {stage_cols} FROM {table.fullname} WITH NO DATA"),
        copy=f"COPY {stage} ({col_list}) FROM STDIN",
        merge=merge,
    )


def _upsert_many(session, model, rows: list[dict], key: Sequence[str], *,
                 constraint: str | None = None, nulls_conflict: bool = False,
                 compare: bool = True) -> int:
    """Bulk INSERT … ON CONFLICT DO UPDATE; returns the rows inserted or changed.

    `key` = the conflict columns (duplicates collapsed by _dedupe). All rows are streamed with COPY
    into a temporary staging table and merged with one statement. With `compare`, a row whose
    values are all unchanged is not rewritten (and not counted)."""
    if not rows:
        return 0
    rows = _dedupe(rows, key, nulls_conflict)
    cols = list(rows[0])
    sql = _merge_sql(model.__table__, cols, key, constraint, compare)
    # psycopg's own connection — the session's, so this is the same transaction
    raw = session.connection().connection.driver_connection
    with raw.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS {sql.stage}")
        cur.execute(sql.create)
        with cur.copy(sql.copy) as copy:
            for r in rows:
                copy.write_row([r[c] for c in cols])
        cur.execute(sql.merge)
        changed = cur.rowcount
        cur.execute(f"DROP TABLE {sql.stage}")
    return max(changed, 0)


# --------------------------------------------------------------------------- #
# Position legs (built first — every other position-type row hangs off a leg)
# --------------------------------------------------------------------------- #
@dataclass
class _Open:
    """build 37 — the open half of a leg: its latest bronze.raw_position row (newest captured_at,
    then the highest bronze id — what the full run's `>=` scan in id order ends on)."""
    at: datetime                    # captured_at → last_seen_at
    bid: int                        # bronze id (tie-break on the same captured_at)
    ing: str                        # ingest_id → last_ingest_id (open vs stale)
    upl: float | None
    fee: float | None
    idx: float | None               # → idx_px (also kept once the leg is closed)
    side: str | None
    size: float | None
    entry: float | None
    ccy: str | None                 # the row's ccy, else the one carried from earlier rows


@dataclass
class _Closed:
    """build 37 — the closed half: the leg's bronze.raw_closed_position (positions-history) row."""
    bid: int
    side: str                       # direction, lower-case ('' when missing)
    size: float | None              # openMaxPos or closeTotalPos
    entry: float | None
    exit: float | None
    closed_at: datetime | None
    type: str | None
    rpnl: float | None
    fee: float | None
    ccy: str | None


@dataclass
class _Leg:
    key: LegKey
    inst_id: str
    side: str | None = None
    status: str = "stale"           # open | closed | stale (vanished from snapshots, no close yet)
    size: float | None = None
    entry_px: float | None = None
    exit_px: float | None = None
    closed_at: datetime | None = None
    close_type: str | None = None
    last_seen_at: datetime | None = None
    last_ingest_id: str | None = None
    realized_pnl: float | None = None
    upl: float | None = None
    fee: float | None = None
    ccy: str | None = None
    idx_px: float | None = None
    n_snapshots: int = 0
    n_fills: int = 0
    id: int | None = None
    res: Resolution | None = None
    link_id: int | None = None
    extra: dict = field(default_factory=dict)
    o: _Open | None = None          # build 37: the two halves the columns above are merged from
    c: _Closed | None = None
    # build 37, incremental: (strategy_id, strategy_source, closed_at) as stored before this run —
    # None for a leg new in this run
    stored: tuple | None = None


def _pos_side(size: float | None) -> str:
    return "short" if (size or 0) < 0 else ("long" if (size or 0) > 0 else "flat")


def _apply_position(leg: _Leg, pos) -> None:
    """One bronze.raw_position row of the leg: counted, and the open half if it is the newest."""
    leg.n_snapshots += 1
    o = leg.o
    if o is None or (pos.captured_at, pos.id) >= (o.at, o.bid):
        size = _f(pos.p_pos)
        leg.o = _Open(at=pos.captured_at, bid=pos.id, ing=pos.ingest_id, upl=_f(pos.p_upl),
                      fee=_f(pos.p_fee), idx=_f(pos.p_idxPx), side=_pos_side(size),
                      size=abs(size) if size is not None else None, entry=_f(pos.p_avgPx),
                      ccy=pos.p_ccy or (o.ccy if o is not None else None))


def _apply_closed(leg: _Leg, c) -> None:
    """The leg's bronze.raw_closed_position row → the closed half. (A leg has one such row; a
    second one, newer, would take over with the same fall-backs the full run applies.)"""
    prev = leg.c
    if prev is not None and c.id < prev.bid:
        return
    leg.c = _Closed(
        bid=c.id, side=(c.p_direction or "").lower() or (prev.side if prev else ""),
        size=_f(c.p_openMaxPos) or _f(c.p_closeTotalPos) or (prev.size if prev else None),
        entry=_f(c.p_openAvgPx), exit=_f(c.p_closeAvgPx),
        closed_at=_ts(c.p_uTime) or c.captured_at, type=c.p_type,
        rpnl=_f(c.p_realizedPnl), fee=_f(c.p_fee),
        ccy=c.p_ccy or (prev.ccy if prev else None))


def _merge_leg(leg: _Leg, latest_run: dict[int, str]) -> None:
    """The leg's columns from its two halves: the latest position row, then the positions-history
    row on top (closed values win; side / size / ccy fall back to the open ones when empty); open
    vs stale by whether the latest row is from the sub-account's newest snapshot run."""
    o, c = leg.o, leg.c
    leg.last_seen_at = o.at if o else None
    leg.last_ingest_id = o.ing if o else None
    leg.idx_px = o.idx if o else None
    leg.upl = o.upl if o else None
    leg.fee = o.fee if o else None
    leg.side = o.side if o else None
    leg.size = o.size if o else None
    leg.entry_px = o.entry if o else None
    leg.ccy = o.ccy if o else None
    leg.exit_px = leg.closed_at = leg.close_type = leg.realized_pnl = None
    leg.status = "open" if (o is not None and latest_run.get(leg.key[1]) == o.ing) else "stale"
    if c is not None:
        leg.status = "closed"
        leg.side = c.side or leg.side
        leg.size = c.size or leg.size
        leg.entry_px = c.entry
        leg.exit_px = c.exit
        leg.closed_at = c.closed_at
        leg.close_type = c.type
        leg.realized_pnl = c.rpnl
        leg.fee = c.fee
        leg.ccy = c.ccy or leg.ccy
        leg.upl = None


# src JSON (silver.position_leg.src): datetimes as ISO text, non-finite floats as text
def _jnum(v):
    return str(v) if isinstance(v, float) and not math.isfinite(v) else v


def _unjnum(v):
    return float(v) if isinstance(v, str) else v


def _jdt(v: datetime | None) -> str | None:
    return v.isoformat() if v is not None else None


def _undt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


_NUM_O = ("upl", "fee", "idx", "size", "entry")
_NUM_C = ("size", "entry", "exit", "rpnl", "fee")


def _src_json(leg: _Leg) -> str:
    o, c = leg.o, leg.c
    out: dict[str, Any] = {"o": None, "c": None}
    if o is not None:
        out["o"] = {"at": _jdt(o.at), "bid": o.bid, "ing": o.ing, "side": o.side, "ccy": o.ccy,
                    **{k: _jnum(getattr(o, k)) for k in _NUM_O}}
    if c is not None:
        out["c"] = {"bid": c.bid, "side": c.side, "closed_at": _jdt(c.closed_at), "type": c.type,
                    "ccy": c.ccy, **{k: _jnum(getattr(c, k)) for k in _NUM_C}}
    return json.dumps(out, separators=(",", ":"))


def _halves(src: dict) -> tuple[_Open | None, _Closed | None]:
    o = c = None
    if src.get("o"):
        d = src["o"]
        o = _Open(at=_undt(d["at"]), bid=d["bid"], ing=d["ing"], side=d["side"], ccy=d["ccy"],
                  **{k: _unjnum(d[k]) for k in _NUM_O})
    if src.get("c"):
        d = src["c"]
        c = _Closed(bid=d["bid"], side=d["side"], closed_at=_undt(d["closed_at"]), type=d["type"],
                    ccy=d["ccy"], **{k: _unjnum(d[k]) for k in _NUM_C})
    return o, c


def _latest_snapshot_runs(session, lk: _Lookups, in_progress: frozenset[str] = frozenset(),
                          where=None) -> dict[int, tuple[datetime, str]]:
    """subaccount_id -> (captured_at, ingest_id) of its most recent snapshot run (balances are
    written on every run, positions only when something is open — so the run is identified via
    raw_balance). Runs still being written (build 17) don't count. build 37: `where` limits it to
    the runs being processed (incremental: merged with the stored state, `_newest_runs`)."""
    latest: dict[int, tuple[datetime, str]] = {}
    q = (select(RawBalance.cex_code, RawBalance.account_label, RawBalance.subacct_name,
                RawBalance.ingest_id, func.max(RawBalance.captured_at))
         .group_by(RawBalance.cex_code, RawBalance.account_label, RawBalance.subacct_name,
                   RawBalance.ingest_id))
    if where is not None:
        q = q.where(where)
    for cex, label, sub_name, ingest_id, cap in session.execute(q).all():
        sub_id = lk.resolve_subaccount(cex, label, sub_name)
        if sub_id is None or cap is None or ingest_id in in_progress:
            continue
        if sub_id not in latest or cap > latest[sub_id][0]:
            latest[sub_id] = (cap, ingest_id)
    return latest


def _leg_for(legs: dict[LegKey, _Leg], key: LegKey, inst_id: str) -> _Leg:
    return legs.get(key) or legs.setdefault(key, _Leg(key=key, inst_id=inst_id))


def _apply_rows(lk: _Lookups, legs: dict[LegKey, _Leg], br: _Bronze) -> None:
    """Fold bronze position / positions-history rows into the legs' halves (both modes)."""
    # open side: every snapshot row contributes; the latest one sets the current state
    for pos in br.positions:
        sub_id = lk.resolve_subaccount(pos.cex_code, pos.account_label, pos.subacct_name)
        pos_id, c_time = pos.p_posId or "", _ts(pos.p_cTime)
        if sub_id is None or not pos_id or c_time is None:
            continue
        key = (pos.cex_code, sub_id, str(pos_id), c_time)
        _apply_position(_leg_for(legs, key, _or(pos.p_instId, "")), pos)
    # closed side: positions-history rows close (and fully describe) their leg
    for c in br.closed:
        sub_id = lk.resolve_subaccount(c.cex_code, c.account_label, c.subacct_name)
        c_time = c.pos_opened_at or _ts(c.p_cTime)
        if sub_id is None or not c.ext_id or c_time is None:
            continue
        key = (c.cex_code, sub_id, c.ext_id, c_time)
        _apply_closed(_leg_for(legs, key, _or(c.p_instId, "")), c)


def _collect_legs(session, lk: _Lookups, br: _Bronze,
                  latest: dict[int, tuple[datetime, str]]) -> dict[LegKey, _Leg]:
    """Full run: every leg from all bronze rows."""
    legs: dict[LegKey, _Leg] = {}
    _apply_rows(lk, legs, br)
    latest_run = {sub: v[1] for sub, v in latest.items()}
    for leg in legs.values():
        _merge_leg(leg, latest_run)
    return legs


def _upsert_legs(session, lk: _Lookups, legs: dict[LegKey, _Leg],
                 fill_counts: dict | None) -> int:
    """Resolve every leg's box and write every leg (`fill_counts` None: keep leg.n_fills — the
    incremental run recounts them afterwards)."""
    now = datetime.now(timezone.utc)
    rows = []
    for leg in legs.values():
        cex, sub_id, pos_id, c_time = leg.key
        parsed = _parse(leg.inst_id)
        leg.res, leg.link_id = lk.resolve_leg(leg.key, TagRecord(
            inst_id=leg.inst_id, underlying=parsed.underlying, opt_type=parsed.opt_type,
            side=leg.side, opened_at=c_time,
        ))
        if fill_counts is not None:
            leg.n_fills = fill_counts.get(leg.key, 0)
        rows.append({
            "cex_code": cex, "subaccount_id": sub_id, "pos_id": pos_id, "pos_opened_at": c_time,
            "inst_id": leg.inst_id, "underlying": parsed.underlying, "opt_type": parsed.opt_type,
            "strike": parsed.strike, "expiry": parsed.expiry, "side": leg.side,
            "status": leg.status, "size": leg.size, "entry_px": leg.entry_px,
            "exit_px": leg.exit_px, "closed_at": leg.closed_at, "close_type": leg.close_type,
            "last_seen_at": leg.last_seen_at, "realized_pnl": leg.realized_pnl, "upl": leg.upl,
            "fee": leg.fee, "ccy": leg.ccy, "idx_px": leg.idx_px, "n_fills": leg.n_fills,
            "n_snapshots": leg.n_snapshots, "strategy_id": leg.res.strategy_id,
            "strategy_source": leg.res.source, "rule_strategy_id": leg.res.rule_strategy_id,
            "strategy_link_id": leg.link_id, "updated_at": now,
            "last_ingest_id": leg.last_ingest_id, "src": _src_json(leg),      # build 37
        })
    # few rows, and updated_at is the Box builder's "as of" → always refreshed (compare=False)
    changed = _upsert_many(session, PositionLeg, rows,
                           ["cex_code", "subaccount_id", "pos_id", "pos_opened_at"], compare=False)
    ids = {(r.cex_code, r.subaccount_id, r.pos_id, r.pos_opened_at): r.id for r in session.execute(
        select(PositionLeg.id, PositionLeg.cex_code, PositionLeg.subaccount_id, PositionLeg.pos_id,
               PositionLeg.pos_opened_at))}
    for leg in legs.values():
        leg.id = ids.get(leg.key)
    return changed


def _fill_leg_index(
        legs: dict[LegKey, _Leg]) -> dict[tuple[str, int, str], list[tuple[LegKey, LegWindow]]]:
    """(cex_code, subaccount_id, inst_id) -> [(leg key, its time window)]."""
    idx: dict[tuple[str, int, str], list[tuple[LegKey, LegWindow]]] = defaultdict(list)
    for i, leg in enumerate(legs.values()):
        cex, sub_id, _pos, c_time = leg.key
        idx[(cex, sub_id, leg.inst_id)].append(
            (leg.key, LegWindow(leg_id=i, opened_at=c_time, closed_at=leg.closed_at)))
    return idx


def _match_fills(lk: _Lookups, legs: dict[LegKey, _Leg], br: _Bronze) -> dict[int, LegKey | None]:
    """raw_trade_fill.id -> leg key (or None when no leg window contains the fill)."""
    idx = _fill_leg_index(legs)
    out: dict[int, LegKey | None] = {}
    for f in br.fills:
        sub_id = lk.resolve_subaccount(f.cex_code, f.account_label, f.subacct_name)
        if sub_id is None:
            continue
        filled_at = _ts(f.p_ts or f.p_fillTime)
        cands = idx.get((f.cex_code, sub_id, f.inst_id or _or(f.p_instId, "")), [])
        hit = match_fill_to_leg(filled_at, [w for _k, w in cands]) if filled_at else None
        out[f.id] = (next((k for k, w in cands if w.leg_id == hit), None)
                     if hit is not None else None)
    return out


# --------------------------------------------------------------------------- #
# Transforms — each returns (rows written, rows skipped, rows inserted or changed)
# --------------------------------------------------------------------------- #
def _count(counter: Counter | None, ingest_id: str) -> None:
    """build 37: rows skipped (unresolved sub-account) per ingest run → silver.ingest_run_done."""
    if counter is not None:
        counter[ingest_id] += 1


def _transform_balances(session, lk: _Lookups, where=None,
                        skipped_by_run: Counter | None = None) -> tuple[int, int, int]:
    rows, skipped = [], 0
    for b in _read(session, RawBalance, _BAL_FIELDS, where=where):
        sub_id = lk.resolve_subaccount(b.cex_code, b.account_label, b.subacct_name)
        if sub_id is None:
            skipped += 1
            _count(skipped_by_run, b.ingest_id)
            continue
        rows.append({
            "cex_code": b.cex_code, "subaccount_id": sub_id,
            "ccy": b.p_ccy, "total": _f(b.p_eq),
            "available": _f(b.p_availEq or b.p_availBal),
            "usd_value": _f(b.p_eqUsd),
            "captured_at": b.captured_at, "ingest_id": b.ingest_id,
        })
    changed = _upsert_many(session, BalanceSnapshot, rows, ["subaccount_id", "ccy", "captured_at"])
    return len(rows), skipped, changed


def _transform_margin(session, lk: _Lookups, where=None,
                      skipped_by_run: Counter | None = None) -> tuple[int, int, int]:
    rows, skipped = [], 0
    for m in _read(session, RawMargin, _MARGIN_FIELDS, json_fields=("details",), where=where):
        sub_id = lk.resolve_subaccount(m.cex_code, m.account_label, m.subacct_name)
        if sub_id is None:
            skipped += 1
            _count(skipped_by_run, m.ingest_id)
            continue
        if m.p_imr not in (None, "") and m.p_mgnRatio not in (None, ""):
            details = m.j_details or []
            eq_usd = (sum((_f(d.get("eqUsd")) or 0) for d in details) if details
                      else _f(m.p_totalEq))
            scope, imr, mmr, ratio = "ACCOUNT", _f(m.p_imr), _f(m.p_mmr), _f(m.p_mgnRatio)
        else:
            scope = m.p_ccy or "ACCOUNT"
            eq_usd, imr, mmr, ratio = (_f(m.p_eqUsd), _f(m.p_imr), _f(m.p_mmr), _f(m.p_mgnRatio))
        rows.append({
            "cex_code": m.cex_code, "subaccount_id": sub_id, "scope": scope,
            "eq_usd": eq_usd, "imr_usd": imr, "mmr_usd": mmr, "margin_ratio": ratio,
            "captured_at": m.captured_at, "ingest_id": m.ingest_id,
        })
    changed = _upsert_many(session, MarginSnapshot, rows, ["subaccount_id", "scope", "captured_at"])
    return len(rows), skipped, changed


def _load_greeks(session, where=None) -> dict[tuple[str, str | None], Any]:
    """Greeks by (ingest_id, instId) — only for snapshot runs that have positions (build 37:
    and, incremental, only for the runs being processed)."""
    runs = select(RawPosition.ingest_id).distinct()
    cond = RawOptSummary.ingest_id.in_(runs)
    return {(o.ingest_id, o.p_instId): o for o in _read(
        session, RawOptSummary, _GREEK_FIELDS,
        where=cond if where is None else cond & where)}


def _transform_positions(session, lk: _Lookups, legs: dict[LegKey, _Leg], br: _Bronze,
                         where=None, skipped_by_run: Counter | None = None
                         ) -> tuple[int, int, int]:
    greeks = _load_greeks(session, where)
    rows, skipped = [], 0
    for pos in br.positions:
        sub_id = lk.resolve_subaccount(pos.cex_code, pos.account_label, pos.subacct_name)
        if sub_id is None:
            skipped += 1
            _count(skipped_by_run, pos.ingest_id)
            continue
        inst_id = _or(pos.p_instId, "")
        parsed = _parse(inst_id)
        size = _f(pos.p_pos)
        side = _pos_side(size)
        g = greeks.get((pos.ingest_id, inst_id))
        pos_id, c_time = (pos.p_posId or None), _ts(pos.p_cTime)
        leg = legs.get((pos.cex_code, sub_id, str(pos_id), c_time)) if pos_id and c_time else None
        res = leg.res if leg is not None else lk.resolve_unkeyed(sub_id, TagRecord(
            inst_id=inst_id, underlying=parsed.underlying, opt_type=parsed.opt_type, side=side))
        rows.append({
            "cex_code": pos.cex_code, "subaccount_id": sub_id, "strategy_id": res.strategy_id,
            "strategy_source": res.source, "pos_id": pos_id, "pos_opened_at": c_time,
            "position_leg_id": leg.id if leg is not None else None,
            "inst_id": inst_id, "underlying": parsed.underlying, "opt_type": parsed.opt_type,
            "strike": parsed.strike, "expiry": parsed.expiry, "side": side, "size": size,
            "avg_px": _f(pos.p_avgPx),
            "mark_px": _f(pos.p_markPx or (g.p_markPx if g is not None else None)),
            "idx_px": _f(pos.p_idxPx), "fwd_px": _f(g.p_fwdPx if g is not None else None),
            "upl": _f(pos.p_upl), "fee": _f(pos.p_fee),
            "pnl": _f(pos.p_pnl), "realized_pnl": _f(pos.p_realizedPnl),   # build 21
            "notional_usd": _f(pos.p_notionalUsd), "opt_val": _f(pos.p_optVal),
            # coin greeks (opt-summary) + Black-Scholes dollar greeks (positions)
            "delta": _f(g.p_delta if g is not None else None),
            "gamma": _f(g.p_gamma if g is not None else None),
            "theta": _f(g.p_theta if g is not None else None),
            "vega": _f(g.p_vega if g is not None else None),
            "iv": _f(g.p_markVol if g is not None else None),
            "delta_bs": _f(pos.p_deltaBS), "gamma_bs": _f(pos.p_gammaBS),
            "theta_bs": _f(pos.p_thetaBS), "vega_bs": _f(pos.p_vegaBS),
            "captured_at": pos.captured_at, "ingest_id": pos.ingest_id,
        })
    changed = _upsert_many(session, PositionSnapshot, rows,
                           ["subaccount_id", "inst_id", "side", "captured_at"])
    return len(rows), skipped, changed


def _transform_fills(session, lk: _Lookups, legs: dict[LegKey, _Leg],
                     fill_legs: dict[int, LegKey | None], br: _Bronze,
                     skipped_by_run: Counter | None = None) -> tuple[int, int, int]:
    """Fills carry no strategy of their own — only the link to their leg (position_leg_id)."""
    rows, skipped = [], 0
    for f in br.fills:
        sub_id = lk.resolve_subaccount(f.cex_code, f.account_label, f.subacct_name)
        if sub_id is None:
            skipped += 1
            _count(skipped_by_run, f.ingest_id)
            continue
        inst_id = f.inst_id or _or(f.p_instId, "")
        parsed = _parse(inst_id)
        okx_side = (f.p_side or "").lower()          # buy | sell
        leg_key = fill_legs.get(f.id)
        leg = legs.get(leg_key) if leg_key else None
        rows.append({
            "cex_code": f.cex_code, "subaccount_id": sub_id,
            "position_leg_id": leg.id if leg is not None else None,
            "inst_id": inst_id, "underlying": parsed.underlying, "opt_type": parsed.opt_type,
            "strike": parsed.strike, "expiry": parsed.expiry, "side": okx_side,
            "size": _f(f.p_fillSz), "price": _f(f.p_fillPx),
            "fee": _f(f.p_fee), "fee_ccy": f.p_feeCcy,
            "realized_pnl": _f(f.p_fillPnl), "idx_px": _f(f.p_fillIdxPx), "trade_id": f.trade_id,
            "filled_at": _ts(f.p_ts or f.p_fillTime), "ingest_id": f.ingest_id,
        })
    changed = _upsert_many(session, TradeFill, rows, ["cex_code", "inst_id", "trade_id"])
    return len(rows), skipped, changed


def _transform_closed(session, lk: _Lookups, legs: dict[LegKey, _Leg], br: _Bronze,
                      skipped_by_run: Counter | None = None) -> tuple[int, int, int]:
    rows, skipped = [], 0
    for c in br.closed:
        sub_id = lk.resolve_subaccount(c.cex_code, c.account_label, c.subacct_name)
        if sub_id is None:
            skipped += 1
            _count(skipped_by_run, c.ingest_id)
            continue
        inst_id = _or(c.p_instId, "")
        parsed = _parse(inst_id)
        side = (c.p_direction or "").lower() or None
        opened_at = c.pos_opened_at or _ts(c.p_cTime)
        closed_at = _ts(c.p_uTime) or c.captured_at
        leg = legs.get((c.cex_code, sub_id, c.ext_id, opened_at)) if opened_at else None
        res = leg.res if leg is not None else lk.resolve_unkeyed(sub_id, TagRecord(
            inst_id=inst_id, underlying=parsed.underlying, opt_type=parsed.opt_type,
            side=side, opened_at=opened_at))
        rows.append({
            "cex_code": c.cex_code, "subaccount_id": sub_id, "strategy_id": res.strategy_id,
            "strategy_source": res.source, "position_leg_id": leg.id if leg is not None else None,
            "inst_id": inst_id, "underlying": parsed.underlying, "opt_type": parsed.opt_type,
            "strike": parsed.strike, "expiry": parsed.expiry, "close_type": c.p_type,
            "side": side, "size": _f(c.p_closeTotalPos), "open_avg_px": _f(c.p_openAvgPx),
            "close_avg_px": _f(c.p_closeAvgPx), "realized_pnl": _f(c.p_realizedPnl),
            "pnl": _f(c.p_pnl), "fee": _f(c.p_fee), "ccy": c.p_ccy,
            "opened_at": opened_at, "closed_at": closed_at, "ext_id": c.ext_id,
            "ingest_id": c.ingest_id,
        })
    # uq_silver_closed_position is NULLS NOT DISTINCT → rows with a NULL in the key do conflict
    changed = _upsert_many(session, ClosedPosition, rows, ["cex_code", "ext_id", "opened_at"],
                           constraint="uq_silver_closed_position", nulls_conflict=True)
    return len(rows), skipped, changed


def _transform_bills(s, lk: _Lookups, where=None,
                     skipped_by_run: Counter | None = None) -> tuple[int, int, int]:
    rows, skipped = [], 0
    for b in _read(s, RawBill, _BILL_FIELDS, extra=(RawBill.bill_id,), where=where):
        sub_id = lk.resolve_subaccount(b.cex_code, b.account_label, b.subacct_name)
        if sub_id is None:
            skipped += 1
            _count(skipped_by_run, b.ingest_id)
            continue
        inst_id = b.p_instId or None
        parsed = _parse(inst_id or "")
        rows.append({
            "cex_code": b.cex_code, "subaccount_id": sub_id, "bill_id": b.bill_id,
            "inst_id": inst_id, "underlying": parsed.underlying, "opt_type": parsed.opt_type,
            "strike": parsed.strike, "expiry": parsed.expiry,
            "bill_type": b.p_type, "sub_type": b.p_subType,
            "px": _f(b.p_px), "pnl": _f(b.p_pnl), "fee": _f(b.p_fee),
            "ccy": b.p_ccy, "billed_at": _ts(b.p_ts), "ingest_id": b.ingest_id,
        })
    changed = _upsert_many(s, Bill, rows, ["cex_code", "bill_id"])
    return len(rows), skipped, changed


_NUM = r"^-?[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?$"   # a plain decimal string, as OKX sends prices


def _transform_index_candles(s) -> tuple[int, int, int]:
    """bronze.raw_index_candle → silver.index_candle (typed OHLC), new bronze rows only.

    Watermark = max(silver.index_candle.bronze_id): bronze ids only grow, so a minute the collector
    back-fills later (a hole) arrives with a higher id and is still picked up. One INSERT … SELECT —
    no rows go through Python. Rows whose o/h/l/c are not numbers are skipped (counted)."""
    wm = s.execute(text("SELECT COALESCE(MAX(bronze_id), 0) FROM silver.index_candle")).scalar_one()
    pending = s.execute(text(
        "SELECT count(*) FROM bronze.raw_index_candle WHERE id > :wm"), {"wm": wm}).scalar_one()
    if not pending:
        return 0, 0, 0
    written = s.execute(text("""
        INSERT INTO silver.index_candle
               (cex_code, inst_id, bar, ts, open, high, low, close, bronze_id, ingest_id)
        SELECT b.cex_code, b.inst_id, b.bar, b.ts,
               (b.payload->>1)::numeric, (b.payload->>2)::numeric,
               (b.payload->>3)::numeric, (b.payload->>4)::numeric, b.id, b.ingest_id
          FROM bronze.raw_index_candle b
         WHERE b.id > :wm
           AND jsonb_typeof(b.payload) = 'array'
           AND b.payload->>1 ~ :num AND b.payload->>2 ~ :num
           AND b.payload->>3 ~ :num AND b.payload->>4 ~ :num
        ON CONFLICT ON CONSTRAINT uq_silver_index_candle DO UPDATE
           SET open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
               close = EXCLUDED.close, bronze_id = EXCLUDED.bronze_id,
               ingest_id = EXCLUDED.ingest_id
    """), {"wm": wm, "num": _NUM}).rowcount
    return written, pending - written, written


# --------------------------------------------------------------------------- #
# What silver is built from — lets the pipeline loop skip a run that would change nothing
# --------------------------------------------------------------------------- #
_BRONZE_TABLES = (RawPosition, RawBalance, RawMargin, RawOptSummary, RawTradeFill,
                  RawClosedPosition, RawBill, RawIndexCandle)
_CORE_TABLES = (CexAccount, Subaccount, Strategy, StrategyRule, StrategyLink)


def source_fingerprint() -> tuple:
    """Everything bronze → silver reads, in one cheap query: the newest id of every bronze table
    (bronze is append-only), the ingest runs (count + latest finish, so a run that commits its rows
    late still counts) and a hash of the core rows used for subaccounts and strategy tagging
    (accounts, sub-accounts, boxes, rules, Box builder pins). Same fingerprint ⇒ a silver run would
    write exactly the same rows."""
    def name(model) -> str:
        return cast(Table, model.__table__).fullname

    parts = [f"(SELECT max(id) FROM {name(m)})" for m in _BRONZE_TABLES]
    run = name(IngestRun)
    parts.append(f"(SELECT count(*) || '/' || coalesce(max(finished_at)::text, '') FROM {run})")
    # build 17: the runs left out as "still being written" — changes when one finishes or when a
    # stuck one passes IN_PROGRESS_MAX_MINUTES and counts again
    parts.append(f"(SELECT coalesce(string_agg(ingest_id, ',' ORDER BY ingest_id), '') "
                 f"FROM ({_IN_PROGRESS_SQL}) r)")
    parts += [f"(SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) "
              f"FROM {name(m)} t)" for m in _CORE_TABLES]
    with session_scope() as s:
        return tuple(s.execute(text("SELECT " + ", ".join(parts))).one())


# --------------------------------------------------------------------------- #
# Incremental bookkeeping (build 37)
# --------------------------------------------------------------------------- #
# What decides silver besides bronze, hashed in the run's own database snapshot (REPEATABLE READ),
# so a Box builder change made while a run is going is either in that run or in the next one:
#   mapping  exchange accounts / sub-accounts → a change makes the incremental run rebuild in full
#            (rows skipped as "unresolved sub-account" may resolve now). Display names don't count.
#   rules    boxes (id, sub-account, 'unassigned', deleted) and rules → re-resolve the rows that
#            have no leg. Renames, colours, hedged Q, notification switches don't count.
#   pins     the current Box builder pins → a change alone is reason to run (legs re-resolve).
_FP_SQL = """
    SELECT
      (SELECT md5(coalesce(string_agg(x, '|' ORDER BY x), '')) FROM (
         SELECT ROW(a.id, a.cex_code, a.label, s.id, s.subacct_name)::text AS x
           FROM core.cex_account a JOIN core.subaccount s ON s.cex_account_id = a.id) m)
        AS mapping,
      (SELECT md5(coalesce(string_agg(x, '|' ORDER BY x), '')) FROM (
         SELECT 's' || ROW(id, subaccount_id, name = 'unassigned', deleted_at IS NULL)::text AS x
           FROM core.strategy
         UNION ALL
         SELECT 'r' || t::text FROM core.strategy_rule t) r)
        AS rules,
      (SELECT md5(coalesce(string_agg(x, '|' ORDER BY x), '')) FROM (
         SELECT ROW(id, strategy_id, cex_code, subaccount_id, pos_id, pos_opened_at)::text AS x
           FROM core.strategy_link WHERE superseded_at IS NULL AND action = 'pin') p)
        AS pins"""

# Runs to process: finished (or RUNNING for longer than IN_PROGRESS_MAX — as in full mode) and not
# processed yet, or processed while still RUNNING and finished since (their late rows count too)
_PENDING_SQL = f"""
    SELECT r.ingest_id, r.finished_at, (d.ingest_id IS NOT NULL) AS seen
      FROM bronze.ingest_run r
      LEFT JOIN silver.ingest_run_done d ON d.ingest_id = r.ingest_id
     WHERE NOT (r.status = 'RUNNING'
                AND r.started_at > now() - interval '{IN_PROGRESS_MAX_MINUTES} minutes')
       AND (d.ingest_id IS NULL OR (d.finished_at IS NULL AND r.finished_at IS NOT NULL))
     ORDER BY r.started_at, r.ingest_id"""

_DONE_UPSERT = """
    INSERT INTO silver.ingest_run_done (ingest_id, finished_at, processed_at, mode, skipped)
    VALUES (:ingest_id, :finished_at, now(), :mode, :skipped)
    ON CONFLICT (ingest_id) DO UPDATE
       SET finished_at = EXCLUDED.finished_at, processed_at = EXCLUDED.processed_at,
           mode = EXCLUDED.mode, skipped = EXCLUDED.skipped"""

# full run: every run it read (= every run not in progress) is processed
_DONE_ALL_SQL = f"""
    INSERT INTO silver.ingest_run_done (ingest_id, finished_at, processed_at, mode, skipped)
    SELECT r.ingest_id, r.finished_at, now(), 'full', 0
      FROM bronze.ingest_run r
     WHERE NOT (r.status = 'RUNNING'
                AND r.started_at > now() - interval '{IN_PROGRESS_MAX_MINUTES} minutes')
    ON CONFLICT (ingest_id) DO UPDATE
       SET finished_at = EXCLUDED.finished_at, processed_at = EXCLUDED.processed_at,
           mode = EXCLUDED.mode
     WHERE silver.ingest_run_done.finished_at IS DISTINCT FROM EXCLUDED.finished_at"""


def _fingerprints(s) -> dict[str, str]:
    return dict(s.execute(text(_FP_SQL)).one()._mapping)


def _load_state(s) -> dict[str, Any]:
    return dict(s.execute(text("SELECT key, value FROM silver.pipeline_state")).all())


def _save_state(s, values: dict[str, Any]) -> None:
    for k, v in values.items():
        s.execute(text("""
            INSERT INTO silver.pipeline_state (key, value, updated_at)
            VALUES (:k, CAST(:v AS jsonb), now())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
        """), {"k": k, "v": json.dumps(v)})


def _latest_to_json(latest: dict[int, tuple[datetime, str]]) -> dict[str, list]:
    return {str(sub): [cap.isoformat(), ing] for sub, (cap, ing) in latest.items()}


def _latest_from_json(value: dict | None) -> dict[int, tuple[datetime, str]]:
    return {int(sub): (datetime.fromisoformat(v[0]), v[1]) for sub, v in (value or {}).items()}


def _state_values(fps: dict[str, str], latest: dict[int, tuple[datetime, str]], mode: str,
                  info: dict[str, Any]) -> dict[str, Any]:
    return {"silver_version": SILVER_VERSION, "fp_mapping": fps["mapping"],
            "fp_rules": fps["rules"], "fp_pins": fps["pins"],
            "latest_snapshot_run": _latest_to_json(latest),
            f"last_{mode}": {"at": datetime.now(UTC).isoformat(), **info}}


def _mark_skipped(s, skipped_by_run: Counter, reset: bool) -> None:
    if reset:
        s.execute(text("UPDATE silver.ingest_run_done SET skipped = 0 WHERE skipped <> 0"))
    for ing, n in skipped_by_run.items():
        s.execute(text("UPDATE silver.ingest_run_done SET skipped = :n WHERE ingest_id = :i"),
                  {"n": n, "i": ing})


def _raw_cursor(s):
    return s.connection().connection.driver_connection.cursor()


def _temp_table(s, name: str, ddl: str, rows: Sequence[Sequence[Any]]) -> None:
    """A temporary table for this transaction, filled with one COPY (and analyzed, so the planner
    joins it with the indexes)."""
    with _raw_cursor(s) as cur:
        cur.execute(f"DROP TABLE IF EXISTS {name}")
        cur.execute(f"CREATE TEMP TABLE {name} ({ddl}) ON COMMIT DROP")
        cols = ", ".join(c.strip().split()[0] for c in ddl.split(",")
                         if not c.strip().upper().startswith("PRIMARY"))
        with cur.copy(f"COPY {name} ({cols}) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        cur.execute(f"ANALYZE {name}")


def _load_legs(s) -> dict[LegKey, _Leg] | None:
    """Every silver leg with its two halves (None when a leg has no src: needs a full run)."""
    legs: dict[LegKey, _Leg] = {}
    for r in s.execute(text("""
            SELECT id, cex_code, subaccount_id, pos_id, pos_opened_at, inst_id, n_snapshots,
                   n_fills, strategy_id, strategy_source, closed_at, src
              FROM silver.position_leg ORDER BY id""")):
        if r.src is None:
            return None
        key = (r.cex_code, r.subaccount_id, r.pos_id, r.pos_opened_at)
        leg = _Leg(key=key, inst_id=r.inst_id, id=r.id, n_snapshots=r.n_snapshots or 0,
                   n_fills=r.n_fills or 0)
        leg.o, leg.c = _halves(r.src)
        leg.stored = (r.strategy_id, r.strategy_source, r.closed_at)
        legs[key] = leg
    return legs


def _pos_key(lk: _Lookups, pos) -> LegKey | None:
    sub_id = lk.resolve_subaccount(pos.cex_code, pos.account_label, pos.subacct_name)
    pos_id, c_time = pos.p_posId or "", _ts(pos.p_cTime)
    if sub_id is None or not pos_id or c_time is None:
        return None
    return (pos.cex_code, sub_id, str(pos_id), c_time)


def _retag(s, legs: dict[LegKey, _Leg]) -> tuple[int, int]:
    """Legs whose box changed (pin / rule / deleted box / side): copy the new box onto their
    position_snapshot and closed_position rows — what the full run writes on every row of a leg.
    Returns (legs, rows changed)."""
    moved = [(lg.id, lg.res.strategy_id, lg.res.source) for lg in legs.values()
             if lg.stored is not None and lg.id is not None and lg.res is not None
             and (lg.stored[0], lg.stored[1]) != (lg.res.strategy_id, lg.res.source)]
    if not moved:
        return 0, 0
    _temp_table(s, "_silver_retag",
                "leg_id bigint, strategy_id integer, strategy_source varchar(8)", moved)
    n = 0
    for table in ("position_snapshot", "closed_position"):
        n += s.execute(text(f"""
            UPDATE silver.{table} t
               SET strategy_id = r.strategy_id, strategy_source = r.strategy_source
              FROM _silver_retag r
             WHERE t.position_leg_id = r.leg_id
               AND (t.strategy_id, t.strategy_source)
                   IS DISTINCT FROM (r.strategy_id, r.strategy_source)""")).rowcount
    return len(moved), n


def _relink_fills(s, legs: dict[LegKey, _Leg]) -> int:
    """Fills on an instrument whose legs changed (a new leg, or a leg that closed — its time window
    changed) and fills without a leg yet: matched again against every leg, exactly as the full run
    matches all fills. Returns the fills whose leg changed."""
    insts = {(lg.key[0], lg.key[1], lg.inst_id) for lg in legs.values()
             if lg.stored is None or lg.stored[2] != lg.closed_at}
    _temp_table(s, "_silver_insts", "cex_code varchar(16), subaccount_id integer, "
                "inst_id varchar(64)", sorted(insts))
    rows = s.execute(text("""
        SELECT f.id, f.cex_code, f.subaccount_id, f.inst_id, f.filled_at, f.position_leg_id
          FROM silver.trade_fill f
         WHERE f.position_leg_id IS NULL
            OR EXISTS (SELECT 1 FROM _silver_insts i WHERE i.cex_code = f.cex_code
                          AND i.subaccount_id = f.subaccount_id AND i.inst_id = f.inst_id)
    """)).all()
    if not rows:
        return 0
    idx = _fill_leg_index(legs)
    moves = []
    for f in rows:
        cands = idx.get((f.cex_code, f.subaccount_id, f.inst_id), [])
        hit = match_fill_to_leg(f.filled_at, [w for _k, w in cands]) if f.filled_at else None
        key = next((k for k, w in cands if w.leg_id == hit), None) if hit is not None else None
        leg_id = legs[key].id if key is not None else None
        if leg_id != f.position_leg_id:
            moves.append((f.id, leg_id))
    if moves:
        _temp_table(s, "_silver_relink", "fill_id bigint, leg_id bigint", moves)
        s.execute(text("""UPDATE silver.trade_fill f SET position_leg_id = r.leg_id
                            FROM _silver_relink r WHERE f.id = r.fill_id"""))
    return len(moves)


def _recount_fills(s) -> int:
    """n_fills of every leg = its silver.trade_fill rows (= the bronze fills the full run counts:
    same unique key)."""
    return s.execute(text("""
        UPDATE silver.position_leg l SET n_fills = c.n
          FROM (SELECT l2.id, count(f.id) AS n
                  FROM silver.position_leg l2
                  LEFT JOIN silver.trade_fill f ON f.position_leg_id = l2.id
                 GROUP BY l2.id) c
         WHERE l.id = c.id AND l.n_fills IS DISTINCT FROM c.n""")).rowcount


def _recount_snapshots(s, leg_ids: set[int]) -> int:
    """n_snapshots of legs touched by a run processed again (its rows were counted before) =
    their silver.position_snapshot rows (one per run and leg: captured_at is the fetch time)."""
    if not leg_ids:
        return 0
    return s.execute(text("""
        UPDATE silver.position_leg l SET n_snapshots = c.n
          FROM (SELECT position_leg_id, count(*) AS n FROM silver.position_snapshot
                 WHERE position_leg_id = ANY(:ids) GROUP BY position_leg_id) c
         WHERE l.id = c.position_leg_id AND l.n_snapshots IS DISTINCT FROM c.n"""),
        {"ids": sorted(leg_ids)}).rowcount


def _reresolve_unkeyed(s, lk: _Lookups) -> int:
    """Rows with no leg (no posId / cTime) are tagged by rules alone; after a box / rule change
    they are tagged again, as the full run would. Returns rows changed."""
    n = 0
    groups = s.execute(text("""
        SELECT DISTINCT subaccount_id, inst_id, underlying, opt_type, side
          FROM silver.position_snapshot WHERE position_leg_id IS NULL""")).all()
    new = []
    for g in groups:
        res = lk.resolve_unkeyed(g.subaccount_id, TagRecord(
            inst_id=g.inst_id, underlying=g.underlying, opt_type=g.opt_type, side=g.side))
        new.append((g.subaccount_id, g.inst_id, g.underlying, g.opt_type, g.side,
                    res.strategy_id, res.source))
    if new:
        _temp_table(s, "_silver_unkeyed_pos", "subaccount_id integer, inst_id varchar(64), "
                    "underlying varchar(32), opt_type varchar(2), side varchar(8), "
                    "strategy_id integer, strategy_source varchar(8)", new)
        n += s.execute(text("""
            UPDATE silver.position_snapshot p
               SET strategy_id = u.strategy_id, strategy_source = u.strategy_source
              FROM _silver_unkeyed_pos u
             WHERE p.position_leg_id IS NULL AND p.subaccount_id = u.subaccount_id
               AND p.inst_id = u.inst_id AND p.underlying IS NOT DISTINCT FROM u.underlying
               AND p.opt_type IS NOT DISTINCT FROM u.opt_type
               AND p.side IS NOT DISTINCT FROM u.side
               AND (p.strategy_id, p.strategy_source)
                   IS DISTINCT FROM (u.strategy_id, u.strategy_source)""")).rowcount
    closed = s.execute(text("""
        SELECT id, subaccount_id, inst_id, underlying, opt_type, side, opened_at
          FROM silver.closed_position WHERE position_leg_id IS NULL""")).all()
    moves = []
    for c in closed:
        res = lk.resolve_unkeyed(c.subaccount_id, TagRecord(
            inst_id=c.inst_id, underlying=c.underlying, opt_type=c.opt_type, side=c.side,
            opened_at=c.opened_at))
        moves.append((c.id, res.strategy_id, res.source))
    if moves:
        _temp_table(s, "_silver_unkeyed_closed",
                    "row_id bigint, strategy_id integer, strategy_source varchar(8)", moves)
        n += s.execute(text("""
            UPDATE silver.closed_position c
               SET strategy_id = u.strategy_id, strategy_source = u.strategy_source
              FROM _silver_unkeyed_closed u
             WHERE c.id = u.row_id
               AND (c.strategy_id, c.strategy_source)
                   IS DISTINCT FROM (u.strategy_id, u.strategy_source)""")).rowcount
    return n


def _log_results(results: dict[str, tuple[int, int]], changed: dict[str, int]) -> None:
    for table, (written, skipped) in results.items():
        logger.info("silver %s: %d written (%d new or changed), %d skipped (%s)", table, written,
                    changed[table], skipped,
                    "not numeric" if table == "index_candle" else "unresolved subaccount")


# --------------------------------------------------------------------------- #
def run() -> dict[str, tuple[int, int]]:
    """Full rebuild: run all bronze->silver transforms over every bronze row. Returns
    {table: (written, skipped_unresolved)}. build 37: also resets the incremental bookkeeping —
    every run it read is marked processed, the core fingerprints and newest snapshot runs stored."""
    t0 = time.perf_counter()
    changed: dict[str, int] = {}
    with session_scope() as s:
        # build 17: one snapshot of the database for every read of this run — the in-progress
        # runs, raw_position and raw_balance (the newest run) are then consistent with each other
        # even while a collector commits. Only the pipeline writes silver (under its lock), so
        # REPEATABLE READ can't hit a write conflict here.
        s.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        lk = _Lookups(s)
        if not lk.subaccount:
            logger.warning("no subaccounts found in core — seed core data first (make seed); "
                           "all bronze rows will be skipped")
        fps = _fingerprints(s)                       # build 37: in the same database snapshot
        br = _read_bronze(s)        # raw_position / raw_closed_position / raw_trade_fill, once
        # legs first: every position-type row (snapshot / closed / fill) hangs off a leg
        latest = _latest_snapshot_runs(s, lk, br.in_progress)
        legs = _collect_legs(s, lk, br, latest)
        fill_legs = _match_fills(lk, legs, br)
        fill_counts: dict[LegKey, int] = defaultdict(int)
        for k in fill_legs.values():
            if k is not None:
                fill_counts[k] += 1
        changed["position_leg"] = _upsert_legs(s, lk, legs, fill_counts)
        skipped_by_run: Counter = Counter()
        steps = {
            "balance_snapshot": lambda: _transform_balances(s, lk, None, skipped_by_run),
            "margin_snapshot": lambda: _transform_margin(s, lk, None, skipped_by_run),
            "position_leg": lambda: (len(legs), 0, changed["position_leg"]),
            "position_snapshot": lambda: _transform_positions(s, lk, legs, br, None,
                                                              skipped_by_run),
            "trade_fill": lambda: _transform_fills(s, lk, legs, fill_legs, br, skipped_by_run),
            "closed_position": lambda: _transform_closed(s, lk, legs, br, skipped_by_run),
            "bill": lambda: _transform_bills(s, lk, None, skipped_by_run),
            "index_candle": lambda: _transform_index_candles(s),
        }
        results: dict[str, tuple[int, int]] = {}
        for table, step in steps.items():
            written, skipped, changed[table] = step()
            results[table] = (written, skipped)
        # build 37: bookkeeping for the incremental runs that follow
        n_runs = s.execute(text(_DONE_ALL_SQL)).rowcount
        _mark_skipped(s, skipped_by_run, reset=True)
        _save_state(s, _state_values(fps, latest, "full", {
            "seconds": round(time.perf_counter() - t0, 1), "legs": len(legs)}))
        unlinked = sum(1 for k in fill_legs.values() if k is None)
        if unlinked:
            logger.info("silver trade_fill: %d fill(s) not matched to a position leg yet", unlinked)
        pinned = sum(1 for lg in legs.values() if lg.link_id is not None)
        logger.info("silver position_leg: %d legs (%d pinned manually)", len(legs), pinned)
    _log_results(results, changed)
    logger.info("silver full rebuild done in %.1f s (%d ingest runs newly marked processed)",
                time.perf_counter() - t0, max(n_runs, 0))
    return results


def _needs_full(s, state: dict[str, Any], fps: dict[str, str]) -> str | None:
    """Why the incremental run can't vouch for silver and must rebuild in full, or None."""
    if state.get("silver_version") is None:
        return "no incremental state yet (first run with build 37, or after a reset)"
    if state["silver_version"] != SILVER_VERSION:
        return f"SILVER_VERSION changed ({state['silver_version']} → {SILVER_VERSION})"
    if state.get("fp_mapping") != fps["mapping"]:
        return "exchange accounts / sub-accounts changed (skipped rows may resolve now)"
    if s.execute(text("SELECT EXISTS (SELECT 1 FROM silver.position_leg WHERE src IS NULL)")
                 ).scalar_one():
        return "position legs without their src halves"
    return None


def run_incremental() -> dict[str, tuple[int, int]]:
    """Process only the bronze ingest runs silver has not processed yet (build 37; see the module
    docstring). Falls back to `run()` when it can't vouch for its state. Returns
    {table: (written, skipped_unresolved)} like `run()`."""
    t0 = time.perf_counter()
    reason: str | None = None
    with session_scope() as s:
        s.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        state = _load_state(s)
        fps = _fingerprints(s)
        reason = _needs_full(s, state, fps)
        if reason is None:
            out = _incremental(s, state, fps, t0)
    if reason is not None:
        logger.info("silver: full rebuild instead of incremental — %s", reason)
        return run()
    return out


def _incremental(s, state: dict[str, Any], fps: dict[str, str],
                 t0: float) -> dict[str, tuple[int, int]]:
    pending = s.execute(text(_PENDING_SQL)).all()
    rules_changed = state.get("fp_rules") != fps["rules"]
    pins_changed = state.get("fp_pins") != fps["pins"]
    changed: dict[str, int] = {}
    results: dict[str, tuple[int, int]] = {}
    if not pending and not rules_changed and not pins_changed:
        written, skipped, changed["index_candle"] = _transform_index_candles(s)
        results["index_candle"] = (written, skipped)
        logger.info("silver: nothing new (no finished ingest run to process, no box / rule / pin "
                    "change) — skipped; index candles: %d new", written)
        return results

    lk = _Lookups(s)
    loaded = _load_legs(s)
    assert loaded is not None                       # _needs_full checked for src
    legs = loaded
    again = {r.ingest_id for r in pending if r.seen}     # processed before, still RUNNING then
    _temp_table(s, _RUNS_TABLE, "ingest_id varchar(36) PRIMARY KEY",
                [(r.ingest_id,) for r in pending])
    where = _runs_filter()
    br = _read_bronze(s, where)
    _apply_rows(lk, legs, br)
    # newest snapshot run per sub-account: the stored one, or a newer one among these runs
    latest = _latest_from_json(state.get("latest_snapshot_run"))
    for sub, (cap, ing) in _latest_snapshot_runs(s, lk, br.in_progress, where).items():
        if sub not in latest or cap > latest[sub][0]:
            latest[sub] = (cap, ing)
    latest_run = {sub: v[1] for sub, v in latest.items()}
    for leg in legs.values():
        _merge_leg(leg, latest_run)
    fill_legs = _match_fills(lk, legs, br)          # the new fills
    changed["position_leg"] = _upsert_legs(s, lk, legs, None)
    skipped_by_run: Counter = Counter()
    steps = {
        "balance_snapshot": lambda: _transform_balances(s, lk, where, skipped_by_run),
        "margin_snapshot": lambda: _transform_margin(s, lk, where, skipped_by_run),
        "position_leg": lambda: (len(legs), 0, changed["position_leg"]),
        "position_snapshot": lambda: _transform_positions(s, lk, legs, br, where, skipped_by_run),
        "trade_fill": lambda: _transform_fills(s, lk, legs, fill_legs, br, skipped_by_run),
        "closed_position": lambda: _transform_closed(s, lk, legs, br, skipped_by_run),
        "bill": lambda: _transform_bills(s, lk, where, skipped_by_run),
        "index_candle": lambda: _transform_index_candles(s),
    }
    for table, step in steps.items():
        written, skipped, changed[table] = step()
        results[table] = (written, skipped)

    # what the full run gets by rewriting everything
    n_legs_moved, n_rows_moved = _retag(s, legs)
    n_relinked = _relink_fills(s, legs)
    if br.fills or n_relinked:
        _recount_fills(s)
    touched_again = {legs[k].id for pos in br.positions if pos.ingest_id in again
                     for k in [_pos_key(lk, pos)] if k is not None and k in legs}
    _recount_snapshots(s, {i for i in touched_again if i is not None})
    n_unkeyed = _reresolve_unkeyed(s, lk) if rules_changed else 0

    for r in pending:
        s.execute(text(_DONE_UPSERT), {"ingest_id": r.ingest_id, "finished_at": r.finished_at,
                                       "mode": "incremental",
                                       "skipped": skipped_by_run.get(r.ingest_id, 0)})
    secs = time.perf_counter() - t0
    _save_state(s, _state_values(fps, latest, "incremental", {
        "seconds": round(secs, 2), "runs": len(pending), "again": len(again)}))

    _log_results(results, changed)
    n_skipped = sum(skipped_by_run.values())
    if n_skipped:
        logger.warning("silver: %d bronze row(s) of %d run(s) skipped — unresolved sub-account "
                       "(silver.ingest_run_done.skipped); the next full rebuild reads them again",
                       n_skipped, len(skipped_by_run))
    logger.info("silver incremental done in %.2f s: %d ingest run(s) (%d again)%s; boxes: %d "
                "leg(s) moved, %d row(s) re-tagged%s; %d fill(s) re-matched",
                secs, len(pending), len(again), ", pins changed" if pins_changed else "",
                n_legs_moved, n_rows_moved,
                f", {n_unkeyed} row(s) without a leg re-tagged (rules changed)"
                if rules_changed else "", n_relinked)
    return results
