"""build 35 — the worker sends the equity notifications (i / j) and stores their state only when
Telegram accepted the message (DB reads / writes stubbed: the real ones need PostgreSQL)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

import app.worker.alerts as w
from app.domain.alerts import EQUITY_SCOPE, AccountEquity, Setting

T0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def _stub(monkeypatch, settings, accounts, states=None):
    saved: dict = {"box": {}, "feed": {}, "acct": {}}

    @contextmanager
    def lock():
        yield True

    @contextmanager
    def scope():
        yield object()

    monkeypatch.setattr(w, "alerts_lock", lock)
    monkeypatch.setattr(w, "session_scope", scope)
    monkeypatch.setattr(w, "load_settings", lambda s: settings)
    monkeypatch.setattr(w, "load_boxes", lambda *a: [])
    monkeypatch.setattr(w, "load_equity", lambda s: accounts)
    monkeypatch.setattr(w, "load_account_states", lambda s, a: dict(states or {}))
    monkeypatch.setattr(w, "save_states", lambda s, st, now: saved["box"].update(st))
    monkeypatch.setattr(w, "save_feed_states", lambda s, st, now: saved["feed"].update(st))
    monkeypatch.setattr(w, "save_account_states", lambda s, st, now: saved["acct"].update(st))
    return saved


SETS = {(EQUITY_SCOPE, "equity_warning"): Setting(EQUITY_SCOPE, "equity_warning", 200000),
        (EQUITY_SCOPE, "equity_critical"): Setting(EQUITY_SCOPE, "equity_critical", 50000,
                                                   critical=True)}
ACCTS = [AccountEquity(7, "OKX_K · Straddle sell", "OKX", 150000.0, T0),
         AccountEquity(8, "OKX_E · main", "OKX", 30000.0, T0)]


def test_sent_and_stored(monkeypatch):
    saved = _stub(monkeypatch, SETS, ACCTS)
    res = w.run_once(now=T0, fetch=None, send_many=lambda msgs: [True] * len(msgs))
    assert len(res.sent) == 2 and res.failed == []
    assert "#equity_warning" in res.sent[0] and "OKX_K · Straddle sell" in res.sent[0]
    assert "CRITICAL · Equity below 50,000 USD" in res.sent[1]
    acct = saved["acct"]
    w7, w8 = acct[(7, "equity_warning")], acct[(8, "equity_warning")]
    assert w7.armed is False and w7.last_value == 150000
    assert acct[(8, "equity_critical")].armed is False
    assert w8.armed is False and w8.last_sent_at is None            # j covers i: done, not sent


def test_refused_message_is_not_stored(monkeypatch):
    saved = _stub(monkeypatch, SETS, ACCTS[:1])
    res = w.run_once(now=T0, fetch=None, send_many=lambda msgs: [False] * len(msgs))
    assert res.sent == [] and len(res.failed) == 1
    assert saved["acct"] == {}


def test_only_equity_on_still_checks(monkeypatch):
    _stub(monkeypatch, SETS, ACCTS[:1])
    res = w.run_once(now=T0, dry_run=True, fetch=None)
    assert res.skipped is None and len(res.dry_run) == 1


def test_equity_switched_off_is_not_read(monkeypatch):
    off = {k: Setting(v.asset, v.code, v.threshold, enabled=False) for k, v in SETS.items()}
    _stub(monkeypatch, off, ACCTS)
    res = w.run_once(now=T0, dry_run=True, fetch=None)
    assert res.skipped == "no notification is switched on"
