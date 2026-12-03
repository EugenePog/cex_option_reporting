"""Fees per position leg as their own numbers — opening / closing, coin and USD (build 28)

  gold (rebuilt every pipeline run — the next run fills them for all history)
    * position_leg: + premium_fee_coin / premium_fee_usd   the fees inside premium_net_* (the trades
                                                           that opened or added to the position)
                    + close_fee_coin / close_fee_usd       the fees inside close_net_* (trades that
                                                           reduced / closed it, the expiry)
                    coin, and USD at each trade's own price; − = paid. premium_net − premium_fee =
                    the premium alone; graph ①'s box hover shows premium, closing and fees on
                    their own lines (they add up to the P&L).

Revision ID: 0033_leg_fees
Revises: 0032_virtual_boxes
Create Date: 2026-12-03
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033_leg_fees"
down_revision: str | None = "0032_virtual_boxes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("premium_fee_coin", "premium_fee_usd", "close_fee_coin", "close_fee_usd")


def upgrade() -> None:
    for name in COLUMNS:
        op.add_column("position_leg", sa.Column(name, sa.Numeric(), nullable=True), schema="gold")


def downgrade() -> None:
    for name in reversed(COLUMNS):
        op.drop_column("position_leg", name, schema="gold")
