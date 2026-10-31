"""Turn an inbound message into a Request row, idempotently, and match it to a client."""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from email.utils import parseaddr

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.enums import Source
from app.models import ClientContact, Request

MAX_BODY_CHARS = 50_000

# Never match a whole free-mail domain to one client.
FREEMAIL_DOMAINS = frozenset(
    {
        "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
        "yahoo.co.in", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
        "rediffmail.com", "zoho.com", "gmx.com", "yandex.com", "mail.com",
    }
)


@dataclass(frozen=True)
class Attachment:
    filename: str
    mime_type: str
    size: int


@dataclass(frozen=True)
class InboundMessage:
    source: Source
    external_id: str  # idempotency key: Gmail *message* id (a reply is a new request)
    sender: str  # raw From header
    subject: str
    body_text: str
    received_at: datetime | None = None
    thread_id: str | None = None
    attachments: list[Attachment] = field(default_factory=list)


def normalize_email(raw: str) -> str | None:
    _, addr = parseaddr(raw)
    addr = addr.strip().lower()
    return addr if "@" in addr and not addr.startswith("@") else None


def match_client(session: Session, sender: str, channel: Source = Source.GMAIL) -> int | None:
    """Exact contact match first, then a domain-level contact ("@acme.com")."""
    email = normalize_email(sender)
    if email is None:
        return None
    exact = session.scalar(
        select(ClientContact.client_id).where(
            ClientContact.channel == channel, ClientContact.identity == email
        )
    )
    if exact is not None:
        return exact
    domain = email.rsplit("@", 1)[1]
    if domain in FREEMAIL_DOMAINS:
        return None
    return session.scalar(
        select(ClientContact.client_id).where(
            ClientContact.channel == channel, ClientContact.identity == f"@{domain}"
        )
    )


def ingest_message(session: Session, msg: InboundMessage) -> int | None:
    """Insert a Request. Returns its id, or None if this message was already ingested.

    Uses ON CONFLICT DO NOTHING (not try/except IntegrityError, which would abort the
    surrounding Postgres transaction)."""
    client_id = match_client(session, msg.sender, msg.source)
    raw = {
        "from": msg.sender,
        "sender_email": normalize_email(msg.sender),
        "subject": msg.subject,
        "body": msg.body_text[:MAX_BODY_CHARS],
        "body_truncated": len(msg.body_text) > MAX_BODY_CHARS,
        "thread_id": msg.thread_id,
        "received_at": msg.received_at.isoformat() if msg.received_at else None,
        "attachments": [asdict(a) for a in msg.attachments],
    }
    stmt = (
        insert(Request)
        .values(
            source=msg.source,
            external_id=msg.external_id,
            client_id=client_id,
            raw_payload=raw,
        )
        .on_conflict_do_nothing(constraint="uq_request_source_external")
        .returning(Request.id)
    )
    return session.execute(stmt).scalar_one_or_none()
