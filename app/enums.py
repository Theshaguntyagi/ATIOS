from enum import StrEnum


class TaskStatus(StrEnum):
    DRAFT = "draft"
    BLOCKED = "blocked"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    DONE = "done"


class Role(StrEnum):
    COPYWRITER = "copywriter"
    DESIGNER = "designer"
    DEVELOPER = "developer"
    QA = "qa"
    ACCOUNT_MANAGER = "account_manager"


class Priority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class RequestStatus(StrEnum):
    RECEIVED = "received"  # ingested, not yet decomposed
    DRAFTED = "drafted"  # task graph staged for AM review
    DISPATCHED = "dispatched"  # AM approved; tasks live
    REJECTED = "rejected"  # AM discarded the draft
    FAILED = "failed"  # decomposition failed; in exception queue


class AccessLevel(StrEnum):
    ADMIN = "admin"  # setup data, everything
    AM = "am"  # approves drafts for their clients
    MEMBER = "member"  # specialists: work their own queue
    OPS = "ops"  # operations lead: dashboards across all clients, read-only on work


class OutboxStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"  # gave up after max attempts (dead-letter)
    SKIPPED = "skipped"  # undeliverable by design (e.g. no Slack ID); not retried


class Source(StrEnum):
    GMAIL = "gmail"
    FIREFLIES = "fireflies"
    OTTER = "otter"
    WHATSAPP = "whatsapp"
    MANUAL = "manual"
    SLACK = "slack"
