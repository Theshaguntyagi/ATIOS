"""Read-only numbers for the ops dashboard and the pilot success metric."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.enums import OutboxStatus, RequestStatus, TaskStatus
from app.models import (
    Client,
    JiraWorklog,
    LlmCall,
    OutboxEvent,
    Request,
    Task,
    TaskEdge,
    TeamMember,
    TimeEntry,
)

OPEN = (TaskStatus.BLOCKED, TaskStatus.READY, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW)


# ---------------------------------------------------------------- pilot metric


def classify_edit(llm_draft: dict[str, Any], final: list[tuple[str, str, frozenset[str]]]) -> str:
    """Compare the AI plan with what the AM dispatched.

    Tasks are compared as (title, role, parent titles). 'unchanged' = identical; 'minor' = at
    most max(1, 20% of tasks) differ; otherwise 'major'."""
    by_temp = {t["temp_id"]: t for t in llm_draft.get("tasks", [])}
    planned = {
        (t["title"].strip().lower(), t["role"],
         frozenset(by_temp[d]["title"].strip().lower() for d in t.get("depends_on", [])
                   if d in by_temp))
        for t in by_temp.values()
    }
    actual = {(title.strip().lower(), role, frozenset(p.lower() for p in parents))
              for title, role, parents in final}
    # A changed task appears once on each side; count it once.
    diff = max(len(planned - actual), len(actual - planned))
    if diff == 0:
        return "unchanged"
    if diff <= max(1, round(0.2 * max(len(planned), len(actual)))):
        return "minor"
    return "major"


def edit_rate(session: Session) -> dict[str, int]:
    counts = {"unchanged": 0, "minor": 0, "major": 0}
    reqs = session.scalars(select(Request).where(
        Request.status == RequestStatus.DISPATCHED, Request.llm_draft.is_not(None))).all()
    for req in reqs:
        tasks = session.scalars(select(Task).where(Task.request_id == req.id)).all()
        titles = {t.id: t.title for t in tasks}
        parents: dict[int, set[str]] = {t.id: set() for t in tasks}
        for e in session.scalars(select(TaskEdge).where(TaskEdge.child_id.in_(titles))):
            parents[e.child_id].add(titles[e.parent_id])
        final = [(t.title, t.role.value, frozenset(parents[t.id])) for t in tasks]
        counts[classify_edit(req.llm_draft or {}, final)] += 1
    return counts


# ---------------------------------------------------------------- ops dashboard


@dataclass
class MemberLoad:
    name: str
    role: str
    open_tasks: int
    open_hours: Decimal
    capacity: Decimal

    @property
    def utilization(self) -> float:
        return float(self.open_hours / self.capacity) if self.capacity else 0.0


@dataclass
class ClientBurn:
    name: str
    budget: Decimal | None
    burned: Decimal

    @property
    def pct(self) -> float | None:
        return float(self.burned / self.budget) if self.budget else None


def member_load(session: Session) -> list[MemberLoad]:
    rows = session.execute(
        select(TeamMember.name, TeamMember.role, TeamMember.weekly_capacity_hours,
               func.count(Task.id), func.coalesce(func.sum(Task.estimated_hours), 0))
        .outerjoin(Task, (Task.assignee_id == TeamMember.id) & Task.status.in_(OPEN))
        .where(TeamMember.is_active.is_(True))
        .group_by(TeamMember.id)
        .order_by(func.count(Task.id).desc(), TeamMember.name)
    ).all()
    return [MemberLoad(n, r.value, c, Decimal(h), Decimal(cap)) for n, r, cap, c, h in rows]


def client_burn(session: Session) -> list[ClientBurn]:
    jira_hours = (
        select(Request.client_id, (func.sum(JiraWorklog.seconds) / 3600.0).label("h"))
        .join(Task, Task.request_id == Request.id).join(JiraWorklog, JiraWorklog.task_id == Task.id)
        .group_by(Request.client_id).subquery()
    )
    manual_hours = (
        select(Request.client_id, func.sum(TimeEntry.hours).label("h"))
        .join(Task, Task.request_id == Request.id).join(TimeEntry, TimeEntry.task_id == Task.id)
        .group_by(Request.client_id).subquery()
    )
    rows = session.execute(
        select(Client.name, Client.budget_hours,
               func.coalesce(jira_hours.c.h, 0), func.coalesce(manual_hours.c.h, 0))
        .outerjoin(jira_hours, jira_hours.c.client_id == Client.id)
        .outerjoin(manual_hours, manual_hours.c.client_id == Client.id)
        .order_by(Client.name)
    ).all()
    return [ClientBurn(n, b, (Decimal(str(j)) + Decimal(str(m))).quantize(Decimal("0.1")))
            for n, b, j, m in rows]


def sla_breaches(session: Session, today: date | None = None) -> list[Task]:
    today = today or date.today()
    return list(session.scalars(
        select(Task).where(Task.status.in_(OPEN), Task.due_date.is_not(None),
                           Task.due_date < today).order_by(Task.due_date)))


def stuck_blocked(session: Session, days: int = 3) -> list[Task]:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    return list(session.scalars(
        select(Task).where(Task.status == TaskStatus.BLOCKED, Task.updated_at < cutoff)
        .order_by(Task.updated_at)))


@dataclass
class EditedPlan:
    request: Request
    client: str
    planned: list[str]
    final: list[str]


def ai_quality(session: Session, limit: int = 20) -> dict[str, Any]:
    """12.4: what the AI got wrong, so AMs can turn it into playbook lessons."""
    failed = session.execute(
        select(Request, Client.name).outerjoin(Client, Request.client_id == Client.id)
        .where(Request.status == RequestStatus.FAILED).order_by(Request.id.desc()).limit(limit)
    ).all()
    reasons: dict[str, int] = {}
    for req, _ in failed:
        key = (req.failure_reason or "unknown").split(":")[0][:80]
        reasons[key] = reasons.get(key, 0) + 1

    edited: list[EditedPlan] = []
    reqs = session.execute(
        select(Request, Client.name).join(Client, Request.client_id == Client.id)
        .where(Request.status == RequestStatus.DISPATCHED, Request.llm_draft.is_not(None))
        .order_by(Request.id.desc()).limit(200)
    ).all()
    for req, client_name in reqs:
        tasks = session.scalars(select(Task).where(Task.request_id == req.id)
                                .order_by(Task.id)).all()
        titles = {t.id: t.title for t in tasks}
        parents: dict[int, set[str]] = {t.id: set() for t in tasks}
        for e in session.scalars(select(TaskEdge).where(TaskEdge.child_id.in_(titles))):
            parents[e.child_id].add(titles[e.parent_id])
        final = [(t.title, t.role.value, frozenset(parents[t.id])) for t in tasks]
        if classify_edit(req.llm_draft or {}, final) == "major":
            edited.append(EditedPlan(
                req, client_name,
                [f"{t['title']} ({t['role']})" for t in (req.llm_draft or {}).get("tasks", [])],
                [f"{t.title} ({t.role.value})" for t in tasks]))
        if len(edited) >= limit:
            break
    return {"failed": failed, "reasons": sorted(reasons.items(), key=lambda kv: -kv[1]),
            "edited": edited}


def llm_usage(session: Session, days: int = 30, cost_in: float = 0.0,
              cost_out: float = 0.0) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=days)
    calls, ok, tin, tout, lat = session.execute(
        select(func.count(), func.count().filter(LlmCall.ok.is_(True)),
               func.coalesce(func.sum(LlmCall.prompt_tokens), 0),
               func.coalesce(func.sum(LlmCall.completion_tokens), 0),
               func.avg(LlmCall.latency_ms))
        .where(LlmCall.created_at >= since)
    ).one()
    requests = session.scalar(select(func.count(func.distinct(LlmCall.request_id)))
                              .where(LlmCall.created_at >= since)) or 0
    cost = (tin / 1000 * cost_in + tout / 1000 * cost_out) if (cost_in or cost_out) else None
    return {"days": days, "calls": calls, "ok": ok, "prompt_tokens": int(tin),
            "completion_tokens": int(tout), "avg_latency_ms": int(lat or 0),
            "requests": requests, "cost_usd": round(cost, 2) if cost is not None else None,
            "calls_per_request": round(calls / requests, 2) if requests else None}


def alert_latency(session: Session, days: int = 30, target_s: float = 10.0) -> dict[str, Any]:
    """PRD 3: "The AM receives a Slack notification within 10 seconds". Measured from the
    moment ATIOS received the request to the moment its draft-ready alert was sent."""
    since = datetime.now(UTC) - timedelta(days=days)
    seconds = func.extract("epoch", OutboxEvent.sent_at - Request.created_at)
    n, p50, p90, within = session.execute(
        select(func.count(), func.percentile_cont(0.5).within_group(seconds),
               func.percentile_cont(0.9).within_group(seconds),
               func.count().filter(seconds <= target_s))
        .select_from(OutboxEvent)
        .join(Request, Request.id == OutboxEvent.payload["request_id"].as_integer())
        .where(OutboxEvent.event_type == "draft_ready", OutboxEvent.status == OutboxStatus.SENT,
               OutboxEvent.sent_at >= since)
    ).one()
    return {"days": days, "target_s": target_s, "alerts": n,
            "p50_s": round(float(p50), 1) if p50 is not None else None,
            "p90_s": round(float(p90), 1) if p90 is not None else None,
            "within_target_pct": round(100 * within / n) if n else None}


def health(session: Session) -> dict[str, int]:
    def count(q) -> int:
        return session.scalar(select(func.count()).select_from(q.subquery())) or 0

    return {
        "failed_alerts": count(select(OutboxEvent.id).where(
            OutboxEvent.status == OutboxStatus.FAILED)),
        "skipped_alerts": count(select(OutboxEvent.id).where(
            OutboxEvent.status == OutboxStatus.SKIPPED)),
        "pending_alerts": count(select(OutboxEvent.id).where(
            OutboxEvent.status == OutboxStatus.PENDING)),
        "failed_requests": count(select(Request.id).where(
            Request.status == RequestStatus.FAILED)),
        "unmatched_requests": count(select(Request.id).where(
            Request.status == RequestStatus.RECEIVED, Request.client_id.is_(None))),
        "unassigned_open_tasks": count(select(Task.id).where(
            Task.status.in_(OPEN), Task.assignee_id.is_(None))),
    }
