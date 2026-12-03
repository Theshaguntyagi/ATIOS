"""Jira Cloud sync.

Outbound (ATIOS -> Jira): only issue creation, via the outbox (idempotent: we look the issue up
by an `atios-task-<id>` label before creating, so a retry never creates a duplicate).

Inbound (Jira -> ATIOS) via webhook: status, due date, worklogs. Status flows ONE way (Jira is
the source of truth for Jira-tracked work), so updates can't echo back and forth.

Unverified against a live Jira site: endpoint shapes follow the public REST v3 docs.
"""

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import audit
from app.enums import TaskStatus
from app.models import Client, JiraWorklog, OutboxEvent, Request, Task
from app.outbox import EventType, enqueue
from app.schedule import cascade_slip
from app.state_machine import ExternalStatusConflict, InvalidTransition, system_transition
from app.throttle import call as throttled

log = logging.getLogger("atios.jira")
ACTOR = "system:jira"

# Jira status *category* -> ATIOS status. Categories are stable across custom workflows.
CATEGORY_TO_STATUS = {
    "new": TaskStatus.READY,
    "indeterminate": TaskStatus.IN_PROGRESS,
    "done": TaskStatus.DONE,
}


class JiraClient(Protocol):
    def find_issue(self, label: str) -> tuple[str, str] | None:
        """Return (issue_id, key) of the issue carrying this label, if any."""

    def create_issue(
        self, project_key: str, summary: str, description: str, label: str
    ) -> tuple[str, str]:
        """Create a Task issue; return (issue_id, key)."""


def task_label(task_id: int) -> str:
    return f"atios-task-{task_id}"


class JiraRestClient:
    def __init__(self, site: str, email: str, token: str) -> None:
        import httpx2

        self._http = httpx2.Client(base_url=site.rstrip("/") + "/rest/api/3",
                                   auth=(email, token), timeout=30)

    def find_issue(self, label: str) -> tuple[str, str] | None:
        resp = throttled("jira", lambda: self._http.get(
            "/search/jql", params={"jql": f'labels = "{label}"', "fields": "key", "maxResults": 1}))
        resp.raise_for_status()
        issues = resp.json().get("issues", [])
        return (str(issues[0]["id"]), issues[0]["key"]) if issues else None

    def create_issue(
        self, project_key: str, summary: str, description: str, label: str
    ) -> tuple[str, str]:
        body = {"fields": {
            "project": {"key": project_key},
            "issuetype": {"name": "Task"},
            "summary": summary[:255],
            "labels": [label],
            "description": {"type": "doc", "version": 1, "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": description or summary}]}
            ]},
        }}
        resp = throttled("jira", lambda: self._http.post("/issue", json=body))
        resp.raise_for_status()
        data = resp.json()
        return str(data["id"]), data["key"]


# ---------------------------------------------------------------- outbound (outbox handler)


def handle_create_issue(session: Session, event: OutboxEvent, jira: JiraClient | None,
                        base_url: str) -> None:
    from app.worker import Undeliverable  # local import: worker imports this module

    task = session.execute(
        select(Task).where(Task.id == event.payload["task_id"]).with_for_update()
    ).scalar_one_or_none()
    if task is None:
        raise Undeliverable("task no longer exists")
    if task.jira_key:
        return  # already linked (retry after success, or found earlier)
    if jira is None:
        raise Undeliverable("Jira is not configured (JIRA_SITE / JIRA_EMAIL / JIRA_API_TOKEN)")
    req = session.get(Request, task.request_id)
    client = session.get(Client, req.client_id) if req and req.client_id else None
    if client is None or not client.jira_project_key:
        raise Undeliverable("client has no Jira project key")

    label = task_label(task.id)
    found = jira.find_issue(label)
    issue_id, key = found or jira.create_issue(
        client.jira_project_key, task.title,
        f"{task.description}\n\nATIOS: {base_url}/tasks/{task.id}".strip(), label,
    )
    task.jira_issue_id, task.jira_key = issue_id, key
    audit.record(session, ACTOR, "task", task.id, "jira_linked", key=key, reused=bool(found))


# ---------------------------------------------------------------- inbound (webhook)


def apply_webhook(session: Session, payload: dict[str, Any]) -> str:
    """Apply one Jira webhook event. Returns a short description for logs/tests."""
    event = payload.get("webhookEvent", "")
    if event in ("jira:issue_updated", "jira:issue_created"):
        return _apply_issue(session, payload.get("issue") or {})
    if event in ("worklog_created", "worklog_updated", "worklog_deleted"):
        return _apply_worklog(session, event, payload.get("worklog") or {})
    return f"ignored {event or 'unknown event'}"


def _find_task(session: Session, *, key: str | None = None, issue_id: str | None = None) -> Task | None:
    q = select(Task)
    if key:
        q = q.where(Task.jira_key == key)
    elif issue_id:
        q = q.where(Task.jira_issue_id == str(issue_id))
    else:
        return None
    return session.execute(q).scalar_one_or_none()


def _apply_issue(session: Session, issue: dict[str, Any]) -> str:
    task = _find_task(session, key=issue.get("key"), issue_id=issue.get("id"))
    if task is None:
        return "no linked task"
    fields = issue.get("fields") or {}
    notes = []

    new_due, why = effective_due_date(fields)
    if why != "absent" and new_due != task.due_date:
        old_due = task.due_date
        audit.record(session, ACTOR, "task", task.id, "due_date_changed",
                     old=old_due.isoformat() if old_due else None,
                     new=new_due.isoformat() if new_due else None, source=why)
        task.due_date = new_due
        notes.append(f"due {new_due}" + (" (sprint end)" if why == "sprint" else ""))
        moved = cascade_slip(session, task.id, old_due, new_due, ACTOR)
        if moved:
            notes.append(f"{len(moved)} downstream moved")

    # Remaining Estimate: fields.timetracking.remainingEstimateSeconds, else fields.timeestimate
    tt = fields.get("timetracking") or {}
    remaining_s = tt.get("remainingEstimateSeconds", fields.get("timeestimate"))
    if remaining_s is not None:
        new_rem = (Decimal(int(remaining_s)) / 3600).quantize(Decimal("0.01"))
        if new_rem != task.remaining_estimate_hours:
            task.remaining_estimate_hours = new_rem
            notes.append(f"remaining {new_rem}h")

    category = (((fields.get("status") or {}).get("statusCategory")) or {}).get("key")
    target = CATEGORY_TO_STATUS.get(category or "")
    if target is not None:
        try:
            path = system_transition(session, task.id, target, ACTOR)
            if path:
                notes.append("status " + " -> ".join(p.value for p in path))
        except (ExternalStatusConflict, InvalidTransition) as exc:
            audit.record(session, ACTOR, "task", task.id, "jira_status_conflict",
                         jira_category=category, detail=str(exc))
            enqueue(session, EventType.JIRA_CONFLICT,
                    {"task_id": task.id, "jira_key": task.jira_key, "detail": str(exc)})
            notes.append("status conflict")
    return f"{task.jira_key}: " + (", ".join(notes) or "no change")


def effective_due_date(fields: dict[str, Any]) -> tuple[date | None, str]:
    """The task's target date from a Jira issue: its own due date, else the end of the sprint
    it sits in (the latest open sprint if it was carried over). Returns (date, source) where
    source is "duedate", "sprint", "cleared" or "absent" (payload says nothing about dates)."""
    from app.config import get_settings

    due_raw = fields.get("duedate")
    if due_raw:
        return date.fromisoformat(str(due_raw)[:10]), "duedate"
    sprints = fields.get(get_settings().jira_sprint_field)
    if isinstance(sprints, list):
        ends = []
        for sp in sprints:
            if isinstance(sp, dict) and sp.get("endDate") and sp.get("state") != "closed":
                ends.append(date.fromisoformat(str(sp["endDate"])[:10]))
        if ends:
            return max(ends), "sprint"
    if "duedate" in fields:
        return None, "cleared"
    return None, "absent"


def _apply_worklog(session: Session, event: str, worklog: dict[str, Any]) -> str:
    wid = str(worklog.get("id") or "")
    if not wid:
        return "worklog without id"
    if event == "worklog_deleted":
        session.execute(delete(JiraWorklog).where(JiraWorklog.worklog_id == wid))
        return f"worklog {wid} deleted"
    task = _find_task(session, issue_id=worklog.get("issueId"))
    if task is None:
        return "worklog for unlinked issue"
    seconds = max(int(worklog.get("timeSpentSeconds") or 0), 0)
    session.execute(
        insert(JiraWorklog)
        .values(worklog_id=wid, task_id=task.id, seconds=seconds)
        .on_conflict_do_update(index_elements=["worklog_id"], set_={"seconds": seconds})
    )
    return f"worklog {wid} = {seconds}s on task {task.id}"
