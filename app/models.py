from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.enums import (
    AccessLevel,
    OutboxStatus,
    Priority,
    RequestStatus,
    Role,
    Source,
    TaskStatus,
)


def _pg_enum(enum_cls: type, name: str) -> Enum:
    return Enum(enum_cls, name=name, values_callable=lambda e: [m.value for m in e])


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSONB}


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    jira_sync_enabled: Mapped[bool] = mapped_column(Boolean, server_default="false")
    jira_project_key: Mapped[str | None] = mapped_column(String(32))
    # Receives draft-ready alerts and alerts for unassigned tasks.
    account_manager_id: Mapped[int | None] = mapped_column(ForeignKey("team_members.id"))
    budget_hours: Mapped[Decimal | None] = mapped_column(Numeric(8, 1))  # retainer pool
    # 12.5: playbooks are re-checked every PLAYBOOK_REVIEW_DAYS; the AM is reminded once a week
    playbook_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    playbook_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    playbook: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Read by the admin panel (names instead of ids, pickers in forms).
    account_manager: Mapped["TeamMember | None"] = relationship()

    def __str__(self) -> str:
        return self.name


class ClientContact(Base):
    """Sender identities used to match an inbound message to a client."""

    __tablename__ = "client_contacts"
    __table_args__ = (UniqueConstraint("channel", "identity", name="uq_contact_identity"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    channel: Mapped[Source] = mapped_column(_pg_enum(Source, "source"))
    # Lowercased exact email ("jo@acme.com"), whole domain ("@acme.com"), or phone.
    identity: Mapped[str] = mapped_column(String(320))

    client: Mapped[Client] = relationship()


class Mailbox(Base):
    """A Gmail mailbox ATIOS polls. With client_id set (one mailbox per client account),
    every email in it belongs to that client; otherwise the sender is matched."""

    __tablename__ = "mailboxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    address: Mapped[str] = mapped_column(String(320), unique=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    # "delegated": service account impersonates `address` (GMAIL_SERVICE_ACCOUNT_FILE);
    # "token": OAuth token file for this mailbox at `token_file`.
    auth: Mapped[str] = mapped_column(String(16), server_default="delegated")
    token_file: Mapped[str | None] = mapped_column(String(500))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default="true")
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)

    client: Mapped[Client | None] = relationship()


class TeamMember(Base):
    __tablename__ = "team_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[Role] = mapped_column(_pg_enum(Role, "role"))
    access_level: Mapped[AccessLevel] = mapped_column(
        _pg_enum(AccessLevel, "access_level"), server_default=AccessLevel.MEMBER.value
    )
    slack_user_id: Mapped[str | None] = mapped_column(String(32))
    weekly_capacity_hours: Mapped[Decimal] = mapped_column(Numeric(5, 1), server_default="40")
    is_active: Mapped[bool] = mapped_column(Boolean, server_default="true")

    def __str__(self) -> str:
        return self.name


class Request(Base):
    """One inbound client request (email thread, meeting, message)."""

    __tablename__ = "requests"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_request_source_external"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    source: Mapped[Source] = mapped_column(_pg_enum(Source, "source"))
    external_id: Mapped[str] = mapped_column(String(255))  # idempotency key
    status: Mapped[RequestStatus] = mapped_column(
        _pg_enum(RequestStatus, "request_status"), server_default=RequestStatus.RECEIVED.value
    )
    summary: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[Priority | None] = mapped_column(_pg_enum(Priority, "priority"))
    raw_payload: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    # The AI's original plan, kept to measure how much AMs edit it (pilot metric).
    llm_draft: Mapped[dict[str, Any] | None] = mapped_column()
    failure_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    client: Mapped[Client | None] = relationship(viewonly=True)

    def __str__(self) -> str:
        return f"#{self.id} {self.summary or ''}".strip()


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint("remaining_parents >= 0", name="ck_tasks_remaining_parents_nonneg"),
        # Ready means every parent is Done. (No mirror check for Blocked: _release_children
        # flushes the decrement before flipping status, and CHECKs can't be deferred.)
        CheckConstraint(
            "status <> 'ready' OR remaining_parents = 0", name="ck_tasks_ready_has_no_open_parents"
        ),
        UniqueConstraint("request_id", "temp_id", name="uq_task_request_temp"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey("requests.id", ondelete="CASCADE"), index=True
    )
    temp_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, server_default="")
    role: Mapped[Role] = mapped_column(_pg_enum(Role, "role"))
    deliverable_template: Mapped[str | None] = mapped_column(String(100))
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("team_members.id"), index=True)
    estimated_hours: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    requires_jira: Mapped[bool] = mapped_column(Boolean, server_default="false")
    jira_key: Mapped[str | None] = mapped_column(String(32), unique=True)
    jira_issue_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    due_date: Mapped[date | None] = mapped_column(Date)
    # From Jira's time tracking ("Remaining Estimate"), in hours; None until Jira reports it.
    remaining_estimate_hours: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    status: Mapped[TaskStatus] = mapped_column(
        _pg_enum(TaskStatus, "task_status"), server_default=TaskStatus.DRAFT.value, index=True
    )
    # Count of parents not yet Done. Changed only by app.state_machine.
    remaining_parents: Mapped[int] = mapped_column(Integer, server_default="0")
    assignee: Mapped["TeamMember | None"] = relationship(viewonly=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TaskEdge(Base):
    """parent must be Done before child becomes Ready."""

    __tablename__ = "task_edges"
    __table_args__ = (CheckConstraint("parent_id <> child_id", name="ck_task_edges_no_self"),)

    parent_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    child_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class JiraWorklog(Base):
    """One row per Jira worklog: updates replace seconds, deletes remove the row.
    Burn = SUM(seconds), so edits never double-count (PRD defect #2)."""

    __tablename__ = "jira_worklogs"

    worklog_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    seconds: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LlmCall(Base):
    """One row per LLM call: tokens + latency, for cost tracking (13.8)."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("requests.id", ondelete="SET NULL"), index=True)
    purpose: Mapped[str] = mapped_column(String(32))  # decompose | transcribe
    model: Mapped[str | None] = mapped_column(String(100))
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True)


class TimeEntry(Base):
    """Hours logged in ATIOS for work not tracked in Jira (Jira time comes via worklogs)."""

    __tablename__ = "time_entries"
    __table_args__ = (CheckConstraint("hours > 0 AND hours <= 24", name="ck_time_entry_hours"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("team_members.id"))
    hours: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    note: Mapped[str] = mapped_column(String(300), server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebhookDelivery(Base):
    """Replay protection: a delivery id is processed at most once per source."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (UniqueConstraint("source", "delivery_id", name="uq_webhook_delivery"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    delivery_id: Mapped[str] = mapped_column(String(128))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_entity", "entity_type", "entity_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(64))  # member:<id> | system:<component>
    entity_type: Mapped[str] = mapped_column(String(32))  # task | request
    entity_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict[str, Any]] = mapped_column(server_default="{}")


class TaskComment(Base):
    __tablename__ = "task_comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("team_members.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TaskAttachment(Base):
    """Metadata only; bytes live in app.storage under a random key."""

    __tablename__ = "task_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    uploaded_by: Mapped[int] = mapped_column(ForeignKey("team_members.id"))
    original_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(127))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    storage_key: Mapped[str] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Notification(Base):
    """In-app notification (the bell). Written in the same transaction as the event."""

    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_member_unread", "member_id", "read_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("team_members.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, server_default="")
    link: Mapped[str] = mapped_column(String(300), server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboxEvent(Base):
    """Side effects (Slack, Jira, email), written in the same transaction as the state change."""

    __tablename__ = "outbox"
    __table_args__ = (
        Index(
            "ix_outbox_pending_due",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column()
    status: Mapped[OutboxStatus] = mapped_column(
        _pg_enum(OutboxStatus, "outbox_status"), server_default=OutboxStatus.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
