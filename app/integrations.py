"""Integration status for the admin settings page (13.4).

Secrets are deliberately NOT editable in the UI: they live in the server environment
(.env.prod / a secret manager), so a compromised admin session or a DB dump can't leak them.
This page shows what is configured, the exact URLs to register, and recent activity/errors.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.enums import OutboxStatus, Source
from app.models import Client, LlmCall, Mailbox, OutboxEvent, Request, WebhookDelivery
from app.outbox import EventType

ALERT_EVENTS = (EventType.TASK_READY, EventType.DRAFT_READY, EventType.DECOMPOSITION_FAILED,
                EventType.UPSTREAM_REOPENED, EventType.JIRA_CONFLICT,
                EventType.PLAYBOOK_REVIEW_DUE, EventType.TEST_MESSAGE)


@dataclass
class Integration:
    name: str
    configured: bool
    detail: str
    urls: list[tuple[str, str]]
    last_activity: datetime | None = None
    last_error: str | None = None


def _last_request(s: Session, source: Source) -> datetime | None:
    return s.scalar(select(func.max(Request.created_at)).where(Request.source == source))


def _last_delivery(s: Session, source: str) -> datetime | None:
    return s.scalar(select(func.max(WebhookDelivery.received_at))
                    .where(WebhookDelivery.source == source))


def _outbox(s: Session, types: tuple[str, ...]) -> tuple[datetime | None, str | None]:
    sent = s.scalar(select(func.max(OutboxEvent.sent_at)).where(
        OutboxEvent.event_type.in_(types), OutboxEvent.status == OutboxStatus.SENT))
    err = s.scalar(select(OutboxEvent.last_error).where(
        OutboxEvent.event_type.in_(types),
        OutboxEvent.status.in_((OutboxStatus.FAILED, OutboxStatus.SKIPPED)))
        .order_by(OutboxEvent.id.desc()).limit(1))
    return sent, err


def mailboxes(s: Session) -> list[tuple[Mailbox, str | None]]:
    return list(s.execute(select(Mailbox, Client.name).outerjoin(Client, Mailbox.client_id ==
                                                                  Client.id)
                          .order_by(Mailbox.address)).all())


def status(s: Session, settings: Settings) -> list[Integration]:
    base = settings.base_url.rstrip("/")
    alerts_sent, alerts_err = _outbox(s, ALERT_EVENTS)
    jira_sent, jira_err = _outbox(s, (EventType.JIRA_CREATE_ISSUE,))
    ff_sent, ff_err = _outbox(s, (EventType.FIREFLIES_FETCH,))
    vn_sent, vn_err = _outbox(s, (EventType.TRANSCRIBE_MEDIA,))
    last_llm = s.scalar(select(func.max(LlmCall.created_at)))
    teams = settings.notify_backend == "teams"
    teams_dm = settings.notify_backend == "teams_dm"
    boxes = s.scalars(select(Mailbox).where(Mailbox.is_active.is_(True))).all()
    mailbox_count = len(boxes)
    mailbox_error = next((f"{b.address}: {b.last_error}" for b in boxes if b.last_error), None)

    def latest(*values: datetime | None) -> datetime | None:
        present = [v for v in values if v is not None]
        return max(present) if present else None

    return [
        Integration("Google sign-in", bool(settings.google_client_id and
                                           settings.google_workspace_domain),
                    f"Workspace domain: {settings.google_workspace_domain or '—'}",
                    [("OAuth redirect URI", f"{base}/auth/callback")]),
        Integration("Alerts (Teams direct messages)", bool(
                        settings.ms_tenant_id and settings.ms_client_id and
                        settings.ms_client_secret and settings.ms_refresh_token),
                    "Microsoft Graph, sent as the ATIOS service account · triage channel: "
                    + ("webhook set" if settings.teams_webhook_url else "— (unknown senders skipped)"),
                    [], alerts_sent, alerts_err)
        if teams_dm else
        Integration("Alerts (Teams channel)" if teams else "Alerts (Slack DMs)",
                    bool(settings.teams_webhook_url) if teams else bool(settings.slack_bot_token),
                    "Teams incoming webhook" if teams else
                    f"Triage channel: {settings.slack_triage_channel or '— (unknown senders skipped)'}",
                    [], alerts_sent, alerts_err),
        Integration("Slack buttons & “Send to ATIOS”", bool(settings.slack_signing_secret),
                    "Interactivity + message shortcut (callback id send_to_atios)",
                    [("Interactivity request URL", f"{base}/slack/interactions")],
                    _last_request(s, Source.SLACK)),
        Integration("Gmail intake", bool(settings.gmail_token_file or
                                         settings.gmail_service_account_file),
                    f"{mailbox_count} mailbox(es) · label ATIOS/Process · poll every "
                    f"{int(settings.gmail_poll_seconds)}s",
                    [], _last_request(s, Source.GMAIL), mailbox_error),
        Integration("AI breakdown (gateway)", bool(settings.llm_base_url and settings.llm_model),
                    f"Model: {settings.llm_model or '—'}", [], last_llm),
        Integration("Jira", bool(settings.jira_site and settings.jira_api_token),
                    f"Site: {settings.jira_site or '—'} · webhook secret "
                    f"{'set' if settings.jira_webhook_secret else 'missing'}",
                    [("Webhook URL", f"{base}/webhooks/jira")],
                    latest(_last_delivery(s, "jira"), jira_sent), jira_err),
        Integration("Fireflies", bool(settings.fireflies_api_key and
                                      settings.fireflies_webhook_secret),
                    "Event: meeting.transcribed", [("Webhook URL", f"{base}/webhooks/fireflies")],
                    latest(_last_delivery(s, "fireflies"), ff_sent), ff_err),
        Integration("Otter.ai (via Zapier)", bool(settings.otter_webhook_secret),
                    "Zap: Otter “New Recording” → Webhooks POST, header X-ATIOS-Token",
                    [("Webhook URL", f"{base}/webhooks/otter")], _last_request(s, Source.OTTER)),
        Integration("WhatsApp (Twilio)", bool(settings.twilio_account_sid and
                                              settings.twilio_auth_token),
                    "Voice notes transcribed via the gateway" if settings.llm_base_url else
                    "Voice notes NOT transcribed (no gateway)",
                    [("Incoming message webhook", f"{base}/webhooks/twilio")],
                    latest(_last_request(s, Source.WHATSAPP), vn_sent), vn_err),
        Integration("File storage", True,
                    f"S3 bucket {settings.s3_bucket}" if settings.s3_bucket else
                    f"Local disk ({settings.upload_dir}), max {settings.max_upload_mb} MB", []),
    ]
