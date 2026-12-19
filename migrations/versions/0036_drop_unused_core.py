"""Drop two core tables that no code ever used (build 39)

  core
    * instrument          (0004) — planned as a shared instrument list filled by the silver
                          pipeline; never written: silver parses inst_id on every row
                          (app/domain/instruments.py), contract sizes live in core.contract_size.
    * pipeline_watermark  (0004) — planned as the incremental pipelines' watermark; never written:
                          incremental silver (build 37) keeps its state in silver.pipeline_state /
                          silver.ingest_run_done, gold is a full rebuild.

Both are expected to be empty; a row count is printed if they are not. Downgrade recreates them as
0004 did (empty).

Revision ID: 0036_drop_unused_core
Revises: 0035_incremental_silver
Create Date: 2026-12-17
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036_drop_unused_core"
down_revision: str | None = "0035_incremental_silver"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

C = "core"
TABLES = ("instrument", "pipeline_watermark")


def upgrade() -> None:
    if not op.get_context().as_sql:                  # offline (--sql) runs can't count rows
        conn = op.get_bind()
        for t in TABLES:
            exists = conn.execute(sa.text("SELECT to_regclass(:t) IS NOT NULL"),
                                  {"t": f"{C}.{t}"}).scalar()
            if exists:
                n = conn.execute(sa.text(f"SELECT count(*) FROM {C}.{t}")).scalar()
                if n:
                    print(f"0036: dropping {C}.{t} with {n} row(s) — no code read or wrote them")
    for t in TABLES:
        op.execute(f"DROP TABLE IF EXISTS {C}.{t}")


def downgrade() -> None:
    op.create_table(
        "instrument",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("cex_code", sa.String(16)),
        sa.Column("inst_id", sa.String(64)),
        sa.Column("underlying", sa.String(32), nullable=True),
        sa.Column("opt_type", sa.String(2), nullable=True),
        sa.Column("strike", sa.Numeric(), nullable=True),
        sa.Column("expiry", sa.Date(), nullable=True),
        sa.Column("contract_ccy", sa.String(16), nullable=True),
        sa.Column("tick_size", sa.Numeric(), nullable=True),
        sa.UniqueConstraint("cex_code", "inst_id", name="uq_instrument_cex_inst"),
        schema=C,
    )
    op.create_table(
        "pipeline_watermark",
        sa.Column("stage", sa.String(16), primary_key=True),
        sa.Column("cex_code", sa.String(16), primary_key=True),
        sa.Column("last_processed_ts", sa.DateTime(timezone=True), nullable=True),
        schema=C,
    )
