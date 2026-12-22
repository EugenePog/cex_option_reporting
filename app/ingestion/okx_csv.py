"""OKX statement CSV → bronze: option positions only. Pure — no database, no network.

The statement is OKX's account-bill export (web: Assets → Bills → export; one file per account).
Line 1 is a header like `UID:746036860484731745,Account Type:Sub,Time Zone:UTC+8`, then a CSV with
one row per ledger entry (bill): `id` = the OKX billId, `Time` in the statement's time zone, `Trade
Type` (Option, Swap, Margin, Transfer, …), `Symbol` (instId), `Action`, `Amount` (contracts),
`Filled Price`, `PnL`, `Fee`, `Fee Unit`, balances, and USD conversions. Every line starts with a
UTF-8 byte-order mark.

Only OPTION rows are used — trades (Buy / Sell) and expiry rows (Exercised, Counterparty
exercised, Expired OTM); every other row (swap trades, funding fees, margin interest, transfers…)
is counted and skipped. The file has no OKX position id, so positions are REBUILT: per instrument,
in time order, a position starts when a trade moves the size away from 0 and ends when it is back
at 0 (a closing trade, or the expiry row). Each rebuilt position becomes bronze rows shaped like the
API's (OKX field names, numbers as strings), so bronze → silver needs no change:

  raw_closed_position  one per CLOSED position: posId = "csv-<billId of its first trade>",
                       cTime = that trade's time, uTime = the closing trade / expiry row, direction,
                       openMaxPos / closeTotalPos (contracts), openAvgPx, closeAvgPx (traded closes
                       only; "" when it all expired), pnl = Σ PnL, fee = Σ Fee, realizedPnl = pnl +
                       fee (as OKX), type "2" (closed); the expiry is recognised downstream by time
  raw_trade_fill       one per trade: tradeId = "csv-<billId>", billId, ordId, side, fillSz, fillPx,
                       fee, feeCcy, fillPnl, ts (no fillIdxPx: the pipeline prices the trade at the
                       1-minute index candle of its minute)
  raw_bill             every option row of the position: billId, type / subType (from Action),
                       px (the settlement price on expiry rows), pnl, fee, ccy, sz, bal…

Every payload also carries `_import` (source, file, statement UID, the row's line).

Positions that can't be rebuilt with certainty are NOT loaded (reason `unsupported`): an action the
loader doesn't know, a trade that flips the position through zero, an expiry row whose quantity or
direction doesn't match the rebuilt position, or a trade that opens / adds to a position but
realizes PnL — proof the position was opened before the file starts. Positions still open at the end
of the file are left to the API's snapshots (reason `open`). The duplicate checks against what the
API already put into bronze are in `decide` (see there).
"""
from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

SOURCE = "okx_statement_csv"
ID_PREFIX = "csv-"                      # synthetic posId / tradeId of imported rows
MATCH_MARGIN = timedelta(minutes=2)     # time slack when comparing with API positions
DEFAULT_MIN_AGE_DAYS = 90               # OKX positions-history / fills-history depth

OPTION = "Option"
TRADE_SIGN = {"Buy": 1, "Sell": -1}
EXPIRY_ACTIONS = ("Exercised", "Counterparty exercised", "Expired OTM")
# Action text → OKX bills `type` / `subType` (2 trade: 1 buy, 2 sell · 3 delivery: 170 exercised,
# 171 counterparty exercised, 172 expired OTM)
ACTION_CODES = {"Buy": ("2", "1"), "Sell": ("2", "2"), "Exercised": ("3", "170"),
                "Counterparty exercised": ("3", "171"), "Expired OTM": ("3", "172")}
_OPTION_INST = re.compile(r"^[A-Z0-9]+-[A-Z0-9]+-\d{6}-\d+(\.\d+)?-[CP]$")
_TZ = re.compile(r"^UTC(?:\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?)?$", re.IGNORECASE)

# canonical name → accepted header spellings (OKX has used both "Filled Price" and "Fill Price")
COLUMNS: dict[str, tuple[str, ...]] = {
    "id": ("id",), "order_id": ("Order id", "Order ID"), "time": ("Time",),
    "trade_type": ("Trade Type",), "symbol": ("Symbol",), "action": ("Action",),
    "amount": ("Amount",), "unit": ("Trading Unit",),
    "px": ("Filled Price", "Fill Price", "Fill price"), "pnl": ("PnL",), "fee": ("Fee",),
    "fee_unit": ("Fee Unit",), "pos_chg": ("Position Change",), "pos_bal": ("Position Balance",),
    "bal_chg": ("Balance Change",), "bal": ("Balance",), "bal_unit": ("Balance Unit",),
}
REQUIRED = ("id", "order_id", "time", "trade_type", "symbol", "action", "amount", "px", "pnl",
            "fee", "fee_unit")


class StatementError(ValueError):
    """The file is not an OKX statement this loader can read (nothing is loaded)."""


# --------------------------------------------------------------------------- #
# Reading the file
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Row:
    line: int                    # line number in the file (1 = the statement header)
    bill_id: str
    order_id: str                # "" when the statement shows 0 (system events)
    at: datetime                 # UTC
    symbol: str
    action: str
    amount: Decimal              # contracts
    px: Decimal                  # option price (coin) on trades; settlement price on expiry rows
    pnl: Decimal
    fee: Decimal
    ccy: str
    raw: dict[str, str] = field(default_factory=dict)   # the row as in the file (header → text)

    @property
    def order(self) -> tuple:
        return (self.at, int(self.bill_id) if self.bill_id.isdigit() else 0, self.bill_id)


@dataclass
class Statement:
    file: str
    uid: str
    account_type: str
    tz_text: str
    rows: int                                    # data rows in the file
    options: list[Row]
    skipped: Counter = field(default_factory=Counter)   # not-option rows by Trade Type


def parse_tz(text: str) -> timezone:
    """'UTC+8' / 'UTC+08:00' / 'UTC-5' / 'UTC' → a fixed offset."""
    m = _TZ.match((text or "").strip())
    if not m:
        raise StatementError(f"unknown time zone {text!r} in the statement header")
    sign, hh, mm = m.groups()
    if sign is None:
        return UTC
    off = timedelta(hours=int(hh), minutes=int(mm or 0))
    return timezone(off if sign == "+" else -off)


def _dec(text: str | None, what: str, line: int) -> Decimal:
    t = (text or "").strip()
    if t == "":
        return Decimal(0)
    try:
        return Decimal(t)
    except InvalidOperation as e:
        raise StatementError(f"line {line}: {what} {t!r} is not a number") from e


def read_statement(path: str | Path) -> Statement:
    """Parse the file: header line, columns, option rows (UTC); other rows are only counted."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        raise StatementError(f"{p.name}: not a UTF-8 text file") from e
    lines = text.replace("\ufeff", "").splitlines()
    if not lines:
        raise StatementError(f"{p.name}: empty file")
    meta: dict[str, str] = {}
    for part in next(csv.reader([lines[0]])):
        key, _, value = part.partition(":")
        meta[key.strip().lower()] = value.strip()
    if "time zone" not in meta:
        raise StatementError("line 1 is not an OKX statement header (UID, Account Type, Time "
                             "Zone) — export the bills from OKX again, unchanged")
    tz = parse_tz(meta["time zone"])

    reader = csv.reader(lines[1:])
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration as e:
        raise StatementError("no column header on line 2") from e
    col: dict[str, int] = {}
    for name, spellings in COLUMNS.items():
        for s in spellings:
            if s in header:
                col[name] = header.index(s)
                break
    missing = [COLUMNS[c][0] for c in REQUIRED if c not in col]
    if missing:
        raise StatementError("missing columns: " + ", ".join(missing))

    st = Statement(file=p.name, uid=meta.get("uid", ""), account_type=meta.get("account type", ""),
                   tz_text=meta["time zone"], rows=0, options=[])
    for i, cells in enumerate(reader, start=3):
        if not any(c.strip() for c in cells):
            continue
        st.rows += 1
        if len(cells) < len(header):
            raise StatementError(f"line {i}: {len(cells)} values, expected {len(header)}")

        def get(name: str, cells: list[str] = cells) -> str:
            return cells[col[name]].strip() if name in col else ""

        if get("trade_type") != OPTION:
            st.skipped[get("trade_type") or "(empty)"] += 1
            continue
        try:
            local = datetime.strptime(get("time"), "%Y-%m-%d %H:%M:%S")
        except ValueError as e:
            raise StatementError(
                f"line {i}: time {get('time')!r} is not YYYY-MM-DD HH:MM:SS") from e
        order_id = get("order_id")
        st.options.append(Row(
            line=i, bill_id=get("id"), order_id="" if order_id in ("", "0") else order_id,
            at=local.replace(tzinfo=tz).astimezone(UTC), symbol=get("symbol"),
            action=get("action"), amount=_dec(get("amount"), "Amount", i),
            px=_dec(get("px"), "Filled Price", i), pnl=_dec(get("pnl"), "PnL", i),
            fee=_dec(get("fee"), "Fee", i), ccy=get("fee_unit") or get("bal_unit"),
            raw={h: cells[k].strip() for k, h in enumerate(header)}))
    return st


# --------------------------------------------------------------------------- #
# Rebuilding positions
# --------------------------------------------------------------------------- #
@dataclass
class Position:
    """One rebuilt option position (a lifecycle from size 0 back to 0)."""
    inst_id: str
    side: str = ""                   # long | short
    rows: list[Row] = field(default_factory=list)
    opened_at: datetime | None = None
    closed_at: datetime | None = None   # None = still open at the end of the file
    expired: bool = False
    max_qty: Decimal = Decimal(0)    # contracts
    problem: str | None = None       # why it can't be rebuilt with certainty

    @property
    def ext_id(self) -> str:
        first = next((r for r in self.rows if r.action in TRADE_SIGN), self.rows[0])
        return ID_PREFIX + first.bill_id

    @property
    def bill_ids(self) -> list[str]:
        return [r.bill_id for r in self.rows]

    def _trades(self, opening: bool) -> list[Row]:
        sign = 1 if self.side == "long" else -1
        return [r for r in self.rows if r.action in TRADE_SIGN
                and (TRADE_SIGN[r.action] == sign) == opening]

    @property
    def open_qty(self) -> Decimal:
        return sum((r.amount for r in self._trades(True)), Decimal(0))

    @property
    def open_avg_px(self) -> Decimal | None:
        q = self.open_qty
        return sum((r.amount * r.px for r in self._trades(True)), Decimal(0)) / q if q else None

    @property
    def close_avg_px(self) -> Decimal | None:
        """Average price of the TRADED closes; None when nothing was closed by a trade."""
        trades = self._trades(False)
        q = sum((r.amount for r in trades), Decimal(0))
        return sum((r.amount * r.px for r in trades), Decimal(0)) / q if q else None

    @property
    def close_qty(self) -> Decimal:
        return sum((r.amount for r in self.rows if r.action not in TRADE_SIGN
                    or TRADE_SIGN[r.action] != (1 if self.side == "long" else -1)), Decimal(0))

    @property
    def pnl(self) -> Decimal:
        return sum((r.pnl for r in self.rows), Decimal(0))

    @property
    def fee(self) -> Decimal:
        return sum((r.fee for r in self.rows), Decimal(0))

    @property
    def settle_px(self) -> Decimal | None:
        return next((r.px for r in self.rows if r.action in EXPIRY_ACTIONS), None)

    @property
    def ccy(self) -> str:
        return next((r.ccy for r in self.rows if r.ccy), "")


def build_positions(rows: Iterable[Row]) -> list[Position]:
    """Replay each instrument's option rows in time order (see the module docstring)."""
    by_inst: dict[str, list[Row]] = {}
    for r in rows:
        by_inst.setdefault(r.symbol, []).append(r)
    out: list[Position] = []
    for inst, seq in sorted(by_inst.items()):
        done: list[Position] = []
        cur: Position | None = None
        qty = Decimal(0)                          # signed contracts
        problem: str | None = None
        for r in sorted(seq, key=lambda x: x.order):
            if not _OPTION_INST.match(inst):
                problem = f"line {r.line}: {inst!r} is not an option instrument id"
            elif r.action in TRADE_SIGN:
                sign = TRADE_SIGN[r.action]
                if r.amount <= 0:
                    problem = f"line {r.line}: trade amount {r.amount} must be > 0"
                elif qty == 0 or qty * sign > 0:        # opens / adds to the position
                    if r.pnl != 0:
                        problem = (f"line {r.line}: an opening {r.action.lower()} realizes PnL "
                                   f"{r.pnl} — the position was opened before the file starts")
                    else:
                        if qty == 0:
                            cur = Position(inst_id=inst, side="long" if sign > 0 else "short",
                                           opened_at=r.at)
                        qty += sign * r.amount
                elif r.amount > abs(qty):
                    problem = (f"line {r.line}: {r.action.lower()} {r.amount} flips the position "
                               f"of {abs(qty)} through zero")
                else:
                    qty += sign * r.amount
            elif r.action in EXPIRY_ACTIONS:
                want = {"Exercised": "long", "Counterparty exercised": "short"}.get(r.action)
                if qty == 0 or cur is None:
                    problem = (f"line {r.line}: {r.action} without an open position — opened "
                               "before the file starts?")
                elif r.amount != abs(qty):
                    problem = (f"line {r.line}: {r.action} of {r.amount} but the rebuilt position "
                               f"is {abs(qty)}")
                elif want is not None and want != cur.side:
                    problem = f"line {r.line}: {r.action} on a {cur.side} position"
                else:
                    qty = Decimal(0)
                    cur.expired = True
            else:
                problem = f"line {r.line}: action {r.action!r} is not supported"
            if problem:
                if cur is None:
                    cur = Position(inst_id=inst, opened_at=r.at)
                cur.rows.append(r)
                break
            assert cur is not None
            cur.rows.append(r)
            cur.max_qty = max(cur.max_qty, abs(qty))
            if qty == 0:
                cur.closed_at = r.at
                done.append(cur)
                cur = None
        if cur is not None:
            done.append(cur)                      # still open, or where the problem was found
        if problem:                               # conservative: none of the instrument's positions
            for p in done:
                p.problem = problem
        out.extend(done)
    return out


# --------------------------------------------------------------------------- #
# What is already in bronze → what to load
# --------------------------------------------------------------------------- #
@dataclass
class Existing:
    """What bronze already holds (read by okx_csv_import): the target account's API positions and
    snapshots; API fills and earlier imports under ANY account (their ids are unique at OKX)."""
    api_closed: dict[str, list[tuple[datetime, datetime]]] = field(default_factory=dict)
    api_open_seen: dict[str, list[datetime]] = field(default_factory=dict)   # raw_position times
    api_fill_bills: set[str] = field(default_factory=set)         # billIds of API fills
    api_fill_orders: set[tuple[str, str]] = field(default_factory=set)   # (instId, ordId)
    # bill id / (instId, ordId) of an API fill under ANOTHER account → "label/sub" (for the report)
    fill_elsewhere: dict[str | tuple[str, str], str] = field(default_factory=dict)
    imported: set[str] = field(default_factory=set)               # csv- posIds already loaded


REASONS = {
    "load": "loaded",
    "unsupported": "can't be rebuilt with certainty",
    "open": "still open at the end of the file (the API's snapshots own it)",
    "already_imported": "already imported from a statement",
    "api_closed_position": "the API already loaded this position (positions-history)",
    "api_open_position": "the API saw this position open (snapshots)",
    "api_fills": "the API already loaded trades of this position",
    "too_recent": "closed less than the minimum age ago — the API can still return it",
}


@dataclass
class Decision:
    position: Position
    reason: str                     # a key of REASONS
    detail: str = ""

    @property
    def load(self) -> bool:
        return self.reason == "load"


def _overlaps(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> bool:
    return a0 <= b1 + MATCH_MARGIN and b0 <= a1 + MATCH_MARGIN


def decide(positions: Sequence[Position], ex: Existing, now: datetime,
           min_age_days: int = DEFAULT_MIN_AGE_DAYS) -> list[Decision]:
    """Load a position only if it is complete, closed, not loaded before and unknown to the API.

    In this order (the first that applies decides):
      unsupported          can't be rebuilt with certainty (see build_positions)
      open                 not closed by the end of the file
      already_imported     its posId "csv-<billId>" is in bronze (re-running the import is a no-op)
      api_closed_position  an API closed position of the same instrument overlaps its open → close
                           window (± MATCH_MARGIN)
      api_open_position    an API position snapshot of the instrument falls in that window
      api_fills            an API fill has one of its bill ids, or the same instrument + order id
                           — under any account (OKX bill / order ids are unique), so even a forced
                           import under the wrong account never loads a trade twice
      too_recent           closed less than `min_age_days` ago: OKX still returns it through the
                           API, which then must be the only source (a later backfill would
                           otherwise bring it in a second time under its real posId)
    """
    cutoff = now - timedelta(days=min_age_days)
    out: list[Decision] = []
    for p in positions:
        if p.problem:
            out.append(Decision(p, "unsupported", p.problem))
            continue
        if p.closed_at is None or p.opened_at is None:
            out.append(Decision(p, "open"))
            continue
        if p.ext_id in ex.imported:
            out.append(Decision(p, "already_imported", p.ext_id))
            continue
        hit = next(((o, c) for o, c in ex.api_closed.get(p.inst_id, [])
                    if _overlaps(p.opened_at, p.closed_at, o, c)), None)
        if hit:
            out.append(Decision(p, "api_closed_position",
                                f"API position {hit[0]:%Y-%m-%d %H:%M} → {hit[1]:%Y-%m-%d %H:%M}"))
            continue
        seen = next((t for t in ex.api_open_seen.get(p.inst_id, [])
                     if p.opened_at - MATCH_MARGIN <= t <= p.closed_at + MATCH_MARGIN), None)
        if seen:
            out.append(Decision(p, "api_open_position", f"snapshot {seen:%Y-%m-%d %H:%M}"))
            continue
        bills = [b for b in p.bill_ids if b in ex.api_fill_bills]
        orders = [r.order_id for r in p.rows
                  if r.order_id and (p.inst_id, r.order_id) in ex.api_fill_orders]
        if bills or orders:
            key = bills[0] if bills else (p.inst_id, orders[0])
            where = ex.fill_elsewhere.get(key)
            out.append(Decision(p, "api_fills",
                                (f"bill {bills[0]}" if bills else f"order {orders[0]}")
                                + (f" under {where}" if where else "")))
            continue
        if p.closed_at > cutoff:
            out.append(Decision(p, "too_recent", f"closed {p.closed_at:%Y-%m-%d}"))
            continue
        out.append(Decision(p, "load"))
    return out


@dataclass
class AccountCheck:
    ok: bool
    message: str
    # bills of the file found under other accounts: bill_id → (label, subacct, ingest mode)
    elsewhere: dict[str, tuple[str, str, str]] = field(default_factory=dict)

    @property
    def suggest(self) -> tuple[str, str] | None:
        """The one other (label, subacct) holding the file's bills, if there is exactly one."""
        accounts = {(lbl, sub) for lbl, sub, _ in self.elsewhere.values()}
        return next(iter(accounts)) if len(accounts) == 1 else None


def account_check(option_bills: int, here: int, elsewhere: dict[str, int]) -> AccountCheck:
    """Do the file's option bills belong to the target account? `here` = how many of them bronze
    already holds (from the API) under the target account, `elsewhere` = under other accounts."""
    if elsewhere:
        where = ", ".join(f"{k} ({n})" for k, n in sorted(elsewhere.items()))
        return AccountCheck(False, f"{sum(elsewhere.values())} of the file's {option_bills} option "
                                   f"bills are already in bronze under {where} — wrong account?")
    if here:
        return AccountCheck(True, f"{here} of {option_bills} option bills are already in bronze "
                                  "under this account — the file belongs to it")
    return AccountCheck(True, "none of the file's option bills is in bronze yet — the account "
                              "can't be confirmed from the data; check the UID")


# --------------------------------------------------------------------------- #
# Bronze rows (OKX API field names, numbers as strings)
# --------------------------------------------------------------------------- #
def _num(d: Decimal | None) -> str:
    if d is None:
        return ""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _ms(t: datetime) -> str:
    return str(int(t.timestamp() * 1000))


def _uly(inst_id: str) -> str:
    return "-".join(inst_id.split("-")[:2])


@dataclass
class BronzeRows:
    closed: dict                    # raw_closed_position: ext_id, pos_opened_at, captured_at,
                                    # payload
    fills: list[dict]               # raw_trade_fill: inst_id, trade_id, captured_at, payload
    bills: list[dict]               # raw_bill: bill_id, captured_at, payload


def bronze_rows(p: Position, st: Statement) -> BronzeRows:
    """The rows one CLOSED position puts into bronze (see the module docstring)."""
    assert p.closed_at is not None and p.opened_at is not None and not p.problem

    def meta(r: Row | None = None) -> dict:
        m = {"source": SOURCE, "file": st.file, "uid": st.uid, "tz": st.tz_text}
        if r is not None:
            m["line"] = r.line
        return m

    closed_payload = {
        "instType": "OPTION", "instId": p.inst_id, "uly": _uly(p.inst_id), "posId": p.ext_id,
        "cTime": _ms(p.opened_at), "uTime": _ms(p.closed_at), "direction": p.side,
        "posSide": "net", "mgnMode": "", "type": "2",
        "openMaxPos": _num(p.max_qty), "closeTotalPos": _num(p.close_qty),
        "openAvgPx": _num(p.open_avg_px), "closeAvgPx": _num(p.close_avg_px),
        "pnl": _num(p.pnl), "fee": _num(p.fee), "realizedPnl": _num(p.pnl + p.fee),
        "ccy": p.ccy, "_import": {**meta(), "bill_ids": p.bill_ids,
                                  "settle_px": _num(p.settle_px), "expired": p.expired},
    }
    fills = []
    bills = []
    for r in p.rows:
        typ, sub = ACTION_CODES[r.action]
        if r.action in TRADE_SIGN:
            fills.append({"inst_id": p.inst_id, "trade_id": ID_PREFIX + r.bill_id,
                          "captured_at": r.at, "payload": {
                "instType": "OPTION", "instId": p.inst_id, "tradeId": ID_PREFIX + r.bill_id,
                "billId": r.bill_id, "ordId": r.order_id, "side": r.action.lower(),
                "posSide": "net", "subType": sub, "execType": "",
                "fillSz": _num(r.amount), "fillPx": _num(r.px), "fee": _num(r.fee),
                "feeCcy": r.ccy, "fillPnl": _num(r.pnl), "ts": _ms(r.at), "fillTime": _ms(r.at),
                "_import": meta(r)}})
        raw = r.raw
        bills.append({"bill_id": r.bill_id, "captured_at": r.at, "payload": {
            "billId": r.bill_id, "ordId": r.order_id, "instType": "OPTION", "instId": p.inst_id,
            "type": typ, "subType": sub, "sz": _num(r.amount), "px": _num(r.px),
            "pnl": _num(r.pnl), "fee": _num(r.fee), "ccy": r.ccy,
            "balChg": raw.get("Balance Change", ""), "bal": raw.get("Balance", ""),
            "posBalChg": raw.get("Position Change", ""), "posBal": raw.get("Position Balance", ""),
            "ts": _ms(r.at),
            "_import": {**meta(r), "action": r.action,
                        "usd": {k: v for k, v in raw.items() if k.endswith("-USD")}}}})
    return BronzeRows(
        closed={"ext_id": p.ext_id, "pos_opened_at": p.opened_at, "captured_at": p.closed_at,
                "payload": closed_payload},
        fills=fills, bills=bills)


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def position_line(d: Decision) -> str:
    p = d.position
    end = f"{p.closed_at:%Y-%m-%d %H:%M}" if p.closed_at else "open"
    how = "expiry" if p.expired else ("traded" if p.closed_at else "")
    qty = f"{_num(p.max_qty)} ct" if p.max_qty else ""
    pnl = f"realized {_num(p.pnl + p.fee)} {p.ccy}" if p.closed_at and not p.problem else ""
    start = f"{p.opened_at:%Y-%m-%d %H:%M}" if p.opened_at else "?"
    text = f"{p.inst_id:<24} {p.side or '?':<5} {start} → {end:<16}  {how:<6} {qty:>7}  {pnl}"
    return text.rstrip() + (f"  ({d.detail})" if d.detail and not d.load else "")
