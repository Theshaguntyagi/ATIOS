import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import select

from app import webhooks
from app.enums import RequestStatus, Source
from app.models import Client, ClientContact, OutboxEvent, Request
from app.notify import FakeNotifier
from app.outbox import EventType
from app.playbooks import add_lesson, queue_review_reminders, stale_clients
from app.worker import process_one as deliver_one
from tests.test_integrations import (
    SLACK_SECRET,
    app_client,
    jw,  # noqa: F401  (fixture)
)
from tests.test_screens import w  # noqa: F401  (fixture)
from tests.test_web import DOMAIN, make_client


def slack_post(c, payload):
    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(SLACK_SECRET.encode(), f"v0:{ts}:".encode() + body,
                           hashlib.sha256).hexdigest()
    return c.post("/slack/interactions", content=body, headers={
        "x-slack-request-timestamp": ts, "x-slack-signature": sig,
        "content-type": "application/x-www-form-urlencoded"})


def shortcut(user="U_AM", channel="C0ACME", ts="1700000000.0001", text="Need a banner by Fri"):
    return {"type": "message_action", "callback_id": "send_to_atios", "user": {"id": user},
            "channel": {"id": channel, "name": "acme-project"},
            "message": {"ts": ts, "text": text},
            "response_url": "https://hooks.slack.com/actions/x"}


# ---------------------------------------------------------------- 1.7 Slack intake


def test_send_to_atios_shortcut_creates_matched_request(factory, jw, monkeypatch):  # noqa: F811
    replies = []
    monkeypatch.setattr(webhooks, "_post_to_slack_response_url",
                        lambda url, body: replies.append(body["text"]))
    with factory.begin() as s:
        s.add(ClientContact(client_id=jw["client"], channel=Source.SLACK, identity="c0acme"))
    c = app_client()
    assert slack_post(c, shortcut()).status_code == 200
    assert slack_post(c, shortcut()).status_code == 200  # same message again
    with factory() as s:
        reqs = s.scalars(select(Request).where(Request.source == Source.SLACK)).all()
    assert len(reqs) == 1 and reqs[0].client_id == jw["client"]
    assert reqs[0].raw_payload["body"] == "Need a banner by Fri"
    assert reqs[0].raw_payload["sent_by_member_id"] == jw["am"]
    assert replies[0].startswith("Sent to ATIOS as request #") and "already" in replies[1]


def test_shortcut_refused_for_unknown_slack_user(factory, jw, monkeypatch):  # noqa: F811
    replies = []
    monkeypatch.setattr(webhooks, "_post_to_slack_response_url",
                        lambda url, body: replies.append(body["text"]))
    slack_post(app_client(), shortcut(user="U_STRANGER"))
    assert "isn't linked" in replies[0]
    with factory() as s:
        assert s.scalar(select(Request).where(Request.source == Source.SLACK)) is None


# ---------------------------------------------------------------- 12.4 lessons


def token(c):
    return re.search(r'<meta name="csrf" content="([^"]+)">', c.get("/").text).group(1)


def as_(handle):
    c = make_client()
    c.get("/auth/dev-login", params={"email": f"{handle}@{DOMAIN}"})
    return c


def test_am_adds_and_removes_lessons_for_own_client_only(factory, w):  # noqa: F811
    am = as_("am")
    t = token(am)
    r = am.post(f"/clients/{w['acme']}/lessons", data={"csrf": t, "lesson": "  Always add QA  "})
    assert r.status_code == 303
    with factory() as s:
        assert s.get(Client, w["acme"]).playbook["lessons"] == ["Always add QA"]
    assert "Always add QA" in am.get("/ops/ai").text
    assert am.post(f"/clients/{w['globex']}/lessons",
                   data={"csrf": t, "lesson": "x"}).status_code == 403
    am.post(f"/clients/{w['acme']}/lessons", data={"csrf": t, "remove": "0"})
    with factory() as s:
        assert s.get(Client, w["acme"]).playbook["lessons"] == []
    assert as_("dee").get("/ops/ai").status_code == 403


def test_lessons_are_deduplicated_and_capped(factory, w):  # noqa: F811
    with factory.begin() as s:
        for i in range(30):
            add_lesson(s, w["acme"], f"rule {i}", "system:test")
        add_lesson(s, w["acme"], "rule 29", "system:test")
    with factory() as s:
        lessons = s.get(Client, w["acme"]).playbook["lessons"]
    assert len(lessons) == 25 and lessons[-1] == "rule 29" and lessons.count("rule 29") == 1


def test_ai_quality_page_lists_failures(factory, w):  # noqa: F811
    with factory.begin() as s:
        s.add(Request(client_id=w["acme"], source=Source.GMAIL, external_id="f1",
                      status=RequestStatus.FAILED, failure_reason="LLM output invalid: cycle"))
    page = as_("am").get("/ops/ai").text
    assert "LLM output invalid" in page and "Acme" in page


# ---------------------------------------------------------------- 12.5 playbook refresh


def test_new_client_is_not_flagged_on_day_one(factory, jw):  # noqa: F811
    with factory() as s:
        assert stale_clients(s, 14) == []  # never reviewed, but only just added


def test_template_problems_are_detected_and_hidden_from_the_ai():
    from app.playbooks import template_problems, usable_templates

    templates = {
        "ok": {"tasks": [{"key": "a", "title": "A", "role": "designer"},
                         {"key": "b", "title": "B", "role": "qa", "depends_on": ["a"]}]},
        "plain": {"hours": 4},
        "bad_role": {"tasks": [{"key": "a", "title": "A", "role": "wizard"}]},
        "dangling": {"tasks": [{"key": "a", "title": "A", "role": "qa", "depends_on": ["z"]}]},
        "loop": {"tasks": [{"key": "a", "title": "A", "role": "qa", "depends_on": ["b"]},
                           {"key": "b", "title": "B", "role": "qa", "depends_on": ["a"]}]},
        "dupe": {"tasks": [{"key": "a", "title": "A", "role": "qa"},
                           {"key": "a", "title": "B", "role": "qa"}]},
    }
    assert set(template_problems(templates)) == {"bad_role", "dangling", "loop", "dupe"}
    assert set(usable_templates(templates)) == {"ok", "plain"}


def test_review_reminders_once_a_week_until_reviewed(factory, jw):  # noqa: F811
    from sqlalchemy import update

    now = datetime.now(UTC)
    with factory.begin() as s:  # client added a month ago, never reviewed
        s.execute(update(Client).values(created_at=now - timedelta(days=30)))
    with factory.begin() as s:
        assert queue_review_reminders(s, 14, now) == 1  # never reviewed -> remind
    with factory.begin() as s:
        assert queue_review_reminders(s, 14, now + timedelta(days=3)) == 0  # not again so soon
    with factory.begin() as s:
        assert queue_review_reminders(s, 14, now + timedelta(days=8)) == 1  # weekly nudge
    notifier = FakeNotifier()
    while deliver_one(factory, notifier):
        pass
    assert any("playbook" in t and d == "U_AM" for d, t in notifier.sent)

    am = make_client()
    am.get("/auth/dev-login", params={"email": f"am@{DOMAIN}"})
    assert am.post(f"/clients/{jw['client']}/playbook-reviewed",
                   data={"csrf": token(am)}).status_code == 303
    with factory.begin() as s:
        assert stale_clients(s, 14) == []
        assert queue_review_reminders(s, 14, now + timedelta(days=9)) == 0
    with factory() as s:
        assert s.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == EventType.PLAYBOOK_REVIEW_DUE)).all()
