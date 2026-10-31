"""Load demo data into the dev database so the screens can be tried without credentials.

    uv run python -m scripts.seed_demo            # once
    uv run python -m scripts.seed_demo --reset    # wipe ALL dev data first, then re-seed

Creates a team, one client, one inbound email, and decomposes it with a canned plan (no LLM).
Then run the app with DEV_LOGIN=true and sign in at /auth/dev-login?email=<one of below>.
"""

import json
import sys

from sqlalchemy import select

from app import decompose
from app.db import SessionLocal
from app.enums import AccessLevel, Role, Source
from app.intake import InboundMessage, ingest_message
from app.models import Client, ClientContact, TeamMember

DOMAIN = "demo.local"
TEAM = [
    ("admin", "Admin User", Role.ACCOUNT_MANAGER, AccessLevel.ADMIN),
    ("amy", "Amy (AM)", Role.ACCOUNT_MANAGER, AccessLevel.AM),
    ("cy", "Cy (Copy)", Role.COPYWRITER, AccessLevel.MEMBER),
    ("dee", "Dee (Design)", Role.DESIGNER, AccessLevel.MEMBER),
    ("dev", "Dev (Developer)", Role.DEVELOPER, AccessLevel.MEMBER),
    ("quinn", "Quinn (QA)", Role.QA, AccessLevel.MEMBER),
]

CANNED_PLAN = {
    "summary": "Launch the Diwali sale landing page with banner and copy.",
    "priority": "high",
    "tasks": [
        {"temp_id": "t1", "title": "Write landing page copy", "role": "copywriter"},
        {"temp_id": "t2", "title": "Design hero banner", "role": "designer",
         "deliverable_template": "banner", "depends_on": ["t1"]},
        {"temp_id": "t3", "title": "Build landing page", "role": "developer",
         "estimated_hours": 6, "depends_on": ["t1", "t2"]},
        {"temp_id": "t4", "title": "QA landing page on mobile and desktop", "role": "qa",
         "estimated_hours": 2, "depends_on": ["t3"]},
    ],
}


class CannedLLM:
    def complete(self, messages):
        return json.dumps(CANNED_PLAN)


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


def main() -> None:
    if "--reset" in sys.argv:
        reset()
    with SessionLocal.begin() as s:
        if s.scalar(select(Client).where(Client.name == "Acme Retail")):
            print("demo data already present")
            return
        members = {}
        for handle, name, role, level in TEAM:
            m = TeamMember(email=f"{handle}@{DOMAIN}", name=name, role=role, access_level=level)
            s.add(m)
            members[handle] = m
        s.flush()
        client = Client(
            name="Acme Retail",
            account_manager_id=members["amy"].id,
            playbook={
                "rules": "Brand colours: navy and gold. Every page needs mobile QA.",
                "deliverable_templates": {"banner": {"hours": 4}},
            },
        )
        s.add(client)
        s.flush()
        s.add(ClientContact(client_id=client.id, channel=Source.GMAIL, identity="@acme.example"))
        ingest_message(s, InboundMessage(
            source=Source.GMAIL, external_id="demo-msg-1", thread_id="demo-thread-1",
            sender="Priya <priya@acme.example>", subject="Diwali sale landing page",
            body_text="Hi team,\n\nWe need a landing page for the Diwali sale going live next "
                      "Friday: hero banner, short copy, and make sure it works on mobile.\n\n"
                      "Thanks,\nPriya",
        ))
        ingest_message(s, InboundMessage(
            source=Source.GMAIL, external_id="demo-msg-2", sender="someone@unknown-co.example",
            subject="Can you quote for SEO?", body_text="Please send a quote for SEO work.",
        ))

    decompose.process_one(SessionLocal, CannedLLM())
    print("Seeded. Sign in as one of:")
    for handle, name, _, level in TEAM:
        print(f"  {handle + '@' + DOMAIN:<20} {name:<18} ({level.value})")


if __name__ == "__main__":
    main()
