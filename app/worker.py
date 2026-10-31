"""Outbox worker: delivers queued side effects. Run with `uv run python -m app.worker`.

Delivery is at-least-once: if the process dies after Slack accepts a message but before the
commit, that message is sent again on restart. Each event is claimed in its own transaction
with FOR UPDATE SKIP LOCKED, so several workers can run without double-sending.
"""

import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.enums import OutboxStatus
from app.models import Client, OutboxEvent, Request, Task, TeamMember
from app.notify import Notifier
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
        dest = _am_slack(session, req.client_id) or _triage(settings)
        return Message(
            dest,
            f"New draft to review: {p.get('task_count', '?')} tasks for request #{req.id}\n"
            f"{settings.base_url}/requests/{req.id}",
        )
    if event.event_type == EventType.DECOMPOSITION_FAILED:
        req = session.get(Request, p["request_id"])
        if req is None:
            raise Undeliverable(f"request {p['request_id']} no longer exists")
        dest = _am_slack(session, req.client_id) or _triage(settings)
        return Message(
            dest,
            f"Couldn't break down request #{req.id} automatically. "
            f"Please break it down manually:\n{settings.base_url}/requests/{req.id}",
        )
    raise UnknownEvent(f"unknown event type {event.event_type!r}")


def _task(session: Session, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise Undeliverable(f"task {task_id} no longer exists")
    return task


def _person_or_am(session: Session, task: Task, settings: Settings) -> str:
    """Assignee if set, else the client's AM, else the triage channel."""
    if task.assignee_id is not None:
        member = session.get(TeamMember, task.assignee_id)
        if member is None or not member.is_active or not member.slack_user_id:
            raise Undeliverable(f"assignee {task.assignee_id} has no active Slack ID")
        return member.slack_user_id
    req = session.get(Request, task.request_id)
    return _am_slack(session, req.client_id if req else None) or _triage(settings)


def _am_slack(session: Session, client_id: int | None) -> str | None:
    if client_id is None:
        return None
    client = session.get(Client, client_id)
    if client is None or client.account_manager_id is None:
        return None
    am = session.get(TeamMember, client.account_manager_id)
    return am.slack_user_id if am and am.is_active and am.slack_user_id else None


def _triage(settings: Settings) -> str:
    if not settings.slack_triage_channel:
        raise Undeliverable("no recipient and SLACK_TRIAGE_CHANNEL is not set")
    return settings.slack_triage_channel


# ---------------------------------------------------------------- processing


def backoff(attempts: int, settings: Settings) -> timedelta:
    seconds = settings.outbox_backoff_base_seconds * 2 ** (attempts - 1)
    return timedelta(seconds=min(seconds, settings.outbox_backoff_max_seconds))


def process_one(
    factory: sessionmaker[Session], notifier: Notifier, settings: Settings | None = None
) -> bool:
    """Deliver at most one due event. Returns False when nothing is due."""
    settings = settings or get_settings()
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
            msg = render(session, event, settings)
            notifier.send(msg.destination, msg.text)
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


def run_forever(factory: sessionmaker[Session], notifier: Notifier, settings: Settings) -> None:
    log.info("outbox worker started")
    while True:
        try:
            while process_one(factory, notifier, settings):
                pass
        except Exception:
            log.exception("outbox loop error")
        time.sleep(settings.outbox_poll_seconds)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    if not settings.slack_bot_token:
        raise SystemExit("SLACK_BOT_TOKEN is not set")
    from app.db import SessionLocal
    from app.notify import SlackNotifier

    run_forever(SessionLocal, SlackNotifier(settings.slack_bot_token), settings)


if __name__ == "__main__":
    main()
