import pytest
from fastapi.testclient import TestClient

from app.auth import LoginRejected, verify_google_identity
from app.config import Settings, get_settings
from app.contracts import DispatchPayload
from app.enums import AccessLevel, Role, Source
from app.main import create_app
from app.models import Request, TeamMember
from app.state_machine import create_draft
from tests.conftest import payload

DOMAIN = "envigo.example"


def make_client(**overrides) -> TestClient:
    base = {
        "database_url": get_settings().test_database_url,
        "env": "dev",
        "dev_login": True,
        "google_workspace_domain": DOMAIN,
    }
    return TestClient(create_app(Settings(**(base | overrides))), follow_redirects=False)


@pytest.fixture
def people(factory) -> dict[str, int]:
    with factory.begin() as s:
        admin = TeamMember(email=f"admin@{DOMAIN}", name="Ad", role=Role.ACCOUNT_MANAGER,
                           access_level=AccessLevel.ADMIN)
        member = TeamMember(email=f"dee@{DOMAIN}", name="Dee", role=Role.DESIGNER)
        gone = TeamMember(email=f"gone@{DOMAIN}", name="Old", role=Role.QA, is_active=False)
        s.add_all([admin, member, gone])
        s.flush()
        return {"admin": admin.id, "member": member.id}


def login(client: TestClient, email: str) -> None:
    r = client.get("/auth/dev-login", params={"email": email})
    assert r.status_code == 303, r.text


# ---------------------------------------------------------------- google identity checks


def good_userinfo(**kw):
    return {"hd": DOMAIN, "email_verified": True, "email": f"Dee@{DOMAIN}"} | kw


def test_google_identity_accepted_and_lowercased():
    assert verify_google_identity(good_userinfo(), Settings(google_workspace_domain=DOMAIN)) == (
        f"dee@{DOMAIN}"
    )


@pytest.mark.parametrize(
    "userinfo",
    [
        good_userinfo(hd="other.com"),
        {k: v for k, v in good_userinfo().items() if k != "hd"},  # personal gmail has no hd
        good_userinfo(email_verified=False),
        good_userinfo(email="dee@other.com"),
    ],
)
def test_google_identity_rejected(userinfo):
    with pytest.raises(LoginRejected):
        verify_google_identity(userinfo, Settings(google_workspace_domain=DOMAIN))


def test_google_identity_rejected_when_domain_unconfigured():
    with pytest.raises(LoginRejected):
        verify_google_identity(good_userinfo(), Settings(google_workspace_domain=""))


# ---------------------------------------------------------------- app config


def test_prod_requires_secret_key():
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(Settings(env="prod", secret_key=""))


def test_healthz(factory):
    assert make_client().get("/healthz").json() == {"status": "ok"}


def test_google_login_unconfigured_returns_503(factory):
    assert make_client(google_client_id="").get("/auth/login").status_code == 503


# ---------------------------------------------------------------- dev login + session


def test_dev_login_is_off_by_default(factory, people):
    client = make_client(dev_login=False)
    assert client.get("/auth/dev-login", params={"email": f"dee@{DOMAIN}"}).status_code == 404


def test_dev_login_impossible_in_prod(factory, people):
    client = make_client(env="prod", secret_key="s" * 32)
    assert client.get("/auth/dev-login", params={"email": f"dee@{DOMAIN}"}).status_code == 404


@pytest.mark.parametrize("email", [f"stranger@{DOMAIN}", f"gone@{DOMAIN}"])
def test_dev_login_rejects_non_roster_and_inactive(factory, people, email):
    assert make_client().get("/auth/dev-login", params={"email": email}).status_code == 403


def test_dev_login_help_lists_team_members_as_links(factory, people):
    page = make_client().get("/login-help").text
    assert f"/auth/dev-login?email=dee%40{DOMAIN}" in page and "Dee" in page
    assert f"gone@{DOMAIN}" not in page  # inactive members aren't offered
    assert "dev-login" not in make_client(dev_login=False).get("/login-help").text


def test_me_requires_login_then_returns_member(factory, people):
    client = make_client()
    assert client.get("/me").status_code == 401
    login(client, f"DEE@{DOMAIN}")
    body = client.get("/me").json()
    assert body["email"] == f"dee@{DOMAIN}" and body["access_level"] == "member"
    client.get("/auth/logout")
    assert client.get("/me").status_code == 401


def test_deactivated_member_loses_session(factory, people):
    client = make_client()
    login(client, f"dee@{DOMAIN}")
    with factory.begin() as s:
        s.get(TeamMember, people["member"]).is_active = False
    assert client.get("/me").status_code == 401


# ---------------------------------------------------------------- admin panel


def test_admin_requires_admin_level(factory, people):
    anon = make_client()
    r = anon.get("/admin/")
    assert r.status_code == 302 and r.headers["location"] == "/login"
    assert anon.get("/admin/login").headers["location"] == "/login"  # not SQLAdmin's own form

    member = make_client()
    login(member, f"dee@{DOMAIN}")
    r = member.get("/admin/")
    assert r.status_code == 302 and r.headers["location"] == "/"

    admin = make_client()
    login(admin, f"admin@{DOMAIN}")
    assert admin.get("/admin/").status_code == 200
    assert admin.get("/admin/client/create").status_code == 200
    assert admin.get("/admin/team-member/list").status_code == 200


def test_tasks_and_outbox_are_read_only_in_admin(factory, people):
    with factory.begin() as s:
        req = Request(source=Source.GMAIL, external_id="m1")
        s.add(req)
        s.flush()
        (task,) = create_draft(s, DispatchPayload.model_validate(payload(req.id, {"a": []})))

    admin = make_client()
    login(admin, f"admin@{DOMAIN}")
    assert admin.get("/admin/task/list").status_code == 200
    for path in (
        f"/admin/task/edit/{task.id}",
        "/admin/task/create",
        f"/admin/request/edit/{req.id}",
        "/admin/task-edge/create",
        "/admin/outbox-event/create",
    ):
        assert admin.get(path).status_code in (403, 404), path
    r = admin.post(f"/admin/task/edit/{task.id}", data={"status": "done", "title": "hacked"})
    assert r.status_code in (403, 404)
    with factory() as s:
        from app.models import Task

        t = s.get(Task, task.id)
        assert (t.status, t.title) == ("draft", "Task a")
