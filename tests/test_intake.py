import base64
from dataclasses import dataclass, field

import pytest
from sqlalchemy import func, select

from app.enums import Source
from app.gmail import parse_gmail_message as parse
from app.gmail import poll_once
from app.intake import InboundMessage, ingest_message, match_client, normalize_email
from app.models import Client, ClientContact, Request


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def gmail_json(msg_id="m1", sender="Jo <Jo@Acme.com>", plain="Hi team", rich=None, files=()):
    parts = [{"mimeType": "text/plain", "body": {"data": b64(plain)}}]
    if rich:
        parts.append({"mimeType": "text/html", "body": {"data": b64(rich)}})
    body = {"mimeType": "multipart/alternative", "parts": parts}
    attach = [
        {"mimeType": "application/pdf", "filename": f, "body": {"attachmentId": "x", "size": 10}}
        for f in files
    ]
    return {
        "id": msg_id,
        "threadId": "t1",
        "internalDate": "1761900000000",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": "Banner"}],
            "parts": [body, *attach],
        },
    }


def inbound(msg_id="m1", sender="jo@acme.com") -> InboundMessage:
    return InboundMessage(Source.GMAIL, msg_id, sender, "Subject", "Body", thread_id="t1")


@pytest.fixture
def acme(factory) -> int:
    with factory.begin() as s:
        c = Client(name="Acme")
        other = Client(name="Other")
        s.add_all([c, other])
        s.flush()
        s.add_all(
            [
                ClientContact(client_id=c.id, channel=Source.GMAIL, identity="@acme.com"),
                ClientContact(client_id=other.id, channel=Source.GMAIL, identity="ceo@acme.com"),
                ClientContact(client_id=c.id, channel=Source.GMAIL, identity="founder@gmail.com"),
            ]
        )
        return c.id


# ---------------------------------------------------------------- parsing


def test_parse_prefers_plain_text_and_keeps_attachment_metadata():
    msg = parse(gmail_json(plain="Plain body", rich="<p>Rich</p>", files=("brief.pdf",)))
    assert msg.external_id == "m1" and msg.thread_id == "t1"
    assert msg.sender == "Jo <Jo@Acme.com>" and msg.subject == "Banner"
    assert msg.body_text == "Plain body"
    assert [a.filename for a in msg.attachments] == ["brief.pdf"]
    assert msg.received_at is not None and msg.received_at.tzinfo is not None


def test_parse_falls_back_to_html_stripped():
    data = gmail_json()
    data["payload"]["parts"][0]["parts"] = [
        {"mimeType": "text/html", "body": {"data": b64("<style>x{}</style><p>Hello&nbsp;<b>there</b></p>")}}
    ]
    assert parse(data).body_text == "Hello\xa0there"


@pytest.mark.parametrize(
    "raw, expected",
    [("Jo <Jo@Acme.COM>", "jo@acme.com"), ("plain@x.io", "plain@x.io"), ("no address", None), ("", None)],
)
def test_normalize_email(raw, expected):
    assert normalize_email(raw) == expected


# ---------------------------------------------------------------- client matching


def test_exact_contact_beats_domain(factory, acme):
    with factory() as s:
        other_id = s.scalar(select(Client.id).where(Client.name == "Other"))
        assert match_client(s, "CEO <ceo@acme.com>") == other_id
        assert match_client(s, "someone@acme.com") == acme


def test_freemail_domain_never_matches_but_exact_freemail_contact_does(factory, acme):
    with factory.begin() as s:
        # even if someone mistakenly adds "@gmail.com" as a domain contact
        s.add(ClientContact(client_id=acme, channel=Source.GMAIL, identity="@gmail.com"))
    with factory() as s:
        assert match_client(s, "random.person@gmail.com") is None
        assert match_client(s, "founder@gmail.com") == acme


def test_unknown_sender_gets_no_client(factory, acme):
    with factory() as s:
        assert match_client(s, "x@unknown.org") is None


# ---------------------------------------------------------------- ingestion


def test_ingest_is_idempotent(factory, acme):
    with factory.begin() as s:
        first = ingest_message(s, inbound())
    with factory.begin() as s:
        second = ingest_message(s, inbound())
    assert first is not None and second is None
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Request)) == 1
        req = s.get(Request, first)
        assert req.client_id == acme
        assert req.raw_payload["thread_id"] == "t1"
        assert req.raw_payload["sender_email"] == "jo@acme.com"


def test_duplicate_does_not_abort_the_transaction(factory, acme):
    with factory.begin() as s:
        ingest_message(s, inbound("m1"))
    with factory.begin() as s:
        assert ingest_message(s, inbound("m1")) is None
        assert ingest_message(s, inbound("m2")) is not None  # same tx still usable
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Request)) == 2


def test_long_body_is_truncated(factory, acme):
    msg = InboundMessage(Source.GMAIL, "big", "jo@acme.com", "S", "x" * 60_000)
    with factory.begin() as s:
        rid = ingest_message(s, msg)
    with factory() as s:
        raw = s.get(Request, rid).raw_payload
        assert len(raw["body"]) == 50_000 and raw["body_truncated"] is True


# ---------------------------------------------------------------- poller


@dataclass
class FakeGmail:
    messages: dict[str, InboundMessage]
    labeled: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)
    fail_mark: bool = False
    fail_get: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.labeled = list(self.messages)

    def list_to_process(self) -> list[str]:
        return list(self.labeled)

    def get_message(self, message_id: str) -> InboundMessage:
        if message_id in self.fail_get:
            raise RuntimeError("gmail 500")
        return self.messages[message_id]

    def mark_processed(self, message_id: str) -> None:
        if self.fail_mark:
            raise RuntimeError("label api down")
        self.marked.append(message_id)
        self.labeled.remove(message_id)


def test_poll_ingests_and_swaps_labels(factory, acme):
    gmail = FakeGmail({"m1": inbound("m1"), "m2": inbound("m2")})
    stats = poll_once(factory, gmail)
    assert (stats.ingested, stats.duplicates, stats.errors) == (2, 0, 0)
    assert gmail.marked == ["m1", "m2"] and gmail.labeled == []


def test_failed_label_swap_does_not_duplicate_on_next_poll(factory, acme):
    gmail = FakeGmail({"m1": inbound("m1")}, fail_mark=True)
    poll_once(factory, gmail)
    assert gmail.labeled == ["m1"]  # still labeled
    gmail.fail_mark = False
    stats = poll_once(factory, gmail)
    assert (stats.ingested, stats.duplicates) == (0, 1)
    assert gmail.labeled == []
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Request)) == 1


def test_request_is_committed_before_label_swap(factory, acme):
    seen_in_db: list[bool] = []

    class CheckingGmail(FakeGmail):
        def mark_processed(self, message_id: str) -> None:
            with factory() as s:  # separate connection: sees only committed rows
                seen_in_db.append(
                    s.scalar(select(Request.id).where(Request.external_id == message_id))
                    is not None
                )
            super().mark_processed(message_id)

    poll_once(factory, CheckingGmail({"m1": inbound("m1")}))
    assert seen_in_db == [True]


def test_failed_fetch_leaves_label_for_retry(factory, acme):
    gmail = FakeGmail({"m1": inbound("m1"), "bad": inbound("bad")}, fail_get={"bad"})
    stats = poll_once(factory, gmail)
    assert (stats.ingested, stats.errors) == (1, 1)
    assert gmail.labeled == ["bad"]  # not marked: will be retried
