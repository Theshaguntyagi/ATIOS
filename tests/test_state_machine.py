import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.contracts import DispatchPayload
from app.enums import RequestStatus
from app.enums import TaskStatus as S
from app.models import OutboxEvent, Request, Task, TaskEdge
from app.outbox import EventType
from app.state_machine import (
    InvalidRequestState,
    InvalidTransition,
    create_draft,
    dispatch_request,
    reject_draft,
    transition_status,
)
from tests.conftest import payload


def draft_and_dispatch(factory: sessionmaker[Session], request_id: int, deps) -> dict[str, int]:
    """Create + dispatch a graph; return {temp_id: task id}."""
    with factory.begin() as s:
        tasks = create_draft(s, DispatchPayload.model_validate(payload(request_id, deps)))
        ids = {t.temp_id: t.id for t in tasks}
    with factory.begin() as s:
        dispatch_request(s, request_id)
    return ids


def move(factory, task_id, *statuses):
    for st in statuses:
        with factory.begin() as s:
            transition_status(s, task_id, st)


def task(factory, task_id) -> Task:
    with factory() as s:
        return s.get(Task, task_id)


def events(factory, event_type: str, task_id: int | None = None) -> list[OutboxEvent]:
    with factory() as s:
        q = select(OutboxEvent).where(OutboxEvent.event_type == event_type)
        if task_id is not None:
            q = q.where(OutboxEvent.payload["task_id"].as_integer() == task_id)
        return list(s.execute(q).scalars())


# ---------------------------------------------------------------- draft & dispatch


def test_create_draft_stages_graph(factory, seed):
    with factory.begin() as s:
        tasks = create_draft(
            s, DispatchPayload.model_validate(payload(seed["request"], {"a": [], "b": ["a"]}))
        )
        by = {t.temp_id: t for t in tasks}
    assert all(t.status == S.DRAFT for t in tasks)
    assert by["a"].remaining_parents == 0 and by["b"].remaining_parents == 1
    with factory() as s:
        assert s.get(Request, seed["request"]).status == RequestStatus.DRAFTED
        assert s.scalar(select(func.count()).select_from(TaskEdge)) == 1
    assert len(events(factory, EventType.DRAFT_READY)) == 1


def test_dispatch_sets_ready_and_blocked(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    assert task(factory, ids["a"]).status == S.READY
    assert task(factory, ids["b"]).status == S.BLOCKED
    assert len(events(factory, EventType.TASK_READY, ids["a"])) == 1
    assert events(factory, EventType.TASK_READY, ids["b"]) == []


def test_dispatch_twice_and_redraft_rejected(factory, seed):
    draft_and_dispatch(factory, seed["request"], {"a": []})
    with pytest.raises(InvalidRequestState), factory.begin() as s:
        dispatch_request(s, seed["request"])
    with pytest.raises(InvalidRequestState), factory.begin() as s:
        create_draft(s, DispatchPayload.model_validate(payload(seed["request"], {"z": []})))


def test_reject_draft_removes_tasks(factory, seed):
    with factory.begin() as s:
        create_draft(s, DispatchPayload.model_validate(payload(seed["request"], {"a": [], "b": ["a"]})))
    with factory.begin() as s:
        reject_draft(s, seed["request"], "duplicate of last week's request")
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Task)) == 0
        assert s.get(Request, seed["request"]).status == RequestStatus.REJECTED


# ---------------------------------------------------------------- transitions


@pytest.mark.parametrize(
    "path, illegal",
    [
        ([], S.DONE),  # ready -> done (must start first)
        ([], S.IN_REVIEW),
        ([S.IN_PROGRESS, S.DONE], S.READY),  # done -> ready
        ([S.IN_PROGRESS], S.BLOCKED),  # users can't block manually
    ],
)
def test_illegal_transitions_rejected(factory, seed, path, illegal):
    ids = draft_and_dispatch(factory, seed["request"], {"a": []})
    move(factory, ids["a"], *path)
    with pytest.raises(InvalidTransition), factory.begin() as s:
        transition_status(s, ids["a"], illegal)


def test_blocked_task_cannot_be_started(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    with pytest.raises(InvalidTransition), factory.begin() as s:
        transition_status(s, ids["b"], S.IN_PROGRESS)


def test_draft_task_cannot_be_started(factory, seed):
    with factory.begin() as s:
        (t,) = create_draft(s, DispatchPayload.model_validate(payload(seed["request"], {"a": []})))
    with pytest.raises(InvalidTransition), factory.begin() as s:
        transition_status(s, t.id, S.IN_PROGRESS)


def test_review_cycle_allowed(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": []})
    move(factory, ids["a"], S.IN_PROGRESS, S.IN_REVIEW, S.IN_PROGRESS, S.IN_REVIEW, S.DONE)
    assert task(factory, ids["a"]).status == S.DONE


# ---------------------------------------------------------------- unblock cascade


def test_single_parent_done_unblocks_child(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"], "c": ["b"]})
    move(factory, ids["a"], S.IN_PROGRESS, S.DONE)
    b, c = task(factory, ids["b"]), task(factory, ids["c"])
    assert (b.status, b.remaining_parents) == (S.READY, 0)
    assert (c.status, c.remaining_parents) == (S.BLOCKED, 1)  # only direct children unblock
    assert len(events(factory, EventType.TASK_READY, ids["b"])) == 1


def test_child_waits_for_all_parents(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": [], "c": ["a", "b"]})
    move(factory, ids["a"], S.IN_PROGRESS, S.DONE)
    assert task(factory, ids["c"]).status == S.BLOCKED
    move(factory, ids["b"], S.IN_PROGRESS, S.DONE)
    c = task(factory, ids["c"])
    assert (c.status, c.remaining_parents) == (S.READY, 0)
    assert len(events(factory, EventType.TASK_READY, ids["c"])) == 1


# ---------------------------------------------------------------- reopen


def test_reopen_reblocks_ready_child(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    move(factory, ids["a"], S.IN_PROGRESS, S.DONE)
    assert task(factory, ids["b"]).status == S.READY
    move(factory, ids["a"], S.IN_PROGRESS)  # reopen
    b = task(factory, ids["b"])
    assert (b.status, b.remaining_parents) == (S.BLOCKED, 1)
    move(factory, ids["a"], S.DONE)  # finishing again releases it again
    assert task(factory, ids["b"]).status == S.READY


def test_reopen_alerts_started_child_without_moving_it(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    move(factory, ids["a"], S.IN_PROGRESS, S.DONE)
    move(factory, ids["b"], S.IN_PROGRESS)
    move(factory, ids["a"], S.IN_PROGRESS)  # reopen
    b = task(factory, ids["b"])
    assert (b.status, b.remaining_parents) == (S.IN_PROGRESS, 1)
    (alert,) = events(factory, EventType.UPSTREAM_REOPENED, ids["b"])
    assert alert.payload["reopened_parent_id"] == ids["a"]
    # counter stays consistent: parent done again -> back to 0, status untouched
    move(factory, ids["a"], S.DONE)
    b = task(factory, ids["b"])
    assert (b.status, b.remaining_parents) == (S.IN_PROGRESS, 0)


def test_unstarting_child_of_reopened_parent_blocks_it(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    move(factory, ids["a"], S.IN_PROGRESS, S.DONE)
    move(factory, ids["b"], S.IN_PROGRESS)
    move(factory, ids["a"], S.IN_PROGRESS)  # reopen while b is being worked
    move(factory, ids["b"], S.READY)  # specialist un-starts b
    b = task(factory, ids["b"])
    assert (b.status, b.remaining_parents) == (S.BLOCKED, 1)
    move(factory, ids["a"], S.DONE)
    assert task(factory, ids["b"]).status == S.READY


def test_db_rejects_ready_with_open_parents(factory, seed):
    from sqlalchemy.exc import IntegrityError

    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    with pytest.raises(IntegrityError), factory.begin() as s:
        s.get(Task, ids["b"]).status = S.READY  # bypassing the state machine
        s.flush()


# ---------------------------------------------------------------- outbox atomicity


def test_outbox_and_status_roll_back_together(factory, seed):
    ids = draft_and_dispatch(factory, seed["request"], {"a": [], "b": ["a"]})
    move(factory, ids["a"], S.IN_PROGRESS)
    before = len(events(factory, EventType.TASK_READY))

    with pytest.raises(RuntimeError), factory.begin() as s:
        transition_status(s, ids["a"], S.DONE)
        raise RuntimeError("crash before commit")

    assert task(factory, ids["a"]).status == S.IN_PROGRESS
    assert task(factory, ids["b"]).status == S.BLOCKED
    assert len(events(factory, EventType.TASK_READY)) == before
