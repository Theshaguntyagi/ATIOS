"""Outbox worker: delivers queued side effects. Run with `uv run python -m app.worker`.

Delivery is at-least-once: if the process dies after Slack accepts a message but before the
commit, that message is sent again on restart. Each event is claimed in its own transaction
with FOR UPDATE SKIP LOCKED, so several workers can run without double-sending.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.enums import OutboxStatus
from app.models import Client, OutboxEvent, Request, Task, TeamMember
from app.notify import TEAMS_DM_PREFIX, TEAMS_PREFIX, Notifier
from app.outbox import EventType

log = logging.getLogger("atios.worker")


class Undeliverable(Exception):
    """Permanent: retrying will not help (no recipient, no Slack ID). Marks the event skipped."""


class UnknownEvent(Exception):
    """Programming error: no renderer for this event type. Dead-lettered immediately."""


@dataclass(frozen=True)
class Message:
    destination: str
    text: str
    blocks: list[dict[str, Any]] | None = None


@dataclass
class Deps:
    """Everything a handler may need. Unconfigured integrations are None (-> skipped)."""

    notifier: Notifier
    settings: Settings
    jira: Any = None  # app.jira.JiraClient
    fireflies: Any = None  # app.fireflies.FirefliesClient
    transcriber: Any = None  # app.whatsapp.Transcriber
    media: Any = None  # app.whatsapp.MediaFetcher


def _handlers() -> dict[str, Callable[[Session, OutboxEvent, Deps], None]]:
    """Non-Slack side effects. Everything else is rendered as a Slack message."""
    from app import fireflies, jira, whatsapp

    return {
        EventType.JIRA_CREATE_ISSUE: lambda s, e, d: jira.handle_create_issue(
            s, e, d.jira, d.settings.base_url),
        EventType.FIREFLIES_FETCH: lambda s, e, d: fireflies.handle_fetch(s, e, d.fireflies),
        EventType.TRANSCRIBE_MEDIA: lambda s, e, d: whatsapp.handle_transcribe(
            s, e, d.media, d.transcriber),
    }


def deliver(session: Session, event: OutboxEvent, deps: Deps) -> None:
    handler = _handlers().get(event.event_type)
    if handler is not None:
        handler(session, event, deps)
        return
    msg = render(session, event, deps.settings)
    deps.notifier.send(msg.destination, msg.text, msg.blocks)


# ---------------------------------------------------------------- rendering


def render(session: Session, event: OutboxEvent, settings: Settings) -> Message:
    p = event.payload
    if event.event_type == EventType.TASK_READY:
        task = _task(session, p["task_id"])
        dest = _person_or_am(session, task, settings)
        return Message(dest, f"Ready to start: *{task.title}*\n{settings.base_url}/tasks/{task.id}")
    if event.event_type == EventType.UPSTREAM_REOPENED:
        task = _task(session, p["task_id"])
        dest = _person_or_am(session, task, settings)
        return Message(
            dest,
            f"Heads up: work that *{task.title}* depends on was reopened. "
            f"Check before continuing.\n{settings.base_url}/tasks/{task.id}",
        )
    if event.event_type == EventType.DRAFT_READY:
        req = session.get(Request, p["request_id"])
        if req is None:
            raise Undeliverable(f"request {p['request_id']} no longer exists")
        dest = _am_slack(session, req.client_id, settings) or _triage(settings)
        client = session.get(Client, req.client_id) if req.client_id else None
        text = (f"New task decomposition draft ready for review "
                f"[Client: {client.name if client else 'unmatched sender'}]: "
                f"{p.get('task_count', '?')} tasks, request #{req.id}\n"
                f"{settings.base_url}/requests/{req.id}")
        blocks = None
        if settings.slack_signing_secret:  # interactivity configured: add an Approve button
            blocks = [
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {"type": "actions", "elements": [
                    {"type": "button", "action_id": "approve_draft", "style": "primary",
                     "text": {"type": "plain_text", "text": "Approve & dispatch"},
                     "value": str(req.id)},
                    {"type": "button", "action_id": "edit_draft",
                     "text": {"type": "plain_text", "text": "Edit in Slack"},
                     "value": str(req.id)},
                    {"type": "button", "action_id": "open_draft", "url":
                     f"{settings.base_url}/requests/{req.id}",
                     "text": {"type": "plain_text", "text": "Review first"}},
                ]},
            ]
        return Message(dest, text, blocks)
    if event.event_type == EventType.TEST_MESSAGE:
        dest = _destination(session.get(TeamMember, p["member_id"]), settings)
        if dest is None:
            raise Undeliverable("that team member has no Slack ID")
        return Message(dest, "ATIOS test message: alerts reach you. ✅")
    if event.event_type == EventType.PLAYBOOK_REVIEW_DUE:
        client = session.get(Client, p["client_id"])
        if client is None:
            raise Undeliverable("client no longer exists")
        dest = _am_slack(session, client.id, settings)
        if dest is None:
            raise Undeliverable(f"client {client.id} has no AM with a Slack ID")
        return Message(
            dest,
            f"Time for the regular check of *{client.name}*'s playbook (rules, deliverable "
            f"templates, lessons). Review and mark it done:\n{settings.base_url}/ops/ai",
        )
    if event.event_type == EventType.JIRA_CONFLICT:
        task = _task(session, p["task_id"])
        req = session.get(Request, task.request_id)
        dest = _am_slack(session, req.client_id if req else None, settings) or _triage(settings)
        return Message(
            dest,
            f"Jira {p.get('jira_key', '')} changed status, but ATIOS couldn't apply it to "
            f"*{task.title}* ({p.get('detail', '')}). Please check.\n"
            f"{settings.base_url}/tasks/{task.id}",
        )
    if event.event_type == EventType.DECOMPOSITION_FAILED:
        req = session.get(Request, p["request_id"])
        if req is None:
            raise Undeliverable(f"request {p['request_id']} no longer exists")
        dest = _am_slack(session, req.client_id, settings) or _triage(settings)
        return Message(
            dest,
            f"Couldn't break down request #{req.id} automatically. "
            f"Please break it down manually:\n{settings.base_url}/requests/{req.id}",
        )
    if event.event_type in (EventType.TASK_ASSIGNED, EventType.MENTIONED):
        task = _task(session, p["task_id"])
        dest = _destination(session.get(TeamMember, p["member_id"]), settings)
        if dest is None:
            raise Undeliverable(f"member {p['member_id']} has no active Slack ID")
        by = session.get(TeamMember, p["by"]) if p.get("by") else None
        who = by.name if by else "Someone"
        if event.event_type == EventType.TASK_ASSIGNED:
            return Message(dest, f"{who} assigned you *{task.title}*\n"
                                 f"{settings.base_url}/tasks/{task.id}")
        return Message(dest, f"{who} mentioned you on *{task.title}*: "
                             f"{p.get('excerpt', '')}\n{settings.base_url}/tasks/{task.id}")
    if event.event_type == EventType.TASKS_RESCHEDULED:
        task = _task(session, p["task_id"])
        dest = _am_slack(session, p.get("client_id"), settings) or _triage(settings)
        changes = p.get("changes") or []
        lines = "\n".join(f"• {c['title']}: {c['old']} → {c['new']}" for c in changes[:10])
        more = f"\n…and {len(changes) - 10} more" if len(changes) > 10 else ""
        return Message(
            dest,
            f"*{task.title}* slipped {p.get('days')} day(s) in Jira, so {len(changes)} "
            f"dependent task(s) moved:\n{lines}{more}\n{settings.base_url}/tasks/{task.id}",
        )
    raise UnknownEvent(f"unknown event type {event.event_type!r}")


def _task(session: Session, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise Undeliverable(f"task {task_id} no longer exists")
    return task


def _destination(member: TeamMember | None, settings: Settings) -> str | None:
    """Slack user id in slack mode; "teams:<name>" in teams (channel) mode; "teams-dm:<email>"
    in teams_dm mode. None if unreachable."""
    if member is None or not member.is_active:
        return None
    if settings.notify_backend == "teams_dm":
        return TEAMS_DM_PREFIX + member.email.lower()
    if settings.notify_backend == "teams":
        return TEAMS_PREFIX + member.name
    return member.slack_user_id or None


def _person_or_am(session: Session, task: Task, settings: Settings) -> str:
    """Assignee if set, else the client's AM, else the triage channel."""
    if task.assignee_id is not None:
        dest = _destination(session.get(TeamMember, task.assignee_id), settings)
        if dest is None:
            raise Undeliverable(f"assignee {task.assignee_id} has no active Slack ID")
        return dest
    req = session.get(Request, task.request_id)
    return _am_slack(session, req.client_id if req else None, settings) or _triage(settings)


def _am_slack(session: Session, client_id: int | None, settings: Settings) -> str | None:
    if client_id is None:
        return None
    client = session.get(Client, client_id)
    if client is None or client.account_manager_id is None:
        return None
    return _destination(session.get(TeamMember, client.account_manager_id), settings)


def _triage(settings: Settings) -> str:
    if settings.notify_backend == "teams_dm":
        if not settings.teams_webhook_url:
            raise Undeliverable("no recipient and TEAMS_WEBHOOK_URL (triage channel) is not set")
        return TEAMS_PREFIX
    if settings.notify_backend == "teams":
        return TEAMS_PREFIX  # the Teams channel itself
    if not settings.slack_triage_channel:
        raise Undeliverable("no recipient and SLACK_TRIAGE_CHANNEL is not set")
    return settings.slack_triage_channel


# ---------------------------------------------------------------- processing


def backoff(attempts: int, settings: Settings) -> timedelta:
    seconds = settings.outbox_backoff_base_seconds * 2 ** (attempts - 1)
    return timedelta(seconds=min(seconds, settings.outbox_backoff_max_seconds))


def process_one(
    factory: sessionmaker[Session],
    notifier: Notifier,
    settings: Settings | None = None,
    **integrations: Any,
) -> bool:
    """Deliver at most one due event. Returns False when nothing is due."""
    settings = settings or get_settings()
    deps = Deps(notifier=notifier, settings=settings, **integrations)
    with factory.begin() as session:
        event = session.execute(
            select(OutboxEvent)
            .where(
                OutboxEvent.status == OutboxStatus.PENDING,
                OutboxEvent.next_attempt_at <= func.now(),
            )
            .order_by(OutboxEvent.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        ).scalar_one_or_none()
        if event is None:
            return False

        event.attempts += 1
        try:
            with session.begin_nested():  # a failed handler can't leave half-written rows
                deliver(session, event, deps)
        except Undeliverable as exc:
            event.status = OutboxStatus.SKIPPED
            event.last_error = str(exc)
            log.warning("outbox %s skipped: %s", event.id, exc)
        except Exception as exc:  # noqa: BLE001 - any send failure is retried, then dead-lettered
            event.last_error = f"{type(exc).__name__}: {exc}"[:2000]
            if event.attempts >= settings.outbox_max_attempts or isinstance(exc, UnknownEvent):
                event.status = OutboxStatus.FAILED
                log.error("outbox %s failed permanently: %s", event.id, exc)
            else:
                event.next_attempt_at = func.now() + backoff(event.attempts, settings)
                log.warning("outbox %s attempt %s failed: %s", event.id, event.attempts, exc)
        else:
            event.status = OutboxStatus.SENT
            event.sent_at = func.now()
            event.last_error = None
    return True


def run_forever(factory: sessionmaker[Session], notifier: Notifier, settings: Settings,
                **integrations: Any) -> None:
    from app.wake import OUTBOX, Waiter

    log.info("outbox worker started with %s", sorted(k for k, v in integrations.items() if v))
    waiter = Waiter(settings.database_url, OUTBOX)
    last_purge = 0.0
    while True:
        try:
            while process_one(factory, notifier, settings, **integrations):
                pass
            if time.monotonic() - last_purge > 3600:  # hourly housekeeping
                from app.playbooks import queue_review_reminders
                from app.privacy import purge_closed_bodies

                with factory.begin() as s:
                    n = purge_closed_bodies(s, settings.retention_days)
                    r = queue_review_reminders(s, settings.playbook_review_days)
                if n or r:
                    log.info("housekeeping: purged %s bodies, %s playbook reminders", n, r)
                last_purge = time.monotonic()
        except Exception:
            log.exception("outbox loop error")
        waiter.wait(settings.outbox_poll_seconds)  # woken at once by outbox.enqueue


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    from app.db import SessionLocal

    run_forever(SessionLocal, build_notifier(settings), settings, **build_integrations(settings))


def build_notifier(settings: Settings) -> Notifier:
    if settings.notify_backend == "teams_dm":
        need = (settings.ms_tenant_id, settings.ms_client_id, settings.ms_client_secret,
                settings.ms_refresh_token)
        if not all(need):
            raise SystemExit("NOTIFY_BACKEND=teams_dm needs MS_TENANT_ID, MS_CLIENT_ID, "
                             "MS_CLIENT_SECRET and MS_REFRESH_TOKEN")
        from app.notify import TeamsGraphNotifier, TeamsWebhookNotifier

        channel = TeamsWebhookNotifier(settings.teams_webhook_url) \
            if settings.teams_webhook_url else None
        return TeamsGraphNotifier(*need, channel=channel)
    if settings.notify_backend == "teams":
        if not settings.teams_webhook_url:
            raise SystemExit("NOTIFY_BACKEND=teams needs TEAMS_WEBHOOK_URL")
        from app.notify import TeamsWebhookNotifier

        return TeamsWebhookNotifier(settings.teams_webhook_url)
    if not settings.slack_bot_token:
        raise SystemExit("SLACK_BOT_TOKEN is not set")
    from app.notify import SlackNotifier

    return SlackNotifier(settings.slack_bot_token)


def build_integrations(settings: Settings) -> dict[str, Any]:
    """Real clients for whichever integrations are configured; the rest stay None."""
    out: dict[str, Any] = {}
    if settings.jira_site and settings.jira_email and settings.jira_api_token:
        from app.jira import JiraRestClient

        out["jira"] = JiraRestClient(settings.jira_site, settings.jira_email,
                                     settings.jira_api_token)
    if settings.fireflies_api_key:
        from app.fireflies import FirefliesApiClient

        out["fireflies"] = FirefliesApiClient(settings.fireflies_api_key)
    if settings.twilio_account_sid and settings.twilio_auth_token:
        from app.whatsapp import GatewayTranscriber, TwilioMediaFetcher

        out["media"] = TwilioMediaFetcher(settings.twilio_account_sid, settings.twilio_auth_token)
        if settings.llm_base_url:
            out["transcriber"] = GatewayTranscriber(settings)
    return out


if __name__ == "__main__":
    main()
