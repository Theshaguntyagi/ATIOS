"""Server-rendered screens, one workspace per role (see app/ui.py):

  Specialist      /  (my queue) · /done · /tasks/{id}
  Assistant manager /  (inbox) · /inflight · /queue · /requests/{id} · /ops/ai · /ops
  Ops lead        /  (dashboard) · /ops/ai
  Admin           everything above + /settings · /admin

URLs /tasks/{id} and /requests/{id} are the ones the Slack worker links to: keep them stable.
"""

import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, sessionmaker

from app import audit, integrations, metrics, notifications, playbooks, reports, task_edits, ui
from app.audit import member_actor
from app.auth import SESSION_KEY
from app.config import Settings
from app.contracts import DispatchPayload
from app.enums import AccessLevel, Priority, RequestStatus, Role, TaskStatus
from app.intake import TriageError, assign_client
from app.models import (
    AuditEvent,
    Client,
    JiraWorklog,
    Task,
    TaskAttachment,
    TaskComment,
    TaskEdge,
    TeamMember,
    TimeEntry,
)
from app.models import Request as WorkRequest
from app.outbox import EventType, enqueue
from app.state_machine import (
    ALLOWED_TRANSITIONS,
    InvalidRequestState,
    InvalidTransition,
    create_draft,
    dispatch_request,
    reject_draft,
    replace_draft,
    transition_status,
)
from app.storage import Storage

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.globals.update(ui.template_globals())


def _asset_version(name: str) -> str:
    """Content hash for cache busting: browsers fetch atios.css/js again whenever they change."""
    import hashlib

    path = Path(__file__).parent / "static" / name
    return hashlib.sha256(path.read_bytes()).hexdigest()[:10] if path.exists() else "0"


TEMPLATES.env.globals["asset_v"] = {n: _asset_version(n) for n in ("atios.css", "atios.js")}
BLANK_ROWS = 3
S = TaskStatus
OPEN = (S.BLOCKED, S.READY, S.IN_PROGRESS, S.IN_REVIEW)
PRIORITY_RANK = case(
    {Priority.URGENT: 0, Priority.HIGH: 1, Priority.MEDIUM: 2, Priority.LOW: 3},
    value=WorkRequest.priority,
    else_=4,
)
# (target, label, primary?) per current status; filtered by ALLOWED_TRANSITIONS.
ACTIONS: dict[TaskStatus, list[tuple[TaskStatus, str, bool]]] = {
    S.READY: [(S.IN_PROGRESS, "Start", True)],
    S.IN_PROGRESS: [(S.IN_REVIEW, "Send to review", True), (S.DONE, "Mark done", False),
                    (S.READY, "Stop working", False)],
    S.IN_REVIEW: [(S.DONE, "Mark done", True), (S.IN_PROGRESS, "Back to in progress", False)],
    S.DONE: [(S.IN_PROGRESS, "Reopen", False)],
}
HINTS = {
    S.DRAFT: "Starts once the assistant manager approves the plan.",
    S.BLOCKED: "Waiting on earlier steps. It becomes ready automatically.",
    S.READY: "Starting tells your assistant manager you're on it.",
    S.IN_PROGRESS: "Attach your work, then send it for review or mark it done.",
    S.IN_REVIEW: "Marking done hands off to the next people automatically.",
    S.DONE: "Reopen only if it needs another pass; work that depends on it is paused.",
}
STAGE = {S.READY: 0, S.IN_PROGRESS: 1, S.IN_REVIEW: 2, S.DONE: 3}


class NeedsLogin(Exception):
    pass


def flash(request: Request, text: str, kind: str = "ok") -> None:
    """A toast shown on the next page render."""
    request.session["flash"] = [*request.session.get("flash", []), {"text": text, "kind": kind}]


def wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


# ---------------------------------------------------------------- permissions


def is_admin(m: TeamMember) -> bool:
    return m.access_level == AccessLevel.ADMIN


def can_manage_request(m: TeamMember, client: Client | None) -> bool:
    if is_admin(m):
        return True
    return (
        client is not None
        and m.access_level == AccessLevel.AM
        and client.account_manager_id == m.id
    )


def can_change_task(m: TeamMember, task: Task, client: Client | None) -> bool:
    return task.assignee_id == m.id or can_manage_request(m, client)


def can_view_task(m: TeamMember, task: Task, client: Client | None) -> bool:
    """Assignee, or any AM/ops/admin (they may look across clients; only some may act)."""
    return can_change_task(m, task, client) or m.access_level != AccessLevel.MEMBER


def actor_label(actor: str, names: dict[int, str]) -> str:
    kind, _, ident = actor.partition(":")
    if kind == "member" and ident.isdigit():
        return names.get(int(ident), f"member #{ident}")
    labels = {"engine": "ATIOS (automatic)", "decompose": "ATIOS AI", "jira": "Jira",
              "triage": "Triage", "retention": "Retention"}
    return labels.get(ident, ident or actor)


# ---------------------------------------------------------------- draft form parsing


@dataclass
class DraftRow:
    temp_id: str = ""
    title: str = ""
    description: str = ""
    role: str = ""
    assignee_id: str = ""
    estimated_hours: str = ""
    requires_jira: bool = False
    depends_on: str = ""


def rows_from_tasks(tasks: list[Task], edges: list[TaskEdge]) -> list[DraftRow]:
    temp = {t.id: t.temp_id for t in tasks}
    parents: dict[int, list[str]] = {}
    for e in edges:
        parents.setdefault(e.child_id, []).append(temp[e.parent_id])
    return [
        DraftRow(
            temp_id=t.temp_id, title=t.title, description=t.description, role=t.role.value,
            assignee_id=str(t.assignee_id or ""),
            estimated_hours="" if t.estimated_hours is None else f"{t.estimated_hours.normalize()}",
            requires_jira=t.requires_jira, depends_on=", ".join(sorted(parents.get(t.id, []))),
        )
        for t in tasks
    ]


def rows_from_form(form: Any) -> list[DraftRow]:
    indices = sorted({int(k.split("-")[1]) for k in form if k.startswith("tasks-")})
    rows = []
    for i in indices:
        def get(name: str, i: int = i) -> str:
            return str(form.get(f"tasks-{i}-{name}", "")).strip()

        rows.append(DraftRow(get("temp_id"), get("title"), get("description"), get("role"),
                             get("assignee_id"), get("estimated_hours"),
                             form.get(f"tasks-{i}-requires_jira") == "on", get("depends_on")))
    return rows


def payload_from_rows(request_id: int, summary: str, priority: str, rows: list[DraftRow]) -> dict:
    tasks = []
    for n, r in enumerate((r for r in rows if r.title), start=1):
        try:
            hours = Decimal(r.estimated_hours) if r.estimated_hours else None
        except InvalidOperation:
            raise ValueError(f"task '{r.title}': hours must be a number") from None
        tasks.append({
            "temp_id": r.temp_id or f"t{n}",
            "title": r.title,
            "description": r.description,
            "role": r.role,
            "assignee_id": int(r.assignee_id) if r.assignee_id else None,
            "estimated_hours": hours,
            "requires_jira": r.requires_jira,
            "depends_on": [d.strip() for d in r.depends_on.split(",") if d.strip()],
        })
    return {"request_id": request_id, "summary": summary, "priority": priority, "tasks": tasks}


def format_errors(exc: Exception) -> list[str]:
    if isinstance(exc, ValidationError):
        out = []
        for e in exc.errors():
            loc = ".".join(str(p) for p in e["loc"] if p != "__root__")
            out.append(f"{loc}: {e['msg']}" if loc else e["msg"])
        return out
    return [str(exc)]


def request_title(req: WorkRequest) -> str:
    raw = req.raw_payload or {}
    return (raw.get("subject") or req.summary or f"Request #{req.id}").strip()[:160]


@dataclass
class InboxRow:
    req: WorkRequest
    client: Client | None
    title: str
    sub: str
    task_count: int = 0
    hours: Decimal | None = None
    done: int = 0
    awaiting_media: bool = False


FLIGHT_LIMIT = 200  # newest in-flight requests shown on /inflight


@dataclass
class FlightRow:
    req: WorkRequest
    client: Client | None
    title: str
    total: int
    done: int
    pct: int
    late: int
    active: list[Task] = field(default_factory=list)


# ---------------------------------------------------------------- router


def build_router(
    factory: sessionmaker[Session], storage: Storage, settings: Settings
) -> APIRouter:
    router = APIRouter()
    max_upload = settings.max_upload_mb * 1024 * 1024

    def member(request: Request) -> TeamMember:
        mid = request.session.get(SESSION_KEY)
        if mid is None:
            raise NeedsLogin
        with factory() as s:
            m = s.get(TeamMember, mid)
        if m is None or not m.is_active:
            request.session.clear()
            raise NeedsLogin
        return m

    def csrf_token(request: Request) -> str:
        tok = request.session.get("csrf")
        if not tok:
            tok = request.session["csrf"] = secrets.token_urlsafe(24)
        return tok

    async def check_csrf(request: Request) -> None:
        form = await request.form()
        expected = request.session.get("csrf", "")
        sent = str(form.get("csrf", ""))
        # An empty session token must never match an empty submitted one.
        if not expected or not secrets.compare_digest(sent, expected):
            raise HTTPException(403, "invalid or missing CSRF token; reload the page")

    def render(request: Request, name: str, ctx: dict, status: int = 200) -> HTMLResponse:
        m: TeamMember | None = ctx.get("me")
        shell: dict[str, Any] = {"csrf": csrf_token(request),
                                 "flashes": request.session.pop("flash", [])}
        if m is not None:
            with factory() as s:
                nav = ui.nav_for(s, m)
                shell.update(ws=ui.workspace_for(m), nav=nav,
                             unread=notifications.unread_count(s, m.id),
                             can_create=m.access_level in (AccessLevel.AM, AccessLevel.ADMIN))
            shell["active_href"] = ctx.get("active_href") or ui.active_href(
                nav, request.url.path, str(request.url.query))
        return TEMPLATES.TemplateResponse(request, name, {**shell, **ctx}, status_code=status)

    def load_request(s: Session, rid: int, m: TeamMember) -> tuple[WorkRequest, Client | None]:
        req = s.get(WorkRequest, rid)
        if req is None:
            raise HTTPException(404, "request not found")
        client = s.get(Client, req.client_id) if req.client_id else None
        if not can_manage_request(m, client):
            raise HTTPException(403, "only the client's assistant manager or an admin can do this")
        return req, client

    def scoped(q: Any, m: TeamMember) -> Any:
        """Restrict a query joined to Client to this AM's clients (admins see all)."""
        return q if is_admin(m) else q.where(Client.account_manager_id == m.id)

    # ------------------------------------------------------------ home, per workspace

    @router.get("/", response_class=HTMLResponse)
    def home(request: Request, tab: str = "needs", m: TeamMember = Depends(member)):
        ws = ui.workspace_for(m)
        if ws == "spec":
            return queue_page(request, m)
        if ws == "ops":
            return ops_page(request, m)
        return inbox_page(request, m, tab if tab in ("needs", "dispatched", "rejected")
                          else "needs")

    def inbox_page(request: Request, m: TeamMember, tab: str) -> HTMLResponse:
        groups = {"needs": (RequestStatus.DRAFTED, RequestStatus.FAILED, RequestStatus.RECEIVED),
                  "dispatched": (RequestStatus.DISPATCHED,), "rejected": (RequestStatus.REJECTED,)}
        with factory() as s:
            # Aggregate in SQL: an agency's request history grows without bound, and each row
            # carries the whole email body in raw_payload.
            per_status = {st: (n, unmatched, oldest) for st, n, unmatched, oldest in s.execute(
                scoped(select(WorkRequest.status, func.count(),
                              func.count().filter(WorkRequest.client_id.is_(None)),
                              func.min(WorkRequest.created_at))
                       .select_from(WorkRequest)
                       .outerjoin(Client, WorkRequest.client_id == Client.id), m)
                .group_by(WorkRequest.status)).all()}

            def n_of(st: RequestStatus) -> int:
                return per_status.get(st, (0, 0, None))[0]

            counts = {k: sum(n_of(st) for st in v) for k, v in groups.items()}
            base = select(WorkRequest, Client).outerjoin(Client, WorkRequest.client_id == Client.id)
            picked = list(s.execute(scoped(base, m).where(WorkRequest.status.in_(groups[tab]))
                                    .order_by(WorkRequest.id.desc()).limit(200)).all())
            ids = [r.id for r, _ in picked]
            agg = {rid: (n, h, d) for rid, n, h, d in s.execute(
                select(Task.request_id, func.count(), func.sum(Task.estimated_hours),
                       func.count().filter(Task.status == S.DONE))
                .where(Task.request_id.in_(ids)).group_by(Task.request_id)).all()} if ids else {}
            rows = []
            for r, c in picked:
                raw = r.raw_payload or {}
                if r.status == RequestStatus.FAILED:
                    sub = r.failure_reason or "AI breakdown failed"
                else:
                    sub = r.summary or " ".join(str(raw.get("body", "")).split())[:140]
                n, h, d = agg.get(r.id, (0, None, 0))
                rows.append(InboxRow(r, c, request_title(r), sub, n, h, d,
                                     bool(raw.get("awaiting_media"))))
            today = datetime.now(UTC).date()
            open_q = (select(func.count(), func.count().filter(Task.due_date < today))
                      .select_from(Task)
                      .join(WorkRequest, Task.request_id == WorkRequest.id)
                      .outerjoin(Client, WorkRequest.client_id == Client.id)
                      .where(Task.status.in_(OPEN)))
            in_flight, past_due = s.execute(scoped(open_q, m)).one()
            stats = {
                "drafted": n_of(RequestStatus.DRAFTED),
                "oldest_draft": per_status.get(RequestStatus.DRAFTED, (0, 0, None))[2],
                "failed": n_of(RequestStatus.FAILED),
                "received": n_of(RequestStatus.RECEIVED),
                "unmatched": per_status.get(RequestStatus.RECEIVED, (0, 0, None))[1],
                "in_flight": in_flight,
                "past_due": past_due,
            }
        return render(request, "inbox.html", {"me": m, "rows": rows, "tab": tab, "counts": counts,
                                              "greeting": ui.greeting(),
                                              "stats": stats, "is_admin": is_admin(m)})

    @router.get("/inflight", response_class=HTMLResponse)
    def inflight(request: Request, m: TeamMember = Depends(member)):
        if m.access_level not in (AccessLevel.AM, AccessLevel.ADMIN):
            raise HTTPException(403, "for assistant managers")
        with factory() as s:
            unfinished = select(Task.id).where(Task.request_id == WorkRequest.id,
                                               Task.status != S.DONE).exists()
            q = (select(WorkRequest, Client).outerjoin(Client, WorkRequest.client_id == Client.id)
                 .where(WorkRequest.status == RequestStatus.DISPATCHED, unfinished)
                 .order_by(WorkRequest.id.desc()).limit(FLIGHT_LIMIT))
            reqs = list(s.execute(scoped(q, m)).all())
            tasks_by: dict[int, list[Task]] = {}
            if reqs:
                for t in s.scalars(select(Task).where(Task.request_id.in_(
                        [r.id for r, _ in reqs])).order_by(Task.id)):
                    tasks_by.setdefault(t.request_id, []).append(t)
            names = dict(s.execute(select(TeamMember.id, TeamMember.name)).all())
        today = datetime.now(UTC).date()
        rows = []
        for r, c in reqs:
            ts = tasks_by.get(r.id, [])
            done = sum(t.status == S.DONE for t in ts)
            if not ts or done == len(ts):
                continue
            rows.append(FlightRow(
                r, c, request_title(r), len(ts), done, round(100 * done / len(ts)),
                sum(1 for t in ts if t.status != S.DONE and t.due_date and t.due_date < today),
                [t for t in ts if t.status in (S.READY, S.IN_PROGRESS, S.IN_REVIEW)]))
        return render(request, "inflight.html", {"me": m, "rows": rows, "names": names,
                                                 "capped": len(reqs) == FLIGHT_LIMIT})

    # ------------------------------------------------------------ specialist queue

    @router.get("/queue", response_class=HTMLResponse)
    def my_queue(request: Request, m: TeamMember = Depends(member)):
        return queue_page(request, m)

    def queue_page(request: Request, m: TeamMember) -> HTMLResponse:
        with factory() as s:
            def mine(*statuses: TaskStatus) -> list[Any]:
                return list(s.execute(
                    select(Task, WorkRequest, Client)
                    .join(WorkRequest, Task.request_id == WorkRequest.id)
                    .outerjoin(Client, WorkRequest.client_id == Client.id)
                    .where(Task.assignee_id == m.id, Task.status.in_(statuses))
                    .order_by(PRIORITY_RANK, Task.due_date.is_(None), Task.due_date, Task.id)
                ).all())

            ready, working = mine(S.READY), mine(S.IN_PROGRESS, S.IN_REVIEW)
            waiting = [(t, c) for t, _, c in mine(S.BLOCKED)]
            names = dict(s.execute(select(TeamMember.id, TeamMember.name)).all())
            unlocks: dict[int, list[str]] = {}
            for e, child in s.execute(select(TaskEdge, Task).join(Task, TaskEdge.child_id ==
                                                                   Task.id)
                                      .where(TaskEdge.parent_id.in_([t.id for t, _, _ in ready]))):
                unlocks.setdefault(e.parent_id, []).append(
                    f"{child.title} ({names.get(child.assignee_id, 'unassigned')})")
            waits: dict[int, list[str]] = {}
            for e, parent in s.execute(select(TaskEdge, Task).join(Task, TaskEdge.parent_id ==
                                                                   Task.id)
                                       .where(TaskEdge.child_id.in_([t.id for t, _ in waiting]),
                                              Task.status != S.DONE)):
                waits.setdefault(e.child_id, []).append(
                    f"{names.get(parent.assignee_id, 'unassigned')} · {parent.title}")
            work_ids = [t.id for t, _, _ in working]
            logged: dict[int, Decimal] = {}
            if work_ids:
                for tid, h in s.execute(select(TimeEntry.task_id, func.sum(TimeEntry.hours))
                                        .where(TimeEntry.task_id.in_(work_ids))
                                        .group_by(TimeEntry.task_id)):
                    logged[tid] = Decimal(h)
                for tid, sec in s.execute(select(JiraWorklog.task_id, func.sum(JiraWorklog.seconds))
                                          .where(JiraWorklog.task_id.in_(work_ids))
                                          .group_by(JiraWorklog.task_id)):
                    logged[tid] = logged.get(tid, Decimal(0)) + Decimal(sec) / 3600
            booked = s.scalar(select(func.coalesce(func.sum(Task.estimated_hours), 0)).where(
                Task.assignee_id == m.id, Task.status.in_(OPEN))) or 0
        return render(request, "queue.html", {
            "me": m, "ready": ready, "working": working, "waiting": waiting,
            "unlocks": unlocks, "waits": waits, "logged": logged, "booked": booked,
            "hello": ui.greeting(), "narrow": True})

    @router.get("/done", response_class=HTMLResponse)
    def done(request: Request, m: TeamMember = Depends(member)):
        since = datetime.now(UTC) - timedelta(days=7)
        with factory() as s:
            tasks = list(s.execute(
                select(Task, Client).join(WorkRequest, Task.request_id == WorkRequest.id)
                .outerjoin(Client, WorkRequest.client_id == Client.id)
                .where(Task.assignee_id == m.id, Task.status == S.DONE, Task.updated_at >= since)
                .order_by(Task.updated_at.desc())).all())
            total = s.scalar(select(func.coalesce(func.sum(TimeEntry.hours), 0)).where(
                TimeEntry.member_id == m.id, TimeEntry.created_at >= since)) or 0
        return render(request, "done.html", {"me": m, "tasks": tasks, "total_hours": total,
                                             "narrow": True})

    # ------------------------------------------------------------ task detail + transitions

    def load_task(s: Session, task_id: int, m: TeamMember) -> tuple[Task, WorkRequest, Client | None]:
        task = s.get(Task, task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        req = s.get(WorkRequest, task.request_id)
        client = s.get(Client, req.client_id) if req.client_id else None
        if not can_view_task(m, task, client):
            raise HTTPException(403, "not your task")
        return task, req, client

    @router.get("/tasks/{task_id}", response_class=HTMLResponse)
    def task_detail(request: Request, task_id: int, m: TeamMember = Depends(member)):
        with factory() as s:
            task, req, client = load_task(s, task_id, m)
            parents = s.execute(
                select(Task).join(TaskEdge, TaskEdge.parent_id == Task.id)
                .where(TaskEdge.child_id == task.id).order_by(Task.id)
            ).scalars().all()
            children = s.execute(
                select(Task).join(TaskEdge, TaskEdge.child_id == Task.id)
                .where(TaskEdge.parent_id == task.id).order_by(Task.id)
            ).scalars().all()
            assignee = s.get(TeamMember, task.assignee_id) if task.assignee_id else None
            am = s.get(TeamMember, client.account_manager_id) if (
                client and client.account_manager_id) else None
            actions = []
            if can_change_task(m, task, client):
                allowed = ALLOWED_TRANSITIONS[task.status]
                actions = [(st.value, label, primary) for st, label, primary in
                           ACTIONS.get(task.status, []) if st in allowed]
            comments = s.execute(
                select(TaskComment, TeamMember)
                .join(TeamMember, TaskComment.author_id == TeamMember.id)
                .where(TaskComment.task_id == task.id).order_by(TaskComment.id)
            ).all()
            files = s.scalars(select(TaskAttachment).where(TaskAttachment.task_id == task.id)
                              .order_by(TaskAttachment.id)).all()
            history = s.scalars(select(AuditEvent).where(
                AuditEvent.entity_type == "task", AuditEvent.entity_id == task.id
            ).order_by(AuditEvent.id)).all()
            names = dict(s.execute(select(TeamMember.id, TeamMember.name)).all())
            time_entries = s.scalars(select(TimeEntry).where(TimeEntry.task_id == task.id)
                                     .order_by(TimeEntry.id)).all()
            jira_seconds = s.scalar(select(func.coalesce(func.sum(JiraWorklog.seconds), 0))
                                    .where(JiraWorklog.task_id == task.id)) or 0
            members = list(s.scalars(select(TeamMember).where(TeamMember.is_active.is_(True))
                                     .order_by(TeamMember.name)))
            siblings = list(s.scalars(select(Task).where(Task.request_id == req.id)))
            edges = list(s.scalars(select(TaskEdge).where(
                TaskEdge.child_id.in_([t.id for t in siblings])))) if siblings else []
        levels = ui.chain_levels(siblings, edges)
        level_of = {t.id: i for i, lvl in enumerate(levels) for t in lvl}
        logged = sum((e.hours for e in time_entries), Decimal(0)) + Decimal(jira_seconds) / 3600
        mine = task.assignee_id == m.id
        return render(request, "task.html", {
            "me": m, "task": task, "req": req, "client": client, "parents": parents,
            "children": children, "assignee": assignee, "am": am, "actions": actions,
            "hint": HINTS.get(task.status, ""), "stage": STAGE.get(task.status, -1),
            "step_of": (level_of.get(task.id, 0) + 1, len(levels)) if len(levels) > 1 else None,
            "comments": comments, "files": files, "history": history,
            "actor_name": lambda a: actor_label(a, names), "names": names,
            "can_upload": can_change_task(m, task, client),
            "can_manage": can_manage_request(m, client),
            "max_upload_mb": settings.max_upload_mb,
            "members": members,
            "time_entries": time_entries, "jira_hours": Decimal(jira_seconds) / 3600,
            "logged_hours": logged.quantize(Decimal("0.01")),
            "back_href": "/" if mine or ui.workspace_for(m) in ("spec", "ops") else
            f"/requests/{req.id}" if can_manage_request(m, client) else "/",
            "back_label": "My queue" if mine or ui.workspace_for(m) == "spec" else
            "Request" if can_manage_request(m, client) else "Back",
        })

    @router.post("/tasks/{task_id}/time", dependencies=[Depends(check_csrf)])
    def log_time(request: Request, task_id: int, hours: str = Form(...), note: str = Form(""),
                 m: TeamMember = Depends(member)):
        try:
            value = Decimal(hours)
        except InvalidOperation:
            raise HTTPException(400, "hours must be a number") from None
        if not (Decimal(0) < value <= 24):
            raise HTTPException(400, "hours must be between 0 and 24")
        with factory.begin() as s:
            task, _, client = load_task(s, task_id, m)
            if not can_change_task(m, task, client):
                raise HTTPException(403, "only the assignee, the client's AM or an admin can "
                                         "log time")
            if task.jira_key:
                raise HTTPException(409, f"log time in Jira ({task.jira_key}); it syncs here")
            s.add(TimeEntry(task_id=task_id, member_id=m.id, hours=value,
                            note=note.strip()[:300]))
            audit.record(s, member_actor(m.id), "task", task_id, "time_logged",
                         hours=str(value))
        flash(request, f"Logged {ui.hours(value)}")
        return RedirectResponse(f"/tasks/{task_id}#time", status_code=303)

    # ------------------------------------------------------------ ops, AI quality, settings

    @router.get("/ops", response_class=HTMLResponse)
    def ops(request: Request, m: TeamMember = Depends(member)):
        if m.access_level == AccessLevel.MEMBER:
            raise HTTPException(403, "the ops dashboard is for assistant managers, ops and admins")
        return ops_page(request, m)

    def ops_page(request: Request, m: TeamMember) -> HTMLResponse:
        with factory() as s:
            counts = dict(s.execute(select(Task.status, func.count()).where(
                Task.status.in_(OPEN)).group_by(Task.status)).all())
            ctx = {
                "me": m,
                "load": metrics.member_load(s),
                "burn": metrics.client_burn(s),
                "breaches": metrics.sla_breaches(s),
                "stuck": metrics.stuck_blocked(s),
                "health": metrics.health(s),
                "edits": metrics.edit_rate(s),
                "llm": metrics.llm_usage(s, 30, settings.llm_cost_per_1k_input,
                                         settings.llm_cost_per_1k_output),
                "latency": metrics.alert_latency(s),
                "names": dict(s.execute(select(TeamMember.id, TeamMember.name)).all()),
                "flight": {"total": sum(counts.values()), "ready": counts.get(S.READY, 0),
                           "in_progress": counts.get(S.IN_PROGRESS, 0),
                           "in_review": counts.get(S.IN_REVIEW, 0),
                           "blocked": counts.get(S.BLOCKED, 0)},
            }
            today = datetime.now(UTC).date()
            ctx["hours_weekly"] = reports.weekly(
                reports.time_rows(s, today - timedelta(weeks=8), today), 8, today)
            done_at = s.scalars(select(AuditEvent.at).where(
                AuditEvent.entity_type == "task", AuditEvent.action == "status_changed",
                AuditEvent.data["to"].astext == S.DONE.value,
                AuditEvent.at >= datetime.now(UTC) - timedelta(weeks=8)))
            done_rows = [reports.TimeRow(at.date(), None, None, 0, Decimal(1), "", "")
                         for at in done_at]
            ctx["done_weekly"] = reports.weekly(done_rows, 8, today)
        total = sum(ctx["edits"].values())
        ctx["edit_total"] = total
        ctx["approved_as_is_pct"] = (
            round(100 * (ctx["edits"]["unchanged"] + ctx["edits"]["minor"]) / total)
            if total else None)
        return render(request, "ops.html", ctx)

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, test: str = "", m: TeamMember = Depends(member)):
        if not is_admin(m):
            raise HTTPException(403, "admins only")
        with factory() as s:
            items = integrations.status(s, settings)
            boxes = integrations.mailboxes(s)
        return render(request, "settings.html", {"me": m, "items": items, "cfg": settings,
                                                 "mailboxes": boxes,
                                                 "test_queued": test == "queued"})

    @router.post("/settings/test-message", dependencies=[Depends(check_csrf)])
    def test_message(m: TeamMember = Depends(member)):
        if not is_admin(m):
            raise HTTPException(403, "admins only")
        with factory.begin() as s:
            enqueue(s, EventType.TEST_MESSAGE, {"member_id": m.id})
        return RedirectResponse("/settings?test=queued", status_code=303)

    @router.get("/ops/ai", response_class=HTMLResponse)
    def ops_ai(request: Request, m: TeamMember = Depends(member)):
        if m.access_level == AccessLevel.MEMBER:
            raise HTTPException(403, "for assistant managers, ops and admins")
        with factory() as s:
            all_clients = list(s.scalars(select(Client).order_by(Client.name)))
            # AMs see their own clients; ops and admins see every client.
            clients = [c for c in all_clients
                       if m.access_level in (AccessLevel.OPS, AccessLevel.ADMIN)
                       or can_manage_request(m, c)]
            editable = {c.id for c in clients if can_manage_request(m, c)}
            stale = {c.id for c in playbooks.stale_clients(s, settings.playbook_review_days)}
            problems = {c.id: playbooks.template_problems(
                (c.playbook or {}).get("deliverable_templates") or {}) for c in clients}
            ctx = {"me": m, "quality": metrics.ai_quality(s), "clients": clients,
                   "editable": editable, "stale": stale,
                   "review_days": settings.playbook_review_days, "problems": problems}
        return render(request, "ops_ai.html", ctx)

    def _managed_client(s: Session, cid: int, m: TeamMember) -> Client:
        client = s.get(Client, cid)
        if client is None:
            raise HTTPException(404, "client not found")
        if not can_manage_request(m, client):
            raise HTTPException(403, "only the client's assistant manager or an admin can do this")
        return client

    @router.post("/clients/{cid}/lessons", dependencies=[Depends(check_csrf)])
    def lesson(cid: int, lesson: str = Form(""), remove: str = Form(""),
               m: TeamMember = Depends(member)):
        with factory.begin() as s:
            _managed_client(s, cid, m)
            if remove.isdigit():
                playbooks.remove_lesson(s, cid, int(remove), member_actor(m.id))
            else:
                try:
                    playbooks.add_lesson(s, cid, lesson, member_actor(m.id))
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/ops/ai#client-{cid}", status_code=303)

    @router.post("/clients/{cid}/playbook-reviewed", dependencies=[Depends(check_csrf)])
    def playbook_reviewed(cid: int, m: TeamMember = Depends(member)):
        with factory.begin() as s:
            _managed_client(s, cid, m)
            playbooks.mark_reviewed(s, cid, member_actor(m.id))
        return RedirectResponse(f"/ops/ai#client-{cid}", status_code=303)

    # ------------------------------------------------------------ task collaboration

    @router.post("/tasks/{task_id}/comments", dependencies=[Depends(check_csrf)])
    def add_comment(request: Request, task_id: int, body: str = Form(...),
                    m: TeamMember = Depends(member)):
        text = body.strip()
        if not text:
            raise HTTPException(400, "comment is empty")
        with factory.begin() as s:
            task, _, client = load_task(s, task_id, m)
            if not can_change_task(m, task, client) and m.access_level == AccessLevel.MEMBER:
                raise HTTPException(403, "not your task")
            s.add(TaskComment(task_id=task_id, author_id=m.id, body=text[:10_000]))
            task_edits.on_comment(s, task, client, m, text)
        flash(request, "Comment posted")
        return RedirectResponse(f"/tasks/{task_id}#comments", status_code=303)

    @router.post("/tasks/{task_id}/attachments", dependencies=[Depends(check_csrf)])
    async def upload(request: Request, task_id: int, file: UploadFile,
                     m: TeamMember = Depends(member)):
        data = await file.read(max_upload + 1)
        if len(data) > max_upload:
            raise HTTPException(413, f"file is larger than {settings.max_upload_mb} MB")
        if not data:
            raise HTTPException(400, "file is empty")
        name = Path(file.filename or "file").name[:255] or "file"
        ctype = (file.content_type or "application/octet-stream")[:127]
        with factory.begin() as s:
            task, _, client = load_task(s, task_id, m)
            if not can_change_task(m, task, client):
                raise HTTPException(403, "only the assignee, the client's AM or an admin can "
                                         "upload files")
            key = storage.put(data, ctype)
            s.add(TaskAttachment(task_id=task_id, uploaded_by=m.id, original_name=name,
                                 content_type=ctype, size_bytes=len(data), storage_key=key))
            audit.record(s, member_actor(m.id), "task", task_id, "file_attached", name=name)
        flash(request, f"Uploaded {name}")
        return RedirectResponse(f"/tasks/{task_id}#files", status_code=303)

    @router.get("/attachments/{attachment_id}")
    def download(attachment_id: int, m: TeamMember = Depends(member)):
        with factory() as s:
            att = s.get(TaskAttachment, attachment_id)
            if att is None:
                raise HTTPException(404, "file not found")
            load_task(s, att.task_id, m)  # same visibility rule as the task itself
        data = storage.get(att.storage_key)
        ascii_name = att.original_name.encode("ascii", "replace").decode().replace('"', "")
        return Response(data, media_type="application/octet-stream", headers={
            # Always download, never render inline: an uploaded HTML/SVG can't run script here.
            "Content-Disposition": f'attachment; filename="{ascii_name}"; '
                                   f"filename*=UTF-8''{quote(att.original_name)}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })

    @router.post("/tasks/{task_id}/status", dependencies=[Depends(check_csrf)])
    def task_status(request: Request, task_id: int, to: str = Form(...),
                    m: TeamMember = Depends(member)):
        try:
            target = TaskStatus(to)
        except ValueError:
            raise HTTPException(400, f"unknown status {to!r}") from None
        with factory.begin() as s:
            task = s.get(Task, task_id)
            if task is None:
                raise HTTPException(404, "task not found")
            req = s.get(WorkRequest, task.request_id)
            client = s.get(Client, req.client_id) if req.client_id else None
            if not can_change_task(m, task, client):
                raise HTTPException(403, "only the assignee, the client's AM or an admin can "
                                         "change this task")
            if task.jira_key:
                # Jira is the source of truth for linked tasks; an ATIOS-side change would be
                # reverted by the next Jira webhook (and look like a reopen downstream).
                raise HTTPException(409, f"Change status in Jira ({task.jira_key}); it syncs "
                                         "here")
            try:
                transition_status(s, task_id, target, actor=member_actor(m.id))
            except InvalidTransition as exc:
                raise HTTPException(409, f"That move isn't allowed from here ({exc})") from exc
            task_edits.on_status(s, task, client, m, target)
            label = ui.STATUS_LABELS[task.status]
            new_status = task.status.value
        if wants_json(request):
            return {"ok": True, "status": new_status, "label": label}
        flash(request, f"Moved to {label}")
        back = request.headers.get("referer", "")
        return RedirectResponse(back if "/tasks?" in back else f"/tasks/{task_id}",
                                status_code=303)

    # ------------------------------------------------------------ request review / approval

    def _request_page(request: Request, s: Session, m: TeamMember, req: WorkRequest,
                      client: Client | None, rows: list[DraftRow] | None = None,
                      errors: list[str] | None = None, summary: str | None = None,
                      priority: str | None = None, status: int = 200) -> HTMLResponse:
        tasks = list(s.execute(select(Task).where(Task.request_id == req.id)
                               .order_by(Task.id)).scalars())
        edges = list(s.execute(select(TaskEdge).where(
            TaskEdge.child_id.in_([t.id for t in tasks]))).scalars()) if tasks else []
        editable = req.status in (RequestStatus.DRAFTED, RequestStatus.FAILED) or (
            req.status == RequestStatus.RECEIVED and req.client_id is not None
        )
        if rows is None:
            rows = rows_from_tasks(tasks, edges) if req.status == RequestStatus.DRAFTED else []
        rows = rows + [DraftRow() for _ in range(BLANK_ROWS)]
        members = list(s.execute(select(TeamMember).where(TeamMember.is_active.is_(True))
                                 .order_by(TeamMember.role, TeamMember.name)).scalars())
        clients = list(s.execute(select(Client).order_by(Client.name)).scalars()) if (
            is_admin(m) and req.client_id is None and req.status == RequestStatus.RECEIVED
        ) else []
        names = {mm.id: mm.name for mm in members}
        notified = sorted({names[t.assignee_id] for t in tasks
                           if t.assignee_id in names and t.status != S.BLOCKED
                           and req.status == RequestStatus.DISPATCHED})
        return render(request, "request.html", {
            "me": m, "req": req, "client": client, "tasks": tasks, "rows": rows,
            "levels": ui.chain_levels(tasks, edges), "title": request_title(req),
            "total_hours": sum((t.estimated_hours for t in tasks if t.estimated_hours),
                               Decimal(0)) or None,
            "done_count": sum(t.status == S.DONE for t in tasks), "notified": notified,
            "errors": errors or [], "editable": editable, "members": members, "names": names,
            "roles": [r.value for r in Role], "priorities": [p.value for p in Priority],
            "summary": summary if summary is not None else (req.summary or ""),
            "priority": priority if priority is not None else (
                req.priority.value if req.priority else "medium"),
            "clients": clients, "raw": req.raw_payload or {},
        }, status)

    @router.get("/requests/{rid:int}", response_class=HTMLResponse)
    def request_detail(request: Request, rid: int, m: TeamMember = Depends(member)):
        with factory() as s:
            req, client = load_request(s, rid, m)
            return _request_page(request, s, m, req, client)

    @router.post("/requests/{rid}/draft", dependencies=[Depends(check_csrf)])
    async def save_draft(request: Request, rid: int, m: TeamMember = Depends(member)):
        form = await request.form()
        rows = rows_from_form(form)
        summary, priority = str(form.get("summary", "")).strip(), str(form.get("priority", ""))
        with factory() as s:
            req, client = load_request(s, rid, m)
            try:
                payload = DispatchPayload.model_validate(
                    payload_from_rows(rid, summary, priority, rows))
                if req.status == RequestStatus.DRAFTED:
                    replace_draft(s, payload, actor=member_actor(m.id))
                else:  # manual breakdown of a FAILED (or matched RECEIVED) request
                    if req.client_id is None:
                        raise InvalidRequestState("set the client first")
                    create_draft(s, payload, actor=member_actor(m.id))
                s.commit()
            except (ValidationError, ValueError, InvalidRequestState) as exc:
                s.rollback()
                return _request_page(request, s, m, req, client, rows=[r for r in rows if r.title],
                                     errors=format_errors(exc), summary=summary,
                                     priority=priority, status=422)
        flash(request, "Draft saved")
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    @router.post("/requests/{rid}/approve", dependencies=[Depends(check_csrf)])
    def approve(request: Request, rid: int, m: TeamMember = Depends(member)):
        with factory.begin() as s:
            load_request(s, rid, m)
            try:
                tasks = dispatch_request(s, rid, actor=member_actor(m.id))
            except InvalidRequestState as exc:
                raise HTTPException(409, str(exc)) from exc
            notifications.resolve(s, f"/requests/{rid}")
        flash(request, f"Dispatched {len(tasks)} tasks to the team")
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    @router.post("/requests/{rid}/reject", dependencies=[Depends(check_csrf)])
    def reject(request: Request, rid: int, reason: str = Form(""),
               m: TeamMember = Depends(member)):
        with factory.begin() as s:
            load_request(s, rid, m)
            try:
                reject_draft(s, rid, reason.strip() or None, actor=member_actor(m.id))
            except InvalidRequestState as exc:
                raise HTTPException(409, str(exc)) from exc
            notifications.resolve(s, f"/requests/{rid}")
        flash(request, "Draft rejected. Nothing was sent to the team.", "info")
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    @router.post("/requests/{rid}/client", dependencies=[Depends(check_csrf)])
    def set_client(request: Request, rid: int, client_id: int = Form(...),
                   remember_sender: str = Form(""), m: TeamMember = Depends(member)):
        if not is_admin(m):
            raise HTTPException(403, "only admins can triage unmatched requests")
        with factory.begin() as s:
            try:
                assign_client(s, rid, client_id, remember_sender == "on",
                              actor=member_actor(m.id))
            except TriageError as exc:
                raise HTTPException(409, str(exc)) from exc
        flash(request, "Client set. ATIOS will break the request down shortly.")
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    from app import web_pages

    web_pages.register(router, web_pages.Ctx(
        factory=factory, settings=settings, member=member, render=render,
        check_csrf=check_csrf, load_task=load_task, scoped=scoped))
    return router
