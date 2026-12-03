"""In-app notifications (the bell in the top bar).

Rows are written in the caller's transaction, so a notification exists exactly when the
change that caused it was committed. Outbox events that alert a person (Slack/Teams) get a
matching in-app row via `from_event`, called by `outbox.enqueue`; UI-only events (comments,
hand-offs to review) call `notify` directly.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.enums import AccessLevel
from app.models import Client, Notification, Request, Task, TeamMember


def notify(s: Session, member_id: int | None, kind: str, title: str, link: str = "",
           body: str = "", skip: int | None = None) -> None:
    """skip: don't notify the person who caused the event."""
    if member_id is None or member_id == skip:
        return
    s.add(Notification(member_id=member_id, kind=kind, title=title[:300], link=link[:300],
                       body=body[:2000]))


def request_label(req: Request) -> str:
    raw = req.raw_payload or {}
    return (raw.get("subject") or req.summary or f"Request #{req.id}").strip()[:120]


def account_managers(s: Session, client_id: int | None) -> list[int]:
    """The client's AM, or every admin when there is none (unmatched sender)."""
    client = s.get(Client, client_id) if client_id else None
    if client is not None and client.account_manager_id:
        return [client.account_manager_id]
    return list(s.scalars(select(TeamMember.id).where(
        TeamMember.access_level == AccessLevel.ADMIN, TeamMember.is_active.is_(True))))


def _task_people(s: Session, task: Task) -> list[int]:
    if task.assignee_id:
        return [task.assignee_id]
    req = s.get(Request, task.request_id)
    return account_managers(s, req.client_id if req else None)


def from_event(s: Session, event_type: str, p: dict[str, Any]) -> None:
    from app.outbox import EventType as E

    if event_type in (E.TASK_READY, E.UPSTREAM_REOPENED, E.JIRA_CONFLICT):
        task = s.get(Task, p["task_id"])
        if task is None:
            return
        if event_type == E.TASK_READY:
            kind, title = "ready", f"Ready to start: {task.title}"
        elif event_type == E.UPSTREAM_REOPENED:
            kind, title = "reopened", f"Work before “{task.title}” was reopened"
        else:
            kind, title = "jira", f"Jira change couldn't be applied to “{task.title}”"
        people = _task_people(s, task) if event_type != E.JIRA_CONFLICT else account_managers(
            s, s.get(Request, task.request_id).client_id)
        for mid in people:
            notify(s, mid, kind, title, f"/tasks/{task.id}")
    elif event_type in (E.DRAFT_READY, E.DECOMPOSITION_FAILED):
        req = s.get(Request, p["request_id"])
        if req is None:
            return
        if event_type == E.DRAFT_READY:
            kind = "draft"
            title = f"Draft ready to review: {request_label(req)}"
            body = f"{p.get('task_count', '?')} tasks proposed by ATIOS"
        else:
            kind, title = "failed", f"Needs manual breakdown: {request_label(req)}"
            body = req.failure_reason or ""
        for mid in account_managers(s, req.client_id):
            notify(s, mid, kind, title, f"/requests/{req.id}", body)
    elif event_type == E.PLAYBOOK_REVIEW_DUE:
        client = s.get(Client, p["client_id"])
        if client is not None:
            for mid in account_managers(s, client.id):
                notify(s, mid, "playbook", f"Time to review {client.name}'s playbook",
                       f"/clients/{client.id}")
    elif event_type in (E.TASK_ASSIGNED, E.MENTIONED):
        task = s.get(Task, p["task_id"])
        if task is None:
            return
        by = s.get(TeamMember, p.get("by")) if p.get("by") else None
        who = by.name if by else "Someone"
        if event_type == E.TASK_ASSIGNED:
            notify(s, p["member_id"], "assigned", f"{who} assigned you “{task.title}”",
                   f"/tasks/{task.id}", skip=p.get("by"))
        else:
            notify(s, p["member_id"], "mention", f"{who} mentioned you on “{task.title}”",
                   f"/tasks/{task.id}#comments", p.get("excerpt", ""), skip=p.get("by"))
    elif event_type == E.TASKS_RESCHEDULED:
        task = s.get(Task, p["task_id"])
        if task is None:
            return
        changes = p.get("changes") or []
        body = "; ".join(f"{c['title']} → {c['new']}" for c in changes[:5])
        for mid in account_managers(s, p.get("client_id")):
            notify(s, mid, "status", f"“{task.title}” slipped {p.get('days')} day(s): "
                   f"{len(changes)} dependent task(s) moved", f"/tasks/{task.id}", body)
        # Each moved task's assignee hears about their own new date.
        for c in changes:
            moved = s.get(Task, c["task_id"])
            if moved is not None and moved.assignee_id:
                notify(s, moved.assignee_id, "status",
                       f"New due date for “{moved.title}”: {c['new']}", f"/tasks/{moved.id}",
                       f"Moved because “{task.title}” slipped in Jira.")


def unread_count(s: Session, member_id: int) -> int:
    return s.scalar(select(func.count()).select_from(Notification).where(
        Notification.member_id == member_id, Notification.read_at.is_(None))) or 0


def recent(s: Session, member_id: int, limit: int = 50) -> list[Notification]:
    return list(s.scalars(select(Notification).where(Notification.member_id == member_id)
                          .order_by(Notification.id.desc()).limit(limit)))


def resolve(s: Session, link: str, kinds: tuple[str, ...] = ("draft", "failed")) -> None:
    """Mark everyone's notifications about something read once it's been dealt with
    (e.g. a draft was approved), so the bell only shows what still needs someone."""
    s.execute(update(Notification).where(Notification.link == link, Notification.kind.in_(kinds),
                                         Notification.read_at.is_(None))
              .values(read_at=datetime.now(UTC)))


def mark_read(s: Session, member_id: int, notification_id: int | None = None) -> None:
    q = update(Notification).where(Notification.member_id == member_id,
                                   Notification.read_at.is_(None))
    if notification_id is not None:
        q = q.where(Notification.id == notification_id)
    s.execute(q.values(read_at=datetime.now(UTC)))
