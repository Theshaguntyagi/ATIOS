"""The only code allowed to change tasks.status.

Invariants:
- tasks.remaining_parents == number of parents not in DONE (for dispatched tasks).
- Status changes, counter changes and outbox events for one action commit together.
- Child rows are always locked in ascending id order, so concurrent parent completions
  serialize on shared children without deadlocking.
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.contracts import DispatchPayload
from app.enums import RequestStatus, TaskStatus
from app.models import Client, Request, Task, TaskEdge
from app.outbox import EventType, enqueue

S = TaskStatus

# Transitions a user (specialist/AM) may request.
ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    S.DRAFT: frozenset(),  # only dispatch_request() moves drafts
    S.BLOCKED: frozenset(),  # only the engine unblocks
    S.READY: frozenset({S.IN_PROGRESS}),
    S.IN_PROGRESS: frozenset({S.READY, S.IN_REVIEW, S.DONE}),
    S.IN_REVIEW: frozenset({S.IN_PROGRESS, S.DONE}),
    S.DONE: frozenset({S.IN_PROGRESS}),  # reopen
}


class InvalidTransition(Exception):
    pass


class InvalidRequestState(Exception):
    pass


# ---------------------------------------------------------------- draft & dispatch


def create_draft(session: Session, payload: DispatchPayload, actor: str = audit.SYSTEM) -> list[Task]:
    """Stage a validated graph as DRAFT tasks for AM review."""
    req = _lock_request(session, payload.request_id)
    if req.status not in (RequestStatus.RECEIVED, RequestStatus.FAILED):
        raise InvalidRequestState(f"request {req.id} is {req.status}, cannot draft")
    tasks = _insert_graph(session, req, payload)
    audit.record(session, actor, "request", req.id, "drafted", task_count=len(tasks))
    enqueue(session, EventType.DRAFT_READY, {"request_id": req.id, "task_count": len(tasks)})
    session.flush()
    return tasks


def replace_draft(session: Session, payload: DispatchPayload, actor: str = audit.SYSTEM) -> list[Task]:
    """AM edit of a staged draft: swap the whole graph atomically.

    Rebuilding from a validated DispatchPayload keeps remaining_parents and acyclicity correct
    without incremental edge surgery."""
    req = _lock_request(session, payload.request_id)
    if req.status != RequestStatus.DRAFTED:
        raise InvalidRequestState(f"request {req.id} is {req.status}, cannot edit draft")
    for task in session.execute(select(Task).where(Task.request_id == req.id)).scalars():
        session.delete(task)  # edges cascade
    session.flush()
    tasks = _insert_graph(session, req, payload)
    audit.record(session, actor, "request", req.id, "draft_edited", task_count=len(tasks))
    session.flush()
    return tasks


def _insert_graph(session: Session, req: Request, payload: DispatchPayload) -> list[Task]:
    tasks: dict[str, Task] = {}
    for spec in payload.tasks:
        task = Task(
            request_id=req.id,
            temp_id=spec.temp_id,
            title=spec.title,
            description=spec.description,
            role=spec.role,
            deliverable_template=spec.deliverable_template,
            assignee_id=spec.assignee_id,
            estimated_hours=spec.estimated_hours,
            requires_jira=spec.requires_jira,
            status=S.DRAFT,
            remaining_parents=len(spec.depends_on),
        )
        session.add(task)
        tasks[spec.temp_id] = task
    session.flush()

    for spec in payload.tasks:
        for parent_temp in spec.depends_on:
            session.add(
                TaskEdge(parent_id=tasks[parent_temp].id, child_id=tasks[spec.temp_id].id)
            )

    req.status = RequestStatus.DRAFTED
    req.summary = payload.summary
    req.priority = payload.priority
    req.failure_reason = None
    return list(tasks.values())


def dispatch_request(session: Session, request_id: int, actor: str = audit.SYSTEM) -> list[Task]:
    """AM approval: DRAFT -> READY (no parents) or BLOCKED (has parents)."""
    req = _lock_request(session, request_id)
    if req.status != RequestStatus.DRAFTED:
        raise InvalidRequestState(f"request {req.id} is {req.status}, cannot dispatch")

    tasks = (
        session.execute(
            select(Task)
            .where(Task.request_id == req.id)
            .order_by(Task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    for task in tasks:
        if task.status != S.DRAFT:
            raise InvalidRequestState(f"task {task.id} is {task.status}, expected draft")
        target = S.READY if task.remaining_parents == 0 else S.BLOCKED
        _set_status(session, task, target, actor)
        if target == S.READY:
            _notify_ready(session, task)

    req.status = RequestStatus.DISPATCHED
    audit.record(session, actor, "request", req.id, "dispatched", task_count=len(tasks))
    session.flush()
    return list(tasks)


def reject_draft(
    session: Session, request_id: int, reason: str | None = None, actor: str = audit.SYSTEM
) -> None:
    req = _lock_request(session, request_id)
    if req.status != RequestStatus.DRAFTED:
        raise InvalidRequestState(f"request {req.id} is {req.status}, cannot reject")
    for task in session.execute(select(Task).where(Task.request_id == req.id)).scalars():
        session.delete(task)  # edges cascade
    req.status = RequestStatus.REJECTED
    req.failure_reason = reason
    audit.record(session, actor, "request", req.id, "rejected", reason=reason)
    session.flush()


# ---------------------------------------------------------------- user transitions


def transition_status(
    session: Session, task_id: int, to_status: TaskStatus, actor: str = audit.SYSTEM
) -> Task:
    """Apply a user-requested status change, plus any downstream unblock/re-block."""
    task = _lock_task(session, task_id)
    from_status = task.status
    if to_status not in ALLOWED_TRANSITIONS[from_status]:
        raise InvalidTransition(f"task {task_id}: {from_status} -> {to_status} not allowed")

    if to_status == S.READY and task.remaining_parents > 0:
        # "Un-starting" a task whose parent was reopened meanwhile: it must wait again.
        to_status = S.BLOCKED
    _set_status(session, task, to_status, actor)
    if to_status == S.DONE:
        _release_children(session, task)
    elif from_status == S.DONE:
        _reblock_children(session, task)
    session.flush()
    return task


class ExternalStatusConflict(Exception):
    """An external system (Jira) reports a status ATIOS can't reach (e.g. task still Blocked)."""


def system_transition(
    session: Session, task_id: int, target: TaskStatus, actor: str
) -> list[TaskStatus]:
    """Move a task to `target` for an external system by walking legal user transitions.

    Jira can jump To Do -> Done; ALLOWED_TRANSITIONS stays strict for people, so we take the
    shortest legal path (e.g. ready -> in_progress -> done), applying every cascade on the way.
    Returns the statuses passed through ([] if already there)."""
    task = _lock_task(session, task_id)
    if task.status == target:
        return []
    if task.status in (S.DRAFT, S.BLOCKED):
        raise ExternalStatusConflict(
            f"task {task_id} is {task.status} in ATIOS; external system reports {target}"
        )
    path = _shortest_path(task.status, target)
    if path is None:
        raise ExternalStatusConflict(f"task {task_id}: no legal path {task.status} -> {target}")
    for step in path:
        transition_status(session, task_id, step, actor=actor)
    return path


def _shortest_path(start: TaskStatus, goal: TaskStatus) -> list[TaskStatus] | None:
    from collections import deque

    prev: dict[TaskStatus, TaskStatus | None] = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        if node == goal:
            path = []
            while prev[node] is not None:
                path.append(node)
                node = prev[node]  # type: ignore[assignment]
            return path[::-1]
        for nxt in sorted(ALLOWED_TRANSITIONS[node]):
            if nxt not in prev:
                prev[nxt] = node
                queue.append(nxt)
    return None


# ---------------------------------------------------------------- internals


def _release_children(session: Session, parent: Task) -> None:
    for child in _lock_children(session, parent.id):
        child.remaining_parents -= 1
        session.flush()  # surface CHECK violation (counter < 0) immediately
        if child.remaining_parents == 0 and child.status == S.BLOCKED:
            _set_status(session, child, S.READY, audit.SYSTEM, cause=parent.id)
            _notify_ready(session, child)


def _reblock_children(session: Session, parent: Task) -> None:
    for child in _lock_children(session, parent.id):
        child.remaining_parents += 1
        if child.status == S.READY:
            _set_status(session, child, S.BLOCKED, audit.SYSTEM, cause=parent.id)
        elif child.status in (S.IN_PROGRESS, S.IN_REVIEW, S.DONE):
            enqueue(
                session,
                EventType.UPSTREAM_REOPENED,
                {
                    "task_id": child.id,
                    "assignee_id": child.assignee_id,
                    "reopened_parent_id": parent.id,
                },
            )
    session.flush()


def _lock_children(session: Session, parent_id: int) -> Sequence[Task]:
    child_ids = select(TaskEdge.child_id).where(TaskEdge.parent_id == parent_id)
    return (
        session.execute(
            select(Task)
            .where(Task.id.in_(child_ids))
            .order_by(Task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )


def _lock_task(session: Session, task_id: int) -> Task:
    task = session.execute(
        select(Task)
        .where(Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if task is None:
        raise LookupError(f"task {task_id} not found")
    return task


def _lock_request(session: Session, request_id: int) -> Request:
    req = session.execute(
        select(Request)
        .where(Request.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if req is None:
        raise LookupError(f"request {request_id} not found")
    return req


def _set_status(
    session: Session, task: Task, status: TaskStatus, actor: str, cause: int | None = None
) -> None:
    # Callers hold a FOR UPDATE lock on `task`, so this read-modify-write is safe.
    if task.status == status:
        return
    data = {"from": task.status.value, "to": status.value}
    if cause is not None:
        data["because_of_task"] = cause
    audit.record(session, actor, "task", task.id, "status_changed", **data)
    task.status = status


def _notify_ready(session: Session, task: Task) -> None:
    enqueue(
        session,
        EventType.TASK_READY,
        {"task_id": task.id, "assignee_id": task.assignee_id, "title": task.title},
    )
    if task.requires_jira and not task.jira_key:
        req = session.get(Request, task.request_id)
        client = session.get(Client, req.client_id) if req and req.client_id else None
        if client is not None and client.jira_sync_enabled:
            # Created when the work can start (PRD), idempotent in the worker.
            enqueue(session, EventType.JIRA_CREATE_ISSUE, {"task_id": task.id})
