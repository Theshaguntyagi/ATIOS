"""Changes to a live task that don't touch its status: details, assignee, due date, hours.

Status stays with state_machine.transition_status. Every change here is audited, and a new
assignee is told through the outbox (Slack/Teams + the in-app bell). Comment @mentions and
hand-offs to review notify people the same way.
"""

import re
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, notifications
from app.audit import member_actor
from app.enums import TaskStatus
from app.models import Client, Task, TeamMember
from app.outbox import EventType, enqueue


class EditError(ValueError):
    pass


def update_task(s: Session, task_id: int, by: TeamMember, *, title: str, description: str,
                assignee_id: int | None, due_date: date | None,
                estimated_hours: Decimal | None) -> list[str]:
    """Apply edits to a dispatched task. Returns the names of the fields that changed."""
    task = s.execute(select(Task).where(Task.id == task_id).with_for_update()
                     .execution_options(populate_existing=True)).scalar_one_or_none()
    if task is None:
        raise EditError("task not found")
    if task.status == TaskStatus.DRAFT:
        raise EditError("edit draft tasks on the request page before approving")
    title = title.strip()
    if not title:
        raise EditError("title can't be empty")
    if estimated_hours is not None and not (Decimal(0) <= estimated_hours <= 1000):
        raise EditError("hours must be between 0 and 1000")
    if assignee_id is not None:
        person = s.get(TeamMember, assignee_id)
        if person is None or not person.is_active:
            raise EditError("that person isn't on the active team")

    new: dict[str, Any] = {"title": title[:300], "description": description.strip(),
                           "assignee_id": assignee_id, "due_date": due_date,
                           "estimated_hours": estimated_hours}
    changes: dict[str, Any] = {}
    for field, value in new.items():
        old = getattr(task, field)
        if old != value:
            changes[field] = {"from": _plain(old), "to": _plain(value)}
            setattr(task, field, value)
    if not changes:
        return []
    audit.record(s, member_actor(by.id), "task", task.id, "edited", **changes)
    if "assignee_id" in changes and assignee_id is not None and task.status != TaskStatus.DONE:
        enqueue(s, EventType.TASK_ASSIGNED,
                {"task_id": task.id, "member_id": assignee_id, "by": by.id})
    s.flush()
    return list(changes)


def _plain(v: Any) -> Any:
    if isinstance(v, (date, Decimal)):
        return str(v)
    return v


def mentioned(s: Session, text: str) -> list[TeamMember]:
    """Active people named with @First or @First Last (case-insensitive)."""
    found = []
    lowered = text.lower()
    for person in s.scalars(select(TeamMember).where(TeamMember.is_active.is_(True))):
        full = person.name.lower()
        first = full.split()[0] if full.split() else full
        for handle in (full, first):
            if re.search(r"(?<![\w@])@" + re.escape(handle) + r"(?![\w])", lowered):
                found.append(person)
                break
    return found


def on_comment(s: Session, task: Task, client: Client | None, by: TeamMember,
               text: str) -> None:
    excerpt = " ".join(text.split())[:200]
    told: set[int] = {by.id}
    for person in mentioned(s, text):
        if person.id not in told:
            enqueue(s, EventType.MENTIONED,
                    {"task_id": task.id, "member_id": person.id, "by": by.id,
                     "excerpt": excerpt})
            told.add(person.id)
    # The assignee and the assistant manager hear about comments on the task (in-app only).
    for mid in (task.assignee_id, client.account_manager_id if client else None):
        if mid is not None and mid not in told:
            notifications.notify(s, mid, "comment", f"{by.name} commented on “{task.title}”",
                                 f"/tasks/{task.id}#comments", excerpt)
            told.add(mid)


def on_status(s: Session, task: Task, client: Client | None, by: TeamMember,
              target: TaskStatus) -> None:
    """Tell the assistant manager when work is handed to review or finished."""
    if client is None or target not in (TaskStatus.IN_REVIEW, TaskStatus.DONE):
        return
    verb = "sent to review" if target == TaskStatus.IN_REVIEW else "finished"
    notifications.notify(s, client.account_manager_id, "status",
                         f"{by.name} {verb} “{task.title}”", f"/tasks/{task.id}", skip=by.id)
