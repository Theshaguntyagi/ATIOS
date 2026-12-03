"""Inbound webhooks: Jira, Fireflies, Twilio (WhatsApp) and Slack interactivity.

Every endpoint: per-source rate limit -> signature check on the RAW body (constant-time) ->
replay protection (UNIQUE source+delivery id) -> work in one transaction. No session cookie or
CSRF here: authenticity comes from the signature. An endpoint whose secret isn't configured
returns 503 instead of accepting unsigned calls.

Signature schemes (checked against vendor docs, 2026-10):
- Jira / Fireflies: X-Hub-Signature = "sha256=" + hex(HMAC-SHA256(secret, body))
  (Fireflies V1 sends the bare hex digest; both forms accepted).
- Slack: X-Slack-Signature = "v0=" + hex(HMAC-SHA256(secret, "v0:{ts}:{body}")), ts within 5 min.
- Twilio: X-Twilio-Signature checked with Twilio's own RequestValidator against the public URL.
- Otter (via Zapier, which can't sign): X-ATIOS-Token == OTTER_WEBHOOK_SECRET, constant-time;
  replays are idempotent through UNIQUE (source, external_id) on the recording id.
"""

import hashlib
import hmac
import json
import logging
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app import fireflies, jira, otter, slack_modal, whatsapp
from app.audit import member_actor
from app.config import Settings
from app.models import Client, TeamMember, WebhookDelivery
from app.models import Request as WorkRequest
from app.outbox import EventType, enqueue
from app.state_machine import InvalidRequestState, dispatch_request

log = logging.getLogger("atios.webhooks")
SLACK_MAX_SKEW_SECONDS = 300


# ---------------------------------------------------------------- verification (pure)


def verify_hub_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header:
        return False
    sent = header.strip()
    sent = sent.split("=", 1)[1] if sent.lower().startswith("sha256=") else sent
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sent.lower(), expected)


def verify_slack_signature(secret: str, timestamp: str | None, body: bytes,
                           signature: str | None, now: float | None = None) -> bool:
    if not (secret and timestamp and signature):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - ts) > SLACK_MAX_SKEW_SECONDS:
        return False  # replayed or clock-skewed
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def verify_twilio_signature(auth_token: str, url: str, params: dict[str, str],
                            signature: str | None) -> bool:
    if not (auth_token and signature):
        return False
    from twilio.request_validator import RequestValidator

    return RequestValidator(auth_token).validate(url, params, signature)


def verify_google_push_token(authorization: str | None, audience: str,
                             service_account: str) -> bool:
    """Pub/Sub authenticated push: "Authorization: Bearer <Google-signed OIDC token>" whose
    audience is our endpoint and whose email is the push subscription's service account."""
    if not (authorization and authorization.lower().startswith("bearer ") and service_account):
        return False
    from google.auth.transport.requests import Request as GoogleRequest
    from google.oauth2 import id_token

    try:
        claims = id_token.verify_oauth2_token(authorization[7:].strip(), GoogleRequest(),
                                              audience=audience)
    except ValueError:
        return False
    return bool(claims.get("email_verified")) and \
        str(claims.get("email", "")).lower() == service_account.lower()


def gmail_push_mailbox(body: dict[str, Any]) -> str | None:
    """Pub/Sub push body -> the mailbox address Gmail says changed."""
    import base64

    data = (body.get("message") or {}).get("data")
    if not data:
        return None
    try:
        decoded = json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))
    except ValueError:
        return None
    address = str(decoded.get("emailAddress") or "").strip().lower()
    return address or None


class RateLimiter:
    """Sliding one-minute window per key, in process memory (enough for one app instance)."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        q = self._hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


def first_delivery(session: Session, source: str, delivery_id: str) -> bool:
    inserted = session.execute(
        insert(WebhookDelivery).values(source=source, delivery_id=delivery_id[:128])
        .on_conflict_do_nothing(constraint="uq_webhook_delivery").returning(WebhookDelivery.id)
    ).scalar_one_or_none()
    return inserted is not None


def _post_to_slack_response_url(url: str, body: dict[str, Any]) -> None:
    import httpx2

    if not url.startswith("https://hooks.slack.com/"):
        raise ValueError("unexpected response_url")  # SSRF guard
    httpx2.post(url, json=body, timeout=10)


# ---------------------------------------------------------------- router


def build_router(
    factory: sessionmaker[Session],
    settings: Settings,
    slack_responder: Callable[[str, dict[str, Any]], None] | None = None,
) -> APIRouter:
    router = APIRouter()
    limiter = RateLimiter(settings.webhook_rate_per_minute)

    def guard(source: str, secret: str) -> None:
        if not secret:
            raise HTTPException(503, f"{source} webhook is not configured")

    def bad_signature(source: str) -> HTTPException:
        # Only failed verifications count toward the limit, so unsigned spam can't use up
        # the quota and get genuine (signed) deliveries rejected.
        if not limiter.allow(f"{source}:bad"):
            return HTTPException(429, "too many invalid requests")
        return HTTPException(401, "bad signature")

    @router.post("/webhooks/jira")
    async def jira_webhook(request: Request) -> dict[str, str]:
        guard("jira", settings.jira_webhook_secret)
        body = await request.body()
        if not verify_hub_signature(settings.jira_webhook_secret, body,
                                    request.headers.get("x-hub-signature")):
            raise bad_signature("jira")
        delivery = request.headers.get("x-atlassian-webhook-identifier") or \
            hashlib.sha256(body).hexdigest()
        payload = json.loads(body or b"{}")
        with factory.begin() as s:
            if not first_delivery(s, "jira", delivery):
                return {"result": "duplicate"}
            result = jira.apply_webhook(s, payload)
        log.info("jira webhook: %s", result)
        return {"result": result}

    @router.post("/webhooks/fireflies")
    async def fireflies_webhook(request: Request) -> dict[str, str]:
        guard("fireflies", settings.fireflies_webhook_secret)
        body = await request.body()
        if not verify_hub_signature(settings.fireflies_webhook_secret, body,
                                    request.headers.get("x-hub-signature")):
            raise bad_signature("fireflies")
        mid = fireflies.meeting_id_from_webhook(json.loads(body or b"{}"))
        if mid is None:
            return {"result": "ignored"}
        with factory.begin() as s:
            if not first_delivery(s, "fireflies", mid):
                return {"result": "duplicate"}
            enqueue(s, EventType.FIREFLIES_FETCH, {"meeting_id": mid})
        return {"result": "queued"}

    @router.post("/webhooks/gmail")
    async def gmail_push(request: Request) -> Response:
        """Gmail watch -> Pub/Sub push. Wakes the Gmail poller for that mailbox right away
        (the poller still polls every GMAIL_POLL_SECONDS as a fallback). Pub/Sub retries
        anything that isn't 2xx, so a message we can't use is acknowledged with 204."""
        guard("gmail", settings.gmail_push_service_account)
        audience = settings.gmail_push_audience or \
            settings.base_url.rstrip("/") + "/webhooks/gmail"
        if not verify_google_push_token(request.headers.get("authorization"), audience,
                                        settings.gmail_push_service_account):
            raise bad_signature("gmail")
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return Response(status_code=204)
        address = gmail_push_mailbox(body if isinstance(body, dict) else {})
        if address is None:
            return Response(status_code=204)
        from app import wake

        with factory.begin() as s:
            wake.signal(s, wake.GMAIL, address)
        return Response(status_code=204)

    @router.post("/webhooks/otter")
    async def otter_webhook(request: Request) -> dict[str, Any]:
        guard("otter", settings.otter_webhook_secret)
        sent = request.headers.get("x-atios-token") or ""
        if not hmac.compare_digest(sent.encode(), settings.otter_webhook_secret.encode()):
            raise bad_signature("otter")
        try:
            payload = json.loads(await request.body() or b"{}")
        except ValueError as exc:
            raise HTTPException(400, "body must be JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "body must be a JSON object")
        with factory.begin() as s:
            result, rid = otter.ingest(s, payload)
        log.info("otter webhook: %s", result)
        return {"result": result, "request_id": rid}

    @router.post("/webhooks/twilio")
    async def twilio_webhook(request: Request) -> Response:
        guard("twilio", settings.twilio_auth_token)
        form = {k: str(v) for k, v in (await request.form()).items()}
        # Validate against the public URL Twilio called, not the proxied internal one.
        url = settings.base_url.rstrip("/") + "/webhooks/twilio"
        if not verify_twilio_signature(settings.twilio_auth_token, url, form,
                                       request.headers.get("x-twilio-signature")):
            raise bad_signature("twilio")
        try:
            with factory.begin() as s:
                whatsapp.ingest_twilio(s, form)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return Response('<?xml version="1.0" encoding="UTF-8"?><Response/>',
                        media_type="text/xml")

    @router.post("/slack/interactions")
    async def slack_interactions(request: Request) -> Response:
        guard("slack", settings.slack_signing_secret)
        body = await request.body()
        if not verify_slack_signature(settings.slack_signing_secret,
                                      request.headers.get("x-slack-request-timestamp"), body,
                                      request.headers.get("x-slack-signature")):
            raise bad_signature("slack")
        form = await request.form()
        payload = json.loads(str(form.get("payload", "{}")))
        respond = slack_responder or _post_to_slack_response_url
        if payload.get("type") == "message_action" and \
                payload.get("callback_id") == "send_to_atios":
            text = _ingest_slack_message(factory, payload)
            if payload.get("response_url"):
                respond(payload["response_url"], {"response_type": "ephemeral", "text": text})
            return JSONResponse({})
        if payload.get("type") == "view_submission" and \
                (payload.get("view") or {}).get("callback_id") == slack_modal.CALLBACK_ID:
            with factory() as s:
                result = slack_modal.apply_submission(
                    s, (payload.get("user") or {}).get("id", ""), payload["view"])
                if result.get("response_action") == "clear":
                    s.commit()
                else:
                    s.rollback()
            return JSONResponse(result)
        edit = next((a for a in payload.get("actions", [])
                     if a.get("action_id") == "edit_draft"), None)
        if edit is not None:
            text = _open_edit_modal(factory, settings, payload, int(edit.get("value", "0")))
            if text and payload.get("response_url"):
                respond(payload["response_url"], {"replace_original": False,
                                                  "response_type": "ephemeral", "text": text})
            return JSONResponse({})
        action = next((a for a in payload.get("actions", [])
                       if a.get("action_id") == "approve_draft"), None)
        if action is None:
            return JSONResponse({})  # e.g. the "Review first" link button
        text = _approve_from_slack(factory, (payload.get("user") or {}).get("id", ""),
                                   int(action.get("value", "0")))
        if payload.get("response_url"):
            respond(payload["response_url"],
                            {"replace_original": False, "response_type": "ephemeral",
                             "text": text})
        return JSONResponse({})

    return router


def _ingest_slack_message(factory: sessionmaker[Session], payload: dict[str, Any]) -> str:
    """1.7: the "Send to ATIOS" message shortcut turns a Slack message into a request.
    Only active team members can use it; the client is matched by Slack channel id."""
    from app.enums import Source
    from app.intake import InboundMessage, ingest_message

    user_id = (payload.get("user") or {}).get("id", "")
    channel_id = (payload.get("channel") or {}).get("id", "")
    message = payload.get("message") or {}
    ts, text = str(message.get("ts", "")), str(message.get("text", "")).strip()
    if not (channel_id and ts):
        return "Couldn't read that message."
    if not text:
        return "That message has no text to send."
    with factory.begin() as s:
        member = s.scalar(select(TeamMember).where(TeamMember.slack_user_id == user_id,
                                                   TeamMember.is_active.is_(True)))
        if member is None:
            return "Your Slack account isn't linked to an active ATIOS team member."
        rid = ingest_message(s, InboundMessage(
            source=Source.SLACK, external_id=f"{channel_id}:{ts}", sender=channel_id.lower(),
            subject=f"Slack message from #{(payload.get('channel') or {}).get('name', channel_id)}",
            body_text=text,
        ), extra={"sent_by_member_id": member.id})
    if rid is None:
        return "This message was already sent to ATIOS."
    return f"Sent to ATIOS as request #{rid}."


def slack_views_open(settings: Settings, trigger_id: str, view: dict[str, Any]) -> None:
    """Open a modal (Slack views.open). Swapped out in tests."""
    from slack_sdk import WebClient

    WebClient(token=settings.slack_bot_token).views_open(trigger_id=trigger_id, view=view)


def _open_edit_modal(factory: sessionmaker[Session], settings: Settings,
                     payload: dict[str, Any], rid: int) -> str | None:
    """"Edit in Slack" button: open the draft editor. Returns an error text, or None."""
    trigger = payload.get("trigger_id") or ""
    if not trigger:
        return "Slack didn't send a trigger id; please try again."
    if not settings.slack_bot_token:
        return "Editing in Slack needs SLACK_BOT_TOKEN; edit the draft in ATIOS instead."
    with factory() as s:
        member, reason = slack_modal.check_access(
            s, (payload.get("user") or {}).get("id", ""), rid)
        if member is None:
            return reason
        view = slack_modal.build_view(s, rid, settings.base_url)
    slack_views_open(settings, trigger, view)  # trigger ids expire after 3 s: open right away
    return None


def _approve_from_slack(factory: sessionmaker[Session], slack_user_id: str, rid: int) -> str:
    from app.web import can_manage_request  # same permission rule as the web route

    with factory.begin() as s:
        member = s.scalar(select(TeamMember).where(TeamMember.slack_user_id == slack_user_id,
                                                   TeamMember.is_active.is_(True)))
        if member is None:
            return "Your Slack account isn't linked to an active ATIOS team member."
        req = s.get(WorkRequest, rid)
        if req is None:
            return f"Request #{rid} no longer exists."
        client = s.get(Client, req.client_id) if req.client_id else None
        if not can_manage_request(member, client):
            return "Only the client's assistant manager or an admin can approve this draft."
        try:
            tasks = dispatch_request(s, rid, actor=member_actor(member.id))
        except InvalidRequestState:
            return f"Request #{rid} is already {req.status.value}; nothing to approve."
        from app import notifications

        notifications.resolve(s, f"/requests/{rid}")  # same as the web Approve
        return f"Approved request #{rid}: {len(tasks)} tasks dispatched."
