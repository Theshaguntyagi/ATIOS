import re
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select, update

from app.decompose import build_messages
from app.decompose import process_one as decompose_one
from app.enums import RequestStatus, Source
from app.enums import TaskStatus as S
from app.metrics import classify_edit, client_burn, health, member_load, sla_breaches
from app.models import Client, JiraWorklog, Request, Task, TimeEntry
from app.privacy import purge_closed_bodies, redact
from app.state_machine import dispatch_request, transition_status
from scripts.eval import evaluate
from tests.test_decompose import (
    GOOD,
    FakeLLM,
    world,  # noqa: F401  (fixture)
)
from tests.test_screens import w  # noqa: F401  (fixture)
from tests.test_web import DOMAIN, make_client


def as_(handle):
    c = make_client()
    assert c.get("/auth/dev-login", params={"email": f"{handle}@{DOMAIN}"}).status_code == 303
    return c


def token(c):
    return re.search(r'<meta name="csrf" content="([^"]+)">', c.get("/").text).group(1)


# ---------------------------------------------------------------- pilot metric


PLAN = {"tasks": [
    {"temp_id": "t1", "title": "Write copy", "role": "copywriter", "depends_on": []},
    {"temp_id": "t2", "title": "Design", "role": "designer", "depends_on": ["t1"]},
    {"temp_id": "t3", "title": "QA", "role": "qa", "depends_on": ["t2"]},
    {"temp_id": "t4", "title": "Publish", "role": "developer", "depends_on": ["t3"]},
    {"temp_id": "t5", "title": "Report", "role": "account_manager", "depends_on": ["t4"]},
]}
SAME = [("Write copy", "copywriter", frozenset()), ("Design", "designer", frozenset({"Write copy"})),
        ("QA", "qa", frozenset({"Design"})), ("Publish", "developer", frozenset({"QA"})),
        ("Report", "account_manager", frozenset({"Publish"}))]


def test_classify_edit():
    assert classify_edit(PLAN, SAME) == "unchanged"
    assert classify_edit(PLAN, [(t.upper(), r, p) for t, r, p in SAME]) == "unchanged"
    one_role_changed = [SAME[0], ("Design", "developer", SAME[1][2]), *SAME[2:]]
    assert classify_edit(PLAN, one_role_changed) == "minor"
    assert classify_edit(PLAN, SAME[:2]) == "major"


def test_decompose_stores_llm_draft_and_ops_reports_edit_rate(factory, world):  # noqa: F811
    decompose_one(factory, FakeLLM([GOOD]))
    with factory() as s:
        req = s.get(Request, world["request"])
        assert [t["temp_id"] for t in req.llm_draft["tasks"]] == ["t1", "t2", "t3"]
    with factory.begin() as s:
        dispatch_request(s, world["request"])
    am = make_client()
    am.get("/auth/dev-login", params={"email": "am@x.com"})
    # world() uses non-domain emails; ops page only needs AM level
    page = am.get("/ops")
    assert page.status_code == 200 and "100%" in page.text


# ---------------------------------------------------------------- ops numbers


def test_load_burn_breaches_and_health(factory, w):  # noqa: F811
    with factory.begin() as s:
        dispatch_request(s, w["req"])
        s.get(Client, w["acme"]).budget_hours = 10
        t2 = s.get(Task, w["t2"])
        t2.estimated_hours, t2.due_date = 6, date.today() - timedelta(days=1)
        s.add(JiraWorklog(worklog_id="w1", task_id=w["t1"], seconds=3 * 3600))
        s.add(TimeEntry(task_id=w["t2"], member_id=w["dee"], hours=6))
    with factory() as s:
        burn = {b.name: b for b in client_burn(s)}
        assert burn["Acme"].burned == 9 and round(burn["Acme"].pct, 2) == 0.9
        assert burn["Globex"].burned == 0 and burn["Globex"].pct is None
        load = {m.name: m for m in member_load(s)}
        assert (load["Dee"].open_tasks, load["Dee"].open_hours) == (1, 6)
        assert [t.id for t in sla_breaches(s)] == [w["t2"]]
        assert health(s)["unassigned_open_tasks"] == 1  # t1 has no assignee


def test_alert_latency_measures_request_to_draft_alert(factory, w):  # noqa: F811
    from app.enums import OutboxStatus
    from app.metrics import alert_latency
    from app.models import OutboxEvent

    now = datetime.now(UTC)
    with factory.begin() as s:
        rid = s.get(Request, w["req"]).id
        s.get(Request, rid).created_at = now - timedelta(seconds=60)
        for secs in (4, 8, 30):  # three alerts for the same request, 4/8/30 s after intake
            s.add(OutboxEvent(event_type="draft_ready", payload={"request_id": rid},
                              status=OutboxStatus.SENT,
                              sent_at=now - timedelta(seconds=60 - secs)))
        s.add(OutboxEvent(event_type="draft_ready", payload={"request_id": rid}))  # unsent
    with factory() as s:
        lat = alert_latency(s)
    # the fixture's own draft alert is still pending, so only these three count
    assert lat["alerts"] == 3 and lat["p50_s"] == 8.0 and lat["within_target_pct"] == 67
    assert "Request → AM alert" in as_("am").get("/ops").text


def test_ops_page_access(factory, w):  # noqa: F811
    assert as_("dee").get("/ops").status_code == 403
    page = as_("am").get("/ops")
    assert page.status_code == 200 and "Budget burn" in page.text


# ---------------------------------------------------------------- time logging


def test_log_time_rules(factory, w):  # noqa: F811
    with factory.begin() as s:
        dispatch_request(s, w["req"])
        transition_status(s, w["t1"], S.IN_PROGRESS)
        transition_status(s, w["t1"], S.DONE)
    dee = as_("dee")
    t = token(dee)
    assert dee.post(f"/tasks/{w['t2']}/time", data={"csrf": t, "hours": "1.5"}).status_code == 303
    assert dee.post(f"/tasks/{w['t2']}/time", data={"csrf": t, "hours": "30"}).status_code == 400
    assert dee.post(f"/tasks/{w['t2']}/time", data={"csrf": t, "hours": "x"}).status_code == 400
    eve = as_("eve")
    assert eve.post(f"/tasks/{w['t2']}/time", data={"csrf": token(eve), "hours": "1"}
                    ).status_code == 403
    with factory.begin() as s:
        s.get(Task, w["t2"]).jira_key = "DEV-7"
    assert dee.post(f"/tasks/{w['t2']}/time", data={"csrf": t, "hours": "1"}).status_code == 409
    assert "1.5 h logged" in dee.get(f"/tasks/{w['t2']}").text


# ---------------------------------------------------------------- privacy


def test_redact_emails_and_phones():
    text = "Call Priya on +91 98765 43210 or (022) 4567-8901, mail priya.k@acme.co.in. Budget 50000."
    out = redact(text)
    assert "priya.k@acme.co.in" not in out and "98765" not in out and "4567" not in out
    assert "[email]" in out and out.count("[phone]") == 2 and "50000" in out


def test_prompt_is_redacted():
    msgs = build_messages(Client(name="A", playbook={}), Request(
        source=Source.GMAIL, external_id="x",
        raw_payload={"subject": "Hi", "body": "Reach me at jo@acme.com / +44 20 7946 0958"}))
    assert "jo@acme.com" not in msgs[1]["content"] and "7946" not in msgs[1]["content"]


def test_retention_purges_only_old_closed_requests(factory, w):  # noqa: F811
    with factory.begin() as s:
        dispatch_request(s, w["req"])
        s.add_all([
            Request(source=Source.GMAIL, external_id="old-open", raw_payload={"body": "keep"}),
            Request(source=Source.GMAIL, external_id="old-rejected", status=RequestStatus.REJECTED,
                    raw_payload={"body": "secret", "from": "Jo <jo@x.com>",
                                 "sender_email": "jo@x.com", "subject": "Hi"}),
        ])
        s.execute(update(Request).values(created_at=datetime.now(UTC) - timedelta(days=200)))
    with factory.begin() as s:
        assert purge_closed_bodies(s, 180) == 2  # dispatched + rejected
    with factory.begin() as s:
        assert purge_closed_bodies(s, 180) == 0  # idempotent
    with factory() as s:
        bodies = dict(s.execute(select(Request.external_id, Request.raw_payload)).all())
    assert bodies["old-open"]["body"] == "keep"
    assert bodies["old-rejected"]["body"] == "" and bodies["old-rejected"]["purged"] is True
    assert "sender_email" not in bodies["old-rejected"] and "from" not in bodies["old-rejected"]
    assert bodies["old-rejected"]["subject"] == "Hi"


# ---------------------------------------------------------------- eval harness


def test_eval_harness_scores_without_db():
    client = Client(name="Acme", playbook={"rules": "x"})
    ok = evaluate(FakeLLM(["nope", GOOD]), client, "Banner", "Make a banner")
    assert ok["valid"] and ok["attempts"] == 2 and len(ok["plan"]["tasks"]) == 3
    bad = evaluate(FakeLLM(["{}", "{}", "{}"]), client, "S", "B")
    assert not bad["valid"] and bad["attempts"] == 3
