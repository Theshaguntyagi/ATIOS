"""Load a 200+ person agency into a SEPARATE database to check ATIOS at full size.

    DATABASE_URL=postgresql+psycopg://atios:atios@localhost:5433/atios_scale \
        uv run python -m scripts.seed_scale [--people 220] [--requests 1500]

Everything goes through the state machine (create_draft, dispatch_request,
transition_status), so remaining_parents, outbox events and notifications are real.
Refuses to run against a database whose name doesn't contain "scale".
Sign in with /auth/dev-login?email=am1@scale.local (or admin@, ops1@, s1@ ...).
"""

import random
import sys
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, text

from app.contracts import DispatchPayload
from app.db import SessionLocal, engine
from app.enums import AccessLevel, Role, Source
from app.enums import TaskStatus as S
from app.models import Base, Client, ClientContact, Request, Task, TeamMember, TimeEntry
from app.state_machine import create_draft, dispatch_request, transition_status

DOMAIN = "scale.local"
SPECIALIST_ROLES = [Role.COPYWRITER, Role.DESIGNER, Role.DESIGNER, Role.DEVELOPER,
                    Role.DEVELOPER, Role.QA]
CHAIN = [("Write copy", Role.COPYWRITER), ("Design visuals", Role.DESIGNER),
         ("Build page", Role.DEVELOPER), ("QA pass", Role.QA)]


def arg(name: str, default: int) -> int:
    return int(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


def main() -> None:
    if "scale" not in (engine.url.database or ""):
        raise SystemExit(f"refusing: {engine.url.database} is not a *scale* database")
    people, n_requests = arg("--people", 220), arg("--requests", 1500)
    rnd = random.Random(7)
    t0 = time.monotonic()
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))

    n_am, n_ops = max(people // 18, 2), 3
    with SessionLocal.begin() as s:
        members = [TeamMember(email=f"admin@{DOMAIN}", name="Admin", role=Role.ACCOUNT_MANAGER,
                              access_level=AccessLevel.ADMIN)]
        members += [TeamMember(email=f"am{i}@{DOMAIN}", name=f"Assistant Manager {i}",
                               role=Role.ACCOUNT_MANAGER, access_level=AccessLevel.AM)
                    for i in range(1, n_am + 1)]
        members += [TeamMember(email=f"ops{i}@{DOMAIN}", name=f"Ops Lead {i}",
                               role=Role.ACCOUNT_MANAGER, access_level=AccessLevel.OPS)
                    for i in range(1, n_ops + 1)]
        for i in range(1, people - len(members) + 1):
            members.append(TeamMember(email=f"s{i}@{DOMAIN}", name=f"Specialist {i}",
                                      role=SPECIALIST_ROLES[i % len(SPECIALIST_ROLES)],
                                      access_level=AccessLevel.MEMBER,
                                      weekly_capacity_hours=rnd.choice([32, 40, 40])))
        s.add_all(members)
        s.flush()
        ams = [m.id for m in members if m.access_level == AccessLevel.AM]
        by_role: dict[Role, list[int]] = {}
        for m in members:
            if m.access_level == AccessLevel.MEMBER:
                by_role.setdefault(m.role, []).append(m.id)
        clients = [Client(name=f"Client {i:03d}", account_manager_id=ams[i % len(ams)],
                          budget_hours=rnd.choice([40, 80, 120, 200]))
                   for i in range(1, people // 3 + 1)]
        s.add_all(clients)
        s.flush()
        s.add_all(ClientContact(client_id=c.id, channel=Source.GMAIL,
                                identity=f"@client{c.id}.example") for c in clients)
        client_ids = [c.id for c in clients]
    print(f"{people} people, {len(client_ids)} clients in {time.monotonic() - t0:.0f}s")

    today = date.today()
    batch = 50
    for start in range(0, n_requests, batch):
        with SessionLocal.begin() as s:
            for n in range(start, min(start + batch, n_requests)):
                cid = rnd.choice(client_ids)
                req = Request(client_id=cid, source=Source.GMAIL, external_id=f"scale-{n}",
                              raw_payload={"sender": f"pm@client{cid}.example",
                                           "subject": f"Request {n}",
                                           "body_text": "Please build the campaign page."})
                s.add(req)
                s.flush()
                specs = []
                for k, (title, role) in enumerate(CHAIN[:rnd.choice([2, 3, 4, 4])]):
                    specs.append({"temp_id": f"t{k + 1}", "title": f"{title} #{n}",
                                  "role": role.value, "assignee_id": rnd.choice(by_role[role]),
                                  "estimated_hours": rnd.choice([1, 2, 3, 4, 6]),
                                  "depends_on": [f"t{k}"] if k else []})
                tasks = create_draft(s, DispatchPayload.model_validate({
                    "request_id": req.id, "summary": f"Campaign page {n}",
                    "priority": rnd.choice(["low", "medium", "high"]), "tasks": specs}))
                for t in tasks:
                    t.due_date = today + timedelta(days=rnd.randint(-5, 30))
                if rnd.random() < 0.08:
                    continue  # leave some drafts for AMs to review
                dispatch_request(s, req.id)
                done = rnd.randint(0, len(tasks))
                for t in sorted(tasks, key=lambda t: t.id)[:done]:
                    transition_status(s, t.id, S.IN_PROGRESS)
                    transition_status(s, t.id, S.DONE)
                    s.add(TimeEntry(task_id=t.id, member_id=t.assignee_id,
                                    hours=Decimal(rnd.choice([1, 2, 3, 4])),
                                    created_at=datetime.now(UTC)
                                    - timedelta(days=rnd.randint(0, 60))))
                if done < len(tasks) and rnd.random() < 0.5:
                    nxt = sorted(tasks, key=lambda t: t.id)[done]
                    transition_status(s, nxt.id, S.IN_PROGRESS)
        print(f"  {min(start + batch, n_requests)}/{n_requests} requests "
              f"({time.monotonic() - t0:.0f}s)", flush=True)
    with SessionLocal() as s:
        n_tasks = s.scalar(select(Task.id).order_by(Task.id.desc()).limit(1))
    print(f"done: {n_requests} requests, ~{n_tasks} tasks in {time.monotonic() - t0:.0f}s "
          f"at {datetime.now(UTC):%H:%M}")


if __name__ == "__main__":
    main()
