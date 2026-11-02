"""Google sign-in restricted to the Workspace domain AND the team roster."""

from typing import Any

from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.enums import AccessLevel
from app.models import TeamMember

SESSION_KEY = "member_id"


class LoginRejected(Exception):
    pass


def verify_google_identity(userinfo: dict[str, Any], settings: Settings) -> str:
    """Return the verified email, or raise. Checks domain claim and email verification."""
    if not settings.google_workspace_domain:
        raise LoginRejected("GOOGLE_WORKSPACE_DOMAIN is not configured")
    if userinfo.get("hd") != settings.google_workspace_domain:
        raise LoginRejected("account is not in the company Workspace")
    if userinfo.get("email_verified") is not True:
        raise LoginRejected("email is not verified")
    email = str(userinfo.get("email", "")).lower()
    if not email.endswith("@" + settings.google_workspace_domain):
        raise LoginRejected("email domain mismatch")
    return email


def find_active_member(session: Session, email: str) -> TeamMember:
    member = session.scalar(
        select(TeamMember).where(func.lower(TeamMember.email) == email.lower())
    )
    if member is None or not member.is_active:
        raise LoginRejected("not on the ATIOS team roster")
    return member


def build_router(settings: Settings, factory: sessionmaker[Session]) -> APIRouter:
    router = APIRouter(prefix="/auth")
    oauth = OAuth()
    if settings.google_client_id:
        oauth.register(
            "google",
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email profile"},
        )

    @router.get("/login")
    async def login(request: Request):
        if not settings.google_client_id:
            raise HTTPException(503, "Google sign-in is not configured")
        redirect_uri = f"{settings.base_url}/auth/callback"
        return await oauth.google.authorize_redirect(
            request, redirect_uri, hd=settings.google_workspace_domain
        )

    @router.get("/callback")
    async def callback(request: Request):
        if not settings.google_client_id:
            raise HTTPException(503, "Google sign-in is not configured")
        token = await oauth.google.authorize_access_token(request)
        try:
            email = verify_google_identity(token.get("userinfo") or {}, settings)
            with factory() as s:
                member = find_active_member(s, email)
        except LoginRejected as exc:
            raise HTTPException(403, str(exc)) from exc
        request.session.clear()
        request.session[SESSION_KEY] = member.id
        return RedirectResponse("/", status_code=303)

    @router.get("/dev-login")
    def dev_login(request: Request, email: str):
        if not (settings.dev_login and settings.env == "dev"):
            raise HTTPException(404)
        try:
            with factory() as s:
                member = find_active_member(s, email)
        except LoginRejected as exc:
            raise HTTPException(
                403, f"{exc}: '{email}'. Pick a team member at /login-help") from exc
        request.session.clear()
        request.session[SESSION_KEY] = member.id
        return RedirectResponse("/", status_code=303)

    @router.get("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    return router


def current_member_dependency(factory: sessionmaker[Session]):
    def current_member(request: Request) -> TeamMember:
        member_id = request.session.get(SESSION_KEY)
        if member_id is None:
            raise HTTPException(401, "sign in required")
        with factory() as s:
            member = s.get(TeamMember, member_id)
        if member is None or not member.is_active:
            request.session.clear()
            raise HTTPException(401, "sign in required")
        return member

    return current_member


def is_admin(member: TeamMember | None) -> bool:
    return member is not None and member.is_active and member.access_level == AccessLevel.ADMIN
