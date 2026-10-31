"""PRD defect #1: parents finishing at the same moment must unblock the child exactly once,
and overlapping fan-ins must not deadlock. Each worker uses its own connection and they are
released together by a barrier, so the transactions genuinely overlap."""

import threading
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.orm import Session, sessionmaker

from app.enums import TaskStatus as S
from app.outbox import EventType
from app.state_machine import transition_status
from tests.conftest import new_request
from tests.test_state_machine import draft_and_dispatch, events, move, task

ROUNDS = 10


def finish_concurrently(factory: sessionmaker[Session], task_ids: list[int]) -> None:
    barrier = threading.Barrier(len(task_ids))

    def finish(task_id: int) -> None:
        barrier.wait()
        with factory.begin() as s:
            transition_status(s, task_id, S.DONE)

    with ThreadPoolExecutor(len(task_ids)) as pool:
        for fut in [pool.submit(finish, t) for t in task_ids]:
            fut.result()  # re-raise any worker error (e.g. deadlock)


def test_fan_in_unblocks_exactly_once(factory):
    parents = [f"p{i}" for i in range(5)]
    for rnd in range(ROUNDS):
        req = new_request(factory, f"fan-in-{rnd}")
        ids = draft_and_dispatch(factory, req, {**{p: [] for p in parents}, "child": parents})
        for p in parents:
            move(factory, ids[p], S.IN_PROGRESS)

        finish_concurrently(factory, [ids[p] for p in parents])

        child = task(factory, ids["child"])
        assert (child.status, child.remaining_parents) == (S.READY, 0), f"round {rnd}"
        assert len(events(factory, EventType.TASK_READY, ids["child"])) == 1, f"round {rnd}"


def test_overlapping_fan_ins_do_not_deadlock(factory):
    # a and b both feed c and d: lock order must be consistent or Postgres reports a deadlock.
    for rnd in range(ROUNDS):
        req = new_request(factory, f"overlap-{rnd}")
        ids = draft_and_dispatch(factory, req, {"a": [], "b": [], "c": ["a", "b"], "d": ["a", "b"]})
        move(factory, ids["a"], S.IN_PROGRESS)
        move(factory, ids["b"], S.IN_PROGRESS)

        finish_concurrently(factory, [ids["a"], ids["b"]])

        for t in ("c", "d"):
            assert task(factory, ids[t]).status == S.READY, f"round {rnd} task {t}"
