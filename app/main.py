"""ASGI app. Run locally with:
    uv run uvicorn app.main:app --reload
"""

import secrets

from fastapi import Depends, FastAPI
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from app.admin import mount_admin
from app.auth import build_router, current_member_dependency
from app.config import Settings, get_settings
from app.db import make_engine
from app.models import TeamMember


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
    mount_admin(app, engine, factory, secret)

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

    @app.get("/")
    def home() -> RedirectResponse:
        # Placeholder until the My Tasks / approval screens exist.
        return RedirectResponse("/me", status_code=303)

    return app


app = create_app()
