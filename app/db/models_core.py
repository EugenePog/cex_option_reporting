"""Core-layer ORM models (schema: core) — settings / dimension tables.

These are the manually-managed tables (users, accounts, subaccounts, strategies, rules, contract
sizes per exchange, Telegram notification settings) plus
a few system tables (audit_log, pipeline_watermark, notification_state — written by the alerts
worker), the app-written manual strategy links (strategy_link, written by the admin Box
builder — NOT seeded) and the admin Analyze tab's what-if boxes / positions (virtual_box,
virtual_leg, build 26 — NOT seeded, never read by the pipeline or the Dashboard).
Silver/gold rows are scoped and tagged via these. Kept in their own module; imported by
app.db.models so a single import registers all.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

CORE = "core"


class CoreUser(Base):
    __tablename__ = "user"
    __table_args__ = {"schema": CORE}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    role: Mapped[str] = mapped_column(String(16), default="client")  # 'client' | 'admin'
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CexAccount(Base):
    __tablename__ = "cex_account"
    __table_args__ = (
        # build 11 (0024): the seed files name an account by exchange + label
        UniqueConstraint("cex_code", "label", name="uq_cex_account_label"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.user.id"))
    cex_code: Mapped[str] = mapped_column(String(16))
    label: Mapped[str] = mapped_column(String(64))  # matches bronze.account_label (e.g. 'OKX_K')
    # Credentials stay in env for dev; nullable here so seeds need not carry secrets.
    api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    passphrase_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    flag: Mapped[str] = mapped_column(String(4), default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Subaccount(Base):
    __tablename__ = "subaccount"
    __table_args__ = (
        # build 11 (0024): the seed files name a sub-account by its account + sub-account name
        UniqueConstraint("cex_account_id", "subacct_name", name="uq_subaccount_name"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cex_account_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.cex_account.id"))
    cex_code: Mapped[str] = mapped_column(String(16))
    subacct_name: Mapped[str] = mapped_column(String(64), default="")  # matches bronze.subacct_name
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


def _key_from_name(ctx) -> str | None:
    """Default for strategy.key: the box name it is created with."""
    return ctx.get_current_parameters().get("name")


class Strategy(Base):
    """A strategy — shown as a *box* in the admin Box builder.

    `send_notifications` (0023) switches the box's Telegram alerts on / off.

    `key` (0024, build 11) is the box's fixed name for the seed files: set from the name when the
    box is created and never changed by a rename; unique per sub-account among boxes that are not
    deleted. The seed loader matches strategy rows (and the boxes named in strategy_rule.csv) on it.

    Deleting a box is a soft delete (`deleted_at`, 0018): its legs are pinned to the account's
    `unassigned` box in changeset `deleted_changeset_id`, its strategy_rule rows stop applying, and
    it disappears from the GUI; the row stays so silver/gold/pin history keep valid FKs and Undo of
    that changeset can restore it. The `unassigned` box itself can't be renamed or deleted (the
    pipeline finds it by name).
    """

    __tablename__ = "strategy"
    __table_args__ = (
        # target of strategy_link's composite FK (strategy must belong to the leg's subaccount)
        UniqueConstraint("id", "subaccount_id", name="uq_strategy_id_subaccount"),
        CheckConstraint("hedged_qty >= 0", name="ck_strategy_hedged_qty"),   # build 22 (0028)
        # build 11 (0024): one active box per key in a sub-account (deleted boxes keep theirs)
        Index("uq_strategy_key_active", "subaccount_id", "key", unique=True,
              postgresql_where=text("deleted_at IS NULL")),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subaccount_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.subaccount.id"))
    name: Mapped[str] = mapped_column(String(64))
    # build 11 (0024): fixed seed key — defaults to the name at creation (the Box builder makes it
    # unique in the account), not changed by renames
    key: Mapped[str] = mapped_column(String(64), default=_key_from_name)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    color: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # soft delete (0018) — NULL = active
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("core.user.id", name="fk_strategy_deleted_by_user"), nullable=True)
    deleted_changeset_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    # Telegram alerts (0023): the alerts worker watches this box only while true. Switched in the
    # Box builder's New box / ✎ edit dialog; off = nothing sent and no core.notification_state rows
    # written (existing rows are kept and used again when it is switched back on).
    send_notifications: Mapped[bool] = mapped_column(Boolean, default=True,
                                                     server_default=text("true"))
    # build 22 (0028): the hedged amount Q of this box — the coin held besides the options and
    # hedged by them (graph ① future-PnL panel: the Q of the boxes shown is added up). Set in the
    # Box builder's New box / ✎ dialog, "Position hedged"; NULL = not set. Must not include option
    # cash (premiums, fees, realized PnL — the panel adds those itself).
    hedged_qty: Mapped[float | None] = mapped_column(Numeric, nullable=True)
    hedged_ccy: Mapped[str | None] = mapped_column(String(16), nullable=True)   # e.g. 'BTC'


class StrategyRule(Base):
    __tablename__ = "strategy_rule"
    __table_args__ = (
        # build 11 (0024): the seed files identify a rule by account + box + condition
        UniqueConstraint("subaccount_id", "strategy_id", "match_json",
                         name="uq_strategy_rule_match"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subaccount_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.subaccount.id"))
    match_json: Mapped[dict] = mapped_column(JSONB)  # e.g. {"inst_pattern": "BTC-USD-*"}
    strategy_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.strategy.id"))
    priority: Mapped[int] = mapped_column(Integer, default=100)


class StrategyLink(Base):
    """Manual strategy link ("pin") for one position leg — written by the admin Box builder.

    Append-only: every Apply / Reset / Undo inserts new rows and stamps `superseded_at` on the row
    it replaces, so the table is its own history. The CURRENT state of a leg is its row with
    superseded_at IS NULL (at most one — partial unique index). action='pin' forces strategy_id onto
    the leg and beats every strategy_rule; action='unpin' hands the leg back to the rules.

    Leg key = (cex_code, subaccount_id, pos_id = OKX posId, pos_opened_at = OKX cTime), the same key
    as silver.position_leg. The composite FK (strategy_id, subaccount_id) → core.strategy(id,
    subaccount_id) guarantees a leg can only be pinned to a strategy of its own subaccount.
    """

    __tablename__ = "strategy_link"
    __table_args__ = (
        ForeignKeyConstraint(["strategy_id", "subaccount_id"],
                             ["core.strategy.id", "core.strategy.subaccount_id"],
                             name="fk_strategy_link_strategy_same_subaccount"),
        CheckConstraint("action IN ('pin', 'unpin')", name="ck_strategy_link_action"),
        CheckConstraint("(action = 'pin') = (strategy_id IS NOT NULL)",
                        name="ck_strategy_link_pin_has_strategy"),
        Index("uq_strategy_link_current", "cex_code", "subaccount_id", "pos_id", "pos_opened_at",
              unique=True, postgresql_where=text("superseded_at IS NULL")),
        Index("ix_strategy_link_changeset", "changeset_id"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subaccount_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.subaccount.id"))
    cex_code: Mapped[str] = mapped_column(String(16))
    pos_id: Mapped[str] = mapped_column(String(64))
    pos_opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    inst_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(8))
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prev_strategy_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("core.strategy.id"), nullable=True)
    changeset_id: Mapped[str] = mapped_column(UUID(as_uuid=False))
    reason: Mapped[str] = mapped_column(Text)
    created_by: Mapped[int] = mapped_column(Integer, ForeignKey("core.user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Instrument(Base):
    """Conformed instrument dimension — populated by the silver pipeline, not seeded."""

    __tablename__ = "instrument"
    __table_args__ = (
        UniqueConstraint("cex_code", "inst_id", name="uq_instrument_cex_inst"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cex_code: Mapped[str] = mapped_column(String(16))
    inst_id: Mapped[str] = mapped_column(String(64))
    underlying: Mapped[str | None] = mapped_column(String(32), nullable=True)
    opt_type: Mapped[str | None] = mapped_column(String(2), nullable=True)  # 'C' | 'P'
    strike: Mapped[float | None] = mapped_column(Numeric, nullable=True)
    expiry: Mapped[datetime | None] = mapped_column(Date, nullable=True)
    contract_ccy: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tick_size: Mapped[float | None] = mapped_column(Numeric, nullable=True)


class ContractSize(Base):
    """Contract size (OKX `ctVal`) per exchange, instrument type and underlying — seeded.
    Added in 0020.

    How many units of the underlying coin one contract represents, e.g. OKX BTC-USD options
    = 0.01 BTC, ETH-USD = 0.1 ETH. Exchanges size contracts differently, so the key includes
    `cex_code`. Read by the silver→gold pipeline (gold.position_leg.size_coin, gold.box_shape) and
    the payoff report; replaces the old hardcoded `_CONTRACT_SIZE` in app/domain/pricing.py.
    """

    __tablename__ = "contract_size"
    __table_args__ = (
        UniqueConstraint("cex_code", "inst_type", "underlying", name="uq_contract_size"),
        CheckConstraint("ct_val > 0", name="ck_contract_size_positive"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cex_code: Mapped[str] = mapped_column(String(16))           # 'OKX'
    inst_type: Mapped[str] = mapped_column(String(16))          # 'OPTION' | 'FUTURES' | 'SWAP'
    underlying: Mapped[str] = mapped_column(String(32))         # 'BTC-USD' (OKX instFamily)
    ct_val: Mapped[float] = mapped_column(Numeric)              # coin units per contract
    ct_val_ccy: Mapped[str] = mapped_column(String(16))         # 'BTC'
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Telegram notification codes for the boxes of graph ① "Price with strategy boxes" (0022).
# a–d compare the live index price with the box strikes, e–f the time with the box's last expiry.
# Build 7: every code uses its threshold — a, b, e are the critical tier, c, d, f the early tier.
NOTIFICATION_CODES: tuple[str, ...] = (
    "top_strike",        # a  price ≥ top strike − X %      X = threshold, % (0 = at the strike)
    "bottom_strike",     # b  price ≤ bottom strike + Y %   Y = threshold, % (0 = at the strike)
    "near_top_pct",      # c  price ≥ top strike − X %      X = threshold, %
    "near_bottom_pct",   # d  price ≤ bottom strike + Y %   Y = threshold, %
    "last_expiry",       # e  time ≥ last expiry − N days   N = threshold, days (0 = at expiry)
    "last_expiry_days",  # f  time ≥ last expiry − N days   N = threshold, days
    # build 17 (0026): the worker can't check an asset — no fresh index price for X minutes (live
    # OKX index failing and no stored candle that new). Per exchange × asset, not per box.
    "no_data_warning",   # g  no price for ≥ X min          X = threshold, minutes
    "no_data_error",     # h  no price for ≥ X min          X = threshold, minutes (critical)
    # build 35 (0034): a sub-account's equity in USD (graph ② "Equity curve", the newest point of
    # gold.balance_timeseries) is below X USD. Per sub-account; the row's asset is "USD" (one
    # setting for every sub-account).
    "equity_warning",    # i  equity < X USD                X = threshold, USD (default 200 000)
    "equity_critical",   # j  equity < X USD                X = threshold, USD (default 50 000)
)


class NotificationSetting(Base):
    """Telegram notification settings — seeded, and edited in the admin Settings tab
    (/api/admin/settings/notifications, build 6). Added in 0022.

    One row per asset × notification code: every account and box (strategy) of that asset shares
    the same settings. `asset` is the option underlying / index, e.g. 'BTC-USD'. Read by the alerts
    worker (`python -m app.cli worker --loop`, pm2 `worker`), which notifies about *alive* boxes
    only — boxes with at least one leg that is still open (not closed, not expired).
    """

    __tablename__ = "notification_setting"
    __table_args__ = (
        UniqueConstraint("asset", "code", name="uq_notification_setting"),
        CheckConstraint("code IN (" + ", ".join(f"'{c}'" for c in NOTIFICATION_CODES) + ")",
                        name="ck_notification_setting_code"),
        CheckConstraint("threshold >= 0", name="ck_notification_setting_threshold"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    asset: Mapped[str] = mapped_column(String(32))              # 'BTC-USD'
    code: Mapped[str] = mapped_column(String(32))               # one of NOTIFICATION_CODES
    threshold: Mapped[float] = mapped_column(Numeric, default=0)  # %, days, min (g/h), USD (i/j)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)   # on / off
    is_critical: Mapped[bool] = mapped_column(Boolean, default=False)  # 🔴 CRITICAL in the chat
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NotificationState(Base):
    """Alerts worker bookkeeping — app-written, not seeded. Added in 0022.

    One row per box (subaccount × strategy × underlying) × notification code, so each notification
    is sent once per crossing: a price notification is *disarmed* when sent and *re-armed* when the
    price is back on the other side (and the re-arm pause has passed, ALERTS_REARM_MINUTES); a time
    notification remembers the box's last expiry it was sent for.
    """

    __tablename__ = "notification_state"
    __table_args__ = {"schema": CORE}

    subaccount_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("core.subaccount.id"), primary_key=True)
    strategy_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("core.strategy.id"), primary_key=True)
    underlying: Mapped[str] = mapped_column(String(32), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    armed: Mapped[bool] = mapped_column(Boolean, default=True)        # price codes
    fired_for_ends_at: Mapped[datetime | None] = mapped_column(       # time codes
        DateTime(timezone=True), nullable=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_value: Mapped[float | None] = mapped_column(Numeric, nullable=True)  # price when sent
    last_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NotificationFeedState(Base):
    """Alerts worker bookkeeping for the no-data notifications (g / h) — app-written. Added in 0026.

    One row per exchange × asset × code: `armed` until the message is sent; re-armed when a fresh
    price is back (then one "✅ … again" message if a g / h message went out, `sent`).
    """

    __tablename__ = "notification_feed_state"
    __table_args__ = {"schema": CORE}

    cex_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    asset: Mapped[str] = mapped_column(String(32), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    armed: Mapped[bool] = mapped_column(Boolean, default=True)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)     # a message went out this outage
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_value: Mapped[float | None] = mapped_column(Numeric, nullable=True)  # minutes without price
    last_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NotificationAccountState(Base):
    """Alerts worker bookkeeping for the equity notifications (i / j) — app-written. Added in 0034.

    One row per sub-account × code: `armed` until the message is sent; re-armed when the equity is
    back at or above the threshold (a new message then waits ALERTS_REARM_MINUTES after the last).
    """

    __tablename__ = "notification_account_state"
    __table_args__ = {"schema": CORE}

    subaccount_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("core.subaccount.id"), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    armed: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_value: Mapped[float | None] = mapped_column(Numeric, nullable=True)   # equity USD when sent
    last_snapshot_at: Mapped[datetime | None] = mapped_column(        # snapshot of that equity
        DateTime(timezone=True), nullable=True)
    last_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VirtualBox(Base):
    """build 26 (0032) — a what-if box of the admin Analyze tab. App-written, not seeded; never read
    by the pipeline, the Dashboard, the Box builder or the alerts worker.

    Two kinds, one table:
      * strategy_id IS NULL      a VIRTUAL box: `name` / `color` of its own; `hedged_qty` = its Q
                                 (Position hedged, ≥ 0, NULL = not set) in `hedged_ccy`.
      * strategy_id = a real box virtual ADDITIONS to that box (core.strategy): `hedged_qty` = what
                                 is added to the box's own Position hedged (may be negative — the
                                 Analyze tab shows and edits the sum, real + virtual, which stays
                                 ≥ 0); no name of its own. At most one per real box × underlying.
    Each belongs to one account and one underlying (the Analyze filters it was made under). Its
    option legs are core.virtual_leg (deleted with it). Virtual legs are not anchored in time: they
    are drawn and valued as if opened NOW, at every redraw ("sliding" with the current time).
    """

    __tablename__ = "virtual_box"
    __table_args__ = (
        # an addition to a real box belongs to that box's own account (as strategy_link)
        ForeignKeyConstraint(["strategy_id", "subaccount_id"],
                             ["core.strategy.id", "core.strategy.subaccount_id"],
                             name="fk_virtual_box_strategy_same_subaccount"),
        CheckConstraint("(strategy_id IS NULL) = (name IS NOT NULL)",
                        name="ck_virtual_box_name_or_strategy"),
        CheckConstraint("strategy_id IS NOT NULL OR hedged_qty IS NULL OR hedged_qty >= 0",
                        name="ck_virtual_box_hedged_qty"),
        Index("uq_virtual_box_strategy", "subaccount_id", "underlying", "strategy_id",
              unique=True, postgresql_where=text("strategy_id IS NOT NULL")),
        Index("uq_virtual_box_name", "subaccount_id", "underlying", text("lower(name)"),
              unique=True, postgresql_where=text("strategy_id IS NULL")),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subaccount_id: Mapped[int] = mapped_column(Integer, ForeignKey("core.subaccount.id"))
    underlying: Mapped[str] = mapped_column(String(32))            # e.g. 'BTC-USD'
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    color: Mapped[str | None] = mapped_column(String(16), nullable=True)
    hedged_qty: Mapped[float | None] = mapped_column(Numeric, nullable=True)
    hedged_ccy: Mapped[str | None] = mapped_column(String(16), nullable=True)   # e.g. 'BTC'
    created_by: Mapped[int | None] = mapped_column(Integer, ForeignKey("core.user.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VirtualLeg(Base):
    """build 26 (0032) — a virtual option position of a core.virtual_box: one row per instrument.

    `qty` = signed size in the coin (BTC): + bought, − sold. For an addition to a real box it is
    the VIRTUAL part only — the Analyze tab shows real open size + qty and stores what the typed
    total needs on top of the real one (a cell set to 0 on a real position = qty = −real). A qty
    of 0 is never stored (the row is deleted). Expired legs (expires_at ≤ now) are ignored.
    """

    __tablename__ = "virtual_leg"
    __table_args__ = (
        UniqueConstraint("virtual_box_id", "inst_id", name="uq_virtual_leg_inst"),
        CheckConstraint("qty <> 0", name="ck_virtual_leg_qty"),
        CheckConstraint("opt_type IN ('C', 'P')", name="ck_virtual_leg_opt_type"),
        {"schema": CORE},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    virtual_box_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("core.virtual_box.id", ondelete="CASCADE"), index=True)
    inst_id: Mapped[str] = mapped_column(String(64))               # 'BTC-USD-270129-72000-C'
    opt_type: Mapped[str] = mapped_column(String(2))               # 'C' | 'P'
    strike: Mapped[float] = mapped_column(Numeric)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))   # 08:00 UTC (OKX)
    qty: Mapped[float] = mapped_column(Numeric)
    updated_by: Mapped[int | None] = mapped_column(Integer, ForeignKey("core.user.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLog(Base):
    """Admin action log — app-written, not seeded."""

    __tablename__ = "audit_log"
    __table_args__ = {"schema": CORE}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("core.user.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str | None] = mapped_column(String(255), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PipelineWatermark(Base):
    """Incremental-pipeline bookkeeping — pipeline-written, not seeded."""

    __tablename__ = "pipeline_watermark"
    __table_args__ = {"schema": CORE}

    stage: Mapped[str] = mapped_column(String(16), primary_key=True)   # 'silver' | 'gold'
    cex_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    last_processed_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
