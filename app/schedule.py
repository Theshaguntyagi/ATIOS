"""Date cascades (PRD 3a): when a task's due date slips, dependent tasks slip with it.

Rules
- Only slips are cascaded (new date later than the old one). Pulling a date earlier never
  pulls downstream deadlines in: those were promised to someone and stay put.
- Every not-Done task downstream (children, grandchildren, ...) that has a due date moves by
  the same number of days. Tasks without a due date are left alone, but the walk continues
  through them so their own children still move.
- Rows are locked in ascending id order, like the unblock engine, to avoid deadlocks.
- Only `due_date` is written here; status stays with app.state_machine.
"""

from collections import deque
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.enums import TaskStatus
from app.models import Request, Task, TaskEdge
from app.outbox import EventType, enqueue


def descendants(session: Session, task_id: int) -> list[int]:
    """Every task reachable from task_id through task_edges (not including it)."""
    seen: set[int] = set()
    queue = deque([task_id])
    while queue:
        tid = queue.popleft()
        for child in session.scalars(select(TaskEdge.child_id).where(TaskEdge.parent_id == tid)):
            if child not in seen and child != task_id:
                seen.add(child)
                queue.append(child)
    return sorted(seen)


def cascade_slip(session: Session, task_id: int, old: date | None, new: date | None,
                 actor: str) -> list[dict]:
    """Shift downstream due dates by (new - old) days when the date slipped.

    Returns the changes ({task_id, title, old, new}) and alerts the client's AM once."""
    if old is None or new is None or new <= old:
        return []
    delta = timedelta(days=(new - old).days)
    ids = descendants(session, task_id)
    if not ids:
        return []
    rows = session.scalars(
        select(Task).where(Task.id.in_(ids)).order_by(Task.id).with_for_update()
    ).all()
    changes = []
    for t in rows:
        if t.status == TaskStatus.DONE or t.due_date is None:
            continue
        before = t.due_date
        t.due_date = before + delta
        audit.record(session, actor, "task", t.id, "due_date_changed",
                     old=before.isoformat(), new=t.due_date.isoformat(), because_of=task_id)
        changes.append({"task_id": t.id, "title": t.title,
                        "old": before.isoformat(), "new": t.due_date.isoformat()})
    if changes:
        source = session.get(Task, task_id)
        req = session.get(Request, source.request_id) if source else None
        enqueue(session, EventType.TASKS_RESCHEDULED, {
            "task_id": task_id, "days": delta.days,
            "client_id": req.client_id if req else None, "changes": changes})
    return changes
