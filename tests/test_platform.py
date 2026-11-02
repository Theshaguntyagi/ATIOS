"""Platform features around the core loop: search, notifications, manual intake, task edits,
@mentions, board moves, tasks/calendar/clients/team/reports pages and their access rules."""

import re
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import decompose, worker
from app.config import Settings
from app.contracts import DispatchPayload
from app.enums import AccessLevel, RequestStatus, Role, Source
from app.enums import TaskStatus as S
from app.models import Client, Notification, OutboxEvent, Task, TeamMember, TimeEntry
from app.models import Request as WorkRequest
from app.outbox import EventType
from app.state_machine import create_draft, dispatch_request
from app.ui import with_mentions
from tests.test_screens import w  # noqa: F401  (fixture)
from tests.test_web import DOMAIN, make_client


def as_(handle):
    c = make_client()
    assert c.get("/auth/dev-login", params={"email": f"{handle}@{DOMAIN}"}).status_code == 303
    return c


def token(c) -> str:
    return re.search(r'<meta name="csrf" content="([^"]+)">', c.get("/").text).group(1)


@pytest.fixture
def live(factory, w):  # noqa: F811
    """w, dispatched: t1 (copy, unassigned) Ready, t2 (Dee) Waiting. Plus a Globex task for Eve."""
    with factory.begin() as s:
        dispatch_request(s, w["req"])
        req = WorkRequest(client_id=w["globex"], source=Source.GMAIL, external_id="g1",
                          raw_payload={"subject": "Globex secret launch"})
        s.add(req)
        s.flush()
        tasks = create_draft(s, DispatchPayload.model_validate({
            "request_id": req.id, "summary": "Globex launch", "priority": "medium",
            "tasks": [{"temp_id": "g1", "title": "Globex secret banner", "role": Role.DESIGNER,
                       "assignee_id": w["eve"]}]}))
        dispatch_request(s, req.id)
        s.add(TeamMember(email=f"omar@{DOMAIN}", name="Omar Lal", role=Role.ACCOUNT_MANAGER,
                         access_level=AccessLevel.OPS))
    return w | {"g_req": req.id, "g_task": tasks[0].id}


# ---------------------------------------------------------------- search scope


def test_search_respects_who_may_see_what(factory, live):
    titles = lambda c, q: [r["label"] for r in c.get("/search", params={"q": q}).json()["results"]]  # noqa: E731
    assert "Globex secret banner" not in titles(as_("am"), "secret")   # other AM's client
    assert "Globex secret launch" not in titles(as_("am"), "secret")
    assert "Globex secret banner" in titles(as_("bo"), "secret")       # Bo manages Globex
    assert "Globex secret banner" in titles(as_("ad"), "secret")
    assert titles(as_("dee"), "Write") == []                           # not Dee's task
    assert "Design" in titles(as_("dee"), "Design")
    omar = [r["type"] for r in as_("omar").get("/search", params={"q": "Globex"}).json()["results"]]
    assert "Request" not in omar and "Task" in omar                    # ops can't open requests
    assert as_("am").get("/search", params={"q": "x"}).json() == {"results": []}


# ---------------------------------------------------------------- notifications


def test_dispatch_notifies_assignee_and_bell_counts(factory, live):
    with factory() as s:
        eve_n = s.scalars(select(Notification).where(Notification.member_id == live["eve"])).all()
    assert [n.kind for n in eve_n] == ["ready"] and eve_n[0].link == f"/tasks/{live['g_task']}"
    eve = as_("eve")
    assert eve.get("/notifications/count").json() == {"unread": 1}
    assert 'class="tb-count">1<' in eve.get("/").text
    assert "Ready to start: Globex secret banner" in eve.get(
        "/notifications", params={"menu": 1}).text
    r = eve.post("/notifications/read", data={"csrf": token(eve)},
                 headers={"accept": "application/json"})
    assert r.json() == {"ok": True}
    assert eve.get("/notifications/count").json() == {"unread": 0}


def test_unassigned_ready_task_notifies_the_account_manager(factory, live):
    with factory() as s:
        kinds = s.scalars(select(Notification.kind).where(
            Notification.member_id == live["am"])).all()
    assert "ready" in kinds  # t1 has no assignee: Amy hears about it


def test_draft_notification_is_resolved_when_approved(factory, w):  # noqa: F811
    am = as_("am")  # the fixture's create_draft already told Amy a draft is ready
    assert "Draft ready to review: Banner" in am.get("/notifications").text
    assert am.get("/notifications/count").json()["unread"] == 1
    am.post(f"/requests/{w['req']}/approve", data={"csrf": token(am)})
    assert am.get("/notifications/count").json()["unread"] == 1  # only the new 'ready' one
    with factory() as s:
        assert s.scalar(select(Notification.read_at).where(Notification.kind == "draft"))


def test_notifications_read_rejects_offsite_redirect(factory, live):
    eve = as_("eve")
    r = eve.post("/notifications/read", data={"csrf": token(eve), "go": "//evil.example"})
    assert r.headers["location"] == "/notifications"


# ---------------------------------------------------------------- manual intake


def test_am_adds_a_request_by_hand(factory, w):  # noqa: F811
    am = as_("am")
    page = am.get("/requests/new").text
    assert "Acme" in page and "Globex" not in page  # only my clients
    r = am.post("/requests/new", data={"csrf": token(am), "client_id": w["acme"],
                                       "subject": "Black Friday email",
                                       "body": "Two emails and a banner by the 20th.",
                                       "mode": "ai"})
    assert r.status_code == 303
    with factory() as s:
        req = s.scalar(select(WorkRequest).where(WorkRequest.source == Source.MANUAL))
    assert r.headers["location"] == f"/requests/{req.id}"
    assert req.client_id == w["acme"] and req.status == RequestStatus.RECEIVED
    assert (req.raw_payload["subject"], req.raw_payload["created_by"]) == (
        "Black Friday email", w["am"])


def test_manual_intake_guards(factory, w):  # noqa: F811
    am = as_("am")
    bad = am.post("/requests/new", data={"csrf": token(am), "client_id": w["globex"],
                                         "subject": "x", "body": "long enough body", "mode": "ai"})
    assert bad.status_code == 422 and "Pick one of your clients" in bad.text
    assert am.post("/requests/new", data={"client_id": w["acme"], "subject": "x"}
                   ).status_code == 403  # no CSRF
    assert as_("dee").get("/requests/new").status_code == 403


def test_manual_breakdown_is_left_for_the_am(factory, w):  # noqa: F811
    am = as_("am")
    am.post("/requests/new", data={"csrf": token(am), "client_id": w["acme"],
                                   "subject": "Phone call", "body": "", "mode": "manual"})

    class Boom:
        def complete(self, messages):
            raise AssertionError("the AI must not pick up a manual-breakdown request")

    assert decompose.process_one(factory, Boom()) is False


# ---------------------------------------------------------------- task edits


def test_am_reassigns_and_new_assignee_is_told(factory, live):
    am = as_("am")
    r = am.post(f"/tasks/{live['t1']}/edit", data={
        "csrf": token(am), "title": "Write banner copy", "description": "Short and festive",
        "assignee_id": live["eve"], "due_date": "2026-12-01", "estimated_hours": "2.5"})
    assert r.status_code == 303
    with factory() as s:
        t = s.get(Task, live["t1"])
        ev = s.scalar(select(OutboxEvent).where(OutboxEvent.event_type == EventType.TASK_ASSIGNED))
        n = s.scalar(select(Notification).where(Notification.kind == "assigned"))
    assert (t.title, t.assignee_id, str(t.due_date), t.estimated_hours, t.status) == (
        "Write banner copy", live["eve"], "2026-12-01", Decimal("2.5"), S.READY)
    assert ev.payload == {"task_id": live["t1"], "member_id": live["eve"], "by": live["am"]}
    assert n.member_id == live["eve"] and "Amy assigned you" in n.title
    assert "edited" in am.get(f"/tasks/{live['t1']}").text  # history


def test_only_managers_edit_task_details(factory, live):
    for who in ("dee", "omar", "bo"):
        c = as_(who)
        r = c.post(f"/tasks/{live['t2']}/edit", data={"csrf": token(c), "title": "hijack"})
        assert r.status_code == 403, who


def test_edit_validation(factory, live):
    am = as_("am")
    tok = token(am)
    assert am.post(f"/tasks/{live['t1']}/edit", data={"csrf": tok, "title": " "}).status_code == 400
    assert am.post(f"/tasks/{live['t1']}/edit", data={
        "csrf": tok, "title": "x", "estimated_hours": "lots"}).status_code == 400


# ---------------------------------------------------------------- comments & mentions


def test_mention_notifies_and_alerts(factory, live):
    am = as_("am")
    am.post(f"/tasks/{live['t2']}/comments",
            data={"csrf": token(am), "body": "@Eve can you pair with @Dee on this?"})
    with factory() as s:
        evs = s.scalars(select(OutboxEvent).where(OutboxEvent.event_type == EventType.MENTIONED)
                        ).all()
        notes = {(n.member_id, n.kind) for n in s.scalars(select(Notification))}
    assert sorted(e.payload["member_id"] for e in evs) == sorted([live["eve"], live["dee"]])
    assert (live["eve"], "mention") in notes and (live["dee"], "mention") in notes
    assert (live["dee"], "comment") not in notes  # mentioned once, not twice
    page = am.get(f"/tasks/{live['t2']}").text
    assert '<span class="mention">@Eve</span>' in page


def test_worker_renders_assignment_and_mention(factory, live):
    with factory.begin() as s:
        s.get(TeamMember, live["eve"]).slack_user_id = "U_EVE"
        cfg = Settings(base_url="https://atios.example")
        for et, extra in ((EventType.TASK_ASSIGNED, {}), (EventType.MENTIONED, {"excerpt": "hi"})):
            ev = OutboxEvent(event_type=et, payload={"task_id": live["t2"],
                                                     "member_id": live["eve"],
                                                     "by": live["am"], **extra})
            msg = worker.render(s, ev, cfg)
            assert msg.destination == "U_EVE" and "Amy" in msg.text
            assert f"https://atios.example/tasks/{live['t2']}" in msg.text


def test_mentions_are_escaped():
    out = str(with_mentions("<b>@Amy</b> and @Cy I'll check"))
    assert "<b>" not in out and '<span class="mention">@Amy</span>' in out
    assert '<span class="mention">@Cy</span> I' in out  # "I'll" isn't part of the name


# ---------------------------------------------------------------- board moves


def test_board_move_returns_json_and_refuses_illegal_moves(factory, live):
    dee_task, copy_task = live["t2"], live["t1"]
    am = as_("am")
    hdr = {"accept": "application/json"}
    r = am.post(f"/tasks/{copy_task}/status", data={"csrf": token(am), "to": "in_progress"},
                headers=hdr)
    assert r.json() == {"ok": True, "status": "in_progress", "label": "In progress"}
    bad = am.post(f"/tasks/{dee_task}/status", data={"csrf": token(am), "to": "done"},
                  headers=hdr)
    assert bad.status_code == 409 and "isn't allowed" in bad.json()["detail"]


# ---------------------------------------------------------------- pages and scope


def test_tasks_list_board_and_csv_are_scoped(factory, live):
    am = as_("am")
    assert "Globex secret banner" not in am.get("/tasks").text
    board = am.get("/tasks", params={"view": "board"}).text
    assert 'data-status="ready"' in board and "Write copy" in board
    assert 'draggable="true"' in board
    assert "Globex secret banner" in as_("ad").get("/tasks").text
    dee = as_("dee").get("/tasks").text
    assert "Design" in dee and "Write copy" not in dee
    csv = am.get("/tasks.csv")
    assert csv.headers["content-type"].startswith("text/csv")
    assert "Write copy" in csv.text and "Globex" not in csv.text
    assert 'draggable="true"' not in as_("omar").get("/tasks", params={"view": "board"}).text


def test_tasks_filters(factory, live):
    ad = as_("ad")
    only_globex = ad.get("/tasks", params={"client": live["globex"]}).text
    assert "Globex secret banner" in only_globex and "Write copy" not in only_globex
    assert "Write copy" not in ad.get("/tasks", params={"status": "blocked"}).text
    assert "No tasks match" in ad.get("/tasks", params={"q": "zzz"}).text


def test_calendar_shows_due_work(factory, live):
    from datetime import date
    with factory.begin() as s:
        s.get(Task, live["t1"]).due_date = date(2026, 12, 15)
    page = as_("am").get("/calendar", params={"month": "2026-12"}).text
    assert "December 2026" in page and "Write copy" in page
    assert "Write copy" not in as_("dee").get("/calendar", params={"month": "2026-12"}).text


def test_client_pages(factory, live):
    am = as_("am")
    assert "Acme" in am.get("/clients").text and "Globex" not in am.get("/clients").text
    assert am.get(f"/clients/{live['acme']}").status_code == 200
    assert am.get(f"/clients/{live['globex']}").status_code == 404
    assert as_("dee").get("/clients").status_code == 403
    assert "Globex" in as_("omar").get("/clients").text


def test_team_and_person_pages(factory, live):
    dee = as_("dee")
    team = dee.get("/team").text
    assert "Eve" in team and "Booked vs capacity" not in team  # specialists: directory only
    assert "Globex secret banner" not in dee.get(f"/team/{live['eve']}").text
    assert "Globex secret banner" in as_("ad").get(f"/team/{live['eve']}").text
    assert "Globex secret banner" not in as_("am").get(f"/team/{live['eve']}").text
    assert dee.get("/profile").headers["location"] == f"/team/{live['dee']}"


def test_time_report_scope_and_csv(factory, live):
    with factory.begin() as s:
        s.add(TimeEntry(task_id=live["t2"], member_id=live["dee"], hours=Decimal("2")))
        s.add(TimeEntry(task_id=live["g_task"], member_id=live["eve"], hours=Decimal("5")))
    ad = as_("ad").get("/reports").text
    assert "7 h" in ad
    am = as_("am")
    assert "2 h" in am.get("/reports").text and "Globex" not in am.get("/reports").text
    csv = am.get("/reports.csv", params={"by": "client"}).text
    assert "Design" in csv and "Globex" not in csv
    assert "Globex" not in as_("dee").get("/reports.csv").text


def test_new_nav_items_per_workspace(factory, live):
    nav = re.compile(r'<nav class="sidebar".*?</nav>', re.S)
    links = lambda c: re.findall(r'<a href="([^"]+)"', nav.search(c.get("/").text).group(0))  # noqa: E731
    assert {"/tasks?view=board", "/calendar", "/team"} <= set(links(as_("dee")))
    assert {"/tasks", "/clients", "/team", "/reports", "/calendar"} <= set(links(as_("am")))
    assert "/requests/new" in as_("am").get("/").text and "/requests/new" not in as_("dee").get(
        "/").text


def test_static_assets_served(factory, live):
    c = make_client()
    assert "atiosPalette" in c.get("/static/atios.js").text
    assert "data-theme" in c.get("/static/atios.css").text
    assert Client  # imported for readability of fixtures
