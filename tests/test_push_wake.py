"""Gmail push + LISTEN/NOTIFY wake-ups (PRD: AM alert within ~10 s)."""

import base64
import json

import pytest

from app import wake, webhooks
from app.config import get_settings
from app.enums import Source
from app.gmail import poll_mailboxes, renew_watches
from app.intake import InboundMessage, ingest_message
from app.models import Mailbox
from app.outbox import EventType, enqueue
from tests.test_intake import FakeGmail, inbound
from tests.test_web import make_client

PUSH_SA = "push@atios-project.iam.gserviceaccount.com"


@pytest.fixture
def waiter():
    w = wake.Waiter(get_settings().test_database_url, wake.GMAIL, wake.DECOMPOSE, wake.OUTBOX)
    w.wait(0)  # connect + LISTEN before anything is signalled
    yield w
    w.close()


def test_signal_is_delivered_only_on_commit(factory, waiter):
    with factory.begin() as s:
        wake.signal(s, wake.GMAIL, "a@x.com")
        assert waiter.wait(0.2) == []  # not committed yet
    assert waiter.wait(2) == ["a@x.com"]
    with pytest.raises(RuntimeError), factory.begin() as s:
        wake.signal(s, wake.GMAIL, "rolled-back")
        raise RuntimeError
    assert waiter.wait(0.3) == []


def test_new_request_wakes_decomposer_and_outbox_event_wakes_worker(factory, waiter):
    with factory.begin() as s:
        rid = ingest_message(s, InboundMessage(source=Source.GMAIL, external_id="w1",
                                               sender="a@b.com", subject="s", body_text="b"))
    assert waiter.wait(2) == [str(rid)]
    with factory.begin() as s:
        enqueue(s, EventType.DECOMPOSITION_FAILED, {"request_id": rid})
    assert waiter.wait(2) == [""]


def push_body(address):
    data = base64.b64encode(json.dumps({"emailAddress": address, "historyId": "9"}).encode())
    return {"message": {"data": data.decode(), "messageId": "1"}, "subscription": "s"}


def test_gmail_push_needs_config_and_a_valid_google_token(factory, waiter, monkeypatch):
    assert make_client().post("/webhooks/gmail", json=push_body("a@x.com")).status_code == 503
    seen = []

    def fake_verify(auth, audience, sa):
        seen.append((auth, audience, sa))
        return auth == "Bearer good"

    monkeypatch.setattr(webhooks, "verify_google_push_token", fake_verify)
    c = make_client(gmail_push_service_account=PUSH_SA, base_url="https://atios.example")
    r = c.post("/webhooks/gmail", json=push_body("a@x.com"),
               headers={"authorization": "Bearer bad"})
    assert r.status_code == 401
    assert waiter.wait(0.3) == []
    r = c.post("/webhooks/gmail", json=push_body("Acme@Agency.com"),
               headers={"authorization": "Bearer good"})
    assert r.status_code == 204
    assert waiter.wait(2) == ["acme@agency.com"]
    assert seen[-1][1:] == ("https://atios.example/webhooks/gmail", PUSH_SA)
    # junk is acknowledged (so Pub/Sub stops retrying) but wakes nobody
    r = c.post("/webhooks/gmail", json={"message": {}}, headers={"authorization": "Bearer good"})
    assert r.status_code == 204 and waiter.wait(0.3) == []


def test_verify_google_push_token_rejects_missing_or_malformed():
    assert not webhooks.verify_google_push_token(None, "aud", PUSH_SA)
    assert not webhooks.verify_google_push_token("Basic x", "aud", PUSH_SA)
    assert not webhooks.verify_google_push_token("Bearer not-a-jwt", "aud", PUSH_SA)


def seed_boxes(factory):
    with factory.begin() as s:
        s.add_all([Mailbox(address="a@agency.com"), Mailbox(address="b@agency.com")])


def test_push_polls_only_the_named_mailbox(factory):
    seed_boxes(factory)
    boxes = {"a@agency.com": FakeGmail({"m1": inbound("m1")}),
             "b@agency.com": FakeGmail({"m2": inbound("m2")})}
    results = poll_mailboxes(factory, lambda box: boxes[box.address], only={"b@agency.com"})
    assert list(results) == ["b@agency.com"] and results["b@agency.com"].ingested == 1


def test_renew_watches_registers_every_mailbox_and_reports_failures(factory):
    seed_boxes(factory)

    class Watchable(FakeGmail):
        def __init__(self, fail=False):
            super().__init__({})
            self.topics, self.fail = [], fail

        def watch(self, topic):
            if self.fail:
                raise RuntimeError("topic permission denied")
            self.topics.append(topic)

    a, b = Watchable(), Watchable(fail=True)
    clients = {"a@agency.com": a, "b@agency.com": b}
    out = renew_watches(factory, lambda box: clients[box.address], {}, "projects/p/topics/t")
    assert a.topics == ["projects/p/topics/t"]
    assert out["a@agency.com"] is None and "permission denied" in out["b@agency.com"]
