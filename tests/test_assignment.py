from decimal import Decimal

from sqlalchemy import select

from app.decompose import assign_members, build_messages, expand_chains
from app.decompose import process_one as decompose_one
from app.enums import Role
from app.enums import TaskStatus as S
from app.models import Client, Request, Task, TeamMember
from tests.test_decompose import (
    FakeLLM,
    plan,
    world,  # noqa: F401  (fixture)
)

CHAIN = {"landing_page": {"tasks": [
    {"key": "copy", "title": "Write copy", "role": "copywriter", "hours": 3},
    {"key": "design", "title": "Design", "role": "designer", "hours": 4, "depends_on": ["copy"]},
    {"key": "build", "title": "Build", "role": "developer", "hours": 6,
     "depends_on": ["copy", "design"], "requires_jira": True},
]}}


def test_expand_chain_rewires_dependencies():
    tasks = [
        {"temp_id": "brief", "title": "Brief", "role": "account_manager", "depends_on": []},
        {"temp_id": "lp", "title": "Diwali page", "role": "developer",
         "deliverable_template": "landing_page", "depends_on": ["brief"]},
        {"temp_id": "qa", "title": "QA", "role": "qa", "depends_on": ["lp"]},
    ]
    out = {t["temp_id"]: t for t in expand_chains(tasks, CHAIN)}
    assert set(out) == {"brief", "lp-copy", "lp-design", "lp-build", "qa"}
    assert out["lp-copy"]["depends_on"] == ["brief"]  # entry point inherits
    assert out["lp-build"]["depends_on"] == ["lp-copy", "lp-design"]
    assert out["qa"]["depends_on"] == ["lp-build"]  # re-pointed to the chain's last step
    assert out["lp-build"]["requires_jira"] is True
    assert out["lp-design"]["title"] == "Diwali page: Design"


def test_llm_template_choice_expands_into_validated_draft(factory, world):  # noqa: F811
    with factory.begin() as s:
        c = s.get(Client, world["client"])
        c.playbook = {**c.playbook, "deliverable_templates": {**c.playbook[
            "deliverable_templates"], **CHAIN}}
    reply = plan([{"temp_id": "t1", "title": "Diwali page", "role": "developer",
                   "deliverable_template": "landing_page"},
                  {"temp_id": "t2", "title": "Report", "role": "account_manager",
                   "depends_on": ["t1"]}])
    llm = FakeLLM([reply])
    assert decompose_one(factory, llm)
    assert "landing_page (expands to: Write copy (copywriter) -> Design (designer)" in \
        llm.calls[0][0]["content"]
    with factory() as s:
        tasks = {t.temp_id: t for t in s.scalars(select(Task).where(
            Task.request_id == world["request"]))}
    assert set(tasks) == {"t1-copy", "t1-design", "t1-build", "t2"}
    assert tasks["t1-build"].estimated_hours == 6 and tasks["t1-build"].remaining_parents == 2
    assert tasks["t2"].remaining_parents == 1
    assert tasks["t1-copy"].assignee_id == world["cw"]


def test_untouched_chain_template_draft_counts_as_unchanged(factory, world):  # noqa: F811
    from app.metrics import edit_rate
    from app.state_machine import dispatch_request

    with factory.begin() as s:
        c = s.get(Client, world["client"])
        c.playbook = {**c.playbook, "deliverable_templates": CHAIN}
    reply = plan([{"temp_id": "t1", "title": "Diwali page", "role": "developer",
                   "deliverable_template": "landing_page"}])
    decompose_one(factory, FakeLLM([reply]))
    with factory.begin() as s:
        dispatch_request(s, world["request"])  # AM approves without edits
    with factory() as s:
        assert edit_rate(s) == {"unchanged": 1, "minor": 0, "major": 0}


def test_assignment_balances_hours_against_capacity(factory, world):  # noqa: F811
    with factory.begin() as s:
        s.get(TeamMember, world["d1"]).weekly_capacity_hours = 40
        s.get(TeamMember, world["d2"]).weekly_capacity_hours = 10  # part-timer
        req = s.get(Request, world["request"])
        # d1 has 8h open (20% of 40); d2 has 3h open (30% of 10) -> d1 is relatively freer
        s.add_all([
            Task(request_id=req.id, temp_id="a", title="A", role=Role.DESIGNER,
                 assignee_id=world["d1"], status=S.IN_PROGRESS, estimated_hours=8),
            Task(request_id=req.id, temp_id="b", title="B", role=Role.DESIGNER,
                 assignee_id=world["d2"], status=S.READY, estimated_hours=3),
            Task(request_id=req.id, temp_id="c", title="Done one", role=Role.DESIGNER,
                 assignee_id=world["d1"], status=S.DONE, estimated_hours=100),  # not open
        ])
    with factory() as s:
        # first 10h task -> d1 (20%) ; d1 now 18/40=45% vs d2 30% -> second goes to d2
        assert assign_members(s, [Role.DESIGNER, Role.DESIGNER],
                              [Decimal(10), Decimal(1)]) == [world["d1"], world["d2"]]


def test_lessons_are_injected_into_prompt():
    client = Client(name="A", playbook={"lessons": ["Always add a QA task for web pages", " "]})
    req = Request(raw_payload={"subject": "s", "body": "b"})
    system = build_messages(client, req)[0]["content"]
    assert "Lessons from past corrections" in system and "Always add a QA task" in system
