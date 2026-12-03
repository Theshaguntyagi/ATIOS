"""ASGI app. Run locally with:
    uv run uvicorn app.main:app --reload --port 8100
"""

import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import web, webhooks
from app.admin import mount_admin
from app.auth import SESSION_KEY, build_router, current_member_dependency
from app.config import Settings, get_settings
from app.db import make_engine
from app.enums import AccessLevel
from app.models import TeamMember
from app.storage import make_storage

# Sign-in page groups, in display order: (access level, label, colour, what they do)
SIGNIN_GROUPS = [
    (AccessLevel.AM, "Assistant manager", "#1D4ED8", "Review AI drafts, approve and dispatch work"),
    (AccessLevel.MEMBER, "Specialist", "#0E7490", "Your queue of tasks ready to start"),
    (AccessLevel.OPS, "Ops lead", "#B54708", "Team load, deadlines, budgets, AI quality"),
    (AccessLevel.ADMIN, "Admin", "#344054", "Integrations, mailboxes, team setup"),
]


def resolve_secret(settings: Settings) -> str:
    if settings.secret_key:
        return settings.secret_key
    if settings.env != "dev":
        raise RuntimeError("SECRET_KEY must be set outside dev")
    return secrets.token_urlsafe(32)  # dev only: sessions reset on restart


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    secret = resolve_secret(settings)
    engine = make_engine(settings.database_url)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    current_member = current_member_dependency(factory)
    dev_login = settings.dev_login and settings.env == "dev"

    app = FastAPI(title="ATIOS")
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        https_only=settings.env != "dev",
        same_site="lax",
        max_age=60 * 60 * 12,
    )
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    app.include_router(build_router(settings, factory))
    app.include_router(web.build_router(factory, make_storage(settings), settings))
    app.include_router(webhooks.build_router(factory, settings))
    mount_admin(app, engine, factory, secret)

    @app.exception_handler(web.NeedsLogin)
    async def needs_login(request: Request, exc: web.NeedsLogin) -> RedirectResponse:
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if "text/html" not in request.headers.get("accept", ""):
            return await http_exception_handler(request, exc)
        titles = {403: "Not allowed", 404: "Not found", 409: "Can't do that right now"}
        return web.TEMPLATES.TemplateResponse(
            request, "error.html",
            {"me": None, "status": exc.status_code, "detail": exc.detail,
             "title": titles.get(exc.status_code, "Something went wrong")},
            status_code=exc.status_code,
        )

    def signin_page(request: Request) -> HTMLResponse:
        if request.session.get(SESSION_KEY):
            with factory() as s:
                m = s.get(TeamMember, request.session[SESSION_KEY])
            if m is not None and m.is_active:
                return RedirectResponse("/", status_code=303)  # type: ignore[return-value]
        groups = []
        if dev_login:
            # Dev only: one-click sign-in per team member, grouped by workspace.
            with factory() as s:
                members = list(s.scalars(select(TeamMember).where(TeamMember.is_active.is_(True))
                                         .order_by(TeamMember.name)))
            groups = [(lvl.value, label, color, hint,
                       [m for m in members if m.access_level == lvl])
                      for lvl, label, color, hint in SIGNIN_GROUPS]
        return web.TEMPLATES.TemplateResponse(
            request, "login.html",
            {"me": None, "groups": groups, "google_enabled": bool(settings.google_client_id)})

    @app.get("/login", response_class=HTMLResponse)
    def login(request: Request) -> HTMLResponse:
        return signin_page(request)

    @app.get("/login-help", response_class=HTMLResponse)
    def login_help(request: Request) -> HTMLResponse:
        return signin_page(request)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/me")
    def me(member: TeamMember = Depends(current_member)) -> dict[str, object]:
        return {
            "id": member.id,
            "email": member.email,
            "name": member.name,
            "role": member.role,
            "access_level": member.access_level,
        }

    return app


app = create_app()
