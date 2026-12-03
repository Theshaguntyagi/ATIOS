"""Each role gets its own workspace: accent, sidebar, home page and permissions."""

import re

import pytest

from app.enums import AccessLevel, Role
from app.enums import TaskStatus as S
from app.models import TeamMember
from app.state_machine import dispatch_request, transition_status
from tests.test_screens import w  # noqa: F401  (fixture)
from tests.test_web import DOMAIN, make_client


@pytest.fixture
def ops(factory):
    with factory.begin() as s:
        s.add(TeamMember(email=f"omar@{DOMAIN}", name="Omar Lal", role=Role.ACCOUNT_MANAGER,
                         access_level=AccessLevel.OPS))


def as_(handle):
    c = make_client()
    assert c.get("/auth/dev-login", params={"email": f"{handle}@{DOMAIN}"}).status_code == 303
    return c


def nav_links(html: str) -> list[str]:
    nav = re.search(r'<nav class="sidebar".*?</nav>', html, re.S).group(0)
    return [h for h in re.findall(r'<a href="([^"]+)"', nav) if h != "/auth/logout"]


@pytest.mark.parametrize("handle, ws, home_marker, nav", [
    ("dee", "ws-spec", "Ready to start", ["/", "/tasks?view=board", "/calendar", "/done", "/team"]),
    ("am", "ws-am", "Drafts to review",
     ["/", "/inflight", "/tasks", "/queue", "/calendar", "/clients", "/team", "/reports", "/ops",
      "/ops/ai"]),
    ("ad", "ws-admin", "Drafts to review",
     ["/", "/inflight", "/tasks", "/queue", "/calendar", "/clients", "/team", "/reports", "/ops",
      "/ops/ai", "/settings", "/admin/"]),
    ("omar", "ws-ops", "Team load",
     ["/", "/tasks", "/calendar", "/clients", "/team", "/reports", "/ops/ai"]),
])
def test_each_role_lands_in_its_own_workspace(factory, w, ops, handle, ws, home_marker, nav):  # noqa: F811
    page = as_(handle).get("/").text
    assert f'<body class="{ws}">' in page
    assert home_marker in page
    assert [link for link in nav_links(page) if link != "/"] == [n for n in nav if n != "/"]


def test_specialists_cannot_open_manager_pages(factory, w):  # noqa: F811
    dee = as_("dee")
    for path in ("/inflight", "/ops", "/ops/ai", "/settings", f"/requests/{w['req']}"):
        assert dee.get(path).status_code == 403, path


def test_ops_lead_sees_everything_but_cannot_act(factory, w, ops):  # noqa: F811
    with factory.begin() as s:
        dispatch_request(s, w["req"])
    omar = as_("omar")
    assert omar.get("/ops/ai").status_code == 200
    assert "Add lesson" not in omar.get("/ops/ai").text  # read-only on playbooks
    assert omar.get(f"/tasks/{w['t1']}").status_code == 200  # may look
    token = re.search(r'<meta name="csrf" content="([^"]+)">', omar.get("/").text).group(1)
    r = omar.post(f"/tasks/{w['t1']}/status", data={"csrf": token, "to": "in_progress"})
    assert r.status_code == 403  # but not act
    assert omar.get(f"/requests/{w['req']}").status_code == 403


def test_inbox_tabs_and_inflight(factory, w):  # noqa: F811
    am = as_("am")
    assert "Draft to review" in am.get("/").text
    with factory.begin() as s:
        dispatch_request(s, w["req"])
        transition_status(s, w["t1"], S.IN_PROGRESS)
    assert "Draft to review" not in am.get("/").text
    assert "Banner" in am.get("/?tab=dispatched").text
    page = am.get("/inflight").text
    assert "0 of 2 done" in page and f'/requests/{w["req"]}' in page
    with factory.begin() as s:  # finishing every task takes it off /inflight (SQL EXISTS)
        transition_status(s, w["t1"], S.DONE)
        transition_status(s, w["t2"], S.IN_PROGRESS)
        transition_status(s, w["t2"], S.DONE)
    assert f'/requests/{w["req"]}' not in am.get("/inflight").text
    home = am.get("/?tab=dispatched").text  # tab counts come from a GROUP BY now
    assert "Banner" in home


def test_done_this_week(factory, w):  # noqa: F811
    with factory.begin() as s:
        dispatch_request(s, w["req"])
        transition_status(s, w["t1"], S.IN_PROGRESS)
        transition_status(s, w["t1"], S.DONE)
        transition_status(s, w["t2"], S.IN_PROGRESS)
        transition_status(s, w["t2"], S.DONE)
    page = as_("dee").get("/done").text
    assert "1 task finished" in page and "Design" in page


def test_request_page_shows_chain_and_dispatch_banner(factory, w):  # noqa: F811
    am = as_("am")
    page = am.get(f"/requests/{w['req']}").text
    assert "Proposed plan" in page and "Step 1 · starts now" in page and "Step 2" in page
    token = re.search(r'<meta name="csrf" content="([^"]+)">', page).group(1)
    am.post(f"/requests/{w['req']}/approve", data={"csrf": token})
    page = am.get(f"/requests/{w['req']}").text
    assert "2 tasks dispatched." in page


def test_signin_page_groups_people_by_workspace(factory, w, ops):  # noqa: F811
    page = make_client().get("/login").text
    for label in ("Assistant manager", "Specialist", "Ops lead", "Admin"):
        assert label in page
    assert f"/auth/dev-login?email=omar%40{DOMAIN}" in page
    assert "Continue with Google" not in page  # not configured in tests
    signed_in = as_("dee")
    assert signed_in.get("/login").status_code == 303  # already signed in -> workspace


def test_stylesheet_is_served(factory):
    r = make_client().get("/static/atios.css")
    assert r.status_code == 200 and "--accent" in r.text
