"""FastAPI app: authenticated Dashboard (graphs ①–⑥) + admin Analyze tab (Ⓐ, build 26: what-if on
graph ① with virtual boxes / positions) + admin Box builder (⑦) + admin Settings (Telegram
notifications, build 6).

Server-rendered pages (Jinja2, dark theme) that fetch JSON from /api/* and draw Plotly charts.
Auth is a signed session cookie; pages redirect to /login when not authenticated.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.db.base import SessionLocal
from app.db.models_core import CoreUser
from app.web.admin.analyze import router as analyze_router
from app.web.admin.box_builder import router as box_builder_router
from app.web.admin.settings import router as settings_router
from app.web.deps import CurrentUser, get_current_user, get_optional_user
from app.web.reports import router as reports_router
from app.web.security import verify_password
from config.settings import get_settings

_HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(_HERE / "templates"))


def _asset_version() -> str:
    """Cache-busting token: newest mtime across static files. Changes → browsers refetch."""
    static = _HERE / "static"
    try:
        return str(int(max(f.stat().st_mtime for f in static.rglob("*") if f.is_file())))
    except ValueError:
        return "0"


templates.env.globals["asset_ver"] = _asset_version()

app = FastAPI(title="CEX Option Reporting")
app.add_middleware(SessionMiddleware, secret_key=get_settings().app_secret_key or "dev-insecure-key")
app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")
app.include_router(reports_router)
app.include_router(box_builder_router)   # admin-only: /api/admin/box-builder/*
app.include_router(settings_router)      # admin-only: /api/admin/settings/*
app.include_router(analyze_router)       # admin-only: /api/admin/analyze/* (build 26)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


# --- auth ----------------------------------------------------------------- #
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if get_optional_user(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    with SessionLocal() as s:
        user = s.execute(select(CoreUser).where(CoreUser.email == email)).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request, "login.html", {"error": "Invalid email or password."}, status_code=401)
    request.session["uid"] = user.id
    return RedirectResponse("/", status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --- pages ---------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    user = get_optional_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "dashboard.html", {"user": user})


@app.get("/analyze", response_class=HTMLResponse)
def analyze_page(request: Request):
    """Admin-only tab (build 26): what-if on graph ① — virtual boxes and virtual option legs /
    Position hedged added to real boxes (core.virtual_box / virtual_leg), API /api/admin/analyze/*."""
    user = get_optional_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.is_admin:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "analyze.html", {"user": user})


@app.get("/box-builder", response_class=HTMLResponse)
def box_builder_page(request: Request):
    """Admin-only tab: move position legs between strategies (manual links over rules)."""
    user = get_optional_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.is_admin:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "box_builder.html", {"user": user})


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    """Admin-only tab: settings — a list on the left, the selected editor on the right: Telegram
    notifications (core.notification_setting). (build 22: Position hedged moved to the box.)"""
    user = get_optional_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.is_admin:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "settings.html", {"user": user})


# JSON identity for the frontend nav
@app.get("/api/me")
def me(user: CurrentUser = Depends(get_current_user)) -> dict:
    return {"id": user.id, "email": user.email, "role": user.role,
            "display_name": user.display_name, "is_admin": user.is_admin}
