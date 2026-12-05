"""Settings tab (admin only) — /api/admin/settings/*.

The tab has a list of settings on the left; each opens an editor on the right. Built so far:

  Telegram notifications — core.notification_setting (migration 0022), read by the alerts worker on
  every check (no restart needed):
    GET    /notifications          rows + the allowed assets and codes
    POST   /notifications          add a row
    PUT    /notifications/{id}     edit a row
    DELETE /notifications/{id}     delete a row

  Rules (enforced here, and by the table's constraints):
    * code  — one of the codes the worker knows (app.db.models_core.NOTIFICATION_CODES);
    * asset — an underlying the accounts actually have (app.web.accounts.account_underlyings — the
              same list as the Dashboard's Underlying selector); an existing row keeps its asset
              even if that asset has no positions any more. Build 35: the equity codes i / j are
              per sub-account, not per asset — their asset is always 'USD' (set here whatever
              the request says; one row per code, used for every active sub-account), and 'USD'
              is refused for the other codes;
    * one row per asset + code (a second one would contradict the first) → 409;
    * threshold — 0 … 100 for a–f (build 7): X / Y percent for a–d (top − X %, bottom + Y %),
              N days for e / f (last expiry − N days); 0 = exactly at the strike / expiry;
              1 … 1440 minutes for g / h (build 17: no fresh price for X min);
              0 … 1 000 000 000 USD for i / j (build 35: sub-account equity < X USD);
    * note — free text (≤ 500 characters).

  Every change is written to core.audit_log. Deleting a row keeps core.notification_state (keyed by
  box × code, not by row) — adding the row back continues from there.

  Accounts (build 34) — one table over core.user → core.cex_account → core.subaccount; two columns
  can be edited, the rest is shown for information:
    GET    /accounts                one row per sub-account (users / exchange accounts without one
                                    get a row too)
    PUT    /users/{id}              user.display_name (≤ 128; empty = none)
    PUT    /subaccounts/{id}        subaccount.display_name (≤ 128; empty = none — the portal then
                                    shows the sub-account name, or "main")
  subacct_name is shown, not edited (same day): it is the key that joins collected (bronze) rows to
  the sub-account. Seed note: `make seed` writes display names back from the CSVs.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select

from app.db.base import SessionLocal
from app.db.models_core import (
    NOTIFICATION_CODES,
    AuditLog,
    CexAccount,
    CoreUser,
    NotificationSetting,
    Subaccount,
)
from app.domain.alerts import (
    CODE_INFO,
    EQUITY_CODES,
    EQUITY_SCOPE,
    THRESHOLD_MAX,
    THRESHOLD_MIN,
    threshold_range,
)
from app.web.accounts import account_label, account_underlyings
from app.web.deps import CurrentUser, require_admin

router = APIRouter(prefix="/api/admin/settings", tags=["admin-settings"])

NOTE_MAX = 500


class NotificationIn(BaseModel):
    asset: str
    code: str
    threshold: float = 0
    is_enabled: bool = True
    is_critical: bool = False
    note: str | None = None


def _row(r: NotificationSetting) -> dict:
    return {"id": r.id, "asset": r.asset, "code": r.code, "threshold": float(r.threshold or 0),
            "is_enabled": bool(r.is_enabled), "is_critical": bool(r.is_critical), "note": r.note,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None}


def _assets(s) -> list[str]:
    """Allowed assets: the underlyings of all accounts (admin) with a non-zero position."""
    return account_underlyings(s, [i for (i,) in s.execute(select(Subaccount.id))])


def _lim(v: float) -> str:
    """A threshold limit for a message: 0, 1440, 1,000,000,000."""
    return f"{int(v):,}" if float(v).is_integer() else f"{v:g}"


def _code_label(code: str) -> str:
    return f"{CODE_INFO[code]['letter']} · {code}"


def _validate(s, body: NotificationIn, current: NotificationSetting | None) -> dict:
    """Checked, normalized column values — or HTTPException (422 / 409)."""
    code = (body.code or "").strip()
    if code not in NOTIFICATION_CODES:
        raise HTTPException(422, f"Unknown notification '{code}'. Allowed: "
                                 + ", ".join(NOTIFICATION_CODES))
    asset = (body.asset or "").strip().upper()
    if code in EQUITY_CODES:                # build 35: per sub-account, one 'USD' row per code
        asset = EQUITY_SCOPE
    elif asset == EQUITY_SCOPE:
        raise HTTPException(422, f"'{EQUITY_SCOPE}' is only for the equity notifications "
                                 f"({', '.join(EQUITY_CODES)}) — pick an asset")
    else:
        keep_asset = current is not None and asset == current.asset
        if not keep_asset and asset not in _assets(s):
            raise HTTPException(422, f"'{asset}' is not an asset of the accounts "
                                     "(no positions in it)")
    unit = CODE_INFO[code]["unit"]
    threshold = float(body.threshold or 0)
    lo, hi = threshold_range(code)
    if not lo <= threshold <= hi:
        raise HTTPException(422, f"Threshold must be between {_lim(lo)} and {_lim(hi)} ({unit})")
    note = (body.note or "").strip() or None
    if note and len(note) > NOTE_MAX:
        raise HTTPException(422, f"Note is too long (max {NOTE_MAX} characters)")
    clash = s.execute(select(NotificationSetting).where(
        NotificationSetting.asset == asset, NotificationSetting.code == code,
        NotificationSetting.id != (current.id if current else -1))).scalar_one_or_none()
    if clash is not None:
        raise HTTPException(409, f"{asset} already has “{_code_label(code)}” (row #{clash.id}) — "
                                 "only one per asset and notification; edit that row instead")
    return {"asset": asset, "code": code, "threshold": threshold, "is_enabled": body.is_enabled,
            "is_critical": body.is_critical, "note": note}


def _audit(s, user_id: int, action: str, r: NotificationSetting) -> None:
    s.add(AuditLog(actor_user_id=user_id, action=action, target=(
        f"notification_setting={r.id} {r.asset} {r.code} threshold={float(r.threshold or 0):g} "
        f"enabled={r.is_enabled} critical={r.is_critical}")[:255]))


@router.get("/notifications")
def list_notifications(user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s:
        rows = s.execute(select(NotificationSetting)).scalars().all()
        assets = _assets(s)
    order = {c: i for i, c in enumerate(NOTIFICATION_CODES)}
    rows = sorted(rows, key=lambda r: (r.asset, order.get(r.code, 99), r.id))
    return {"rows": [_row(r) for r in rows], "assets": assets,
            "codes": [{"code": c, **CODE_INFO[c]} for c in NOTIFICATION_CODES],
            "threshold": {"min": THRESHOLD_MIN, "max": THRESHOLD_MAX},
            "equity_asset": EQUITY_SCOPE}


@router.post("/notifications", status_code=201)
def create_notification(body: NotificationIn, user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s, s.begin():
        r = NotificationSetting(**_validate(s, body, None))
        s.add(r)
        s.flush()
        s.refresh(r)
        _audit(s, user.id, "settings.notification.create", r)
        return _row(r)


@router.put("/notifications/{setting_id}")
def update_notification(setting_id: int, body: NotificationIn,
                        user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s, s.begin():
        r = s.get(NotificationSetting, setting_id)
        if r is None:
            raise HTTPException(404, "Unknown notification setting")
        for k, v in _validate(s, body, r).items():
            setattr(r, k, v)
        r.updated_at = func.now()
        s.flush()
        s.refresh(r)
        _audit(s, user.id, "settings.notification.update", r)
        return _row(r)


@router.delete("/notifications/{setting_id}")
def delete_notification(setting_id: int, user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s, s.begin():
        r = s.get(NotificationSetting, setting_id)
        if r is None:
            raise HTTPException(404, "Unknown notification setting")
        _audit(s, user.id, "settings.notification.delete", r)
        out = _row(r)
        s.delete(r)
        return out


# --------------------------------------------------------------------------- Accounts (build 34)
NAME_MAX = 128


class UserEditIn(BaseModel):
    display_name: str | None = None


class SubaccountEditIn(BaseModel):
    display_name: str | None = None        # subacct_name is the bronze → silver key: not editable


def _clean_name(raw: str | None, what: str, limit: int = NAME_MAX) -> str | None:
    v = (raw or "").strip()
    if len(v) > limit:
        raise HTTPException(422, f"{what} is too long (max {limit} characters)")
    return v or None


def _account_rows(s) -> list[dict]:
    q = (select(CoreUser, CexAccount, Subaccount)
         .select_from(CoreUser)
         .outerjoin(CexAccount, CexAccount.user_id == CoreUser.id)
         .outerjoin(Subaccount, Subaccount.cex_account_id == CexAccount.id))
    out = []
    for u, a, sa in s.execute(q).all():
        out.append({
            "user_id": u.id, "email": u.email, "role": u.role, "user_display_name": u.display_name,
            "user_active": bool(u.is_active),
            "cex_account_id": a.id if a else None, "cex_code": a.cex_code if a else None,
            "label": a.label if a else None,
            "subaccount_id": sa.id if sa else None, "subacct_name": sa.subacct_name if sa else None,
            "sub_display_name": sa.display_name if sa else None,
            "sub_active": bool(sa.is_active) if sa else None,
            "shown_as": (account_label(a.label, sa.display_name, sa.subacct_name)
                         if a and sa else None),
        })
    out.sort(key=lambda r: (r["email"].casefold(), (r["cex_code"] or ""),
                            (r["label"] or "").casefold(), (r["subacct_name"] or ""),
                            r["subaccount_id"] or 0))
    return out


@router.get("/accounts")
def list_accounts(user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s:
        return {"rows": _account_rows(s)}


@router.put("/users/{user_id}")
def update_user(user_id: int, body: UserEditIn, user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s, s.begin():
        u = s.get(CoreUser, user_id)
        if u is None:
            raise HTTPException(404, "Unknown user")
        new = _clean_name(body.display_name, "Display name")
        if new != u.display_name:
            s.add(AuditLog(actor_user_id=user.id, action="settings.user.update", target=(
                f"user={u.id} {u.email} display_name={u.display_name!r}->{new!r}")[:255]))
            u.display_name = new
        return {"user_id": u.id, "display_name": u.display_name}


@router.put("/subaccounts/{subaccount_id}")
def update_subaccount(subaccount_id: int, body: SubaccountEditIn,
                      user: CurrentUser = Depends(require_admin)) -> dict:
    with SessionLocal() as s, s.begin():
        sa = s.get(Subaccount, subaccount_id)
        if sa is None:
            raise HTTPException(404, "Unknown sub-account")
        acct = s.get(CexAccount, sa.cex_account_id)
        changes = []
        disp = _clean_name(body.display_name, "Display name")
        if disp != sa.display_name:
            changes.append(f"display_name={sa.display_name!r}->{disp!r}")
            sa.display_name = disp
        if changes:
            s.add(AuditLog(actor_user_id=user.id, action="settings.subaccount.update", target=(
                f"subaccount={sa.id} {acct.label} " + " ".join(changes))[:255]))
        return {"subaccount_id": sa.id, "subacct_name": sa.subacct_name,
                "display_name": sa.display_name,
                "shown_as": account_label(acct.label, sa.display_name, sa.subacct_name)}
