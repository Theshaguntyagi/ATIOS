from typing import Any

from sqlalchemy.orm import Session

from app.models import OutboxEvent


class EventType:
    TASK_READY = "task_ready"  # notify assignee: task can start
    UPSTREAM_REOPENED = "upstream_reopened"  # notify assignee: a parent was reopened
    DRAFT_READY = "draft_ready"  # notify AM: graph waiting for approval
    DECOMPOSITION_FAILED = "decomposition_failed"  # notify AM: break it down manually
    JIRA_CREATE_ISSUE = "jira_create_issue"  # create (or find) the Jira issue for a task
    JIRA_CONFLICT = "jira_conflict"  # notify AM: Jira status can't be applied in ATIOS
    FIREFLIES_FETCH = "fireflies_fetch"  # fetch a transcript and ingest it as a request
    TRANSCRIBE_MEDIA = "transcribe_media"  # voice note -> text, then release the request
    PLAYBOOK_REVIEW_DUE = "playbook_review_due"  # notify AM: playbook needs its periodic check
    TEST_MESSAGE = "test_message"  # admin-triggered check that alerts are delivered
    TASK_ASSIGNED = "task_assigned"  # notify a person: a live task was (re)assigned to them
    MENTIONED = "mentioned"  # notify a person: @mentioned in a task comment
    TASKS_RESCHEDULED = "tasks_rescheduled"  # notify AM: a slip moved downstream due dates


def enqueue(session: Session, event_type: str, payload: dict[str, Any]) -> None:
    """Record a side effect in the caller's transaction. Sent later by the outbox worker.

    Events that alert a person also get an in-app notification in the same transaction."""
    from app import notifications, wake

    session.add(OutboxEvent(event_type=event_type, payload=payload))
    notifications.from_event(session, event_type, payload)
    wake.signal(session, wake.OUTBOX)  # delivered on commit: the worker sends right away
