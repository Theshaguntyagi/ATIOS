from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import func, select

from app.enums import AccessLevel, Role, Source
from app.gmail import poll_mailboxes
from app.models import Client, ClientContact, Mailbox, Request, TeamMember
from scripts.setup_import import apply, read, write_template
from tests.test_intake import FakeGmail, inbound
from tests.test_web import DOMAIN, make_client


def seed_accounts(factory) -> dict[str, int]:
    with factory.begin() as s:
        acme, globex = Client(name="Acme"), Client(name="Globex")
        s.add_all([acme, globex])
        s.flush()
        s.add(ClientContact(client_id=globex.id, channel=Source.GMAIL, identity="@globex.com"))
        s.add_all([Mailbox(address="acme@agency.com", client_id=acme.id),
                   Mailbox(address="shared@agency.com"),
                   Mailbox(address="broken@agency.com")])
        return {"acme": acme.id, "globex": globex.id}


# ---------------------------------------------------------------- multi-mailbox polling


def test_each_account_mailbox_assigns_its_client(factory):
    ids = seed_accounts(factory)
    boxes = {
        # sender is a Globex address, but it arrived in Acme's mailbox -> Acme
        "acme@agency.com": FakeGmail({"m1": inbound("m1", sender="ceo@globex.com")}),
        "shared@agency.com": FakeGmail({"m1": inbound("m1", sender="ceo@globex.com")}),
    }

    def connect(box):
        if box.address == "broken@agency.com":
            raise RuntimeError("delegation not granted for this mailbox")
        return boxes[box.address]

    results = poll_mailboxes(factory, connect)
    assert results["acme@agency.com"].ingested == 1
    assert results["shared@agency.com"].ingested == 1  # same Gmail id, different mailbox
    with factory() as s:
        reqs = {r.external_id: r for r in s.scalars(select(Request))}
        assert reqs["acme@agency.com:m1"].client_id == ids["acme"]
        assert reqs["shared@agency.com:m1"].client_id == ids["globex"]  # matched by sender
        assert reqs["acme@agency.com:m1"].raw_payload["mailbox"] == "acme@agency.com"
        status = {b.address: b for b in s.scalars(select(Mailbox))}
    assert status["acme@agency.com"].last_ingested_at is not None
    assert status["acme@agency.com"].last_error is None
    assert "delegation not granted" in status["broken@agency.com"].last_error
    assert status["broken@agency.com"].last_polled_at is not None


def test_repolling_does_not_duplicate_and_inactive_boxes_are_skipped(factory):
    seed_accounts(factory)
    with factory.begin() as s:
        s.scalar(select(Mailbox).where(Mailbox.address == "broken@agency.com")).is_active = False
    acme = FakeGmail({"m1": inbound("m1")}, fail_mark=True)  # label swap keeps failing
    shared = FakeGmail({})
    connect = {"acme@agency.com": acme, "shared@agency.com": shared}.__getitem__
    poll_mailboxes(factory, lambda b: connect(b.address))
    second = poll_mailboxes(factory, lambda b: connect(b.address))
    assert second["acme@agency.com"].duplicates == 1 and "broken@agency.com" not in second
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Request)) == 1


def test_settings_page_lists_mailboxes(factory):
    seed_accounts(factory)
    with factory.begin() as s:
        s.add(TeamMember(email=f"ad@{DOMAIN}", name="Ad", role=Role.ACCOUNT_MANAGER,
                         access_level=AccessLevel.ADMIN))
    c = make_client()
    c.get("/auth/dev-login", params={"email": f"ad@{DOMAIN}"})
    page = c.get("/settings").text
    assert "acme@agency.com" in page and "Any (match by sender)" in page


# ---------------------------------------------------------------- setup import


def test_template_import_roundtrip_and_rerun(factory, tmp_path: Path):
    path = tmp_path / "setup.xlsx"
    write_template(path)
    plan = read(path)
    assert plan.errors == []
    with factory.begin() as s:
        counts = apply(s, plan)
    assert counts["team added"] == 2 and counts["accounts added"] == 1
    with factory() as s:
        acme = s.scalar(select(Client).where(Client.name == "Acme Retail"))
        amy = s.scalar(select(TeamMember).where(TeamMember.email == "amy@agency.com"))
        assert acme.account_manager_id == amy.id and amy.access_level == AccessLevel.AM
        assert acme.jira_sync_enabled and acme.jira_project_key == "ACME"
        lp = acme.playbook["deliverable_templates"]["landing_page"]["tasks"]
        assert [t["key"] for t in lp] == ["copy", "build"]
        assert lp[1]["depends_on"] == ["copy"] and lp[1]["requires_jira"] is True
        assert acme.playbook["deliverable_templates"]["banner"] == {"hours": 4.0}
        box = s.scalar(select(Mailbox).where(Mailbox.address == "acme@agency.com"))
        assert box.client_id == acme.id
        acme.playbook = {**acme.playbook, "lessons": ["keep me"]}
        s.commit()

    with factory.begin() as s:  # re-running updates in place and keeps lessons
        counts = apply(s, read(path))
    assert counts.get("team added") is None and counts["team updated"] == 2
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(TeamMember)) == 2
        assert s.scalar(select(Client).where(Client.name == "Acme Retail")
                        ).playbook["lessons"] == ["keep me"]


def test_import_reports_every_problem_and_loads_nothing(factory, tmp_path: Path):
    path = tmp_path / "bad.xlsx"
    write_template(path)
    wb = load_workbook(path)
    wb["Team"].append(["bad-email", "X", "wizard", "boss", "", "lots", ""])
    wb["Mailboxes"].append(["x@agency.com", "Unknown Co", "token", "", ""])
    wb["Contacts"].append(["Acme Retail", "fax", "123"])
    wb["Deliverables"].append(["Acme Retail", "loop", "", "a", "A", "qa", 1, "b", ""])
    wb["Deliverables"].append(["Acme Retail", "loop", "", "b", "B", "qa", 1, "a", ""])
    wb.save(path)
    errors = "\n".join(read(path).errors)
    for expected in ("Team row 5: email is missing", "Mailboxes row 4: client 'Unknown Co'",
                     "auth=token needs token_file", "Contacts row 4: channel must be",
                     "loop: steps depend on each other"):
        assert expected in errors, expected
