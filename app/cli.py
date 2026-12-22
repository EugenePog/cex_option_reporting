"""Command-line entrypoints (Typer). pm2 and the Makefile call these.

    python -m app.cli init-db            # create tables (dev; prefer `alembic upgrade head`)
    python -m app.cli snapshot [--loop]  # point-in-time data; --loop fires at SNAPSHOT_TIMES_UTC (default hourly)
    python -m app.cli history  [--loop]  # fills/closed/bills; --loop fires at INGEST_TIME_UTC (default hourly)
    python -m app.cli backfill           # collect full available history once (manual)
    python -m app.cli index-candles [--since YYYY-MM-DD]  # BTC-USD 1m index candles (gaps only)
    python -m app.cli import-okx-csv FILE --label L [--subacct S] [--dry-run]  # OKX statement
    python -m app.cli pipeline [--stage silver|gold|all] [--mode incremental|full] [--loop]
    python -m app.cli worker  [--loop] [--dry-run] [--test]  # Telegram alerts: graph ① boxes, equity
"""
from __future__ import annotations

import logging

import typer

from config.logging import setup_logging

app = typer.Typer(help="CEX option reporting — operational commands.")
logger = logging.getLogger(__name__)


@app.command("init-db")
def init_db() -> None:
    """Create schemas + tables from the ORM metadata (dev convenience)."""
    setup_logging()
    from app.db.base import create_all

    create_all()
    typer.echo("Database schemas and tables created.")


@app.command()
def seed(
    env: str = typer.Option(None, help="Environment folder seed/<env> loaded on top of "
                                       "seed/common (default: APP_ENV, else dev)."),
    folder: str = typer.Option("seed", help="Base folder holding common/ and <env>/."),
    table: str = typer.Option(None, help="Load only this table."),
    replace: bool = typer.Option(False, help="Truncate target tables before loading."),
    wipe_links: bool = typer.Option(
        False, help="With --replace: allow deleting the Box builder's manual strategy links."),
) -> None:
    """Load core/settings CSVs (user, cex_account, subaccount, strategy, strategy_rule,
    contract_size, notification_setting) into the DB — seed/common, then seed/<env>.
    build 11: rows are matched on their natural keys (no ids in the CSVs)."""
    setup_logging()
    from app.db.seed_loader import SeedError, SeedReplaceWouldWipeLinks, load_seed
    from config.settings import get_settings

    env = env or get_settings().app_env or "dev"
    typer.echo(f"Seeding environment '{env}' (seed/common + seed/{env})")
    try:
        counts = load_seed(folder=folder, only=table, replace=replace, wipe_links=wipe_links,
                           env=env)
    except (SeedReplaceWouldWipeLinks, SeedError, FileNotFoundError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    if not counts:
        typer.echo("No seed CSVs found.")
    for t, c in counts.items():
        typer.echo(f"core.{t}: {c['rows']} rows ({c['new']} new, {c['updated']} updated)"
                   f" — {', '.join(c['files'])}")


@app.command()
def snapshot(
    loop: bool = typer.Option(False, help="Run the snapshot scheduler (SNAPSHOT_TIMES_UTC)."),
    label: str = typer.Option(None, help="Only this account label (default: all accounts)."),
) -> None:
    """Collect point-in-time data (balance/positions/margin/greeks) into bronze.

    Runs once for EVERY account in core.cex_account (or just --label). --loop runs the
    scheduler that fires at each SNAPSHOT_TIMES_UTC time (default every hour), over all accounts.
    """
    setup_logging()
    if loop:
        from app.ingestion.scheduler import run_snapshot_scheduler

        run_snapshot_scheduler()
    else:
        from app.ingestion.collector import iter_account_collectors

        collectors = iter_account_collectors(only_label=label)
        if not collectors:
            typer.echo(
                "No CEX accounts to collect. "
                "Seed core.cex_account and set per-label creds in .env."
            )
            raise typer.Exit(1)
        for c in collectors:
            ingest_id = c.collect_snapshot()
            typer.echo(f"[{c.writer.account_label}] snapshot complete. ingest_id={ingest_id}")
        _sync_candles()


@app.command()
def history(
    loop: bool = typer.Option(False, help="Run the history scheduler (INGEST_TIME_UTC, default hourly)."),
    label: str = typer.Option(None, help="Only this account label (default: all accounts)."),
) -> None:
    """Collect history (fills/closed-positions/bills) over a limited window into bronze.

    Runs once for EVERY account in core.cex_account (or just --label). --loop runs the
    scheduler that fires at each INGEST_TIME_UTC time (default every hour), also over all
    accounts.
    """
    setup_logging()
    if loop:
        from app.ingestion.scheduler import run_history_scheduler

        run_history_scheduler()
    else:
        from app.ingestion.collector import iter_account_collectors

        collectors = iter_account_collectors(only_label=label)
        if not collectors:
            typer.echo(
                "No CEX accounts to collect. "
                "Seed core.cex_account and set per-label creds in .env."
            )
            raise typer.Exit(1)
        for c in collectors:
            ingest_id = c.collect_history()
            typer.echo(f"[{c.writer.account_label}] history complete. ingest_id={ingest_id}")
        _sync_candles()
        # build 37: like the scheduled run — a full rebuild of silver and gold afterwards
        from app.pipelines.runner import run_full_after_history

        run_full_after_history()


def _sync_candles() -> None:
    """Top up the index candles after a one-shot snapshot / history run (like the loops)."""
    from app.ingestion.index_candles import sync_index_candles
    from config.settings import get_settings

    n = sync_index_candles(get_settings().ingest_daily_lookback_days)
    typer.echo(f"[market] index candles: {n} new")


@app.command("set-password")
def set_password(email: str = typer.Argument(...),
                 password: str = typer.Option(..., prompt=True, hide_input=True,
                                              confirmation_prompt=True)) -> None:
    """Set (or reset) a portal user's login password."""
    setup_logging()
    from sqlalchemy import select

    from app.db.base import session_scope
    from app.db.models_core import CoreUser
    from app.web.security import hash_password

    with session_scope() as s:
        user = s.execute(select(CoreUser).where(CoreUser.email == email)).scalar_one_or_none()
        if user is None:
            raise typer.BadParameter(f"No user with email {email!r} (seed core first).")
        user.password_hash = hash_password(password)
    typer.echo(f"Password set for {email}.")


@app.command()
def backfill(
    label: str = typer.Option(None, help="Only this account label (default: all accounts)."),
    candles: bool = typer.Option(True, help="Also backfill the index candles (after positions)."),
) -> None:
    """Collect the full available history depth from the exchange (manual, one-off).

    Runs for EVERY account in core.cex_account unless --label narrows it to one. Then, with all
    positions loaded, fills BTC-USD 1-minute index candles from the day of the earliest open or
    closed position in bronze (any account) up to now — missing minutes only.
    """
    setup_logging()
    from app.ingestion.collector import iter_account_collectors

    collectors = iter_account_collectors(only_label=label)
    if not collectors:
        typer.echo(
            "No CEX accounts to backfill. "
            "Seed core.cex_account and set per-label creds in .env."
        )
        raise typer.Exit(1)
    for c in collectors:
        ingest_id = c.backfill()
        typer.echo(f"[{c.writer.account_label}] backfill complete. ingest_id={ingest_id}")
    if candles:
        _backfill_candles(None)


def _backfill_candles(since) -> None:
    from app.ingestion.index_candles import make_index_candle_collector

    collector = make_index_candle_collector()
    if collector is None:
        typer.echo("[market] index candles disabled (INDEX_CANDLE_INST_IDS is empty).")
        return
    try:
        results = collector.backfill(since)
    except Exception as e:  # noqa: BLE001 - account data is already committed
        typer.echo(f"[market] index candle backfill FAILED: {e}", err=True)
        raise typer.Exit(1) from e
    if not results:
        typer.echo("[market] index candles: no positions in bronze yet — nothing to backfill.")
    for r in results:
        typer.echo(f"[market] index candles {r.inst_id} 1m: {r.written} new "
                   f"({r.start:%Y-%m-%d %H:%M} → {r.end:%Y-%m-%d %H:%M} UTC, "
                   f"{r.gaps} gap(s) filled)")


@app.command("index-candles")
def index_candles(
    since: str = typer.Option(None, help="Start date YYYY-MM-DD (UTC). Default: the day of the "
                                         "earliest open or closed position in bronze."),
) -> None:
    """Backfill index candles (INDEX_CANDLE_INST_IDS, default BTC-USD, 1m) — missing minutes only.

    The same step `backfill` runs after loading positions; use it to re-run or extend candles
    without re-collecting account history.
    """
    setup_logging()
    from datetime import datetime, timezone

    start = None
    if since:
        d = datetime.strptime(since, "%Y-%m-%d")
        start = d.replace(tzinfo=timezone.utc)
    _backfill_candles(start)


@app.command("import-okx-csv")
def import_okx_csv(
    file: str = typer.Argument(..., help="OKX statement CSV (Assets → Bills → export)."),
    label: str = typer.Option(..., "--label", help="Account label (core.cex_account.label)."),
    subacct: str = typer.Option("", "--subacct", help="Sub-account name (core.subaccount."
                                                       "subacct_name); empty = the main one."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report only; write nothing."),
    min_age_days: int = typer.Option(90, "--min-age-days",
                                     help="Load only positions closed at least this many days "
                                          "ago (OKX keeps newer ones in its API)."),
    force_account: bool = typer.Option(False, "--force-account",
                                       help="Load even if the file's bills are in bronze under "
                                            "another account."),
    no_pipeline: bool = typer.Option(False, "--no-pipeline",
                                     help="Don't run the full silver + gold rebuild afterwards."),
) -> None:
    """Load option positions from an OKX statement CSV into bronze — never a duplicate.

    Only option trades and expiries are used (every other row is skipped). Positions are rebuilt
    per instrument; a position is loaded only when it is complete and closed, closed at least
    --min-age-days ago, not imported before, and unknown to the API (no overlapping API position,
    position snapshot or fill). See app/ingestion/okx_csv.py. After a real load, silver and gold
    are rebuilt in full (as after a history collection).
    """
    setup_logging()
    from app.ingestion.okx_csv import StatementError
    from app.ingestion.okx_csv_import import CsvImportError, format_report, run_import

    try:
        rep = run_import(file, label=label, subacct=subacct, dry_run=dry_run,
                         min_age_days=min_age_days, force_account=force_account)
    except (StatementError, CsvImportError, FileNotFoundError) as e:
        typer.echo(f"import stopped: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(format_report(rep))
    if rep.stopped:
        raise typer.Exit(1)
    if rep.ingest_id and sum(rep.written.values()) and not no_pipeline:
        # like a history collection: rebuild silver and gold in full (PIPELINE_FULL_AFTER_HISTORY)
        from app.pipelines.runner import run_full_after_history

        run_full_after_history()


@app.command()
def pipeline(
    stage: str = typer.Option("all", help="Which stage to run: silver | gold | all."),
    loop: bool = typer.Option(False, help="Run continuously on a schedule."),
    mode: str = typer.Option(None, help="incremental (only new bronze ingest runs) | full "
                                        "(every bronze row). Default: incremental; with --loop, "
                                        "PIPELINE_MODE."),
) -> None:
    """Run transforms. bronze->silver and silver->gold can run separately via --stage.

        python -m app.cli pipeline --stage silver
        python -m app.cli pipeline --stage gold
        python -m app.cli pipeline                 # both (silver then gold), incremental
        python -m app.cli pipeline --mode full     # both, silver rebuilt from all of bronze

    build 37: incremental silver reads only the bronze ingest runs it has not processed yet (and
    rebuilds in full by itself when it must); gold is always rebuilt in full.
    """
    setup_logging()
    from app.pipelines import runner

    if stage not in ("silver", "gold", "all"):
        raise typer.BadParameter("stage must be silver | gold | all")
    if mode is not None and mode.strip().lower() not in runner.MODES:
        raise typer.BadParameter("mode must be incremental | full")

    if loop:
        runner.run_loop(stage=stage, mode=mode)
    else:
        results = runner.run_stage(stage, (mode or runner.INCREMENTAL).strip().lower())
        for st, tables in results.items():
            for table, val in tables.items():
                # silver returns (written, skipped); gold returns an int count
                if isinstance(val, tuple):
                    typer.echo(f"{st}.{table}: {val[0]} written, {val[1]} skipped")
                else:
                    typer.echo(f"{st}.{table}: {val} rows")


@app.command()
def worker(
    loop: bool = typer.Option(False, help="Check every ALERTS_INTERVAL_SECONDS (pm2 `worker`)."),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Print what would be sent now; send nothing, store nothing."),
    test: bool = typer.Option(False, "--test", help="Send one test message to the Telegram chat."),
) -> None:
    """Telegram alerts: graph ① boxes, no fresh price, sub-account equity.

    What to watch is in core.notification_setting, edited in the admin Settings tab; each code has
    its own threshold, on/off and critical flag:
      a–f  boxes of Dashboard graph ① (per asset): top / bottom strike reached or near (X / Y %
           from the strike), last expiry reached or near (N days before it) — only boxes with at
           least one open leg and alerts switched on;
      g–h  no fresh price for X minutes (per exchange × asset) — the box alerts can't check;
      i–j  an active sub-account's equity in USD (graph ②) below X USD.
    Each fires once per crossing / outage (a repeat waits at least ALERTS_REARM_MINUTES).
    Telegram: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.
    """
    setup_logging()
    from app.worker import alerts, notifier

    if test:
        if not notifier.is_configured():
            typer.echo("Telegram is not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID "
                       "in .env.", err=True)
            raise typer.Exit(1)
        ok = alerts.send_setup_message()
        typer.echo("Test message sent." if ok else "Test message FAILED — see the log above.")
        raise typer.Exit(0 if ok else 1)
    if loop:
        alerts.run_loop()
        return
    res = alerts.run_once(dry_run=dry_run)
    if res.skipped:
        typer.echo(f"[alerts] nothing checked: {res.skipped}")
        return
    typer.echo(f"[alerts] {res.alive} alive box(es) of {res.boxes} checked")
    if dry_run:
        typer.echo(f"[alerts] dry run — {len(res.dry_run)} message(s) would be sent:")
        for m in res.dry_run:
            typer.echo("\n" + m)
    else:
        typer.echo(f"[alerts] {len(res.sent)} sent, {len(res.failed)} failed")


if __name__ == "__main__":
    app()
