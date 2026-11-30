"""Analyze tab what-if: virtual boxes and virtual option positions (build 26)

The admin Analyze tab draws graph ① with what-if additions: VIRTUAL boxes, and virtual option legs
/ Position hedged added to REAL boxes. They live in their own tables, apart from everything real:
the pipeline, the Dashboard, the Box builder, the seeds and the alerts worker never read them.

  core
    * virtual_box   one row per virtual box (strategy_id NULL: own name, colour, Q) or per real box
                    × underlying that has virtual additions (strategy_id set: hedged_qty = what is
                    added to the box's Position hedged). Account + underlying = the Analyze filters.
    * virtual_leg   the virtual option positions of a virtual_box, one per instrument: qty = signed
                    size in coin (+ bought / − sold); for a real box the part on top of its real
                    open size. Deleted with the box (ON DELETE CASCADE).

Revision ID: 0032_virtual_boxes
Revises: 0031_deal_usd
Create Date: 2026-11-29
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032_virtual_boxes"
down_revision: str | None = "0031_deal_usd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

C = "core"


def upgrade() -> None:
    op.create_table(
        "virtual_box",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("subaccount_id", sa.Integer(), sa.ForeignKey("core.subaccount.id"),
                  nullable=False),
        sa.Column("underlying", sa.String(32), nullable=False),
        sa.Column("strategy_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(64), nullable=True),
        sa.Column("color", sa.String(16), nullable=True),
        sa.Column("hedged_qty", sa.Numeric(), nullable=True),
        sa.Column("hedged_ccy", sa.String(16), nullable=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("core.user.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.ForeignKeyConstraint(["strategy_id", "subaccount_id"],
                                ["core.strategy.id", "core.strategy.subaccount_id"],
                                name="fk_virtual_box_strategy_same_subaccount"),
        sa.CheckConstraint("(strategy_id IS NULL) = (name IS NOT NULL)",
                           name="ck_virtual_box_name_or_strategy"),
        sa.CheckConstraint("strategy_id IS NOT NULL OR hedged_qty IS NULL OR hedged_qty >= 0",
                           name="ck_virtual_box_hedged_qty"),
        schema=C,
    )
    op.create_index("uq_virtual_box_strategy", "virtual_box",
                    ["subaccount_id", "underlying", "strategy_id"], unique=True, schema=C,
                    postgresql_where=sa.text("strategy_id IS NOT NULL"))
    op.create_index("uq_virtual_box_name", "virtual_box",
                    ["subaccount_id", "underlying", sa.text("lower(name)")], unique=True, schema=C,
                    postgresql_where=sa.text("strategy_id IS NULL"))

    op.create_table(
        "virtual_leg",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("virtual_box_id", sa.Integer(),
                  sa.ForeignKey("core.virtual_box.id", ondelete="CASCADE"), nullable=False),
        sa.Column("inst_id", sa.String(64), nullable=False),
        sa.Column("opt_type", sa.String(2), nullable=False),
        sa.Column("strike", sa.Numeric(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("qty", sa.Numeric(), nullable=False),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("core.user.id"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint("virtual_box_id", "inst_id", name="uq_virtual_leg_inst"),
        sa.CheckConstraint("qty <> 0", name="ck_virtual_leg_qty"),
        sa.CheckConstraint("opt_type IN ('C', 'P')", name="ck_virtual_leg_opt_type"),
        schema=C,
    )
    op.create_index("ix_core_virtual_leg_virtual_box_id", "virtual_leg", ["virtual_box_id"],
                    schema=C)


def downgrade() -> None:
    op.drop_index("ix_core_virtual_leg_virtual_box_id", table_name="virtual_leg", schema=C)
    op.drop_table("virtual_leg", schema=C)
    op.drop_index("uq_virtual_box_name", table_name="virtual_box", schema=C)
    op.drop_index("uq_virtual_box_strategy", table_name="virtual_box", schema=C)
    op.drop_table("virtual_box", schema=C)
