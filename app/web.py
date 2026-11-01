"""Server-rendered screens: My Tasks, task detail, request review/approval, triage queue.

URLs /tasks/{id} and /requests/{id} are the ones the Slack worker links to: keep them stable.
"""

import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app import audit, integrations, metrics, playbooks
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
BLANK_ROWS = 3
QUEUE_STATUSES = (TaskStatus.READY, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW)
PRIORITY_RANK = case(
    {Priority.URGENT: 0, Priority.HIGH: 1, Priority.MEDIUM: 2, Priority.LOW: 3},
    value=WorkRequest.priority,
    else_=4,
)
STATUS_LABELS = {
    TaskStatus.DRAFT: "Draft", TaskStatus.BLOCKED: "Blocked", TaskStatus.READY: "Ready to start",
    TaskStatus.IN_PROGRESS: "In progress", TaskStatus.IN_REVIEW: "In review",
    TaskStatus.DONE: "Done",
}
ACTION_LABELS = {
    TaskStatus.IN_PROGRESS: "Start / resume", TaskStatus.IN_REVIEW: "Send to review",
    TaskStatus.DONE: "Mark done", TaskStatus.READY: "Stop working",
}


class NeedsLogin(Exception):
    pass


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
    """Assignee, or any AM/admin (AMs may look across clients but only act on their own)."""
    return can_change_task(m, task, client) or m.access_level != AccessLevel.MEMBER


def actor_label(actor: str, names: dict[int, str]) -> str:
    kind, _, ident = actor.partition(":")
    if kind == "member" and ident.isdigit():
        return names.get(int(ident), f"member #{ident}")
    labels = {"engine": "ATIOS (automatic)", "decompose": "ATIOS AI", "jira": "Jira",
              "triage": "Triage"}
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
        ctx = {"STATUS_LABELS": STATUS_LABELS, "csrf": csrf_token(request), **ctx}
        return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status)

    def load_request(s: Session, rid: int, m: TeamMember) -> tuple[WorkRequest, Client | None]:
        req = s.get(WorkRequest, rid)
        if req is None:
            raise HTTPException(404, "request not found")
        client = s.get(Client, req.client_id) if req.client_id else None
        if not can_manage_request(m, client):
            raise HTTPException(403, "only the client's account manager or an admin can do this")
        return req, client

    # ------------------------------------------------------------ home: my tasks + my queue

    @router.get("/", response_class=HTMLResponse)
    def home(request: Request, m: TeamMember = Depends(member)):
        with factory() as s:
            mine = s.execute(
                select(Task, WorkRequest, Client)
                .join(WorkRequest, Task.request_id == WorkRequest.id)
                .outerjoin(Client, WorkRequest.client_id == Client.id)
                .where(Task.assignee_id == m.id, Task.status.in_(QUEUE_STATUSES))
                .order_by(PRIORITY_RANK, Task.id)
            ).all()
            review = _review_queue(s, m)
        return render(request, "home.html", {"me": m, "mine": mine, "review": review})

    def _review_queue(s: Session, m: TeamMember) -> list[Any]:
        if m.access_level not in (AccessLevel.AM, AccessLevel.ADMIN):
            return []
        q = (
            select(WorkRequest, Client)
            .outerjoin(Client, WorkRequest.client_id == Client.id)
            .where(
                or_(
                    WorkRequest.status.in_(
                        (RequestStatus.DRAFTED, RequestStatus.FAILED, RequestStatus.RECEIVED)
                    ),
                )
            )
            .order_by(WorkRequest.id.desc())
        )
        if not is_admin(m):
            q = q.where(Client.account_manager_id == m.id)
        return list(s.execute(q).all())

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
            actions = []
            if can_change_task(m, task, client):
                allowed = ALLOWED_TRANSITIONS[task.status]
                actions = [(st.value, ACTION_LABELS[st]) for st in
                           (TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW, TaskStatus.DONE,
                            TaskStatus.READY) if st in allowed]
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
        logged = sum((e.hours for e in time_entries), Decimal(0)) + Decimal(jira_seconds) / 3600
        return render(request, "task.html", {
            "me": m, "task": task, "req": req, "client": client, "parents": parents,
            "children": children, "assignee": assignee, "actions": actions,
            "comments": comments, "files": files, "history": history,
            "actor_name": lambda a: actor_label(a, names), "names": names,
            "can_upload": can_change_task(m, task, client),
            "max_upload_mb": settings.max_upload_mb,
            "time_entries": time_entries, "jira_hours": Decimal(jira_seconds) / 3600,
            "logged_hours": logged.quantize(Decimal("0.01")),
        })

    @router.post("/tasks/{task_id}/time", dependencies=[Depends(check_csrf)])
    def log_time(task_id: int, hours: str = Form(...), note: str = Form(""),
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
        return RedirectResponse(f"/tasks/{task_id}#time", status_code=303)

    @router.get("/ops", response_class=HTMLResponse)
    def ops(request: Request, m: TeamMember = Depends(member)):
        if m.access_level == AccessLevel.MEMBER:
            raise HTTPException(403, "the ops dashboard is for account managers and admins")
        with factory() as s:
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
            }
        total = sum(ctx["edits"].values())
        ctx["approved_as_is_pct"] = (
            round(100 * (ctx["edits"]["unchanged"] + ctx["edits"]["minor"]) / total)
            if total else None)
        return render(request, "ops.html", ctx)

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, m: TeamMember = Depends(member)):
        if not is_admin(m):
            raise HTTPException(403, "admins only")
        with factory() as s:
            items = integrations.status(s, settings)
            boxes = integrations.mailboxes(s)
        return render(request, "settings.html", {"me": m, "items": items, "cfg": settings,
                                                 "mailboxes": boxes})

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
            raise HTTPException(403, "for account managers and admins")
        with factory() as s:
            clients = [c for c in s.scalars(select(Client).order_by(Client.name))
                       if can_manage_request(m, c)]
            stale = {c.id for c in playbooks.stale_clients(s, settings.playbook_review_days)}
            problems = {c.id: playbooks.template_problems(
                (c.playbook or {}).get("deliverable_templates") or {}) for c in clients}
            ctx = {"me": m, "quality": metrics.ai_quality(s), "clients": clients,
                   "stale": stale, "review_days": settings.playbook_review_days,
                   "problems": problems}
        return render(request, "ops_ai.html", ctx)

    def _managed_client(s: Session, cid: int, m: TeamMember) -> Client:
        client = s.get(Client, cid)
        if client is None:
            raise HTTPException(404, "client not found")
        if not can_manage_request(m, client):
            raise HTTPException(403, "only the client's account manager or an admin can do this")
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

    @router.post("/tasks/{task_id}/comments", dependencies=[Depends(check_csrf)])
    def add_comment(task_id: int, body: str = Form(...), m: TeamMember = Depends(member)):
        text = body.strip()
        if not text:
            raise HTTPException(400, "comment is empty")
        with factory.begin() as s:
            load_task(s, task_id, m)
            s.add(TaskComment(task_id=task_id, author_id=m.id, body=text[:10_000]))
        return RedirectResponse(f"/tasks/{task_id}#comments", status_code=303)

    @router.post("/tasks/{task_id}/attachments", dependencies=[Depends(check_csrf)])
    async def upload(task_id: int, file: UploadFile, m: TeamMember = Depends(member)):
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
                raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)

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
            is_admin(m) and req.client_id is None) else []
        names = {mm.id: mm.name for mm in members}
        return render(request, "request.html", {
            "me": m, "req": req, "client": client, "tasks": tasks, "rows": rows,
            "errors": errors or [], "editable": editable, "members": members, "names": names,
            "roles": [r.value for r in Role], "priorities": [p.value for p in Priority],
            "summary": summary if summary is not None else (req.summary or ""),
            "priority": priority if priority is not None else (
                req.priority.value if req.priority else "medium"),
            "clients": clients, "raw": req.raw_payload or {},
        }, status)

    @router.get("/requests/{rid}", response_class=HTMLResponse)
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
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    @router.post("/requests/{rid}/approve", dependencies=[Depends(check_csrf)])
    def approve(rid: int, m: TeamMember = Depends(member)):
        with factory.begin() as s:
            load_request(s, rid, m)
            try:
                dispatch_request(s, rid, actor=member_actor(m.id))
            except InvalidRequestState as exc:
                raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    @router.post("/requests/{rid}/reject", dependencies=[Depends(check_csrf)])
    def reject(rid: int, reason: str = Form(""), m: TeamMember = Depends(member)):
        with factory.begin() as s:
            load_request(s, rid, m)
            try:
                reject_draft(s, rid, reason.strip() or None, actor=member_actor(m.id))
            except InvalidRequestState as exc:
                raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    @router.post("/requests/{rid}/client", dependencies=[Depends(check_csrf)])
    def set_client(rid: int, client_id: int = Form(...), remember_sender: str = Form(""),
                   m: TeamMember = Depends(member)):
        if not is_admin(m):
            raise HTTPException(403, "only admins can triage unmatched requests")
        with factory.begin() as s:
            try:
                assign_client(s, rid, client_id, remember_sender == "on",
                              actor=member_actor(m.id))
            except TriageError as exc:
                raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    return router
