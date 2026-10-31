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


class Source(StrEnum):
    GMAIL = "gmail"
    FIREFLIES = "fireflies"
    WHATSAPP = "whatsapp"
    MANUAL = "manual"
