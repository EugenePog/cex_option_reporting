"""equity alerts: codes equity_warning / equity_critical + core.notification_account_state

build 35. Two Telegram notifications on a sub-account's equity in USD — the value graph ② "Equity
curve" draws (gold.balance_timeseries.equity_usd, newest snapshot of the sub-account):

    i  equity_warning    equity < X USD    X = threshold, USD (default 200 000)
    j  equity_critical   equity < X USD    X = threshold, USD (default 50 000, critical)

They are rows of core.notification_setting like the other codes (Settings → Telegram
notifications), with asset = 'USD': ONE row per code, used for every active sub-account (the
threshold is in USD, so it is the same for all of them).

  core
    * notification_setting: the code check constraint allows the two new codes; the two USD rows
      are added on (warning 200 000, critical 50 000 critical). Existing rows untouched.
    * notification_account_state (NEW, worker-written): one row per sub-account × code — armed,
      last_sent_at, last_value (equity USD when sent), last_snapshot_at, last_message, updated_at.

Revision ID: 0034_equity_alerts
Revises: 0033_leg_fees
Create Date: 2026-12-05
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034_equity_alerts"
down_revision: str | None = "0033_leg_fees"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

C = "core"
OLD_CODES = ("top_strike", "bottom_strike", "near_top_pct", "near_bottom_pct", "last_expiry",
             "last_expiry_days", "no_data_warning", "no_data_error")
NEW_CODES = (*OLD_CODES, "equity_warning", "equity_critical")


def _check(codes: tuple[str, ...]) -> str:
    return "code IN (" + ", ".join(f"'{c}'" for c in codes) + ")"


def upgrade() -> None:
    op.drop_constraint("ck_notification_setting_code", "notification_setting", schema=C,
                       type_="check")
    op.create_check_constraint("ck_notification_setting_code", "notification_setting",
                               _check(NEW_CODES), schema=C)
    op.execute("""
        INSERT INTO core.notification_setting
               (asset, code, threshold, is_enabled, is_critical, note)
        VALUES ('USD', 'equity_warning', 200000, true, false,
                'i: sub-account equity below X USD (graph ② equity curve; X = threshold, USD)'),
               ('USD', 'equity_critical', 50000, true, true,
                'j: sub-account equity below X USD (graph ② equity curve; X = threshold, USD)')
        ON CONFLICT ON CONSTRAINT uq_notification_setting DO NOTHING
    """)
    op.create_table(
        "notification_account_state",
        sa.Column("subaccount_id", sa.Integer(), sa.ForeignKey("core.subaccount.id"),
                  primary_key=True),
        sa.Column("code", sa.String(32), primary_key=True),
        sa.Column("armed", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_value", sa.Numeric(), nullable=True),
        sa.Column("last_snapshot_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_message", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        schema=C,
    )


def downgrade() -> None:
    op.drop_table("notification_account_state", schema=C)
    op.execute("DELETE FROM core.notification_setting "
               "WHERE code IN ('equity_warning', 'equity_critical')")
    op.drop_constraint("ck_notification_setting_code", "notification_setting", schema=C,
                       type_="check")
    op.create_check_constraint("ck_notification_setting_code", "notification_setting",
                               _check(OLD_CODES), schema=C)
