"""Append-only audit trail, written in the same transaction as the change it records.

Actors are strings: "member:<id>" for people, "system:<component>" for automation
(e.g. system:decompose, system:jira, system:engine).
"""

from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditEvent

SYSTEM = "system:engine"


def member_actor(member_id: int) -> str:
    return f"member:{member_id}"


def record(
    session: Session, actor: str, entity_type: str, entity_id: int, action: str, **data: Any
) -> None:
    session.add(
        AuditEvent(actor=actor, entity_type=entity_type, entity_id=entity_id, action=action,
                   data={k: (v.value if hasattr(v, "value") else v) for k, v in data.items()})
    )
