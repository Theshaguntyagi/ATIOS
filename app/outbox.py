from typing import Any

from sqlalchemy.orm import Session

from app.models import OutboxEvent


class EventType:
    TASK_READY = "task_ready"  # notify assignee: task can start
    UPSTREAM_REOPENED = "upstream_reopened"  # notify assignee: a parent was reopened
    DRAFT_READY = "draft_ready"  # notify AM: graph waiting for approval
    DECOMPOSITION_FAILED = "decomposition_failed"  # notify AM: break it down manually


def enqueue(session: Session, event_type: str, payload: dict[str, Any]) -> None:
    """Record a side effect in the caller's transaction. Sent later by the outbox worker."""
    session.add(OutboxEvent(event_type=event_type, payload=payload))
