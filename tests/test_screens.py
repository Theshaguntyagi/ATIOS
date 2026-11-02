import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.contracts import DispatchPayload
from app.enums import AccessLevel, Priority, RequestStatus, Role, Source
from app.enums import TaskStatus as S
from app.models import Client, ClientContact, Request, Task
from app.models import TeamMember as M
from app.state_machine import create_draft, dispatch_request
from tests.test_web import DOMAIN, make_client


@pytest.fixture
def w(factory) -> dict[str, int]:
    """Two AMs (one per client), an admin, two designers, a drafted request for Acme."""
    with factory.begin() as s:
        people = {
            "am": M(email=f"am@{DOMAIN}", name="Amy", role=Role.ACCOUNT_MANAGER,
                    access_level=AccessLevel.AM),
            "other_am": M(email=f"bo@{DOMAIN}", name="Bo", role=Role.ACCOUNT_MANAGER,
                          access_level=AccessLevel.AM),
            "admin": M(email=f"ad@{DOMAIN}", name="Ad", role=Role.ACCOUNT_MANAGER,
                       access_level=AccessLevel.ADMIN),
            "dee": M(email=f"dee@{DOMAIN}", name="Dee", role=Role.DESIGNER),
            "eve": M(email=f"eve@{DOMAIN}", name="Eve", role=Role.DESIGNER),
        }
        s.add_all(people.values())
        s.flush()
        acme = Client(name="Acme", account_manager_id=people["am"].id)
        globex = Client(name="Globex", account_manager_id=people["other_am"].id)
        s.add_all([acme, globex])
        s.flush()
        req = Request(client_id=acme.id, source=Source.GMAIL, external_id="m1",
                      raw_payload={"subject": "Banner", "body": "Make a banner",
                                   "sender_email": "jo@acme.com"})
        s.add(req)
        s.flush()
        tasks = create_draft(s, DispatchPayload.model_validate({
            "request_id": req.id, "summary": "Banner", "priority": Priority.HIGH,
            "tasks": [
                {"temp_id": "t1", "title": "Write copy", "role": Role.COPYWRITER},
                {"temp_id": "t2", "title": "Design", "role": Role.DESIGNER,
                 "assignee_id": people["dee"].id, "depends_on": ["t1"]},
            ],
        }))
        ids = {k: v.id for k, v in people.items()}
        return ids | {"acme": acme.id, "globex": globex.id, "req": req.id,
                      "t1": tasks[0].id, "t2": tasks[1].id}


def as_(email_name: str) -> TestClient:
    c = make_client()
    assert c.get("/auth/dev-login", params={"email": f"{email_name}@{DOMAIN}"}).status_code == 303
    return c


def _csrf_from_any(c: TestClient) -> str:
    """Every rendered page carries the session's CSRF token in a meta tag."""
    return re.search(r'<meta name="csrf" content="([^"]+)">', c.get("/").text).group(1)


def draft_form(token: str, rows: list[dict], summary="Banner v2", priority="urgent") -> dict:
    data = {"csrf": token, "summary": summary, "priority": priority}
    for i, r in enumerate(rows):
        for k, v in r.items():
            data[f"tasks-{i}-{k}"] = v
    return data


def tasks_of(factory, rid) -> dict[str, Task]:
    with factory() as s:
        return {t.temp_id: t for t in s.scalars(select(Task).where(Task.request_id == rid))}


def req_status(factory, rid) -> RequestStatus:
    with factory() as s:
        return s.get(Request, rid).status


# ---------------------------------------------------------------- access


def test_pages_require_login(factory, w):
    c = make_client()
    for path in ("/", f"/requests/{w['req']}", f"/tasks/{w['t1']}"):
        r = c.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login", path


@pytest.mark.parametrize("who, code", [("am", 200), ("ad", 200), ("bo", 403), ("dee", 403)])
def test_request_page_only_for_clients_am_or_admin(factory, w, who, code):
    assert as_(who).get(f"/requests/{w['req']}").status_code == code


def test_html_errors_render_a_page(factory, w):
    r = as_("bo").get(f"/requests/{w['req']}", headers={"accept": "text/html"})
    assert r.status_code == 403 and "Not allowed" in r.text


def test_post_without_csrf_is_rejected(factory, w):
    r = as_("am").post(f"/requests/{w['req']}/approve", data={})
    assert r.status_code == 403
    assert req_status(factory, w["req"]) == RequestStatus.DRAFTED


# ---------------------------------------------------------------- draft review


def test_am_edits_draft_graph(factory, w):
    c = as_("am")
    page = c.get(f"/requests/{w['req']}").text
    assert "Write copy" in page and 'value="t1"' in page
    token = _csrf_from_any(c)
    rows = [
        {"temp_id": "t1", "title": "Write headline", "role": "copywriter"},
        {"temp_id": "t2", "title": "Design", "role": "designer", "assignee_id": str(w["eve"]),
         "estimated_hours": "3.5", "depends_on": "t1"},
        {"temp_id": "", "title": "QA banner", "role": "qa", "depends_on": "t1, t2"},
        {"temp_id": "", "title": "", "role": "qa"},  # blank row ignored
    ]
    r = c.post(f"/requests/{w['req']}/draft", data=draft_form(token, rows))
    assert r.status_code == 303
    t = tasks_of(factory, w["req"])
    assert set(t) == {"t1", "t2", "t3"}
    assert t["t1"].title == "Write headline"
    assert t["t2"].assignee_id == w["eve"] and t["t2"].estimated_hours == 3.5
    assert t["t3"].remaining_parents == 2
    with factory() as s:
        req = s.get(Request, w["req"])
        assert (req.summary, req.priority, req.status) == (
            "Banner v2", Priority.URGENT, RequestStatus.DRAFTED)


def test_invalid_edit_shows_errors_and_keeps_old_draft(factory, w):
    c = as_("am")
    token = _csrf_from_any(c)
    rows = [{"temp_id": "a", "title": "A", "role": "designer", "depends_on": "b"},
            {"temp_id": "b", "title": "B", "role": "designer", "depends_on": "a"}]
    r = c.post(f"/requests/{w['req']}/draft", data=draft_form(token, rows))
    assert r.status_code == 422 and "dependency cycle" in r.text
    assert set(tasks_of(factory, w["req"])) == {"t1", "t2"}


def test_bad_hours_is_a_form_error_not_a_crash(factory, w):
    c = as_("am")
    token = _csrf_from_any(c)
    rows = [{"temp_id": "a", "title": "A", "role": "designer", "estimated_hours": "two"}]
    r = c.post(f"/requests/{w['req']}/draft", data=draft_form(token, rows))
    assert r.status_code == 422 and "hours must be a number" in r.text


def test_approve_dispatches(factory, w):
    c = as_("am")
    r = c.post(f"/requests/{w['req']}/approve", data={"csrf": _csrf_from_any(c)})
    assert r.status_code == 303
    t = tasks_of(factory, w["req"])
    assert (t["t1"].status, t["t2"].status) == (S.READY, S.BLOCKED)
    assert req_status(factory, w["req"]) == RequestStatus.DISPATCHED
    # approving twice is a conflict, not a crash
    assert c.post(f"/requests/{w['req']}/approve",
                  data={"csrf": _csrf_from_any(c)}).status_code == 409


def test_other_am_cannot_approve_or_edit(factory, w):
    c = as_("bo")
    token = _csrf_from_any(c)
    assert c.post(f"/requests/{w['req']}/approve", data={"csrf": token}).status_code == 403
    assert c.post(f"/requests/{w['req']}/draft",
                  data=draft_form(token, [{"title": "x", "role": "qa"}])).status_code == 403
    assert req_status(factory, w["req"]) == RequestStatus.DRAFTED


def test_reject(factory, w):
    c = as_("am")
    r = c.post(f"/requests/{w['req']}/reject", data={"csrf": _csrf_from_any(c), "reason": "dupe"})
    assert r.status_code == 303
    assert req_status(factory, w["req"]) == RequestStatus.REJECTED
    assert tasks_of(factory, w["req"]) == {}


# ---------------------------------------------------------------- my tasks + transitions


def dispatch(factory, rid):
    with factory.begin() as s:
        dispatch_request(s, rid)


def test_my_tasks_shows_only_my_actionable_work(factory, w):
    dispatch(factory, w["req"])
    dee = as_("dee")
    page = dee.get("/").text
    assert f'data-ready-task="{w["t2"]}"' not in page  # blocked: not startable yet
    assert f'data-waiting-task="{w["t2"]}"' in page  # shown under "Coming up" instead
    am = as_("am")
    token = _csrf_from_any(am)
    for to in ("in_progress", "done"):  # AM completes the unassigned copy task
        assert am.post(f"/tasks/{w['t1']}/status", data={"csrf": token, "to": to}
                       ).status_code == 303
    page = dee.get("/").text
    assert f'data-ready-task="{w["t2"]}"' in page  # unblocked -> ready to start
    assert f'data-waiting-task="{w["t2"]}"' not in page


def test_assignee_moves_task_and_others_cannot(factory, w):
    dispatch(factory, w["req"])
    with factory.begin() as s:  # make t2 ready by finishing t1 through the state machine
        from app.state_machine import transition_status
        transition_status(s, w["t1"], S.IN_PROGRESS)
        transition_status(s, w["t1"], S.DONE)

    eve = as_("eve")
    r = eve.post(f"/tasks/{w['t2']}/status", data={"csrf": _csrf_from_any(eve), "to": "in_progress"})
    assert r.status_code == 403
    assert as_("bo").post(f"/tasks/{w['t2']}/status",
                          data={"csrf": _csrf_from_any(as_("bo")), "to": "in_progress"}
                          ).status_code in (403,)

    dee = as_("dee")
    token = _csrf_from_any(dee)
    page = dee.get(f"/tasks/{w['t2']}").text
    assert ">Start</button>" in page
    assert dee.post(f"/tasks/{w['t2']}/status", data={"csrf": token, "to": "in_progress"}
                    ).status_code == 303
    r = dee.post(f"/tasks/{w['t2']}/status", data={"csrf": token, "to": "blocked"})
    assert r.status_code == 409  # illegal transition explained, not a 500
    with factory() as s:
        assert s.get(Task, w["t2"]).status == S.IN_PROGRESS


def test_member_cannot_view_someone_elses_task(factory, w):
    dispatch(factory, w["req"])
    assert as_("eve").get(f"/tasks/{w['t2']}").status_code == 403
    assert as_("dee").get(f"/tasks/{w['t2']}").status_code == 200
    assert as_("bo").get(f"/tasks/{w['t2']}").status_code == 200  # AMs may look, not act


# ---------------------------------------------------------------- exception queue + triage


def test_failed_request_can_be_broken_down_manually(factory, w):
    with factory.begin() as s:
        req = Request(client_id=w["acme"], source=Source.GMAIL, external_id="m2",
                      status=RequestStatus.FAILED, failure_reason="LLM output invalid")
        s.add(req)
        s.flush()
        rid = req.id
    c = as_("am")
    home = c.get("/").text
    assert f"/requests/{rid}" in home and "Needs manual breakdown" in home
    assert "Break it down manually" in c.get(f"/requests/{rid}").text
    r = c.post(f"/requests/{rid}/draft", data=draft_form(
        _csrf_from_any(c), [{"title": "Do the thing", "role": "designer"}]))
    assert r.status_code == 303
    assert req_status(factory, rid) == RequestStatus.DRAFTED
    assert tasks_of(factory, rid)["t1"].title == "Do the thing"


def test_received_request_shows_as_waiting_and_can_be_done_by_hand(factory, w):
    with factory.begin() as s:
        req = Request(client_id=w["acme"], source=Source.GMAIL, external_id="m9",
                      raw_payload={"subject": "Waiting one"})
        s.add(req)
        s.flush()
        rid = req.id
    am = as_("am")
    assert "Waiting for breakdown" in am.get("/").text
    assert "Waiting for breakdown" not in as_("bo").get("/").text  # other AM's client
    r = am.post(f"/requests/{rid}/draft", data=draft_form(
        _csrf_from_any(am), [{"title": "Manual task", "role": "designer"}]))
    assert r.status_code == 303 and req_status(factory, rid) == RequestStatus.DRAFTED


def test_admin_triages_unmatched_sender(factory, w):
    with factory.begin() as s:
        req = Request(source=Source.GMAIL, external_id="m3",
                      raw_payload={"subject": "Hi", "sender_email": "new@startup.io"})
        s.add(req)
        s.flush()
        rid = req.id

    am = as_("am")
    assert "Unmatched sender" not in am.get("/").text  # only admins triage
    assert am.post(f"/requests/{rid}/client", data={"csrf": _csrf_from_any(am),
                                                     "client_id": w["acme"]}).status_code == 403

    admin = as_("ad")
    assert "Unmatched sender" in admin.get("/").text
    assert "Set client" in admin.get(f"/requests/{rid}").text
    r = admin.post(f"/requests/{rid}/client", data={
        "csrf": _csrf_from_any(admin), "client_id": w["acme"], "remember_sender": "on"})
    assert r.status_code == 303
    with factory() as s:
        assert s.get(Request, rid).client_id == w["acme"]
        assert s.scalar(select(ClientContact.client_id).where(
            ClientContact.identity == "new@startup.io")) == w["acme"]
    # a second assignment after triage is fine while still RECEIVED, but not after drafting
    with factory.begin() as s:
        s.get(Request, rid).status = RequestStatus.DRAFTED
    r = admin.post(f"/requests/{rid}/client", data={"csrf": _csrf_from_any(admin),
                                                     "client_id": w["globex"]})
    assert r.status_code == 409
