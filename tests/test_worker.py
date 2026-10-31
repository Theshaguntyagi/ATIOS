import threading
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.contracts import DispatchPayload
from app.enums import AccessLevel, OutboxStatus, Role, Source
from app.models import Client, OutboxEvent, Request, Task, TeamMember
from app.notify import FakeNotifier
from app.outbox import EventType, enqueue
from app.state_machine import create_draft, dispatch_request
from app.worker import backoff, process_one
from tests.conftest import payload

SETTINGS = Settings(slack_triage_channel="", outbox_max_attempts=3)


def seed_people(factory) -> dict[str, int]:
    with factory.begin() as s:
        am = TeamMember(
            email="am@x.com", name="Amy", role=Role.ACCOUNT_MANAGER,
            access_level=AccessLevel.AM, slack_user_id="U_AM",
        )
        designer = TeamMember(email="d@x.com", name="Dee", role=Role.DESIGNER, slack_user_id="U_D")
        no_slack = TeamMember(email="n@x.com", name="Nob", role=Role.DESIGNER)
        s.add_all([am, designer, no_slack])
        s.flush()
        client = Client(name="Acme", account_manager_id=am.id)
        s.add(client)
        s.flush()
        req = Request(client_id=client.id, source=Source.GMAIL, external_id="m1")
        s.add(req)
        s.flush()
        return {"am": am.id, "designer": designer.id, "no_slack": no_slack.id, "request": req.id}


def dispatch_one_task(factory, request_id, assignee_id=None) -> int:
    data = payload(request_id, {"a": []})
    data["tasks"][0]["assignee_id"] = assignee_id
    with factory.begin() as s:
        (t,) = create_draft(s, DispatchPayload.model_validate(data))
    with factory.begin() as s:
        dispatch_request(s, request_id)
    return t.id


def drain(factory, notifier, settings=SETTINGS) -> int:
    n = 0
    while process_one(factory, notifier, settings):
        n += 1
    return n


def outbox(factory) -> list[OutboxEvent]:
    with factory() as s:
        return list(s.execute(select(OutboxEvent).order_by(OutboxEvent.id)).scalars())


def make_due(factory) -> None:
    with factory.begin() as s:
        s.execute(update(OutboxEvent).values(next_attempt_at=OutboxEvent.created_at))


def test_draft_and_ready_alerts_reach_the_right_people(factory):
    ids = seed_people(factory)
    task_id = dispatch_one_task(factory, ids["request"], assignee_id=ids["designer"])
    notifier = FakeNotifier()

    assert drain(factory, notifier) == 2  # draft_ready + task_ready
    dests = [d for d, _ in notifier.sent]
    assert dests == ["U_AM", "U_D"]
    assert f"/tasks/{task_id}" in notifier.sent[1][1]
    assert all(e.status == OutboxStatus.SENT and e.sent_at for e in outbox(factory))


def test_unassigned_task_alert_goes_to_client_am(factory):
    ids = seed_people(factory)
    dispatch_one_task(factory, ids["request"], assignee_id=None)
    notifier = FakeNotifier()
    drain(factory, notifier)
    assert [d for d, _ in notifier.sent] == ["U_AM", "U_AM"]


def test_assignee_without_slack_id_is_skipped_not_retried(factory):
    ids = seed_people(factory)
    dispatch_one_task(factory, ids["request"], assignee_id=ids["no_slack"])
    drain(factory, FakeNotifier())
    task_ready = next(e for e in outbox(factory) if e.event_type == EventType.TASK_READY)
    assert task_ready.status == OutboxStatus.SKIPPED
    assert "no active Slack ID" in task_ready.last_error


def test_unknown_sender_draft_goes_to_triage_channel_or_skips(factory):
    with factory.begin() as s:
        req = Request(source=Source.GMAIL, external_id="stranger")
        s.add(req)
        s.flush()
        enqueue(s, EventType.DRAFT_READY, {"request_id": req.id, "task_count": 2})

    with_triage = FakeNotifier()
    drain(factory, with_triage, Settings(slack_triage_channel="C_TRIAGE"))
    assert with_triage.sent[0][0] == "C_TRIAGE"


def test_unknown_sender_without_triage_channel_is_skipped(factory):
    with factory.begin() as s:
        req = Request(source=Source.GMAIL, external_id="stranger")
        s.add(req)
        s.flush()
        enqueue(s, EventType.DRAFT_READY, {"request_id": req.id})
    drain(factory, FakeNotifier())
    assert outbox(factory)[0].status == OutboxStatus.SKIPPED


def test_send_failure_backs_off_then_dead_letters(factory):
    ids = seed_people(factory)
    dispatch_one_task(factory, ids["request"], assignee_id=ids["designer"])
    flaky = FakeNotifier(fail_with=ConnectionError("slack down"))

    drain(factory, flaky)  # attempt 1 for both events
    events = outbox(factory)
    assert all(e.status == OutboxStatus.PENDING and e.attempts == 1 for e in events)
    assert all(e.next_attempt_at > e.created_at for e in events)
    assert drain(factory, flaky) == 0  # not due yet: backoff respected

    for _ in range(SETTINGS.outbox_max_attempts - 1):
        make_due(factory)
        drain(factory, flaky)
    events = outbox(factory)
    assert all(e.status == OutboxStatus.FAILED for e in events)
    assert all(e.attempts == SETTINGS.outbox_max_attempts for e in events)
    assert "slack down" in events[0].last_error


def test_failure_then_recovery_sends_once(factory):
    ids = seed_people(factory)
    dispatch_one_task(factory, ids["request"], assignee_id=ids["designer"])
    notifier = FakeNotifier(fail_with=TimeoutError("slow"))
    drain(factory, notifier)
    notifier.fail_with = None
    make_due(factory)
    assert drain(factory, notifier) == 2
    assert len(notifier.sent) == 2


def test_unknown_event_type_is_dead_lettered_immediately(factory):
    with factory.begin() as s:
        enqueue(s, "made_up_event", {})
    drain(factory, FakeNotifier())
    (e,) = outbox(factory)
    assert (e.status, e.attempts) == (OutboxStatus.FAILED, 1)


def test_backoff_is_exponential_and_capped():
    s = Settings(outbox_backoff_base_seconds=30, outbox_backoff_max_seconds=600)
    assert [backoff(n, s).total_seconds() for n in (1, 2, 3, 6)] == [30, 60, 120, 600]


def test_concurrent_workers_send_each_event_exactly_once(factory: sessionmaker[Session]):
    ids = seed_people(factory)
    with factory.begin() as s:
        for i in range(40):
            req = Request(client_id=None, source=Source.MANUAL, external_id=f"bulk-{i}")
            s.add(req)
            s.flush()
            t = Task(request_id=req.id, temp_id="a", title=f"T{i}", role=Role.DESIGNER,
                     assignee_id=ids["designer"])
            s.add(t)
            s.flush()
            enqueue(s, EventType.TASK_READY, {"task_id": t.id})

    notifier = FakeNotifier()
    lock = threading.Lock()
    original = notifier.send

    def thread_safe_send(dest, text, blocks=None):
        with lock:
            original(dest, text, blocks)

    notifier.send = thread_safe_send  # type: ignore[method-assign]
    workers = 4
    barrier = threading.Barrier(workers)

    def work() -> None:
        barrier.wait()
        drain(factory, notifier)

    with ThreadPoolExecutor(workers) as pool:
        for fut in [pool.submit(work) for _ in range(workers)]:
            fut.result()

    texts = [t for _, t in notifier.sent]
    assert len(texts) == 40
    assert len(set(texts)) == 40  # no duplicates
    assert all(e.status == OutboxStatus.SENT for e in outbox(factory))
