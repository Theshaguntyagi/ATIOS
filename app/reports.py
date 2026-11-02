"""Logged hours from both sources (ATIOS time entries + synced Jira worklogs), for reports
and charts. Jira worklogs count for the task's assignee on the day they were last updated."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import JiraWorklog, Task, TimeEntry
from app.models import Request as WorkRequest


@dataclass(frozen=True)
class TimeRow:
    day: date
    member_id: int | None
    client_id: int | None
    task_id: int
    hours: Decimal
    note: str
    source: str  # "atios" | "jira"


def time_rows(s: Session, start: date, end: date) -> list[TimeRow]:
    """Entries with start <= day <= end."""
    lo = datetime.combine(start, time.min, UTC)
    hi = datetime.combine(end + timedelta(days=1), time.min, UTC)
    rows = [
        TimeRow(at.date(), mid, cid, tid, Decimal(h), note or "", "atios")
        for at, mid, cid, tid, h, note in s.execute(
            select(TimeEntry.created_at, TimeEntry.member_id, WorkRequest.client_id,
                   TimeEntry.task_id, TimeEntry.hours, TimeEntry.note)
            .join(Task, TimeEntry.task_id == Task.id)
            .join(WorkRequest, Task.request_id == WorkRequest.id)
            .where(TimeEntry.created_at >= lo, TimeEntry.created_at < hi))
    ]
    rows += [
        TimeRow(at.date(), mid, cid, tid, (Decimal(sec) / 3600).quantize(Decimal("0.01")),
                "Jira worklog", "jira")
        for at, mid, cid, tid, sec in s.execute(
            select(JiraWorklog.updated_at, Task.assignee_id, WorkRequest.client_id,
                   JiraWorklog.task_id, JiraWorklog.seconds)
            .join(Task, JiraWorklog.task_id == Task.id)
            .join(WorkRequest, Task.request_id == WorkRequest.id)
            .where(JiraWorklog.updated_at >= lo, JiraWorklog.updated_at < hi))
    ]
    return sorted(rows, key=lambda r: (r.day, r.task_id))


def total(rows: Iterable[TimeRow]) -> Decimal:
    return sum((r.hours for r in rows), Decimal(0))


def by_key(rows: Iterable[TimeRow], key: str) -> dict[int | None, Decimal]:
    out: dict[int | None, Decimal] = defaultdict(Decimal)
    for r in rows:
        out[getattr(r, key)] += r.hours
    return dict(out)


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def weekly(rows: Iterable[TimeRow], weeks: int, today: date) -> list[tuple[str, float]]:
    """[(label, hours)] for the last `weeks` weeks, oldest first."""
    first = week_start(today) - timedelta(weeks=weeks - 1)
    buckets = {first + timedelta(weeks=i): Decimal(0) for i in range(weeks)}
    for r in rows:
        w = week_start(r.day)
        if w in buckets:
            buckets[w] += r.hours
    return [(w.strftime("%d %b"), float(h)) for w, h in buckets.items()]


def daily(rows: Iterable[TimeRow], days: int, today: date) -> list[tuple[str, float]]:
    first = today - timedelta(days=days - 1)
    buckets = {first + timedelta(days=i): Decimal(0) for i in range(days)}
    for r in rows:
        if r.day in buckets:
            buckets[r.day] += r.hours
    return [(d.strftime("%a %d"), float(h)) for d, h in buckets.items()]
