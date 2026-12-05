"""build 34 — Settings → Accounts: one table over users / exchange accounts / sub-accounts, two
columns editable (user.display_name, subaccount.display_name); subacct_name is shown only."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.web.admin.settings as st
from app.db.models_core import AuditLog, CexAccount, CoreUser, Subaccount
from app.web.deps import CurrentUser, require_admin
from app.web.main import app as web

USERS, SUBS = "/api/admin/settings/users", "/api/admin/settings/subaccounts"


@pytest.fixture()
def client(monkeypatch):
    eng = create_engine("sqlite://", poolclass=StaticPool,
                        connect_args={"check_same_thread": False},
                        execution_options={"schema_translate_map": {"core": None}})
    for m in (CoreUser, CexAccount, Subaccount, AuditLog):
        m.__table__.create(eng)
    S = sessionmaker(eng, expire_on_commit=False)
    with S() as s, s.begin():
        s.add_all([CoreUser(id=1, email="a@x.io", role="admin", display_name="Nikola"),
                   CoreUser(id=2, email="b@x.io", role="client", display_name=None,
                            is_active=False)])
        s.add_all([CexAccount(id=1, user_id=1, cex_code="OKX", label="OKX_K"),
                   CexAccount(id=2, user_id=1, cex_code="OKX", label="OKX_E")])
        s.add_all([Subaccount(id=3, cex_account_id=1, cex_code="OKX", subacct_name="",
                              display_name="Straddle sell"),
                   Subaccount(id=4, cex_account_id=1, cex_code="OKX", subacct_name="box",
                              display_name=None)])
    monkeypatch.setattr(st, "SessionLocal", S)
    admin = CurrentUser(id=1, email="a@x.io", role="admin")
    web.dependency_overrides[require_admin] = lambda: admin
    yield TestClient(web), S
    web.dependency_overrides.pop(require_admin, None)


def test_one_row_per_subaccount_users_and_accounts_without_one_too(client):
    c, _ = client
    rows = c.get("/api/admin/settings/accounts").json()["rows"]
    keys = [(r["email"], r["label"], r["subacct_name"]) for r in rows]
    assert keys == [("a@x.io", "OKX_E", None), ("a@x.io", "OKX_K", ""), ("a@x.io", "OKX_K", "box"),
                    ("b@x.io", None, None)]
    r = rows[1]
    assert r["user_display_name"] == "Nikola" and r["role"] == "admin" and r["user_active"] is True
    assert r["sub_display_name"] == "Straddle sell" and r["shown_as"] == "OKX_K · Straddle sell"
    assert rows[3]["user_active"] is False


def test_user_display_name(client):
    c, S = client
    r = c.put(f"{USERS}/2", json={"display_name": "  Konstantine "})
    assert r.status_code == 200 and r.json()["display_name"] == "Konstantine"
    assert c.put(f"{USERS}/2", json={"display_name": ""}).json()["display_name"] is None
    assert c.put(f"{USERS}/2", json={"display_name": "x" * 129}).status_code == 422
    assert c.put(f"{USERS}/9", json={"display_name": "a"}).status_code == 404
    with S() as s:
        actions = [a.action for a in s.execute(select(AuditLog)).scalars()]
    assert actions == ["settings.user.update"] * 2


def test_subaccount_display_name_only(client):
    c, S = client
    r = c.put(f"{SUBS}/3", json={"display_name": "Straddle"}).json()
    assert r["display_name"] == "Straddle" and r["subacct_name"] == ""
    assert r["shown_as"] == "OKX_K · Straddle"
    # the sub-account name is not editable: a sent value is ignored
    r = c.put(f"{SUBS}/4", json={"subacct_name": "box2", "display_name": " "}).json()
    assert r["subacct_name"] == "box" and r["display_name"] is None
    assert r["shown_as"] == "OKX_K · box"
    with S() as s:
        assert s.get(Subaccount, 4).subacct_name == "box"
        targets = [a.target for a in s.execute(select(AuditLog).order_by(AuditLog.id)).scalars()]
    # no change on #4
    assert targets == ["subaccount=3 OKX_K display_name='Straddle sell'->'Straddle'"]
    assert c.put(f"{SUBS}/3", json={"display_name": "x" * 129}).status_code == 422
    assert c.put(f"{SUBS}/9", json={"display_name": "a"}).status_code == 404


def test_accounts_api_is_admin_only():
    c = TestClient(web)
    assert c.get("/api/admin/settings/accounts").status_code in (401, 403)
