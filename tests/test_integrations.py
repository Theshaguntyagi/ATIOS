"""Jira, Fireflies, WhatsApp (Twilio) and Slack interactivity, against fakes."""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, select

from app import webhooks
from app.audit import member_actor
from app.contracts import DispatchPayload
from app.decompose import process_one as decompose_one
from app.enums import AccessLevel, OutboxStatus, Priority, RequestStatus, Role, Source
from app.enums import TaskStatus as S
from app.models import (
    AuditEvent,
    Client,
    ClientContact,
    JiraWorklog,
    OutboxEvent,
    Request,
    Task,
    TaskEdge,
    TeamMember,
)
from app.notify import FakeNotifier
from app.outbox import EventType
from app.state_machine import create_draft, dispatch_request, transition_status
from app.webhooks import RateLimiter, verify_hub_signature, verify_slack_signature
from app.whatsapp import TwilioMediaFetcher
from app.worker import process_one as deliver_one
from tests.test_web import DOMAIN, make_client

JIRA_SECRET, FF_SECRET, SLACK_SECRET, TWILIO_TOKEN = "jsecret", "ffsecret", "ssecret", "ttoken"
BASE = "https://atios.example"


def app_client(**kw):
    return make_client(jira_webhook_secret=JIRA_SECRET, fireflies_webhook_secret=FF_SECRET,
                       slack_signing_secret=SLACK_SECRET, twilio_auth_token=TWILIO_TOKEN,
                       base_url=BASE, **kw)


def hub(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@dataclass
class FakeJira:
    existing: dict[str, tuple[str, str]] = field(default_factory=dict)
    created: list[tuple[str, str, str]] = field(default_factory=list)

    def find_issue(self, label):
        return self.existing.get(label)

    def create_issue(self, project_key, summary, description, label):
        n = len(self.created) + 1
        self.created.append((project_key, summary, label))
        result = (str(10000 + n), f"{project_key}-{n}")
        self.existing[label] = result
        return result


@pytest.fixture
def jw(factory) -> dict[str, int]:
    """Jira-enabled client; graph: dev (jira) -> qa (jira), dev2 (jira) independent."""
    with factory.begin() as s:
        am = TeamMember(email=f"am@{DOMAIN}", name="Amy", role=Role.ACCOUNT_MANAGER,
                        access_level=AccessLevel.AM, slack_user_id="U_AM")
        dev = TeamMember(email=f"dev@{DOMAIN}", name="Dev", role=Role.DEVELOPER,
                         slack_user_id="U_DEV")
        s.add_all([am, dev])
        s.flush()
        client = Client(name="Acme", account_manager_id=am.id, jira_sync_enabled=True,
                        jira_project_key="DEV", budget_hours=40)
        s.add(client)
        s.flush()
        req = Request(client_id=client.id, source=Source.GMAIL, external_id="m1")
        s.add(req)
        s.flush()
        tasks = create_draft(s, DispatchPayload.model_validate({
            "request_id": req.id, "summary": "Build", "priority": Priority.HIGH, "tasks": [
                {"temp_id": "dev", "title": "Build page", "role": Role.DEVELOPER,
                 "assignee_id": dev.id, "requires_jira": True},
                {"temp_id": "qa", "title": "QA page", "role": Role.QA, "requires_jira": True,
                 "depends_on": ["dev"]},
            ]}))
        dispatch_request(s, req.id)
        return {"am": am.id, "dev_member": dev.id, "client": client.id, "req": req.id,
                "dev": tasks[0].id, "qa": tasks[1].id}


def drain(factory, **integrations):
    notifier = FakeNotifier()
    while deliver_one(factory, notifier, **integrations):
        pass
    return notifier


def outbox_by_type(factory, etype):
    with factory() as s:
        return list(s.scalars(select(OutboxEvent).where(OutboxEvent.event_type == etype)))


def task(factory, tid) -> Task:
    with factory() as s:
        return s.get(Task, tid)


# ---------------------------------------------------------------- verification primitives


def test_hub_signature_accepts_prefixed_and_bare_and_rejects_tampering():
    body = b'{"a":1}'
    good = hub("k", body)
    assert verify_hub_signature("k", body, good)
    assert verify_hub_signature("k", body, good.removeprefix("sha256="))  # Fireflies V1
    assert not verify_hub_signature("k", body + b" ", good)
    assert not verify_hub_signature("k", body, None)
    assert not verify_hub_signature("", body, good)


def test_slack_signature_and_replay_window():
    body, ts = b"payload=x", str(int(time.time()))
    sig = "v0=" + hmac.new(b"s", f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    assert verify_slack_signature("s", ts, body, sig)
    assert not verify_slack_signature("s", ts, body, sig, now=int(ts) + 301)
    assert not verify_slack_signature("s", ts, body + b"y", sig)
    assert not verify_slack_signature("s", "nope", body, sig)


def test_rate_limiter_window():
    rl = RateLimiter(2)
    assert rl.allow("x", 0) and rl.allow("x", 1) and not rl.allow("x", 2)
    assert rl.allow("x", 61.5)  # oldest hit expired
    assert rl.allow("y", 2)  # per source


def test_unconfigured_webhooks_refuse(factory):
    c = make_client()
    for path in ("/webhooks/jira", "/webhooks/fireflies", "/webhooks/twilio", "/slack/interactions"):
        assert c.post(path, content=b"{}").status_code == 503, path


# ---------------------------------------------------------------- Jira outbound


def test_jira_issue_created_once_when_task_ready(factory, jw):
    # only the ready task (dev) gets an issue; qa is blocked
    events = outbox_by_type(factory, EventType.JIRA_CREATE_ISSUE)
    assert [e.payload["task_id"] for e in events] == [jw["dev"]]

    fake = FakeJira()
    drain(factory, jira=fake)
    t = task(factory, jw["dev"])
    assert (t.jira_key, t.jira_issue_id) == ("DEV-1", "10001")
    assert fake.created == [("DEV", "Build page", f"atios-task-{jw['dev']}")]


def test_jira_retry_finds_existing_issue_instead_of_duplicating(factory, jw):
    # simulate: issue was created but our commit was lost -> Jira already has the label
    fake = FakeJira(existing={f"atios-task-{jw['dev']}": ("555", "DEV-9")})
    drain(factory, jira=fake)
    assert task(factory, jw["dev"]).jira_key == "DEV-9"
    assert fake.created == []


def test_jira_unconfigured_is_skipped_not_retried(factory, jw):
    drain(factory)  # no jira client
    (e,) = outbox_by_type(factory, EventType.JIRA_CREATE_ISSUE)
    assert e.status == OutboxStatus.SKIPPED and "not configured" in e.last_error


def test_no_jira_event_for_clients_without_sync(factory, jw):
    with factory.begin() as s:
        s.get(Client, jw["client"]).jira_sync_enabled = False
    with factory.begin() as s:
        transition_status(s, jw["dev"], S.IN_PROGRESS)
        transition_status(s, jw["dev"], S.DONE)  # qa becomes ready
    events = outbox_by_type(factory, EventType.JIRA_CREATE_ISSUE)
    assert [e.payload["task_id"] for e in events] == [jw["dev"]]  # nothing new for qa


# ---------------------------------------------------------------- Jira inbound


def link(factory, tid, key, issue_id):
    with factory.begin() as s:
        t = s.get(Task, tid)
        t.jira_key, t.jira_issue_id = key, issue_id


def post_jira(c, payload, delivery="d1", secret=JIRA_SECRET):
    body = json.dumps(payload).encode()
    return c.post("/webhooks/jira", content=body, headers={
        "x-hub-signature": hub(secret, body), "x-atlassian-webhook-identifier": delivery,
        "content-type": "application/json"})


def issue_event(key, category, duedate=None):
    return {"webhookEvent": "jira:issue_updated", "issue": {"key": key, "fields": {
        "status": {"statusCategory": {"key": category}}, "duedate": duedate}}}


def test_jira_done_walks_legal_path_and_unblocks_child(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    c = app_client()
    r = post_jira(c, issue_event("DEV-1", "done", "2026-11-15"))
    assert r.status_code == 200, r.text
    assert task(factory, jw["dev"]).status == S.DONE
    assert str(task(factory, jw["dev"]).due_date) == "2026-11-15"
    assert task(factory, jw["qa"]).status == S.READY  # cascade ran
    with factory() as s:
        steps = [(e.data["from"], e.data["to"]) for e in s.scalars(
            select(AuditEvent).where(AuditEvent.entity_id == jw["dev"],
                                     AuditEvent.action == "status_changed",
                                     AuditEvent.actor == "system:jira"))]
    assert steps == [("ready", "in_progress"), ("in_progress", "done")]


def sprint_event(key, end, state="active", duedate=None):
    event = issue_event(key, "indeterminate", duedate)
    event["issue"]["fields"]["customfield_10020"] = [
        {"id": 1, "name": "Sprint 1", "state": "closed", "endDate": "2026-01-01T00:00:00.000Z"},
        {"id": 2, "name": "Sprint 2", "state": state, "endDate": f"{end}T17:00:00.000Z"}]
    return event


def set_due(factory, tid, d):
    with factory.begin() as s:
        s.get(Task, tid).due_date = date.fromisoformat(d)


def test_jira_sprint_end_sets_due_date_when_issue_has_none(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    r = post_jira(app_client(), sprint_event("DEV-1", "2026-12-12"))
    assert "(sprint end)" in r.json()["result"]
    assert str(task(factory, jw["dev"]).due_date) == "2026-12-12"


def test_jira_own_due_date_beats_sprint_end(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    post_jira(app_client(), sprint_event("DEV-1", "2026-12-12", duedate="2026-12-05"))
    assert str(task(factory, jw["dev"]).due_date) == "2026-12-05"


def test_jira_slip_moves_downstream_dates_and_alerts_am(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    set_due(factory, jw["dev"], "2026-12-10")
    set_due(factory, jw["qa"], "2026-12-14")
    r = post_jira(app_client(), sprint_event("DEV-1", "2026-12-17"))  # slips 7 days
    assert "1 downstream moved" in r.json()["result"]
    assert str(task(factory, jw["qa"]).due_date) == "2026-12-21"
    notifier = drain(factory)
    assert any(d == "U_AM" and "slipped 7 day(s)" in t and "QA page" in t
               for d, t in notifier.sent)
    with factory() as s:
        audit_row = s.scalars(select(AuditEvent).where(
            AuditEvent.entity_id == jw["qa"], AuditEvent.action == "due_date_changed")).one()
    assert audit_row.data["because_of"] == jw["dev"]


def test_jira_earlier_date_does_not_pull_downstream_in(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    set_due(factory, jw["dev"], "2026-12-10")
    set_due(factory, jw["qa"], "2026-12-14")
    post_jira(app_client(), issue_event("DEV-1", "indeterminate", "2026-12-08"))
    assert str(task(factory, jw["dev"]).due_date) == "2026-12-08"
    assert str(task(factory, jw["qa"]).due_date) == "2026-12-14"


def test_jira_payload_without_date_fields_keeps_due_date(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    set_due(factory, jw["dev"], "2026-12-10")
    event = issue_event("DEV-1", "indeterminate")
    del event["issue"]["fields"]["duedate"]
    post_jira(app_client(), event)
    assert str(task(factory, jw["dev"]).due_date) == "2026-12-10"


def test_jira_bad_signature_and_replay(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    c = app_client()
    assert post_jira(c, issue_event("DEV-1", "done"), secret="wrong").status_code == 401
    assert task(factory, jw["dev"]).status == S.READY
    assert post_jira(c, issue_event("DEV-1", "indeterminate"), delivery="x").status_code == 200
    r = post_jira(c, issue_event("DEV-1", "done"), delivery="x")  # same delivery id
    assert r.json() == {"result": "duplicate"}
    assert task(factory, jw["dev"]).status == S.IN_PROGRESS


def test_jira_status_on_blocked_task_is_a_conflict_alert(factory, jw):
    link(factory, jw["qa"], "DEV-2", "10002")  # qa is Blocked in ATIOS
    c = app_client()
    r = post_jira(c, issue_event("DEV-2", "done"))
    assert "conflict" in r.json()["result"]
    assert task(factory, jw["qa"]).status == S.BLOCKED
    notifier = drain(factory)
    assert any("couldn't apply" in t and d == "U_AM" for d, t in notifier.sent)


def test_jira_remaining_estimate_syncs(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    c = app_client()
    event = issue_event("DEV-1", "indeterminate")
    event["issue"]["fields"]["timetracking"] = {"remainingEstimateSeconds": 5400}
    assert "remaining 1.50h" in post_jira(c, event, delivery="r1").json()["result"]
    assert task(factory, jw["dev"]).remaining_estimate_hours == 1.5
    event = issue_event("DEV-1", "indeterminate")
    event["issue"]["fields"]["timeestimate"] = 0  # older payload shape: field-level estimate
    post_jira(c, event, delivery="r2")
    assert task(factory, jw["dev"]).remaining_estimate_hours == 0


def test_worklog_deltas_never_double_count(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    c = app_client()

    def wl(event, seconds=None, wid="w1", delivery=None):
        payload = {"webhookEvent": event, "worklog": {"id": wid, "issueId": "10001",
                                                      "timeSpentSeconds": seconds}}
        assert post_jira(c, payload, delivery=delivery or f"{event}-{wid}-{seconds}"
                         ).status_code == 200

    def total():
        with factory() as s:
            return s.scalar(select(func.coalesce(func.sum(JiraWorklog.seconds), 0)))

    wl("worklog_created", 3600)
    wl("worklog_created", 1800, wid="w2")
    assert total() == 5400
    wl("worklog_updated", 600)  # w1 edited 3600 -> 600: replace, not add
    assert total() == 2400
    wl("worklog_updated", 600, delivery="retry-of-same-update")  # idempotent
    assert total() == 2400
    wl("worklog_deleted", wid="w2")
    assert total() == 600


def test_status_of_jira_linked_task_can_only_change_in_jira(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    c = app_client()
    c.get("/auth/dev-login", params={"email": f"dev@{DOMAIN}"})
    page = c.get(f"/tasks/{jw['dev']}").text
    assert "Change its status in Jira" in page and "Start / resume" not in page
    import re as _re

    token = _re.search(r'<meta name="csrf" content="([^"]+)">', page).group(1)
    r = c.post(f"/tasks/{jw['dev']}/status", data={"csrf": token, "to": "in_progress"})
    assert r.status_code == 409 and "Jira" in r.text
    assert task(factory, jw["dev"]).status == S.READY


def test_invalid_signatures_are_rate_limited_but_valid_ones_are_not(factory, jw):
    link(factory, jw["dev"], "DEV-1", "10001")
    c = app_client(webhook_rate_per_minute=2)
    codes = [post_jira(c, issue_event("DEV-1", "new"), delivery=f"bad{i}", secret="x").status_code
             for i in range(3)]
    assert codes == [401, 401, 429]
    # genuine deliveries still go through while the spam is being throttled
    assert post_jira(c, issue_event("DEV-1", "indeterminate"), delivery="good").status_code == 200


def test_whatsapp_contact_normalized_in_admin_matches_inbound():
    from app.admin import normalize_identity
    from app.whatsapp import normalize_phone

    assert normalize_identity("whatsapp", "+91 98765-43210") == normalize_phone(
        "whatsapp:+919876543210") == "+919876543210"
    assert normalize_identity("gmail", " Jo@Acme.COM ") == "jo@acme.com"


# ---------------------------------------------------------------- Fireflies


@dataclass
class FakeFireflies:
    transcripts: dict

    def get_transcript(self, mid):
        return self.transcripts[mid]


def post_ff(c, payload):
    body = json.dumps(payload).encode()
    return c.post("/webhooks/fireflies", content=body,
                  headers={"x-hub-signature": hub(FF_SECRET, body)})


def test_fireflies_webhook_fetches_and_ingests_with_attendee_matching(factory, jw):
    with factory.begin() as s:
        s.add(ClientContact(client_id=jw["client"], channel=Source.GMAIL, identity="@acme.com"))
    c = app_client()
    assert post_ff(c, {"event": "meeting.transcribed", "data": {"meeting_id": "MTG1"}}
                   ).json() == {"result": "queued"}
    assert post_ff(c, {"event": "meeting.transcribed", "data": {"meeting_id": "MTG1"}}
                   ).json() == {"result": "duplicate"}
    assert post_ff(c, {"event": "meeting.summarized", "data": {"meeting_id": "X"}}
                   ).json() == {"result": "ignored"}

    fake = FakeFireflies({"MTG1": {"title": "Kickoff", "participants": [
        "someone@gmail.com", "Priya@Acme.com"], "sentences": [
        {"speaker_name": "Priya", "text": "We need a banner."}]}})
    drain(factory, fireflies=fake)
    with factory() as s:
        req = s.scalar(select(Request).where(Request.source == Source.FIREFLIES))
    assert req.client_id == jw["client"] and req.external_id == "MTG1"
    assert "Priya: We need a banner." in req.raw_payload["body"]
    assert req.raw_payload["subject"] == "Meeting: Kickoff"


OTTER_SECRET = "otter-secret"


def post_otter(c, payload, token=OTTER_SECRET):
    return c.post("/webhooks/otter", json=payload, headers={"x-atios-token": token})


def test_otter_transcript_becomes_request_matched_by_attendee(factory, jw):
    with factory.begin() as s:
        s.add(ClientContact(client_id=jw["client"], channel=Source.GMAIL, identity="@acme.com"))
    c = app_client(otter_webhook_secret=OTTER_SECRET)
    payload = {"otid": "rec-1", "title": "Weekly sync",
               "attendees": "me@gmail.com, jo@acme.com",
               "segments": [{"speaker": "Jo", "text": "We need a new landing page."},
                            {"speaker": "Amy", "text": "Sure."}]}
    r = post_otter(c, payload)
    assert r.status_code == 200 and r.json()["result"] == "queued", r.text
    with factory() as s:
        req = s.get(Request, r.json()["request_id"])
    assert req.source == Source.OTTER and req.client_id == jw["client"]
    assert req.raw_payload["subject"] == "Meeting: Weekly sync"
    assert "Jo: We need a new landing page." in req.raw_payload["body"]
    assert post_otter(c, payload).json()["result"] == "duplicate"  # Zap retried


def test_otter_rejects_wrong_token_and_unconfigured(factory, jw):
    assert post_otter(app_client(), {"id": "x", "transcript": "hi"}).status_code == 503
    c = app_client(otter_webhook_secret=OTTER_SECRET)
    assert post_otter(c, {"id": "x", "transcript": "hi"}, token="nope").status_code == 401
    assert post_otter(c, {"id": "x", "transcript": ""}).json()["result"].startswith("ignored")


def test_fireflies_v1_payload_shape(factory, jw):
    assert post_ff(app_client(), {"eventType": "Transcription completed", "meetingId": "OLD"}
                   ).json() == {"result": "queued"}


# ---------------------------------------------------------------- WhatsApp (Twilio)


def post_twilio(c, params, token=TWILIO_TOKEN):
    from twilio.request_validator import RequestValidator

    sig = RequestValidator(token).compute_signature(f"{BASE}/webhooks/twilio", params)
    return c.post("/webhooks/twilio", content=urlencode(params), headers={
        "x-twilio-signature": sig, "content-type": "application/x-www-form-urlencoded"})


@dataclass
class FakeMedia:
    def fetch(self, url):
        return b"OggS..."


@dataclass
class FakeTranscriber:
    calls: list = field(default_factory=list)

    def transcribe(self, audio, ctype):
        self.calls.append(ctype)
        return "Please change the banner colour to gold."


def test_whatsapp_text_message_becomes_matched_request(factory, jw):
    with factory.begin() as s:
        s.add(ClientContact(client_id=jw["client"], channel=Source.WHATSAPP,
                            identity="+919876543210"))
    c = app_client()
    r = post_twilio(c, {"MessageSid": "SM1", "From": "whatsapp:+91 98765 43210",
                        "Body": "New banner please", "NumMedia": "0"})
    assert r.status_code == 200 and "<Response/>" in r.text
    assert post_twilio(c, {"MessageSid": "SM1", "From": "whatsapp:+919876543210",
                           "Body": "dup"}).status_code == 200
    with factory() as s:
        reqs = s.scalars(select(Request).where(Request.source == Source.WHATSAPP)).all()
    assert len(reqs) == 1 and reqs[0].client_id == jw["client"]


def test_whatsapp_bad_signature(factory, jw):
    assert post_twilio(app_client(), {"MessageSid": "SM2", "From": "x"}, token="wrong"
                       ).status_code == 401


def test_voice_note_waits_for_transcript_then_is_decomposable(factory, jw):
    with factory.begin() as s:
        s.add(ClientContact(client_id=jw["client"], channel=Source.WHATSAPP, identity="+1555"))
    post_twilio(app_client(), {"MessageSid": "SM3", "From": "whatsapp:+1555", "Body": "",
                               "NumMedia": "1", "MediaContentType0": "audio/ogg",
                               "MediaUrl0": "https://api.twilio.com/2010-04-01/x/Media/ME1"})
    with factory() as s:
        rid = s.scalar(select(Request.id).where(Request.external_id == "SM3"))

    class NeverCalled:
        def complete(self, messages):
            raise AssertionError("must not decompose before the transcript exists")

    assert decompose_one(factory, NeverCalled()) is False  # skipped while awaiting media

    tr = FakeTranscriber()
    drain(factory, media=FakeMedia(), transcriber=tr)
    with factory() as s:
        raw = s.get(Request, rid).raw_payload
    assert raw["awaiting_media"] is False and "banner colour to gold" in raw["body"]
    assert tr.calls == ["audio/ogg"]


def test_voice_note_released_with_note_when_transcription_unconfigured(factory, jw):
    with factory.begin() as s:
        s.add(ClientContact(client_id=jw["client"], channel=Source.WHATSAPP, identity="+1666"))
    post_twilio(app_client(), {"MessageSid": "SM4", "From": "whatsapp:+1666", "NumMedia": "1",
                               "MediaContentType0": "audio/ogg",
                               "MediaUrl0": "https://api.twilio.com/m"})
    drain(factory)
    with factory() as s:
        raw = s.scalar(select(Request.raw_payload).where(Request.external_id == "SM4"))
    assert raw["awaiting_media"] is False and "not configured" in raw["body"]


def test_media_fetcher_refuses_non_twilio_urls():
    with pytest.raises(ValueError):
        TwilioMediaFetcher("sid", "tok").fetch("http://169.254.169.254/latest/meta-data")


# ---------------------------------------------------------------- Slack Approve button


def slack_post(c, payload, secret=SLACK_SECRET, ts=None):
    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = ts or str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body,
                           hashlib.sha256).hexdigest()
    return c.post("/slack/interactions", content=body, headers={
        "x-slack-request-timestamp": ts, "x-slack-signature": sig,
        "content-type": "application/x-www-form-urlencoded"})


@pytest.fixture
def drafted(factory, jw):
    with factory.begin() as s:
        req = Request(client_id=jw["client"], source=Source.GMAIL, external_id="m2")
        s.add(req)
        s.flush()
        create_draft(s, DispatchPayload.model_validate({
            "request_id": req.id, "summary": "x", "priority": "low",
            "tasks": [{"temp_id": "a", "title": "A", "role": "designer"}]}))
        return req.id


def test_slack_approve_button_dispatches_for_the_am(factory, jw, drafted, monkeypatch):
    replies = []
    monkeypatch.setattr(webhooks, "_post_to_slack_response_url",
                        lambda url, body: replies.append((url, body["text"])))
    action = {"type": "block_actions", "user": {"id": "U_AM"},
              "response_url": "https://hooks.slack.com/actions/1",
              "actions": [{"action_id": "approve_draft", "value": str(drafted)}]}
    assert slack_post(app_client(), action).status_code == 200
    with factory() as s:
        assert s.get(Request, drafted).status == RequestStatus.DISPATCHED
    assert "Approved request" in replies[0][1]
    with factory() as s:
        actor = s.scalar(select(AuditEvent.actor).where(AuditEvent.action == "dispatched",
                                                        AuditEvent.entity_id == drafted))
    assert actor == member_actor(jw["am"])


def test_slack_approve_refused_for_non_am_and_bad_signature(factory, jw, drafted, monkeypatch):
    replies = []
    monkeypatch.setattr(webhooks, "_post_to_slack_response_url",
                        lambda url, body: replies.append(body["text"]))
    action = {"user": {"id": "U_DEV"}, "response_url": "https://hooks.slack.com/x",
              "actions": [{"action_id": "approve_draft", "value": str(drafted)}]}
    c = app_client()
    assert slack_post(c, action).status_code == 200
    assert "Only the client's assistant manager" in replies[0]
    assert slack_post(c, action, secret="nope").status_code == 401
    assert slack_post(c, action, ts=str(int(time.time()) - 600)).status_code == 401
    with factory() as s:
        assert s.get(Request, drafted).status == RequestStatus.DRAFTED


@pytest.fixture
def chain(factory, jw):
    """Drafted request with a -> b -> c."""
    with factory.begin() as s:
        req = Request(client_id=jw["client"], source=Source.GMAIL, external_id="m3",
                      summary="Landing page", priority=Priority.HIGH)
        s.add(req)
        s.flush()
        create_draft(s, DispatchPayload.model_validate({
            "request_id": req.id, "summary": "Landing page", "priority": "high", "tasks": [
                {"temp_id": "a", "title": "Copy", "role": "copywriter", "estimated_hours": 2},
                {"temp_id": "b", "title": "Design", "role": "designer", "depends_on": ["a"]},
                {"temp_id": "c", "title": "Build", "role": "developer", "depends_on": ["b"]}]}))
        return req.id


def open_modal(c, rid, user, monkeypatch):
    opened, replies = [], []
    monkeypatch.setattr(webhooks, "slack_views_open",
                        lambda settings, trigger, view: opened.append((trigger, view)))
    monkeypatch.setattr(webhooks, "_post_to_slack_response_url",
                        lambda url, body: replies.append(body["text"]))
    slack_post(c, {"type": "block_actions", "user": {"id": user}, "trigger_id": "T1",
                   "response_url": "https://hooks.slack.com/x",
                   "actions": [{"action_id": "edit_draft", "value": str(rid)}]})
    return opened, replies


def submission(view, user="U_AM", **changes):
    """Slack view_submission built from the modal's initial values plus `changes`
    (block_id -> element value dict)."""
    values = {}
    for b in view["blocks"]:
        if b.get("type") != "input":
            continue
        el, v = b["element"], {}
        if el["type"] == "plain_text_input":
            v = {"value": el.get("initial_value")}
        elif el["type"] == "static_select":
            v = {"selected_option": el.get("initial_option")}
        elif el["type"] == "number_input":
            v = {"value": el.get("initial_value")}
        elif el["type"] == "users_select":
            v = {"selected_user": el.get("initial_user")}
        elif el["type"] == "checkboxes":
            v = {"selected_options": []}
        values[b["block_id"]] = {"v": v}
    for block, v in changes.items():
        values[block] = {"v": v}
    return {"type": "view_submission", "user": {"id": user},
            "view": {**view, "state": {"values": values}}}


def graph(factory, rid):
    with factory() as s:
        tasks = {t.id: t for t in s.scalars(select(Task).where(Task.request_id == rid))}
        edges = s.scalars(select(TaskEdge).where(TaskEdge.child_id.in_(list(tasks)))).all()
        return ({t.temp_id: t for t in tasks.values()},
                sorted((tasks[e.parent_id].temp_id, tasks[e.child_id].temp_id) for e in edges))


def test_slack_edit_button_opens_modal_for_am_only(factory, jw, chain, monkeypatch):
    c = app_client(slack_bot_token="xoxb-test")
    opened, replies = open_modal(c, chain, "U_DEV", monkeypatch)
    assert opened == [] and "Only the client's assistant manager" in replies[0]
    opened, replies = open_modal(c, chain, "U_AM", monkeypatch)
    trigger, view = opened[0]
    assert trigger == "T1" and replies == []
    assert view["callback_id"] == "atios_edit_draft"
    titles = [b["element"]["initial_value"] for b in view["blocks"]
              if b.get("block_id", "").endswith("_title")]
    assert titles == ["Copy", "Design", "Build"]


def test_slack_modal_saves_edits_rewires_removed_task_and_approves(factory, jw, chain,
                                                                     monkeypatch):
    c = app_client(slack_bot_token="xoxb-test")
    (_, view), = open_modal(c, chain, "U_AM", monkeypatch)[0]
    body = submission(view, **{
        "0_title": {"value": "Homepage copy"},
        "2_role": {"selected_option": {"value": "qa"}},
        "2_hours": {"value": "3.5"},
        "2_assignee": {"selected_user": "U_DEV"},
        "1_remove": {"selected_options": [{"value": "remove"}]},
        "approve": {"selected_options": [{"value": "approve"}]},
    })
    r = slack_post(c, body)
    assert r.json() == {"response_action": "clear"}, r.text
    tasks, edges = graph(factory, chain)
    assert sorted(tasks) == ["a", "c"] and edges == [("a", "c")]  # c now waits for a
    assert tasks["a"].title == "Homepage copy"
    assert (tasks["c"].role, tasks["c"].estimated_hours) == (Role.QA, 3.5)
    assert tasks["c"].assignee_id == jw["dev_member"]
    with factory() as s:
        assert s.get(Request, chain).status == RequestStatus.DISPATCHED
        actor = s.scalar(select(AuditEvent.actor).where(AuditEvent.action == "draft_edited",
                                                        AuditEvent.entity_id == chain))
    assert actor == member_actor(jw["am"])


def test_slack_modal_reports_field_errors_and_leaves_draft_alone(factory, jw, chain,
                                                                  monkeypatch):
    c = app_client(slack_bot_token="xoxb-test")
    (_, view), = open_modal(c, chain, "U_AM", monkeypatch)[0]
    r = slack_post(c, submission(view, **{"0_title": {"value": " "},
                                         "1_assignee": {"selected_user": "U_STRANGER"}}))
    errors = r.json()["errors"]
    assert set(errors) == {"0_title", "1_assignee"}
    r = slack_post(c, submission(view, user="U_DEV"))
    assert "Only the client's assistant manager" in r.json()["errors"]["0_title"]
    tasks, edges = graph(factory, chain)
    assert sorted(tasks) == ["a", "b", "c"] and edges == [("a", "b"), ("b", "c")]
    assert tasks["a"].title == "Copy"


def test_draft_message_has_approve_button_when_interactivity_configured(factory, jw, drafted):
    from app.config import Settings

    notifier = FakeNotifier()
    settings = Settings(slack_signing_secret="x", base_url=BASE)
    while deliver_one(factory, notifier, settings):
        pass
    blocks = [b for (d, t), b in zip(notifier.sent, notifier.blocks, strict=True)
              if "draft ready for review [Client: Acme]" in t][-1]
    button = blocks[1]["elements"][0]
    assert (button["action_id"], button["value"]) == ("approve_draft", str(drafted))
