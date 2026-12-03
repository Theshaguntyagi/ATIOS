"""Setup-data admin (/admin): every form must save what it shows, and bad input must come
back as a readable form error, never a 500 or a raw SQL message."""

import json

import pytest

from app.enums import AccessLevel, Role, Source
from app.models import Client, ClientContact, Mailbox, TeamMember
from app.models import Request as WorkRequest
from tests.test_web import DOMAIN, login, make_client


@pytest.fixture
def setup(factory) -> dict[str, int]:
    with factory.begin() as s:
        ad = TeamMember(email=f"admin@{DOMAIN}", name="Ad Min", role=Role.ACCOUNT_MANAGER,
                        access_level=AccessLevel.ADMIN)
        amy = TeamMember(email=f"amy@{DOMAIN}", name="Amy Mehta", role=Role.ACCOUNT_MANAGER,
                         access_level=AccessLevel.AM)
        s.add_all([ad, amy])
        s.flush()
        acme = Client(name="Acme Retail", account_manager_id=amy.id, playbook={})
        s.add(acme)
        s.flush()
        s.add(WorkRequest(source=Source.GMAIL, external_id="m1", client_id=acme.id))
        return {"admin": ad.id, "amy": amy.id, "acme": acme.id}


@pytest.fixture
def admin(setup):
    c = make_client()
    login(c, f"admin@{DOMAIN}")
    return c


def assert_form_error(r, text):
    assert r.status_code == 400, r.status_code
    assert text in r.text, r.text[-2000:]
    assert "INSERT INTO" not in r.text and "UPDATE " not in r.text  # no raw SQL shown


def test_every_page_opens(admin, setup):
    for view in ("client", "client-contact", "mailbox", "team-member", "request", "task",
                 "task-edge", "outbox-event"):
        assert admin.get(f"/admin/{view}/list").status_code == 200, view
        assert admin.get(f"/admin/{view}/list", params={"search": "x"}).status_code == 200, view
    for path in ("/admin/client/create", "/admin/client-contact/create", "/admin/mailbox/create",
                 "/admin/team-member/create", f"/admin/client/edit/{setup['acme']}",
                 f"/admin/client/details/{setup['acme']}",
                 f"/admin/team-member/edit/{setup['amy']}"):
        assert admin.get(path).status_code == 200, path


def test_names_labels_and_way_back_to_app(admin, setup):
    index = admin.get("/admin/client/list").text
    assert "Amy Mehta" in index  # the AM by name, not "2"
    assert "Assistant manager" in index
    assert "Mailboxes" in index and "Task dependencies" in index
    assert "Mailboxs" not in index and "dependencys" not in index
    assert 'href="/"' in index  # back to the ATIOS workspace


def test_client_form_assigns_account_manager_and_hides_system_fields(admin, setup, factory):
    form = admin.get("/admin/client/create").text
    assert 'name="account_manager"' in form
    assert 'name="created_at"' not in form and 'name="playbook_reminded_at"' not in form
    r = admin.post("/admin/client/create", data={
        "name": "Globex", "account_manager": str(setup["amy"]), "budget_hours": "40",
        "playbook": "{}", "save": "Save"})
    assert r.status_code == 302, r.text[-1500:]
    with factory() as s:
        g = s.query(Client).filter_by(name="Globex").one()
        assert g.account_manager_id == setup["amy"]


def test_client_validation(admin, setup):
    assert_form_error(admin.post("/admin/client/create", data={
        "name": "Acme Retail", "playbook": "{}", "save": "Save"}), "already exists")
    assert_form_error(admin.post("/admin/client/create", data={
        "name": "Neg", "budget_hours": "-5", "playbook": "{}", "save": "Save"}), "0 or more")
    assert_form_error(admin.post("/admin/client/create", data={
        "name": "Bad", "playbook": "{not json", "save": "Save"}), "JSON")


def test_client_with_requests_cannot_be_deleted(admin, setup, factory):
    page = admin.get("/admin/client/list").text
    assert "/admin/client/delete" not in page
    admin.delete("/admin/client/delete", params={"pks": str(setup["acme"])})
    with factory() as s:
        assert s.get(Client, setup["acme"]) is not None


def test_contact_create_links_client_and_normalizes(admin, setup, factory):
    form = admin.get("/admin/client-contact/create").text
    assert 'name="client"' in form
    r = admin.post("/admin/client-contact/create", data={
        "client": str(setup["acme"]), "channel": "gmail", "identity": "  Jo@ACME.com ",
        "save": "Save"})
    assert r.status_code == 302, r.text[-1500:]
    with factory() as s:
        c = s.query(ClientContact).one()
        assert (c.client_id, c.identity) == (setup["acme"], "jo@acme.com")
    assert_form_error(admin.post("/admin/client-contact/create", data={
        "client": str(setup["acme"]), "channel": "gmail", "identity": "JO@acme.com",
        "save": "Save"}), "already")
    assert_form_error(admin.post("/admin/client-contact/create", data={
        "client": "", "channel": "gmail", "identity": "x@y.com", "save": "Save"}),
        "Pick the client")
    assert_form_error(admin.post("/admin/client-contact/create", data={
        "client": str(setup["acme"]), "channel": "gmail", "identity": "acme", "save": "Save"}),
        "must be an address")


def test_mailbox_create_and_auth_check(admin, setup, factory):
    form = admin.get("/admin/mailbox/create").text
    assert 'name="client"' in form
    assert_form_error(admin.post("/admin/mailbox/create", data={
        "address": "a@agency.example", "auth": "bogus", "is_active": "y", "save": "Save"}),
        "delegated")
    r = admin.post("/admin/mailbox/create", data={
        "address": " A@Agency.example ", "client": str(setup["acme"]), "auth": "delegated",
        "is_active": "y", "save": "Save"})
    assert r.status_code == 302, r.text[-1500:]
    with factory() as s:
        m = s.query(Mailbox).one()
        assert (m.address, m.client_id) == ("a@agency.example", setup["acme"])


def test_team_member_validation(admin, setup, factory):
    base = {"name": "New Person", "role": "designer", "access_level": "member",
            "weekly_capacity_hours": "40", "is_active": "y", "save": "Save"}
    assert_form_error(admin.post("/admin/team-member/create",
                                 data=base | {"email": "AMY@" + DOMAIN}), "already")
    assert_form_error(admin.post("/admin/team-member/create",
                                 data=base | {"email": "x@" + DOMAIN,
                                              "weekly_capacity_hours": "-1"}), "0 or more")
    r = admin.post("/admin/team-member/create", data=base | {"email": " New@" + DOMAIN})
    assert r.status_code == 302, r.text[-1500:]
    with factory() as s:
        assert s.query(TeamMember).filter_by(email=f"new@{DOMAIN}").one()


def test_admin_cannot_lock_themselves_out(admin, setup, factory):
    me = {"email": f"admin@{DOMAIN}", "name": "Ad Min", "role": "account_manager",
          "weekly_capacity_hours": "40", "save": "Save"}
    assert_form_error(admin.post(f"/admin/team-member/edit/{setup['admin']}",
                                 data=me | {"access_level": "member", "is_active": "y"}),
                      "your own")
    assert_form_error(admin.post(f"/admin/team-member/edit/{setup['admin']}",
                                 data=me | {"access_level": "admin"}), "your own")
    with factory() as s:
        m = s.get(TeamMember, setup["admin"])
        assert m.access_level == AccessLevel.ADMIN and m.is_active


def test_read_only_views_show_names(admin, setup):
    assert "Acme Retail" in admin.get("/admin/request/list").text


def test_export_works(admin):
    r = admin.get("/admin/client/export/csv")
    assert r.status_code == 200 and "Acme Retail" in r.text
    assert json.loads(admin.get("/admin/team-member/export/json").text)
