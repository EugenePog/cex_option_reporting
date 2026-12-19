"""Build 37 — incremental bronze → silver and the full / incremental modes, without a database: a
leg merged from its two halves exactly as the full run builds it, the src round trip, when the
incremental run must rebuild in full, the runs it picks, the core fingerprints, and the runner
(fallback to full, modes, the full rebuild after a history collection).

The end-to-end check (incremental after every tick vs full rebuilds, same bronze timeline) is
the harness described in CHANGELOG_2026-12-17_INCREMENTAL_SILVER.md; it needs Postgres.
"""
from __future__ import annotations

from collections import namedtuple
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest

from app.pipelines import bronze_to_silver as b2s
from app.pipelines import runner

T = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
KEY = ("OKX", 1, "P1", T)

Pos = namedtuple("Pos", "id captured_at ingest_id p_pos p_upl p_fee p_idxPx p_avgPx p_ccy")
Cl = namedtuple("Cl", "id captured_at p_direction p_openMaxPos p_closeTotalPos p_openAvgPx "
                      "p_closeAvgPx p_uTime p_type p_realizedPnl p_fee p_ccy")


def pos(i, minute, ing, size="-10", ccy="BTC", upl="0.001"):
    return Pos(i, T + timedelta(minutes=minute), ing, size, upl, "-0.003", "65000", "800", ccy)


def closed(i, direction="short", omp="10", ctp="10", ccy="BTC"):
    return Cl(i, T + timedelta(hours=5), direction, omp, ctp, "800", "300",
              str(int((T + timedelta(hours=4)).timestamp() * 1000)), "2", "0.02", "-0.004", ccy)


def leg_from(rows_pos=(), rows_closed=(), latest="r2"):
    leg = b2s._Leg(key=KEY, inst_id="BTC-USD-261218-65000-C")
    for p in rows_pos:
        b2s._apply_position(leg, p)
    for c in rows_closed:
        b2s._apply_closed(leg, c)
    b2s._merge_leg(leg, {1: latest})
    return leg


# ------------------------------------------------------------------------------ leg halves
def test_open_leg_from_its_latest_row():
    leg = leg_from([pos(1, 0, "r1", upl="0.1"), pos(2, 1, "r2", upl="0.2")])
    assert (leg.status, leg.upl, leg.last_ingest_id, leg.n_snapshots) == ("open", 0.2, "r2", 2)
    assert (leg.side, leg.size, leg.entry_px, leg.ccy) == ("short", 10.0, 800.0, "BTC")
    assert leg_from([pos(1, 0, "r1")], latest="r9").status == "stale"


def test_same_time_higher_bronze_id_wins_and_older_rows_do_not_override():
    # the full run scans in id order with `>=` on captured_at: newest time, then highest id
    a = leg_from([pos(5, 3, "rA", upl="0.5"), pos(6, 3, "rB", upl="0.6")])
    assert (a.upl, a.last_ingest_id) == (0.6, "rB")
    b = leg_from([pos(9, 7, "rN", upl="0.9"), pos(4, 2, "rO", upl="0.4")])   # late, older row
    assert (b.upl, b.last_ingest_id, b.n_snapshots) == (0.9, "rN", 2)


def test_ccy_carried_from_earlier_rows():
    assert leg_from([pos(1, 0, "r1", ccy="BTC"), pos(2, 1, "r2", ccy="")]).ccy == "BTC"


def test_closed_half_wins_and_stays_closed():
    c = leg_from([pos(1, 0, "r1"), pos(2, 1, "r2")], [closed(10)])
    assert (c.status, c.upl, c.exit_px, c.realized_pnl) == ("closed", None, 300.0, 0.02)
    assert c.fee == -0.004 and c.closed_at == T + timedelta(hours=4)
    assert (c.last_seen_at, c.idx_px) == (T + timedelta(minutes=1), 65000.0)  # open-only fields
    # a snapshot row processed after the close (a run processed late) does not reopen the leg
    late = leg_from([pos(1, 0, "r1"), pos(2, 1, "r2")], [closed(10)])
    b2s._apply_position(late, pos(3, 2, "r3"))
    b2s._merge_leg(late, {1: "r3"})
    assert late.status == "closed" and late.upl is None


def test_closed_fall_backs_to_the_open_half():
    # direction / sizes / ccy empty on the positions-history row → the open half's values
    leg = leg_from([pos(1, 0, "r1", size="-7", ccy="ETH")],
                   [closed(10, direction="", omp="0", ctp="", ccy="")])
    assert (leg.side, leg.size, leg.ccy) == ("short", 7.0, "ETH")
    only_closed = leg_from([], [closed(10, direction="", omp="", ctp="")])
    assert (only_closed.side, only_closed.size, only_closed.last_seen_at) == (None, None, None)


def test_src_round_trip():
    leg = leg_from([pos(1, 0, "r1"), pos(2, 1, "r2", upl="nan")], [closed(10)])
    o, c = b2s._halves(__import__("json").loads(b2s._src_json(leg)))
    assert o.at == leg.o.at and o.bid == 2 and o.ing == "r2" and o.size == 10.0
    assert o.upl != o.upl                                  # NaN survives (JSON has no NaN)
    assert c == leg.c
    assert b2s._halves({"o": None, "c": None}) == (None, None)


# ------------------------------------------------------------------------------ decisions
class _S:
    def __init__(self, legs_without_src=False):
        self.flag = legs_without_src

    def execute(self, _stmt):
        class _R:
            def scalar_one(self_inner):
                return self.flag
        return _R()


FPS = {"mapping": "m", "rules": "r", "pins": "p"}


def test_when_the_incremental_run_rebuilds_in_full():
    ok = {"silver_version": b2s.SILVER_VERSION, "fp_mapping": "m"}
    assert b2s._needs_full(_S(), ok, FPS) is None
    assert "no incremental state" in b2s._needs_full(_S(), {}, FPS)
    assert "SILVER_VERSION" in b2s._needs_full(_S(), {**ok, "silver_version": -1}, FPS)
    assert "sub-accounts" in b2s._needs_full(_S(), {**ok, "fp_mapping": "x"}, FPS)
    assert "src" in b2s._needs_full(_S(legs_without_src=True), ok, FPS)


def test_pending_runs_follow_the_in_progress_rule_and_take_late_finishes():
    sql = b2s._PENDING_SQL
    assert "r.status = 'RUNNING'" in sql
    assert f"interval '{b2s.IN_PROGRESS_MAX_MINUTES} minutes'" in sql
    assert "d.ingest_id IS NULL" in sql                                     # never processed
    assert "d.finished_at IS NULL AND r.finished_at IS NOT NULL" in sql     # finished since
    assert "ORDER BY r.started_at" in sql


def test_fingerprints_ignore_display_names_and_cosmetic_box_edits():
    sql = b2s._FP_SQL
    assert "display_name" not in sql
    assert "name = 'unassigned'" in sql and "color" not in sql and "hedged" not in sql
    assert "send_notifications" not in sql
    assert "superseded_at IS NULL AND action = 'pin'" in sql


def test_state_round_trip():
    latest = {1: (T, "r1"), 3: (T + timedelta(minutes=1), "r7")}
    assert b2s._latest_from_json(b2s._latest_to_json(latest)) == latest
    vals = b2s._state_values({"mapping": "m", "rules": "r", "pins": "p"}, latest, "full", {"x": 1})
    assert vals["silver_version"] == b2s.SILVER_VERSION and vals["last_full"]["x"] == 1


# ------------------------------------------------------------------------------ runner
@pytest.fixture
def no_lock(monkeypatch):
    monkeypatch.setattr(runner, "pipeline_lock", nullcontext)


def test_incremental_failure_falls_back_to_full(monkeypatch, no_lock):
    def boom():
        raise RuntimeError("incremental bug")
    monkeypatch.setattr(runner.bronze_to_silver, "run_incremental", boom)
    monkeypatch.setattr(runner.bronze_to_silver, "run", lambda: {"full": (1, 0)})
    assert runner.run_silver("incremental") == {"silver": {"full": (1, 0)}}


def test_modes(monkeypatch, no_lock):
    calls = []
    monkeypatch.setattr(runner.bronze_to_silver, "run_incremental", lambda: calls.append("inc"))
    monkeypatch.setattr(runner.bronze_to_silver, "run", lambda: calls.append("full"))
    monkeypatch.setattr(runner.bronze_to_silver, "source_fingerprint", lambda: ("x",))
    monkeypatch.setattr(runner.silver_to_gold, "run", lambda: calls.append("gold"))
    runner.run_stage("all")                          # default: incremental silver, full gold
    runner.run_stage("all", mode="full")
    runner.run_stage("gold", mode="incremental")     # gold is always the full rebuild
    assert calls == ["inc", "gold", "full", "gold", "gold"]
    with pytest.raises(ValueError):
        runner.run_stage("all", mode="fast")


def test_loop_mode(monkeypatch):
    from config.settings import get_settings
    monkeypatch.setattr(get_settings(), "pipeline_mode", "Full")
    assert runner.loop_mode() == "full"
    assert runner.loop_mode("incremental") == "incremental"
    monkeypatch.setattr(get_settings(), "pipeline_mode", "typo")
    assert runner.loop_mode() == "incremental"        # logged, never stops the pipeline


def test_full_rebuild_after_history(monkeypatch):
    from config.settings import get_settings
    calls = []
    monkeypatch.setattr(runner, "run_stage", lambda stage, mode="incremental", **_k:
                        calls.append((stage, mode)))
    monkeypatch.setattr(get_settings(), "pipeline_full_after_history", True)
    runner.run_full_after_history()
    assert calls == [("all", "full")]
    monkeypatch.setattr(get_settings(), "pipeline_full_after_history", False)
    runner.run_full_after_history()
    assert calls == [("all", "full")]                 # switched off

    def boom(*_a, **_k):
        raise RuntimeError("db down")
    monkeypatch.setattr(runner, "run_stage", boom)
    monkeypatch.setattr(get_settings(), "pipeline_full_after_history", True)
    runner.run_full_after_history()                   # never raises into the collector


def test_history_scheduler_runs_the_full_rebuild_after_collecting(monkeypatch):
    from app.ingestion import scheduler
    order = []
    monkeypatch.setattr(scheduler, "iter_account_collectors", lambda: [])
    monkeypatch.setattr(scheduler, "sync_index_candles", lambda _d: order.append("candles"))
    monkeypatch.setattr(runner, "run_full_after_history", lambda: order.append("full"))
    scheduler._run_history()
    assert order == ["candles", "full"]
