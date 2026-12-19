"""incremental silver: ingest_run_done, pipeline_state, position_leg.last_ingest_id / src

build 37. The bronze -> silver loop processes only the bronze ingest runs it has not processed yet
(app/pipelines/bronze_to_silver.run_incremental); a full rebuild (`--mode full`, and after every
history collection) still re-reads everything and resets this bookkeeping.

  silver
    * ingest_run_done (NEW): one row per processed bronze.ingest_run — finished_at as seen when
      processed (NULL = it was still RUNNING but older than 10 min), processed_at, mode
      (full | incremental), skipped (rows of unresolved sub-accounts).
    * pipeline_state (NEW): key → JSON value — silver version, core fingerprints, newest snapshot
      run per sub-account, last full / incremental run.
    * position_leg: + last_ingest_id (the snapshot run of the leg's latest position row) and
      + src (JSONB: the two halves the leg is merged from). Both NULL until the next pipeline run;
      the first run after this migration is a full rebuild (no state yet) and fills them.

No data is changed; downgrade drops the two tables and the two columns.

Revision ID: 0035_incremental_silver
Revises: 0034_equity_alerts
Create Date: 2026-12-17
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0035_incremental_silver"
down_revision: str | None = "0034_equity_alerts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "silver"


def upgrade() -> None:
    op.add_column("position_leg", sa.Column("last_ingest_id", sa.String(36), nullable=True),
                  schema=S)
    op.add_column("position_leg", sa.Column("src", postgresql.JSONB(), nullable=True), schema=S)
    op.create_table(
        "ingest_run_done",
        sa.Column("ingest_id", sa.String(36), primary_key=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
        schema=S,
    )
    op.create_table(
        "pipeline_state",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", postgresql.JSONB(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        schema=S,
    )


def downgrade() -> None:
    op.drop_table("pipeline_state", schema=S)
    op.drop_table("ingest_run_done", schema=S)
    op.drop_column("position_leg", "src", schema=S)
    op.drop_column("position_leg", "last_ingest_id", schema=S)
