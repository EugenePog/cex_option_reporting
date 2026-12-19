"""Pipeline orchestration entrypoints (bronze -> silver -> gold), runnable per stage.

Every stage run takes a Postgres advisory lock, so the pm2 pipeline loop, an on-demand recompute
(e.g. after a Box builder Apply in the web app) and the full rebuild after a history collection
never run concurrently — the second caller simply waits for the first to finish.

Build 37 — two modes:
  * incremental: bronze -> silver processes only the bronze ingest runs it has not processed yet
    (bronze_to_silver.run_incremental; it rebuilds in full by itself when it can't vouch for its
    state). If it raises, silver is rebuilt in full in the same call, so a bug in the incremental
    path costs time, never data. The pm2 loop (PIPELINE_MODE, default incremental), the Box
    builder recompute and a manual `pipeline` run use it.
  * full: every bronze row is read again (bronze_to_silver.run). `pipeline --mode full`, and
    after every history collection (run_full_after_history, PIPELINE_FULL_AFTER_HISTORY).
  silver -> gold is a full rebuild in both modes (fast since build 36; incremental gold is the
  next step of the performance plan).
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text

from app.pipelines import bronze_to_silver, silver_to_gold

logger = logging.getLogger(__name__)

# Arbitrary app-wide key for pg_advisory_lock (int64); one pipeline run at a time.
PIPELINE_LOCK_KEY = 0x0CE0_B0C5

INCREMENTAL, FULL = "incremental", "full"
MODES = (INCREMENTAL, FULL)


@contextmanager
def pipeline_lock() -> Iterator[None]:
    """Session-level Postgres advisory lock held for the duration of a pipeline run."""
    from app.db.base import engine

    with engine.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": PIPELINE_LOCK_KEY})
        try:
            yield
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": PIPELINE_LOCK_KEY})
            conn.commit()


def _check_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"unknown pipeline mode {mode!r} (expected incremental|full)")
    return mode


# Fingerprint of the bronze + core rows the last FULL silver run of THIS process was built from
# (bronze_to_silver.source_fingerprint). Only the pm2 loop in full mode uses it to skip unchanged
# runs; the incremental mode skips by itself (no new ingest run, no core change).
_last_silver_source: tuple | None = None


def run_silver(mode: str = INCREMENTAL, skip_unchanged: bool = False) -> dict:
    """bronze -> silver. Full mode with `skip_unchanged`: nothing is done when no bronze row was
    added and no core row silver depends on changed since this process's last silver run
    (build 15)."""
    global _last_silver_source
    if _check_mode(mode) == INCREMENTAL:
        try:
            return {"silver": bronze_to_silver.run_incremental()}
        except Exception:  # noqa: BLE001 - the full rebuild below is the fallback
            logger.exception("silver: the incremental run failed — rebuilding silver in full "
                             "instead (nothing of the failed run was written)")
            _last_silver_source = None
            return {"silver": bronze_to_silver.run()}
    source = bronze_to_silver.source_fingerprint()
    if skip_unchanged and source == _last_silver_source:
        logger.info("silver: skipped — no new bronze rows and no core changes since the last run")
        return {"silver": {}}
    result = {"silver": bronze_to_silver.run()}
    _last_silver_source = source
    return result


def run_gold(mode: str = INCREMENTAL) -> dict:
    """silver -> gold: always the full rebuild (no incremental gold yet), whatever the mode."""
    _check_mode(mode)
    return {"gold": silver_to_gold.run()}


def run_all(mode: str = INCREMENTAL, skip_unchanged: bool = False) -> dict:
    return {**run_silver(mode, skip_unchanged), **run_gold(mode)}


def run_stage(stage: str, mode: str = INCREMENTAL, skip_unchanged: bool = False) -> dict:
    """stage ∈ {'silver', 'gold', 'all'}, mode ∈ {'incremental', 'full'}. Serialized across
    processes via pipeline_lock(). `skip_unchanged` (the pm2 loop in full mode): skip the silver
    step when its sources did not change."""
    _check_mode(mode)
    runners = {"silver": lambda: run_silver(mode, skip_unchanged), "gold": lambda: run_gold(mode),
               "all": lambda: run_all(mode, skip_unchanged)}
    if stage not in runners:
        raise ValueError(f"unknown stage {stage!r} (expected silver|gold|all)")
    with pipeline_lock():
        logger.info("pipeline: stage=%s mode=%s", stage, mode)
        return runners[stage]()


def run_full_after_history() -> None:
    """build 37: after a history collection (fills / closed positions / bills), rebuild silver and
    gold in full — the daily (INGEST_TIME_UTC) reconciliation of the incremental loop: everything
    is read again, so nothing the incremental runs could have missed survives it. Off with
    PIPELINE_FULL_AFTER_HISTORY=false. Never raises: the collector keeps running, and the
    pipeline loop goes on incrementally."""
    from config.settings import get_settings

    if not get_settings().pipeline_full_after_history:
        logger.info("history collected — full rebuild switched off (PIPELINE_FULL_AFTER_HISTORY)")
        return
    logger.info("history collected — full rebuild of silver and gold")
    try:
        run_stage("all", mode=FULL)
    except Exception:  # noqa: BLE001 - never crash the history collector
        logger.exception("the full rebuild after the history collection failed; the pipeline "
                         "loop continues incrementally")


def loop_mode(configured: str | None = None) -> str:
    """The pm2 loop's mode: `configured` (CLI) or PIPELINE_MODE; an unknown value is logged and
    replaced by incremental rather than stopping the pipeline."""
    from config.settings import get_settings

    mode = (configured or get_settings().pipeline_mode or INCREMENTAL).strip().lower()
    if mode not in MODES:
        logger.error("PIPELINE_MODE=%r is not incremental|full — using incremental", mode)
        return INCREMENTAL
    return mode


def run_loop(stage: str = "all", mode: str | None = None) -> None:
    """Run the given stage on a schedule (interval from settings), keeping the process alive."""
    from apscheduler.schedulers.blocking import BlockingScheduler

    from config.settings import get_settings

    interval = get_settings().pipeline_interval_seconds
    mode = loop_mode(mode)
    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(lambda: run_stage(stage, mode, skip_unchanged=True), "interval",
                      seconds=interval, id="pipeline", max_instances=1, coalesce=True)
    logger.info("pipeline scheduler started — stage=%s mode=%s every %d seconds", stage, mode,
                interval)
    run_stage(stage, mode, skip_unchanged=True)  # run immediately
    scheduler.start()
