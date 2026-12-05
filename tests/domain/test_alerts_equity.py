"""Build 35 — equity notifications i / j: a sub-account's equity in USD (graph ② equity curve)
below a threshold. One 'USD' setting per code, checked per sub-account, once per crossing."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.db.models_core import NOTIFICATION_CODES
from app.domain.alerts import (
    CODE_INFO,
    EQUITY_CODES,
    EQUITY_SCOPE,
    AccountEquity,
    Setting,
    evaluate_equity,
    format_equity,
    threshold_range,
)

T0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
REARM = timedelta(minutes=60)
WARN = Setting(EQUITY_SCOPE, "equity_warning", threshold=200000, enabled=True, critical=False)
CRIT = Setting(EQUITY_SCOPE, "equity_critical", threshold=50000, enabled=True, critical=True)


def settings(warn=WARN, crit=CRIT):
    return {(s.asset, s.code): s for s in (warn, crit) if s is not None}


def eq(v, sub=7, at=T0, name="OKX_K · Straddle sell"):
    return AccountEquity(sub, name, "OKX", v, at)


class Chat:
    """Runs checks like the worker: every message accepted, states stored."""

    def __init__(self, sets=None):
        self.sets = settings() if sets is None else sets
        self.states: dict = {}
        self.sent: list[str] = []

    def check(self, now, *accounts):
        ev = evaluate_equity(list(accounts), self.sets, self.states, now, REARM)
        self.states.update(ev.updates)
        for m in ev.messages:
            self.states[m.state_key] = m.new_state
            self.sent.append(m.message)
        return [(m.equity.subaccount_id, m.setting.code) for m in ev.messages]


def test_codes_and_defaults():
    assert NOTIFICATION_CODES[-2:] == EQUITY_CODES
    assert CODE_INFO["equity_warning"]["default"] == 200000
    assert CODE_INFO["equity_critical"]["default"] == 50000
    assert CODE_INFO["equity_critical"]["critical"] and not CODE_INFO["equity_warning"]["critical"]
    assert {CODE_INFO[c]["letter"] for c in EQUITY_CODES} == {"i", "j"}
    assert all(CODE_INFO[c]["unit"] == "USD" and CODE_INFO[c]["scope"] == "account"
               for c in EQUITY_CODES)
    assert threshold_range("equity_warning") == (0, 1_000_000_000)


def test_above_both_thresholds_sends_nothing():
    c = Chat()
    for h in range(5):
        assert c.check(T0 + timedelta(hours=h), eq(250000)) == []
    assert c.sent == [] and c.states == {}


def test_warning_once_then_critical_once_on_the_way_down():
    c = Chat()
    path = [250000, 199999, 150000, 120000, 49999.5, 30000, 20000]
    got = [c.check(T0 + timedelta(hours=i), eq(v)) for i, v in enumerate(path)]
    assert got == [[], [(7, "equity_warning")], [], [], [(7, "equity_critical")], [], []]


def test_exactly_at_the_threshold_is_not_below():
    assert Chat().check(T0, eq(200000)) == []
    assert Chat().check(T0, eq(50000)) == [(7, "equity_warning")]


def test_critical_covers_warning_when_both_are_due_at_once():
    c = Chat()
    assert c.check(T0, eq(40000)) == [(7, "equity_critical")]
    assert c.states[(7, "equity_warning")].armed is False          # done, no message
    # up to 100 000 (between): j re-arms, i stays done — no message on the way up
    assert c.check(T0 + timedelta(hours=1), eq(100000)) == []
    assert c.states[(7, "equity_critical")].armed is True
    assert c.check(T0 + timedelta(hours=2), eq(45000)) == [(7, "equity_critical")]


def test_back_above_rearms_then_a_new_crossing_sends_again_after_the_pause():
    c = Chat()
    assert c.check(T0, eq(190000)) == [(7, "equity_warning")]
    assert c.check(T0 + timedelta(minutes=10), eq(210000)) == []   # back above → re-armed
    assert c.states[(7, "equity_warning")].armed is True
    # below again within the re-arm pause: waits …
    assert c.check(T0 + timedelta(minutes=20), eq(195000)) == []
    assert c.check(T0 + timedelta(minutes=59), eq(195000)) == []
    # … and goes out once the pause has passed
    assert c.check(T0 + timedelta(minutes=60), eq(195000)) == [(7, "equity_warning")]
    assert c.check(T0 + timedelta(hours=3), eq(195000)) == []


def test_each_subaccount_on_its_own():
    c = Chat()
    a, b = eq(300000, sub=7), eq(150000, sub=8, name="OKX_E · main")
    assert c.check(T0, a, b) == [(8, "equity_warning")]
    assert c.check(T0 + timedelta(hours=1), eq(150000, sub=7), b) == [(7, "equity_warning")]


def test_switched_off_codes():
    c = Chat(settings(crit=None))                       # no j row: i is sent even far below
    assert c.check(T0, eq(10000)) == [(7, "equity_warning")]
    off = Setting(EQUITY_SCOPE, "equity_critical", threshold=50000, enabled=False, critical=True)
    c = Chat(settings(crit=off))
    assert c.check(T0, eq(10000)) == [(7, "equity_warning")]
    assert Chat({}).check(T0, eq(10)) == []
    # a box asset's rows don't count: the equity codes are read under 'USD' only
    btc = Setting("BTC-USD", "equity_warning", threshold=200000)
    assert Chat({("BTC-USD", "equity_warning"): btc}).check(T0, eq(10)) == []


def test_message():
    m = format_equity(eq(43210.4, at=T0 - timedelta(minutes=35)), CRIT, T0)
    lines = m.split("\n")
    assert lines[0] == "🔴 <b>CRITICAL · Equity below 50,000 USD</b>"
    assert lines[1] == "<b>OKX_K · Straddle sell</b> · OKX"
    assert lines[2] == "Equity 43,210 USD &lt; 50,000 USD (graph ② equity curve)"
    assert lines[3] == "Balance snapshot 2026-12-05 09:25 UTC (35 min ago)"
    assert lines[4] == "2026-12-05 10:00 UTC · #equity_critical"
    w = format_equity(eq(180000), WARN, T0)
    assert w.startswith("🟡 <b>Equity below 200,000 USD</b>")
