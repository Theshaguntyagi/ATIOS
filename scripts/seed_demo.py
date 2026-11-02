"""Load realistic demo data into the dev database (no credentials needed).

    uv run python -m scripts.seed_demo            # once
    uv run python -m scripts.seed_demo --reset    # wipe ALL dev data first, then re-seed

Every workspace has something to show: drafts to review, work at every stage, a past-due
task, a failed AI breakdown, an unknown sender, logged hours and AI usage.
Sign in at http://localhost:8100/login.
"""

import json
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

from sqlalchemy import select

from app import decompose, notifications, task_edits
from app.contracts import DispatchPayload
from app.db import SessionLocal
from app.enums import AccessLevel, RequestStatus, Role, Source
from app.enums import TaskStatus as S
from app.intake import InboundMessage, ingest_message
from app.models import (
    Client,
    ClientContact,
    LlmCall,
    Mailbox,
    Request,
    Task,
    TaskComment,
    TeamMember,
    TimeEntry,
)
from app.state_machine import create_draft, dispatch_request, transition_status

DOMAIN = "demo.local"
TEAM = [  # handle, name, role, access, weekly hours
    ("admin", "Shagun Tyagi", Role.ACCOUNT_MANAGER, AccessLevel.ADMIN, 40),
    ("amy", "Amy Mehta", Role.ACCOUNT_MANAGER, AccessLevel.AM, 40),
    ("omar", "Omar Lal", Role.ACCOUNT_MANAGER, AccessLevel.OPS, 40),
    ("cy", "Cy Fernandes", Role.COPYWRITER, AccessLevel.MEMBER, 40),
    ("dee", "Dee Kapoor", Role.DESIGNER, AccessLevel.MEMBER, 40),
    ("ravi", "Ravi Nair", Role.DESIGNER, AccessLevel.MEMBER, 32),
    ("dev", "Dev Arora", Role.DEVELOPER, AccessLevel.MEMBER, 40),
    ("quinn", "Quinn Dsouza", Role.QA, AccessLevel.MEMBER, 30),
]

DIWALI_PLAN = {
    "summary": "Launch the Diwali sale landing page with hero banner and copy.",
    "priority": "high",
    "tasks": [
        {"temp_id": "t1", "title": "Write landing page copy", "role": "copywriter",
         "estimated_hours": 3,
         "description": "Hero headline, sub-line, 3 offer blocks and a call to action. Warm, "
                        "festive, not pushy. Keep headlines short for the banner."},
        {"temp_id": "t2", "title": "Design hero banner", "role": "designer",
         "deliverable_template": "banner", "depends_on": ["t1"]},
        {"temp_id": "t3", "title": "Build landing page", "role": "developer",
         "estimated_hours": 6, "depends_on": ["t1", "t2"]},
        {"temp_id": "t4", "title": "QA on mobile and desktop", "role": "qa",
         "estimated_hours": 2, "depends_on": ["t3"]},
    ],
}


class CannedLLM:
    last_call: ClassVar[dict] = {"model": "demo-model", "prompt_tokens": 2400,
                                 "completion_tokens": 520, "latency_ms": 8700, "ok": True}

    def complete(self, messages):
        return json.dumps(DIWALI_PLAN)


def reset() -> None:
    from sqlalchemy import text

    from app.db import engine
    from app.models import Base

    if "atios_test" in str(engine.url) or "prod" in str(engine.url):
        raise SystemExit(f"refusing to reset {engine.url}")
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    print(f"wiped dev data in {engine.url.database}")


def plan(s, req_id: int, summary: str, priority: str, tasks: list[dict]) -> dict[str, int]:
    created = create_draft(s, DispatchPayload.model_validate(
        {"request_id": req_id, "summary": summary, "priority": priority, "tasks": tasks}))
    return {t.temp_id: t.id for t in created}


def move(s, task_id: int, *statuses: S) -> None:
    for st in statuses:
        transition_status(s, task_id, st)


def main() -> None:
    if "--reset" in sys.argv:
        reset()
    today = date.today()
    with SessionLocal.begin() as s:
        if s.scalar(select(Client).where(Client.name == "Acme Retail")):
            print("demo data already present (use --reset to start over)")
            return
        m = {}
        for handle, name, role, level, cap in TEAM:
            m[handle] = TeamMember(email=f"{handle}@{DOMAIN}", name=name, role=role,
                                   access_level=level, weekly_capacity_hours=cap)
            s.add(m[handle])
        s.flush()
        ids = {k: v.id for k, v in m.items()}

        acme = Client(name="Acme Retail", account_manager_id=ids["amy"], budget_hours=120,
                      playbook={"rules": "Brand colours navy and gold. Every page gets mobile QA.",
                                "deliverable_templates": {"banner": {"hours": 4}},
                                "lessons": ["Always add a mobile QA step for web pages"]})
        north = Client(name="Northwind Foods", account_manager_id=ids["amy"], budget_hours=80,
                       playbook={"rules": "Friendly, family tone. Newsletters go out Thursdays."})
        blue = Client(name="Bluepeak Travel", account_manager_id=ids["amy"], budget_hours=50,
                      jira_project_key=None,
                      playbook={"rules": "SEO first: every page needs a meta description."})
        s.add_all([acme, north, blue])
        s.flush()
        s.add_all([
            ClientContact(client_id=acme.id, channel=Source.GMAIL, identity="@acme.example"),
            ClientContact(client_id=north.id, channel=Source.GMAIL, identity="@northwind.example"),
            ClientContact(client_id=blue.id, channel=Source.SLACK, identity="c0bluepeak"),
            Mailbox(address="acme@agency.example", client_id=acme.id),
            Mailbox(address="northwind@agency.example", client_id=north.id),
            Mailbox(address="bluepeak@agency.example", client_id=blue.id),
        ])

        def inbound(source, ext, sender, subject, body, client_id):
            return ingest_message(s, InboundMessage(
                source=source, external_id=ext, sender=sender, subject=subject, body_text=body),
                client_id=client_id)

        # 1. Northwind: meeting transcript, dispatched, work at every stage
        r = inbound(Source.FIREFLIES, "demo-mtg-1", "ops@northwind.example",
                    "Q4 campaign kickoff call",
                    "Priya: We need three social creatives, an October newsletter and tracking.\n"
                    "Amy: Newsletter Thursday, socials the week after.", north.id)
        t = plan(s, r, "Q4 campaign: newsletter, 3 social creatives, tracking.", "medium", [
            {"temp_id": "track", "title": "Set up campaign tracking", "role": "developer",
             "estimated_hours": 3},
            {"temp_id": "news", "title": "Draft October newsletter", "role": "copywriter",
             "estimated_hours": 4},
            {"temp_id": "newsd", "title": "Newsletter design", "role": "designer",
             "estimated_hours": 3, "depends_on": ["news"]},
            {"temp_id": "soc", "title": "Design 3 social creatives", "role": "designer",
             "estimated_hours": 6},
            {"temp_id": "cap", "title": "Social captions for Q4 creatives", "role": "copywriter",
             "estimated_hours": 2, "depends_on": ["soc"]},
        ])
        s.get(Request, r).llm_draft = None
        for key, who in (("track", "dev"), ("news", "cy"), ("newsd", "dee"), ("soc", "ravi"),
                         ("cap", "cy")):
            s.get(Task, t[key]).assignee_id = ids[who]
        s.get(Task, t["news"]).due_date = today + timedelta(days=3)
        s.get(Task, t["soc"]).due_date = today + timedelta(days=5)
        dispatch_request(s, r)
        move(s, t["track"], S.IN_PROGRESS, S.DONE)
        move(s, t["soc"], S.IN_PROGRESS)
        s.add(TimeEntry(task_id=t["track"], member_id=ids["dev"], hours=Decimal("3.5")))
        s.add(TimeEntry(task_id=t["soc"], member_id=ids["ravi"], hours=Decimal("2")))

        # 2. Acme: winter range, dispatched, in progress + a past-due QA task
        r = inbound(Source.GMAIL, "demo-msg-2", "Priya <priya@acme.example>",
                    "Winter range product pages",
                    "Please update the 8 winter range product pages: new copy and retouched "
                    "photos. Needs to be live by Monday.", acme.id)
        t = plan(s, r, "Refresh 8 winter range product pages.", "high", [
            {"temp_id": "photo", "title": "Retouch winter range photos", "role": "designer",
             "estimated_hours": 5},
            {"temp_id": "copy", "title": "Product page copy: winter range", "role": "copywriter",
             "estimated_hours": 3},
            {"temp_id": "qa", "title": "QA winter product pages", "role": "qa",
             "estimated_hours": 2, "depends_on": ["photo"]},
        ])
        for key, who in (("photo", "ravi"), ("copy", "cy"), ("qa", "quinn")):
            s.get(Task, t[key]).assignee_id = ids[who]
        s.get(Task, t["qa"]).due_date = today - timedelta(days=2)
        s.get(Task, t["copy"]).due_date = today + timedelta(days=1)
        dispatch_request(s, r)
        move(s, t["photo"], S.IN_PROGRESS, S.DONE)
        move(s, t["copy"], S.IN_PROGRESS)
        move(s, t["qa"], S.IN_PROGRESS)
        s.add(TimeEntry(task_id=t["photo"], member_id=ids["ravi"], hours=Decimal("6")))
        s.add(TimeEntry(task_id=t["copy"], member_id=ids["cy"], hours=Decimal("1.5"),
                        note="first draft of 4 pages"))
        s.add(TaskComment(task_id=t["copy"], author_id=ids["amy"],
                          body="Priya liked last year's \"Light up every room\" line. Worth a nod."))

        # 3. Bluepeak: blog refresh, dispatched, one ready + one past due
        r = inbound(Source.SLACK, "C0BLUEPEAK:1700000000.1", "c0bluepeak",
                    "Blog refresh: meta descriptions", "Can we refresh the blog SEO this week?",
                    blue.id)
        t = plan(s, r, "Refresh blog SEO.", "low", [
            {"temp_id": "meta", "title": "Rewrite meta descriptions for 12 pages",
             "role": "copywriter", "estimated_hours": 2},
            {"temp_id": "pub", "title": "Publish blog SEO updates", "role": "developer",
             "estimated_hours": 1},
        ])
        s.get(Task, t["meta"]).assignee_id = ids["cy"]
        s.get(Task, t["pub"]).assignee_id = ids["dev"]
        s.get(Task, t["pub"]).due_date = today - timedelta(days=1)
        dispatch_request(s, r)

        # pilot metric: AI baselines for the dispatched requests (unchanged / major edit)
        for req in s.scalars(select(Request).where(Request.status == RequestStatus.DISPATCHED)):
            tasks = list(s.scalars(select(Task).where(Task.request_id == req.id)))
            req.llm_draft = {"summary": req.summary, "priority": "medium", "tasks": [
                {"temp_id": x.temp_id, "title": x.title, "role": x.role.value, "depends_on": []}
                for x in tasks]}
        s.flush()

        # 4. Acme voice note the AI couldn't parse
        r = inbound(Source.WHATSAPP, "demo-wa-1", "+919800000001", "WhatsApp message (voice note)",
                    "[voice note transcript]\nHi, uh, the colours on the banner, can we, the gold "
                    "one, like last time but brighter? And the other thing from Tuesday.",
                    acme.id)
        req = s.get(Request, r)
        req.status = RequestStatus.FAILED
        req.failure_reason = "LLM output invalid after 3 attempts: tasks: list should have at " \
                             "least 1 item"

        # 5. Bluepeak request still waiting for the AI
        inbound(Source.SLACK, "C0BLUEPEAK:1700000999.2", "c0bluepeak",
                "Fix broken redirects after migration",
                "About 30 old URLs 404 since the migration. List attached in the thread.", blue.id)

        # 6. Unknown sender (admin triage)
        inbound(Source.GMAIL, "demo-msg-9", "someone@unknown-co.example",
                "Can you quote for SEO?", "Please send a quote for SEO work.", None)

        # 6b. Finished work from the last two months: fills reports, charts and client pages
        history = [
            (north, "September social pack", [("Write 6 social captions", "copywriter", "cy"),
                                              ("Design 6 social posts", "designer", "dee"),
                                              ("Schedule posts", "developer", "dev")]),
            (acme, "Festive email series", [("Email copy x3", "copywriter", "cy"),
                                            ("Email templates", "designer", "ravi"),
                                            ("Build and test emails", "developer", "dev"),
                                            ("Inbox rendering QA", "qa", "quinn")]),
            (blue, "Summer destinations microsite", [("Destination copy", "copywriter", "cy"),
                                                     ("Microsite design", "designer", "dee"),
                                                     ("Build microsite", "developer", "dev")]),
        ]
        now = datetime.now(UTC)
        for n, (client, subject, steps) in enumerate(history):
            r = inbound(Source.GMAIL, f"demo-old-{n}", f"team@{client.name.split()[0].lower()}"
                        ".example", subject, f"{subject}: brief attached.", client.id)
            t = plan(s, r, subject + ".", "medium", [
                {"temp_id": f"s{i}", "title": title, "role": role, "estimated_hours": 4 + i,
                 "depends_on": [f"s{i - 1}"] if i else []}
                for i, (title, role, _) in enumerate(steps)])
            for i, (_, _, who) in enumerate(steps):
                s.get(Task, t[f"s{i}"]).assignee_id = ids[who]
            dispatch_request(s, r)
            for i, (_, _, who) in enumerate(steps):
                move(s, t[f"s{i}"], S.IN_PROGRESS, S.DONE)
                for week in range(1, 9):  # spread hours over the past eight weeks
                    if (week + i + n) % 3 == 0:
                        continue
                    s.add(TimeEntry(task_id=t[f"s{i}"], member_id=ids[who],
                                    hours=Decimal(str(1 + (week * 7 + i * 3 + n) % 5)),
                                    note="", created_at=now - timedelta(weeks=week, days=i)))
            s.flush()
            for i in range(len(steps)):
                s.get(Task, t[f"s{i}"]).updated_at = now - timedelta(days=3 + 4 * i + n)
        # this week's hours on live work
        for days, task_title, who, h in ((0, "Design 3 social creatives", "ravi", "2.5"),
                                         (1, "Set up campaign tracking", "dev", "1"),
                                         (2, "Product page copy: winter range", "cy", "2"),
                                         (1, "QA winter product pages", "quinn", "1.5")):
            task = s.scalar(select(Task).where(Task.title == task_title))
            s.add(TimeEntry(task_id=task.id, member_id=ids[who], hours=Decimal(h),
                            created_at=now - timedelta(days=days)))

        # more due dates across the month, so the calendar has a rhythm
        for title, days in (("Newsletter design", 6), ("Social captions for Q4 creatives", 9),
                            ("Rewrite meta descriptions for 12 pages", 2)):
            s.scalar(select(Task).where(Task.title == title)).due_date = today + timedelta(
                days=days)

        # conversation with @mentions (creates notifications like the real UI does)
        news = s.scalar(select(Task).where(Task.title == "Draft October newsletter"))
        north_client = s.get(Client, north.id)
        for who, body in (("amy", "Priya wants the recipe section first this month. "
                                  "@Cy can you lead with it?"),
                          ("cy", "On it. @Dee I'll hand over the copy by Wednesday so you "
                                 "have two days for the layout.")):
            author = s.get(TeamMember, ids[who])
            s.add(TaskComment(task_id=news.id, author_id=author.id, body=body))
            task_edits.on_comment(s, news, north_client, author, body)

        for i in range(6):
            s.add(LlmCall(purpose="decompose", model="demo-model", prompt_tokens=2300 + 50 * i,
                          completion_tokens=480 + 20 * i, latency_ms=7800 + 300 * i, ok=i != 5))

        # 7. Acme Diwali draft via the real decomposition path (AM reviews it first)
        inbound(Source.GMAIL, "demo-msg-1", "Priya <priya@acme.example>",
                "Diwali sale landing page",
                "Hi team,\n\nWe need a landing page for the Diwali sale going live next Friday: "
                "hero banner, short copy, and make sure it works on mobile.\n\nBrand colours as "
                "usual (navy and gold).\n\nThanks,\nPriya", acme.id)

    while decompose.process_one(SessionLocal, CannedLLM()):
        pass  # drafts the Diwali request (and anything else waiting with a client)

    with SessionLocal.begin() as s:  # keep the redirects request waiting, as in real life
        for req in s.scalars(select(Request).where(Request.raw_payload["subject"].as_string()
                                                   == "Fix broken redirects after migration")):
            for task in s.scalars(select(Task).where(Task.request_id == req.id)):
                s.delete(task)
            req.status, req.summary, req.priority, req.llm_draft = (
                RequestStatus.RECEIVED, None, None, None)
        # what the UI does on approve/reject: drafts already dealt with leave the bell
        for req in s.scalars(select(Request).where(Request.status != RequestStatus.DRAFTED)):
            notifications.resolve(s, f"/requests/{req.id}")

    print("Seeded. Open http://localhost:8100/login and pick someone:")
    for handle, name, _, level, _ in TEAM:
        print(f"  {handle + '@' + DOMAIN:<20} {name:<16} ({level.value})")


if __name__ == "__main__":
    main()
