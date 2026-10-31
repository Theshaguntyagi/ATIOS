"""PII minimisation (13.10).

- redact(): strip email addresses and phone numbers from text before it goes to the LLM.
- purge_closed_bodies(): after RETENTION_DAYS, drop email/transcript bodies of closed requests
  (dispatched or rejected). Tasks, summaries and the audit trail are kept.
  Run: `uv run python -m app.privacy` (the outbox worker also runs it hourly).
"""

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.enums import RequestStatus
from app.models import Request

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# 10+ digits, allowing +, spaces, dots, dashes and brackets between them
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)")


def redact(text: str) -> str:
    text = EMAIL_RE.sub("[email]", text)
    return PHONE_RE.sub(lambda m: "[phone]" if sum(c.isdigit() for c in m.group()) >= 10
                        else m.group(), text)


def purge_closed_bodies(session: Session, days: int, now: datetime | None = None) -> int:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    reqs = session.scalars(
        select(Request).where(
            Request.status.in_((RequestStatus.DISPATCHED, RequestStatus.REJECTED)),
            Request.created_at < cutoff,
            Request.raw_payload["purged"].as_boolean().is_not(True),
        ).with_for_update(skip_locked=True)
    ).all()
    for req in reqs:
        raw = dict(req.raw_payload or {})
        raw.update(body="", purged=True, purged_at=(now or datetime.now(UTC)).isoformat())
        for key in ("from", "sender_email"):  # sender identity goes too; subject stays
            raw.pop(key, None)
        req.raw_payload = raw
        if req.llm_draft:
            req.llm_draft = {**req.llm_draft, "summary": ""}  # keep structure for metrics only
        audit.record(session, "system:retention", "request", req.id, "body_purged", days=days)
    return len(reqs)


def main() -> None:
    from app.config import get_settings
    from app.db import SessionLocal

    days = get_settings().retention_days
    with SessionLocal.begin() as s:
        print(f"purged {purge_closed_bodies(s, days)} request bodies older than {days} days")


if __name__ == "__main__":
    main()
