"""Prompt feedback loop (12.4) and periodic playbook refresh (12.5).

- Lessons: short rules AMs write after correcting AI drafts. Stored in client.playbook["lessons"]
  and injected into every future prompt for that client (see decompose.build_messages).
- Review: each playbook should be re-checked every PLAYBOOK_REVIEW_DAYS. Stale playbooks show on
  /ops/ai, and the client's AM gets a Slack reminder at most once a week.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import audit
from app.models import Client
from app.outbox import EventType, enqueue

MAX_LESSONS = 25
MAX_LESSON_CHARS = 300
REMIND_EVERY = timedelta(days=7)


def add_lesson(session: Session, client_id: int, text: str, actor: str) -> list[str]:
    lesson = " ".join(text.split())[:MAX_LESSON_CHARS]
    if not lesson:
        raise ValueError("lesson is empty")
    client = session.execute(select(Client).where(Client.id == client_id).with_for_update()
                             ).scalar_one()
    lessons = [x for x in (client.playbook or {}).get("lessons", []) if x != lesson]
    lessons = [*lessons, lesson][-MAX_LESSONS:]
    client.playbook = {**(client.playbook or {}), "lessons": lessons}
    audit.record(session, actor, "client", client_id, "lesson_added", lesson=lesson)
    return lessons


def remove_lesson(session: Session, client_id: int, index: int, actor: str) -> None:
    client = session.execute(select(Client).where(Client.id == client_id).with_for_update()
                             ).scalar_one()
    lessons = list((client.playbook or {}).get("lessons", []))
    if 0 <= index < len(lessons):
        removed = lessons.pop(index)
        client.playbook = {**(client.playbook or {}), "lessons": lessons}
        audit.record(session, actor, "client", client_id, "lesson_removed", lesson=removed)


def mark_reviewed(session: Session, client_id: int, actor: str,
                  now: datetime | None = None) -> None:
    client = session.get(Client, client_id)
    client.playbook_reviewed_at = now or datetime.now(UTC)
    client.playbook_reminded_at = None
    audit.record(session, actor, "client", client_id, "playbook_reviewed")


def stale_clients(session: Session, days: int, now: datetime | None = None) -> list[Client]:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    return list(session.scalars(
        select(Client).where(or_(Client.playbook_reviewed_at.is_(None),
                                 Client.playbook_reviewed_at < cutoff)).order_by(Client.name)))


def queue_review_reminders(session: Session, days: int, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    n = 0
    for client in stale_clients(session, days, now):
        if client.account_manager_id is None:
            continue
        if client.playbook_reminded_at and now - client.playbook_reminded_at < REMIND_EVERY:
            continue
        enqueue(session, EventType.PLAYBOOK_REVIEW_DUE, {"client_id": client.id})
        client.playbook_reminded_at = now
        n += 1
    return n
