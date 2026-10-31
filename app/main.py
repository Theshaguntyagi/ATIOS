"""ASGI app. Run locally with:
    uv run uvicorn app.main:app --reload
"""

import secrets

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import web, webhooks
from app.admin import mount_admin
from app.auth import build_router, current_member_dependency
from app.config import Settings, get_settings
from app.db import make_engine
from app.models import TeamMember
from app.storage import make_storage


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

    app = FastAPI(title="ATIOS")
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        https_only=settings.env != "dev",
        same_site="lax",
        max_age=60 * 60 * 12,
    )
    app.include_router(build_router(settings, factory))
    app.include_router(web.build_router(factory, make_storage(settings), settings))
    app.include_router(webhooks.build_router(factory, settings))
    mount_admin(app, engine, factory, secret)

    @app.exception_handler(web.NeedsLogin)
    async def needs_login(request: Request, exc: web.NeedsLogin) -> RedirectResponse:
        target = "/auth/login" if settings.google_client_id else "/login-help"
        return RedirectResponse(target, status_code=303)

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

    @app.get("/login-help", response_class=HTMLResponse)
    def login_help() -> str:
        hint = ("Dev login: /auth/dev-login?email=you@company.com"
                if settings.dev_login and settings.env == "dev" else
                "Google sign-in is not configured. Ask an admin.")
        return f"<p>Sign-in required.</p><p>{hint}</p>"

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
