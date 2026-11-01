"""Prompt feedback loop (12.4) and periodic playbook refresh (12.5).

- Lessons: short rules AMs write after correcting AI drafts. Stored in client.playbook["lessons"]
  and injected into every future prompt for that client (see decompose.build_messages).
- Review: each playbook should be re-checked every PLAYBOOK_REVIEW_DAYS. Stale playbooks show on
  /ops/ai, and the client's AM gets a Slack reminder at most once a week.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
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
    """Reviewed longer ago than `days`; never-reviewed clients count from when they were added
    (so go-live doesn't send every AM a reminder for every client at once)."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    return list(session.scalars(
        select(Client).where(or_(
            and_(Client.playbook_reviewed_at.is_(None), Client.created_at < cutoff),
            Client.playbook_reviewed_at < cutoff,
        )).order_by(Client.name)))


def template_problems(templates: dict[str, Any]) -> dict[str, str]:
    """Chain templates that can't be expanded safely: {name: problem}. Such templates are
    hidden from the AI (instead of every request failing as an 'AI error')."""
    from app.contracts import find_cycle
    from app.enums import Role

    roles = {r.value for r in Role}
    problems: dict[str, str] = {}
    for name, tpl in templates.items():
        chain = tpl.get("tasks") if isinstance(tpl, dict) else None
        if chain is None:
            continue
        if not isinstance(chain, list) or not chain:
            problems[name] = "`tasks` must be a non-empty list"
            continue
        keys = [str(s.get("key", "")) if isinstance(s, dict) else "" for s in chain]
        if any(not k for k in keys) or len(set(keys)) != len(keys):
            problems[name] = "every step needs a unique `key`"
            continue
        for step in chain:
            if step.get("role") not in roles:
                problems[name] = f"step {step['key']}: unknown role {step.get('role')!r}"
                break
            if not str(step.get("title", "")).strip():
                problems[name] = f"step {step['key']}: missing title"
                break
            unknown = set(step.get("depends_on", [])) - set(keys)
            if unknown:
                problems[name] = f"step {step['key']}: depends on unknown {sorted(unknown)}"
                break
        else:
            if find_cycle({s["key"]: list(s.get("depends_on", [])) for s in chain}):
                problems[name] = "steps depend on each other in a loop"
    return problems


def usable_templates(templates: dict[str, Any]) -> dict[str, Any]:
    bad = template_problems(templates)
    return {k: v for k, v in templates.items() if k not in bad}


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
