"""build 35 — Settings → Telegram notifications: the equity codes i / j are one 'USD' row each (no
asset); the worker reads the newest graph ② equity point of every active sub-account."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.web.admin.settings as st
from app.db.models_core import AuditLog, CexAccount, CoreUser, NotificationSetting, Subaccount
from app.db.models_gold import BalanceTimeseries
from app.web.deps import CurrentUser, require_admin
from app.web.main import app as web
from app.worker.alerts import load_equity

BASE = "/api/admin/settings/notifications"
T0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def _engine():
    eng = create_engine("sqlite://", poolclass=StaticPool,
                        connect_args={"check_same_thread": False},
                        execution_options={"schema_translate_map": {"core": None, "gold": None}})
    for m in (CoreUser, CexAccount, Subaccount, AuditLog, NotificationSetting, BalanceTimeseries):
        m.__table__.create(eng)
    return eng


@pytest.fixture()
def client(monkeypatch):
    S = sessionmaker(_engine(), expire_on_commit=False)
    monkeypatch.setattr(st, "SessionLocal", S)
    monkeypatch.setattr(st, "_assets", lambda s: ["BTC-USD"])
    admin = CurrentUser(id=1, email="a@x.io", role="admin")
    web.dependency_overrides[require_admin] = lambda: admin
    yield TestClient(web), S
    web.dependency_overrides.pop(require_admin, None)


def test_list_offers_the_equity_codes(client):
    c, _ = client
    d = c.get(BASE).json()
    assert d["equity_asset"] == "USD"
    codes = {x["code"]: x for x in d["codes"]}
    assert codes["equity_warning"]["unit"] == "USD" and codes["equity_warning"]["default"] == 200000
    assert codes["equity_critical"]["scope"] == "account" and codes["equity_critical"]["critical"]
    assert "scope" not in codes["top_strike"]


def test_equity_rows_are_always_usd(client):
    c, S = client
    r = c.post(BASE, json={"asset": "BTC-USD", "code": "equity_warning", "threshold": 200000})
    assert r.status_code == 201 and r.json()["asset"] == "USD" and r.json()["threshold"] == 200000
    r = c.post(BASE, json={"asset": "", "code": "equity_critical", "threshold": 50000,
                           "is_critical": True})
    assert r.status_code == 201 and r.json()["asset"] == "USD"
    # one row per code
    r = c.post(BASE, json={"asset": "USD", "code": "equity_warning", "threshold": 1})
    assert r.status_code == 409
    # USD is not an asset for the box codes
    r = c.post(BASE, json={"asset": "USD", "code": "top_strike", "threshold": 0})
    assert r.status_code == 422 and "equity" in r.json()["detail"]
    with S() as s:
        assert sorted((n.asset, n.code) for n in s.execute(select(NotificationSetting)).scalars()) \
            == [("USD", "equity_critical"), ("USD", "equity_warning")]


def test_equity_threshold_range(client):
    c, _ = client
    r = c.post(BASE, json={"asset": "USD", "code": "equity_warning", "threshold": -1})
    assert r.status_code == 422 and "between 0 and 1,000,000,000 (USD)" in r.json()["detail"]
    assert c.post(BASE, json={"asset": "USD", "code": "equity_warning",
                              "threshold": 2_000_000_000}).status_code == 422
    assert c.post(BASE, json={"asset": "USD", "code": "equity_warning",
                              "threshold": 1_000_000_000}).status_code == 201


def test_switching_a_row_between_box_and_equity_codes(client):
    c, _ = client
    rid = c.post(BASE, json={"asset": "BTC-USD", "code": "top_strike"}).json()["id"]
    r = c.put(f"{BASE}/{rid}", json={"asset": "BTC-USD", "code": "equity_critical",
                                     "threshold": 50000})
    assert r.status_code == 200 and r.json()["asset"] == "USD"
    r = c.put(f"{BASE}/{rid}", json={"asset": "USD", "code": "top_strike", "threshold": 0})
    assert r.status_code == 422                         # a box code needs a real asset
    r = c.put(f"{BASE}/{rid}", json={"asset": "BTC-USD", "code": "top_strike", "threshold": 0})
    assert r.status_code == 200 and r.json()["asset"] == "BTC-USD"


def test_load_equity_newest_point_of_active_subaccounts():
    S = sessionmaker(_engine(), expire_on_commit=False)
    with S() as s, s.begin():
        s.add(CoreUser(id=1, email="a@x.io", role="admin"))
        s.add(CexAccount(id=1, user_id=1, cex_code="OKX", label="OKX_K"))
        s.add_all([Subaccount(id=3, cex_account_id=1, cex_code="OKX", subacct_name="",
                              display_name="Straddle sell"),
                   Subaccount(id=4, cex_account_id=1, cex_code="OKX", subacct_name="box"),
                   Subaccount(id=5, cex_account_id=1, cex_code="OKX", subacct_name="old",
                              is_active=False)])
        n = 0
        for sub, pts in {3: [(-2, 260000), (-1, 240000), (0, 190000)],
                         4: [(-1, 80000), (0, None)],    # newest has no value → the one before
                         5: [(0, 10)]}.items():         # inactive → not checked
            for h, v in pts:
                n += 1
                s.add(BalanceTimeseries(id=n, subaccount_id=sub,
                                        captured_at=T0 + timedelta(hours=h), equity_usd=v))
    with S() as s:
        got = load_equity(s)
    assert [(a.subaccount_id, a.account, a.equity_usd, a.at) for a in got] == [
        (3, "OKX_K · Straddle sell", 190000.0, T0),
        (4, "OKX_K · box", 80000.0, T0 - timedelta(hours=1))]
