"""Load an OKX statement CSV into bronze — option positions only, never a duplicate.

`python -m app.cli import-okx-csv FILE --label LABEL [--subacct NAME] [--dry-run]` (`make
import-okx-csv FILE=… LABEL=… [SUBACCT=] [DRY=1] [FORCE=1]`). The file is parsed and the positions
rebuilt by app.ingestion.okx_csv (pure); this module reads what bronze already holds for the target
account, decides what to load (okx_csv.decide), checks the file belongs to the account, and writes
everything in ONE transaction: an ingest_run (mode `csv`, status OK — never visible half-written)
plus the rows of the positions to load, each insert `ON CONFLICT DO NOTHING` on bronze's own keys
(so an API row with the same key always wins and a re-run writes nothing). A transaction-level
advisory lock keeps two imports from interleaving. Nothing in bronze → silver changes: the new
ingest run is processed like any history run (the CLI then runs the same full rebuild as after a
history collection, unless --no-pipeline).

The account check reads bronze.raw_bill: the API collects every option bill of an account (~1 year
deep), and the statement's `id` is the same OKX billId. If the file's option bills are already in
bronze under ANOTHER account (from the API or an earlier import), the import stops
(`--force-account` / make `FORCE=1` overrides; the report lists the bills and the account they
point to); under the target account they confirm it; nowhere → can't tell (a warning; check the UID
printed in the report).
"""
from __future__ import annotations

import logging
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.base import session_scope
from app.db.models import IngestRun, RawBill, RawClosedPosition, RawTradeFill
from app.db.models_core import CexAccount, Subaccount
from app.ingestion.okx_csv import (
    DEFAULT_MIN_AGE_DAYS,
    ID_PREFIX,
    MATCH_MARGIN,
    AccountCheck,
    Decision,
    Existing,
    Position,
    Statement,
    StatementError,
    account_check,
    bronze_rows,
    build_positions,
    decide,
    read_statement,
)

logger = logging.getLogger(__name__)

IMPORT_LOCK_KEY = 0x0CE0_C5F1          # pg advisory xact lock: one statement import at a time
MODE = "csv"                            # bronze.ingest_run.mode of an import


class CsvImportError(RuntimeError):
    """The import can't run (unknown account, wrong exchange…); nothing was written."""


@dataclass
class ImportReport:
    statement: Statement
    label: str
    subacct: str
    subaccount_id: int
    cex_code: str
    dry_run: bool
    min_age_days: int
    account: AccountCheck
    decisions: list[Decision] = field(default_factory=list)
    written: Counter = field(default_factory=Counter)    # closed / fills / bills actually inserted
    planned: Counter = field(default_factory=Counter)    # rows of the positions to load
    ingest_id: str | None = None
    stopped: str | None = None                           # why nothing was written (besides dry run)
    forced: bool = False                                 # account check failed, --force-account
    candles_from: datetime | None = None                 # earliest stored index candle

    @property
    def to_load(self) -> list[Decision]:
        return [d for d in self.decisions if d.load]

    @property
    def earliest_open(self) -> datetime | None:
        return min((d.position.opened_at for d in self.to_load if d.position.opened_at),
                   default=None)


def _resolve_account(s, label: str, subacct: str) -> tuple[str, int]:
    row = s.execute(
        select(CexAccount.cex_code, Subaccount.id)
        .join(Subaccount, Subaccount.cex_account_id == CexAccount.id)
        .where(CexAccount.label == label, Subaccount.subacct_name == (subacct or ""))).first()
    if row is None:
        raise CsvImportError(f"no sub-account {subacct!r} of account {label!r} in core — check "
                           "LABEL / SUBACCT (core.cex_account.label, core.subaccount.subacct_name)")
    if row[0] != "OKX":
        raise CsvImportError(f"account {label!r} is on {row[0]}, the file is an OKX statement")
    return row[0], row[1]


def load_existing(s, cex: str, label: str, subacct: str,
                  positions: list[Position]) -> Existing:
    """What bronze holds, limited to the file's instruments and time span: the account's API
    positions and snapshots; API fills and earlier imports under any account."""
    ex = Existing()
    insts = sorted({p.inst_id for p in positions})
    times = [t for p in positions for t in (p.opened_at, p.closed_at) if t is not None]
    if not insts or not times:
        return ex
    acct = {"cex": cex, "label": label, "sub": subacct or "", "insts": insts}

    # earlier imports — under ANY account: the bronze key (cex_code, posId, cTime) is global, so a
    # position once imported under another label must not look new here
    ex.imported.update(s.execute(text("""
            SELECT ext_id FROM bronze.raw_closed_position
             WHERE cex_code = :cex AND ext_id IN :ids""")
            .bindparams(bindparam("ids", expanding=True)),
            {"cex": cex, "ids": sorted({p.ext_id for p in positions if p.rows})}).scalars())
    for inst, opened, closed in s.execute(text("""
            SELECT payload->>'instId', pos_opened_at, captured_at FROM bronze.raw_closed_position
             WHERE cex_code = :cex AND account_label = :label AND subacct_name = :sub
               AND payload->>'instId' IN :insts
               AND ext_id NOT LIKE :csv""").bindparams(bindparam("insts", expanding=True)),
            {**acct, "csv": ID_PREFIX + "%"}):
        if opened is not None and closed is not None:
            ex.api_closed.setdefault(inst, []).append((opened, closed))
    for inst, at in s.execute(text("""
            SELECT DISTINCT payload->>'instId', captured_at FROM bronze.raw_position
             WHERE cex_code = :cex AND account_label = :label AND subacct_name = :sub
               AND captured_at BETWEEN :t0 AND :t1
               AND payload->>'instId' IN :insts""").bindparams(bindparam("insts", expanding=True)),
            {**acct, "t0": min(times) - MATCH_MARGIN, "t1": max(times) + MATCH_MARGIN}):
        ex.api_open_seen.setdefault(inst, []).append(at)
    # API fills — under ANY account: OKX bill and order ids are unique across accounts, so a match
    # anywhere is the same trade (this keeps a --force-account import from duplicating it)
    for inst, bill, order, lbl, sub in s.execute(text("""
            SELECT inst_id, payload->>'billId', payload->>'ordId', account_label, subacct_name
              FROM bronze.raw_trade_fill
             WHERE cex_code = :cex AND inst_id IN :insts AND trade_id NOT LIKE :csv""")
            .bindparams(bindparam("insts", expanding=True)), {**acct, "csv": ID_PREFIX + "%"}):
        other = (None if lbl == label and (sub or "") == (subacct or "")
                 else f"{lbl}/{sub or '(main)'}")
        if bill:
            ex.api_fill_bills.add(bill)
            if other:
                ex.fill_elsewhere[bill] = other
        if order:
            ex.api_fill_orders.add((inst, order))
            if other:
                ex.fill_elsewhere[(inst, order)] = other
    return ex


def check_account(s, cex: str, label: str, subacct: str, st: Statement) -> AccountCheck:
    ids = sorted({r.bill_id for r in st.options})
    if not ids:
        return AccountCheck(True, "no option rows in the file")
    here, elsewhere, found = 0, defaultdict(int), {}
    # from the API or an earlier import alike: bill ids are global, so bills under another account
    # mean the file (or that earlier import) is someone else's
    for bill_id, lbl, sub, mode in s.execute(text("""
            SELECT b.bill_id, b.account_label, b.subacct_name, r.mode
              FROM bronze.raw_bill b LEFT JOIN bronze.ingest_run r ON r.ingest_id = b.ingest_id
             WHERE b.cex_code = :cex AND b.bill_id IN :ids""")
            .bindparams(bindparam("ids", expanding=True)), {"cex": cex, "ids": ids}):
        if lbl == label and (sub or "") == (subacct or ""):
            here += 1
        else:
            elsewhere[f"{lbl}/{sub or '(main)'}"] += 1
            found[bill_id] = (lbl, sub or "", mode or "?")
    check = account_check(len(ids), here, dict(elsewhere))
    check.elsewhere = found
    return check


def _insert(s, model, values: dict, constraint: str) -> int:
    stmt = (pg_insert(model).values(**values).on_conflict_do_nothing(constraint=constraint)
            .returning(model.id))
    return len(s.execute(stmt).fetchall())


def run_import(path: str | Path, label: str, subacct: str = "", dry_run: bool = False,
               min_age_days: int = DEFAULT_MIN_AGE_DAYS, force_account: bool = False,
               now: datetime | None = None) -> ImportReport:
    """Parse, decide, and (unless dry_run or stopped) write — see the module docstring."""
    now = now or datetime.now(UTC)
    st = read_statement(path)                       # StatementError → nothing touched
    positions = build_positions(st.options)
    with session_scope() as s:
        s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": IMPORT_LOCK_KEY})
        cex, sub_id = _resolve_account(s, label, subacct)
        acct = check_account(s, cex, label, subacct, st)
        rep = ImportReport(statement=st, label=label, subacct=subacct or "", subaccount_id=sub_id,
                           cex_code=cex, dry_run=dry_run, min_age_days=min_age_days, account=acct,
                           decisions=decide(positions, load_existing(s, cex, label, subacct,
                                                                     positions),
                                            now, min_age_days))
        rep.candles_from = s.execute(text(
            "SELECT min(ts) FROM bronze.raw_index_candle WHERE cex_code = :cex"),
            {"cex": cex}).scalar_one_or_none()
        rows = [bronze_rows(d.position, st) for d in rep.to_load]
        rep.planned.update(closed=len(rows), fills=sum(len(r.fills) for r in rows),
                           bills=sum(len(r.bills) for r in rows))
        if not acct.ok and not force_account:
            rep.stopped = (acct.message + " — nothing written (to load anyway: FORCE=1 with make, "
                           "--force-account with the CLI)")
        rep.forced = not acct.ok and force_account
        if dry_run or rep.stopped or not rows:
            s.rollback()
            return rep

        ingest_id = str(uuid.uuid4())
        s.add(IngestRun(ingest_id=ingest_id, cex_code=cex, account_label=label, mode=MODE,
                        started_at=now, status="RUNNING"))
        s.flush()
        base = {"ingest_id": ingest_id, "cex_code": cex, "account_label": label,
                "subacct_name": subacct or ""}
        for r in rows:
            rep.written["closed"] += _insert(s, RawClosedPosition, {**base, **r.closed},
                                             "uq_raw_closed_position_leg")
            for f in r.fills:
                rep.written["fills"] += _insert(s, RawTradeFill, {**base, **f},
                                                "uq_raw_trade_fill_cex_inst_trade")
            for b in r.bills:
                rep.written["bills"] += _insert(s, RawBill, {**base, **b}, "uq_raw_bill_cex_bill")
        run = s.get(IngestRun, ingest_id)
        run.status, run.finished_at = "OK", datetime.now(UTC)
        run.row_count = sum(rep.written.values())
        rep.ingest_id = ingest_id
    logger.info("statement import %s: %s", st.file, dict(rep.written))
    return rep


_MODE_TEXT = {"snapshot": "API snapshot", "history": "API history", "backfill": "API backfill",
              MODE: "statement import"}
MAX_FOUND_LINES = 12


def _account_lines(rep: ImportReport) -> list[str]:
    """The account check, plus — when it failed — which of the file's bills bronze holds under
    which account, the position each belongs to, and the label they point to."""
    from app.ingestion.okx_csv import REASONS

    acct = rep.account
    verdict = "OK" if acct.ok else ("STOP overridden (--force-account)" if rep.forced else "STOP")
    out = [f"Account check: {verdict} — {acct.message}"]
    if not acct.elsewhere:
        return out
    rows = {r.bill_id: r for r in rep.statement.options}
    owner = {b: d for d in rep.decisions for b in d.position.bill_ids}
    last = (datetime.max.replace(tzinfo=UTC), 0)
    found = sorted(acct.elsewhere.items(),
                   key=lambda kv: rows[kv[0]].order if kv[0] in rows else last)
    out.append("  the file's bills already in bronze under another account:")
    for bill_id, (lbl, sub, mode) in found[:MAX_FOUND_LINES]:
        r, d = rows.get(bill_id), owner.get(bill_id)
        what = (f"{r.at:%Y-%m-%d %H:%M}  {r.symbol:<24} {r.action} {r.amount.normalize():f}"
                if r else "?")
        fate = ("" if d is None else "  · its position: "
                + ("LOAD" if d.load else "skip — " + REASONS[d.reason].split(" (")[0]))
        out.append(f"    {what}  bill {bill_id} → {lbl}/{sub or '(main)'}, "
                   f"{_MODE_TEXT.get(mode, mode)}{fate}")
    if len(found) > MAX_FOUND_LINES:
        out.append(f"    … {len(found) - MAX_FOUND_LINES} more")
    if acct.suggest and not acct.ok:
        lbl, sub = acct.suggest
        out.append(f"  → the statement is probably {lbl}/{sub or '(main)'}'s — check with: make "
                   f"import-okx-csv FILE=… LABEL={lbl}" + (f" SUBACCT={sub}" if sub else "")
                   + " DRY=1")
    return out


def format_report(rep: ImportReport) -> str:
    """The text the CLI prints (dry run and real run alike)."""
    from app.ingestion.okx_csv import REASONS, position_line

    st = rep.statement
    out = [f"OKX statement {st.file} · UID {st.uid or '?'} ({st.account_type or '?'}) · "
           f"times {st.tz_text} → UTC",
           f"Account {rep.label} / {rep.subacct or '(main)'} (sub-account #{rep.subaccount_id})",
           f"Rows: {st.rows} — {len(st.options)} option rows used; skipped (not options): "
           + (", ".join(f"{k} {n}" for k, n in st.skipped.most_common()) or "none"),
           *_account_lines(rep), ""]
    groups: dict[str, list[Decision]] = defaultdict(list)
    for d in rep.decisions:
        groups[d.reason].append(d)
    n_closed = sum(1 for d in rep.decisions if d.position.closed_at)
    out.append(f"Positions rebuilt: {len(rep.decisions)} ({n_closed} closed, "
               f"{len(rep.decisions) - n_closed} open or incomplete) — times in UTC")
    for reason in REASONS:
        ds = groups.get(reason, [])
        if not ds:
            continue
        verb = "LOAD" if reason == "load" else "skip"
        out.append(f"  {verb} {len(ds):>3} · {REASONS[reason]}")
        out.extend("        " + position_line(d) for d in ds)
    out.append("")
    p = rep.planned
    if rep.stopped:
        out.append("STOPPED: " + rep.stopped)
    elif rep.dry_run:
        out.append(f"DRY RUN — nothing written. Would write: {p['closed']} closed positions, "
                   f"{p['fills']} fills, {p['bills']} bills (rows already in bronze are kept).")
    elif not rep.to_load:
        out.append("Nothing to load.")
    else:
        w = rep.written
        out.append(f"Written (ingest run {rep.ingest_id}): closed positions {w['closed']}/"
                   f"{p['closed']}, fills {w['fills']}/{p['fills']}, bills {w['bills']}/"
                   f"{p['bills']} (the rest were already in bronze)")
    first = rep.earliest_open
    if first and (rep.candles_from is None or first < rep.candles_from):
        out.append(f"Index candles start {rep.candles_from:%Y-%m-%d}" if rep.candles_from
                   else "No index candles stored yet")
        out.append(f"  → graph ① needs them from {first:%Y-%m-%d}: "
                   "python -m app.cli index-candles   (starts at the earliest position)")
    return "\n".join(out)


__all__ = ["CsvImportError", "ImportReport", "StatementError", "format_report", "run_import"]
