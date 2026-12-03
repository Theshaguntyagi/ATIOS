"""Workspace pages beyond the core intake → approve → work loop (see app/web.py):

  /search (Ctrl+K palette) · /notifications · /requests/new (manual intake)
  /tasks (list + board, CSV) · /tasks/{id}/edit · /calendar
  /clients · /clients/{id} · /team · /team/{id} · /reports (CSV)

Visibility follows the same rules everywhere (`task_scope` / `client_scope`): specialists see
their own work, assistant managers their clients' work (plus anything assigned to them), ops
and admins everything. Ops is read-only.
"""

import csv
import io
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app import notifications, reports, ui
from app.config import Settings
from app.enums import AccessLevel, Priority, RequestStatus, Source, TaskStatus
from app.intake import InboundMessage, ingest_message
from app.models import (
    AuditEvent,
    Client,
    ClientContact,
    Mailbox,
    Task,
    TeamMember,
)
from app.models import Request as WorkRequest
from app.state_machine import ALLOWED_TRANSITIONS
from app.task_edits import EditError, update_task
from app.web import (
    PRIORITY_RANK,
    can_change_task,
    can_manage_request,
    flash,
    request_title,
    wants_json,
)

S = TaskStatus
OPEN = ui.OPEN
BOARD_COLUMNS = [S.BLOCKED, S.READY, S.IN_PROGRESS, S.IN_REVIEW, S.DONE]


@dataclass
class Ctx:
    factory: sessionmaker[Session]
    settings: Settings
    member: Callable[..., TeamMember]
    render: Callable[..., HTMLResponse]
    check_csrf: Callable[..., Any]
    load_task: Callable[..., Any]
    scoped: Callable[..., Any]


def task_scope(q: Any, m: TeamMember) -> Any:
    """q must join Task → WorkRequest → (outer) Client."""
    if m.access_level == AccessLevel.MEMBER:
        return q.where(Task.assignee_id == m.id)
    if m.access_level == AccessLevel.AM:
        return q.where(or_(Client.account_manager_id == m.id, Task.assignee_id == m.id))
    return q


def client_scope(q: Any, m: TeamMember) -> Any:
    if m.access_level == AccessLevel.MEMBER:
        raise HTTPException(403, "client pages are for assistant managers, ops and admins")
    if m.access_level == AccessLevel.AM:
        return q.where(Client.account_manager_id == m.id)
    return q


def tasks_query() -> Any:
    return (select(Task, WorkRequest, Client)
            .join(WorkRequest, Task.request_id == WorkRequest.id)
            .outerjoin(Client, WorkRequest.client_id == Client.id)
            .where(Task.status != S.DRAFT))


def parse_date(v: str) -> date | None:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


@dataclass
class TaskFilters:
    q: str = ""
    status: str = ""
    client: str = ""
    assignee: str = ""
    priority: str = ""
    due: str = ""  # overdue | today | week | none
    view: str = "list"

    def apply(self, query: Any, today: date) -> Any:
        if self.q:
            query = query.where(Task.title.ilike(f"%{self.q}%"))
        if self.status == "open":
            query = query.where(Task.status.in_(OPEN))
        elif self.status in {s.value for s in S}:
            query = query.where(Task.status == S(self.status))
        if self.client.isdigit():
            query = query.where(WorkRequest.client_id == int(self.client))
        if self.assignee == "none":
            query = query.where(Task.assignee_id.is_(None))
        elif self.assignee.isdigit():
            query = query.where(Task.assignee_id == int(self.assignee))
        if self.priority in {p.value for p in Priority}:
            query = query.where(WorkRequest.priority == Priority(self.priority))
        if self.due == "overdue":
            query = query.where(Task.status.in_(OPEN), Task.due_date < today)
        elif self.due == "today":
            query = query.where(Task.due_date == today)
        elif self.due == "week":
            query = query.where(Task.due_date >= today, Task.due_date <= today + timedelta(days=7))
        elif self.due == "none":
            query = query.where(Task.due_date.is_(None))
        return query

    def active(self) -> bool:
        return any((self.q, self.status, self.client, self.assignee, self.priority, self.due))


def register(router: APIRouter, c: Ctx) -> None:
    factory, member, render = c.factory, c.member, c.render
    csrf = [Depends(c.check_csrf)]

    def names(s: Session) -> dict[int, str]:
        return dict(s.execute(select(TeamMember.id, TeamMember.name)).all())

    # ------------------------------------------------------------ search (Ctrl+K)

    @router.get("/search")
    def search(q: str = "", m: TeamMember = Depends(member)):
        q = q.strip()
        if len(q) < 2:
            return {"results": []}
        like = f"%{q}%"
        out: list[dict[str, str]] = []
        with factory() as s:
            for t, _r, cl in s.execute(task_scope(tasks_query(), m)
                                      .where(Task.title.ilike(like)).order_by(Task.id.desc())
                                      .limit(8)):
                out.append({"type": "Task", "label": t.title, "href": f"/tasks/{t.id}",
                            "sub": f"{cl.name if cl else 'No client'} · "
                                   f"{ui.STATUS_LABELS[t.status]}"})
            if m.access_level != AccessLevel.MEMBER:
                rq = (select(WorkRequest, Client)
                      .outerjoin(Client, WorkRequest.client_id == Client.id)
                      .where(or_(WorkRequest.summary.ilike(like),
                                 WorkRequest.raw_payload["subject"].astext.ilike(like))))
                if m.access_level == AccessLevel.AM:
                    rq = rq.where(Client.account_manager_id == m.id)
                elif m.access_level == AccessLevel.OPS:
                    rq = rq.where(WorkRequest.id == -1)  # ops can't open request pages
                for r, cl in s.execute(rq.order_by(WorkRequest.id.desc()).limit(6)):
                    out.append({"type": "Request", "label": request_title(r),
                                "href": f"/requests/{r.id}",
                                "sub": f"{cl.name if cl else 'Unmatched'} · {r.status.value}"})
                for cl in s.scalars(client_scope(select(Client), m)
                                    .where(Client.name.ilike(like)).limit(5)):
                    out.append({"type": "Client", "label": cl.name, "href": f"/clients/{cl.id}",
                                "sub": "Client"})
            for p in s.scalars(select(TeamMember).where(TeamMember.is_active.is_(True),
                                                        TeamMember.name.ilike(like)).limit(5)):
                out.append({"type": "Person", "label": p.name, "href": f"/team/{p.id}",
                            "sub": ui.ROLE_LABELS.get(p.role.value, "")})
        return {"results": out}

    # ------------------------------------------------------------ notifications

    @router.get("/notifications", response_class=HTMLResponse)
    def notifications_page(request: Request, menu: int = 0, m: TeamMember = Depends(member)):
        with factory() as s:
            items = notifications.recent(s, m.id, 8 if menu else 100)
        if menu:  # the bell dropdown: a fragment, no layout
            from app.web import TEMPLATES
            return TEMPLATES.TemplateResponse(request, "_notif_menu.html",
                                              {"items": items})
        return render(request, "notifications.html", {"me": m, "items": items,
                                                      "active_href": "/notifications"})

    @router.get("/notifications/count")
    def notifications_count(m: TeamMember = Depends(member)):
        with factory() as s:
            return {"unread": notifications.unread_count(s, m.id)}

    @router.post("/notifications/read", dependencies=csrf)
    def notifications_read(request: Request, id: str = Form(""), go: str = Form(""),
                           m: TeamMember = Depends(member)):
        with factory.begin() as s:
            notifications.mark_read(s, m.id, int(id) if id.isdigit() else None)
        if wants_json(request):
            return {"ok": True}
        target = go if go.startswith("/") and not go.startswith("//") else "/notifications"
        return RedirectResponse(target, status_code=303)

    # ------------------------------------------------------------ manual intake

    def creatable_clients(s: Session, m: TeamMember) -> list[Client]:
        if m.access_level not in (AccessLevel.AM, AccessLevel.ADMIN):
            raise HTTPException(403, "only assistant managers and admins can add requests")
        return list(s.scalars(client_scope(select(Client), m).order_by(Client.name)))

    @router.get("/requests/new", response_class=HTMLResponse)
    def new_request_form(request: Request, client: str = "", m: TeamMember = Depends(member)):
        with factory() as s:
            clients = creatable_clients(s, m)
        return render(request, "new_request.html", {
            "me": m, "clients": clients, "picked": client, "errors": [], "form": {},
            "active_href": "/"})

    @router.post("/requests/new", dependencies=csrf)
    def new_request(request: Request, client_id: str = Form(""), subject: str = Form(""),
                    body: str = Form(""), sender: str = Form(""), mode: str = Form("ai"),
                    m: TeamMember = Depends(member)):
        errors = []
        with factory() as s:
            clients = creatable_clients(s, m)
        if not client_id.isdigit() or int(client_id) not in {cl.id for cl in clients}:
            errors.append("Pick one of your clients")
        if not subject.strip():
            errors.append("Give the request a short title")
        if mode == "ai" and len(body.strip()) < 10:
            errors.append("Paste the client's message so ATIOS can break it down "
                          "(or choose to break it down yourself)")
        if errors:
            return render(request, "new_request.html", {
                "me": m, "clients": clients, "picked": client_id, "errors": errors,
                "form": {"subject": subject, "body": body, "sender": sender, "mode": mode},
                "active_href": "/"}, 422)
        with factory.begin() as s:
            rid = ingest_message(s, InboundMessage(
                source=Source.MANUAL, external_id=f"manual-{uuid.uuid4()}",
                sender=sender.strip() or m.email, subject=subject.strip()[:300],
                body_text=body.strip(), received_at=datetime.now(UTC)),
                client_id=int(client_id),
                extra={"created_by": m.id, "manual_breakdown": mode != "ai"})
        if mode == "ai":
            flash(request, "Request added. ATIOS is breaking it down; you'll be notified.")
        else:
            flash(request, "Request added. Break it down below.")
        return RedirectResponse(f"/requests/{rid}", status_code=303)

    # ------------------------------------------------------------ all tasks: list + board

    def filters_from(request: Request) -> TaskFilters:
        qp = request.query_params
        return TaskFilters(**{k: qp.get(k, "").strip() for k in
                              ("q", "status", "client", "assignee", "priority", "due")},
                           view="board" if qp.get("view") == "board" else "list")

    def load_tasks(s: Session, m: TeamMember, f: TaskFilters, limit: int = 500) -> list[Any]:
        today = date.today()
        q = f.apply(task_scope(tasks_query(), m), today)
        if f.view == "board" and not f.status:  # keep the Done column to recent work
            q = q.where(or_(Task.status != S.DONE,
                            Task.updated_at >= datetime.now(UTC) - timedelta(days=14)))
        q = q.order_by(Task.due_date.is_(None), Task.due_date, PRIORITY_RANK, Task.id)
        return list(s.execute(q.limit(limit)).all())

    @router.get("/tasks", response_class=HTMLResponse)
    def tasks_page(request: Request, m: TeamMember = Depends(member)):
        f = filters_from(request)
        today = date.today()
        with factory() as s:
            rows = load_tasks(s, m, f)
            people = list(s.scalars(select(TeamMember).where(TeamMember.is_active.is_(True))
                                    .order_by(TeamMember.name)))
            clients = ([] if m.access_level == AccessLevel.MEMBER else
                       list(s.scalars(client_scope(select(Client), m).order_by(Client.name))))
            movable = {t.id for t, _, cl in rows
                       if can_change_task(m, t, cl) and not t.jira_key}
        columns = {st: [r for r in rows if r[0].status == st] for st in BOARD_COLUMNS}
        counts = Counter(t.status for t, _, _ in rows)
        allowed = {st.value: [t.value for t in ALLOWED_TRANSITIONS[st]] for st in BOARD_COLUMNS}
        return render(request, "tasks.html", {
            "me": m, "rows": rows, "f": f, "people": people, "clients": clients,
            "columns": columns, "counts": counts, "movable": movable, "allowed": allowed,
            "today": today, "names": {p.id: p.name for p in people},
            "statuses": [(st.value, ui.STATUS_LABELS[st]) for st in BOARD_COLUMNS],
            "priorities": [p.value for p in Priority],
            "export_q": str(request.url.query)})

    @router.get("/tasks.csv")
    def tasks_csv(request: Request, m: TeamMember = Depends(member)):
        f = filters_from(request)
        with factory() as s:
            rows = load_tasks(s, m, f, limit=10_000)
            who = names(s)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Task ID", "Task", "Client", "Request", "Status", "Priority", "Role",
                    "Assignee", "Estimated hours", "Due date", "Jira"])
        for t, r, cl in rows:
            w.writerow([t.id, t.title, cl.name if cl else "", request_title(r),
                        ui.STATUS_LABELS[t.status], r.priority.value if r.priority else "",
                        ui.ROLE_LABELS.get(t.role.value, ""), who.get(t.assignee_id, ""),
                        t.estimated_hours or "", t.due_date or "", t.jira_key or ""])
        return Response(buf.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="atios-tasks-{date.today()}.csv"'})

    @router.post("/tasks/{task_id}/edit", dependencies=csrf)
    def edit_task(request: Request, task_id: int, title: str = Form(""),
                  description: str = Form(""), assignee_id: str = Form(""),
                  due_date: str = Form(""), estimated_hours: str = Form(""),
                  m: TeamMember = Depends(member)):
        with factory.begin() as s:
            _, _, client = c.load_task(s, task_id, m)
            if not can_manage_request(m, client):
                raise HTTPException(403, "only the client's assistant manager or an admin can "
                                         "edit task details")
            try:
                hours = Decimal(estimated_hours) if estimated_hours.strip() else None
            except InvalidOperation:
                raise HTTPException(400, "hours must be a number") from None
            if due_date and parse_date(due_date) is None:
                raise HTTPException(400, "due date must be YYYY-MM-DD")
            try:
                changed = update_task(
                    s, task_id, m, title=title, description=description,
                    assignee_id=int(assignee_id) if assignee_id.isdigit() else None,
                    due_date=parse_date(due_date), estimated_hours=hours)
            except EditError as exc:
                raise HTTPException(400, str(exc)) from exc
        labels = {"title": "title", "description": "brief", "assignee_id": "assignee",
                  "due_date": "due date", "estimated_hours": "estimate"}
        flash(request, "Updated " + ", ".join(labels[f] for f in changed) if changed
              else "Nothing changed", "ok" if changed else "info")
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)

    # ------------------------------------------------------------ calendar

    @router.get("/calendar", response_class=HTMLResponse)
    def calendar(request: Request, month: str = "", m: TeamMember = Depends(member)):
        today = date.today()
        try:
            first = date.fromisoformat(f"{month}-01") if month else today.replace(day=1)
        except ValueError:
            first = today.replace(day=1)
        nxt = (first + timedelta(days=32)).replace(day=1)
        grid_start = first - timedelta(days=first.weekday())
        grid_end = nxt + timedelta(days=(6 - (nxt - timedelta(days=1)).weekday()) % 7)
        with factory() as s:
            rows = list(s.execute(task_scope(tasks_query(), m).where(
                Task.due_date >= grid_start, Task.due_date < grid_end + timedelta(days=1))
                .order_by(Task.due_date, PRIORITY_RANK, Task.id)).all())
            who = names(s)
        by_day: dict[date, list[Any]] = defaultdict(list)
        for row in rows:
            by_day[row[0].due_date].append(row)
        weeks, d = [], grid_start
        while d <= grid_end - timedelta(days=1) or len(weeks) < 5:
            weeks.append([d + timedelta(days=i) for i in range(7)])
            d += timedelta(days=7)
            if d > grid_end:
                break
        month_rows = [r for r in rows if first <= r[0].due_date < nxt]
        return render(request, "calendar.html", {
            "me": m, "first": first, "weeks": weeks, "by_day": by_day, "today": today,
            "prev": (first - timedelta(days=1)).strftime("%Y-%m"), "next": nxt.strftime("%Y-%m"),
            "names": who, "month_rows": month_rows,
            "late": sum(1 for t, _, _ in month_rows if t.status in OPEN and t.due_date < today),
            "due_open": sum(1 for t, _, _ in month_rows if t.status in OPEN)})

    # ------------------------------------------------------------ clients

    @router.get("/clients", response_class=HTMLResponse)
    def clients_page(request: Request, m: TeamMember = Depends(member)):
        today = date.today()
        with factory() as s:
            clients = list(s.scalars(client_scope(select(Client), m).order_by(Client.name)))
            ids = [cl.id for cl in clients]
            open_by = dict(s.execute(
                select(WorkRequest.client_id, func.count()).join(Task, Task.request_id ==
                                                                 WorkRequest.id)
                .where(Task.status.in_(OPEN), WorkRequest.client_id.in_(ids))
                .group_by(WorkRequest.client_id)).all()) if ids else {}
            late_by = dict(s.execute(
                select(WorkRequest.client_id, func.count()).join(Task, Task.request_id ==
                                                                 WorkRequest.id)
                .where(Task.status.in_(OPEN), Task.due_date < today,
                       WorkRequest.client_id.in_(ids))
                .group_by(WorkRequest.client_id)).all()) if ids else {}
            req_by = dict(s.execute(
                select(WorkRequest.client_id, func.count())
                .where(WorkRequest.client_id.in_(ids),
                       WorkRequest.created_at >= datetime.now(UTC) - timedelta(days=30))
                .group_by(WorkRequest.client_id)).all()) if ids else {}
            waiting_by = dict(s.execute(
                select(WorkRequest.client_id, func.count())
                .where(WorkRequest.client_id.in_(ids), WorkRequest.status.in_(
                    (RequestStatus.DRAFTED, RequestStatus.FAILED)))
                .group_by(WorkRequest.client_id)).all()) if ids else {}
            rows = reports.time_rows(s, date(2000, 1, 1), today)
            used = reports.by_key(rows, "client_id")
            recent = reports.time_rows(s, today - timedelta(weeks=8), today)
            who = names(s)
        trend = {cid: reports.weekly([r for r in recent if r.client_id == cid], 8, today)
                 for cid in ids}
        return render(request, "clients.html", {
            "me": m, "clients": clients, "open_by": open_by, "late_by": late_by,
            "req_by": req_by, "waiting_by": waiting_by, "used": used, "trend": trend,
            "names": who})

    @router.get("/clients/{cid:int}", response_class=HTMLResponse)
    def client_page(request: Request, cid: int, m: TeamMember = Depends(member)):
        today = date.today()
        with factory() as s:
            cl = s.scalar(client_scope(select(Client), m).where(Client.id == cid))
            if cl is None:
                raise HTTPException(404, "client not found (or not one of yours)")
            reqs = list(s.scalars(select(WorkRequest).where(WorkRequest.client_id == cid)
                                  .order_by(WorkRequest.id.desc()).limit(25)))
            tasks = list(s.execute(tasks_query().where(WorkRequest.client_id == cid,
                                                       Task.status.in_(OPEN))
                                   .order_by(Task.due_date.is_(None), Task.due_date,
                                             Task.id)).all())
            done30 = s.scalar(select(func.count()).select_from(Task)
                              .join(WorkRequest, Task.request_id == WorkRequest.id)
                              .where(WorkRequest.client_id == cid, Task.status == S.DONE,
                                     Task.updated_at >= datetime.now(UTC) - timedelta(days=30)))
            contacts = list(s.scalars(select(ClientContact).where(ClientContact.client_id == cid)
                                      .order_by(ClientContact.channel, ClientContact.identity)))
            boxes = list(s.scalars(select(Mailbox).where(Mailbox.client_id == cid)))
            all_rows = [r for r in reports.time_rows(s, date(2000, 1, 1), today)
                        if r.client_id == cid]
            who = names(s)
            req_tasks = dict(s.execute(select(Task.request_id, func.count())
                                       .where(Task.request_id.in_([r.id for r in reqs]))
                                       .group_by(Task.request_id)).all()) if reqs else {}
        used = reports.total(all_rows)
        month_used = reports.total(r for r in all_rows if r.day >= today.replace(day=1))
        by_person = sorted(reports.by_key([r for r in all_rows
                                           if r.day >= today - timedelta(days=30)],
                                          "member_id").items(), key=lambda kv: -kv[1])
        return render(request, "client.html", {
            "me": m, "client": cl, "reqs": reqs, "tasks": tasks, "done30": done30 or 0,
            "contacts": contacts, "boxes": boxes, "used": used, "month_used": month_used,
            "trend": reports.weekly(all_rows, 12, today), "by_person": by_person,
            "names": who, "today": today, "req_tasks": req_tasks,
            "can_manage": can_manage_request(m, cl), "request_title": request_title,
            "late": sum(1 for t, _, _ in tasks if t.due_date and t.due_date < today),
            "active_href": "/clients"})

    # ------------------------------------------------------------ team

    @router.get("/team", response_class=HTMLResponse)
    def team_page(request: Request, m: TeamMember = Depends(member)):
        today = date.today()
        with factory() as s:
            people = list(s.scalars(select(TeamMember).where(TeamMember.is_active.is_(True))
                                    .order_by(TeamMember.name)))
            load = {mid: (n, Decimal(h)) for mid, n, h in s.execute(
                select(Task.assignee_id, func.count(), func.coalesce(
                    func.sum(Task.estimated_hours), 0))
                .where(Task.status.in_(OPEN)).group_by(Task.assignee_id))}
            late = dict(s.execute(select(Task.assignee_id, func.count())
                                  .where(Task.status.in_(OPEN), Task.due_date < today)
                                  .group_by(Task.assignee_id)).all())
            week = reports.by_key(reports.time_rows(s, reports.week_start(today), today),
                                  "member_id")
            clients_of = defaultdict(list)
            for cl in s.scalars(select(Client).order_by(Client.name)):
                if cl.account_manager_id:
                    clients_of[cl.account_manager_id].append(cl.name)
        roles = sorted({p.role.value for p in people}, key=lambda r: list(ui.ROLE_LABELS).index(r))
        return render(request, "team.html", {
            "me": m, "people": people, "load": load, "late": late, "week": week,
            "roles": roles, "clients_of": clients_of,
            "show_load": m.access_level != AccessLevel.MEMBER})

    @router.get("/team/{mid:int}", response_class=HTMLResponse)
    def person_page(request: Request, mid: int, m: TeamMember = Depends(member)):
        today = date.today()
        with factory() as s:
            p = s.get(TeamMember, mid)
            if p is None:
                raise HTTPException(404, "person not found")
            q = (tasks_query().where(Task.assignee_id == mid)
                 .order_by(Task.due_date.is_(None), Task.due_date, Task.id))
            if m.access_level == AccessLevel.AM and mid != m.id:
                q = q.where(Client.account_manager_id == m.id)  # only my clients' work
            elif m.access_level == AccessLevel.MEMBER and mid != m.id:
                q = q.where(Task.id == -1)  # specialists see colleagues' profiles, not work
            rows = list(s.execute(q).all())
            rows_time = [r for r in reports.time_rows(s, today - timedelta(days=13), today)
                         if r.member_id == mid]
            activity = list(s.scalars(select(AuditEvent).where(
                AuditEvent.actor == f"member:{mid}").order_by(AuditEvent.id.desc()).limit(15)))
            task_titles = dict(s.execute(select(Task.id, Task.title).where(Task.id.in_(
                [e.entity_id for e in activity if e.entity_type == "task"]))).all()) \
                if activity else {}
            clients = list(s.scalars(select(Client).where(Client.account_manager_id == mid)
                                     .order_by(Client.name)))
        open_rows = [r for r in rows if r[0].status in OPEN]
        booked = sum((t.estimated_hours or Decimal(0) for t, _, _ in open_rows), Decimal(0))
        show_activity = m.access_level != AccessLevel.MEMBER or mid == m.id
        return render(request, "person.html", {
            "me": m, "p": p, "open_rows": open_rows,
            "done_rows": [r for r in rows if r[0].status == S.DONE][-10:][::-1],
            "booked": booked, "today": today, "clients": clients,
            "daily": reports.daily(rows_time, 14, today), "logged14": reports.total(rows_time),
            "activity": activity if show_activity else [], "task_titles": task_titles,
            "late": sum(1 for t, _, _ in open_rows if t.due_date and t.due_date < today),
            "active_href": "/team"})

    @router.get("/profile")
    def profile(m: TeamMember = Depends(member)):
        return RedirectResponse(f"/team/{m.id}", status_code=303)

    # ------------------------------------------------------------ time reports

    def report_data(request: Request, m: TeamMember) -> dict[str, Any]:
        today = date.today()
        qp = request.query_params
        start = parse_date(qp.get("from", "")) or reports.week_start(today) - timedelta(weeks=3)
        end = parse_date(qp.get("to", "")) or today
        group = qp.get("by", "person")
        if group not in ("person", "client", "day"):
            group = "person"
        with factory() as s:
            rows = reports.time_rows(s, start, end)
            if m.access_level == AccessLevel.MEMBER:
                rows = [r for r in rows if r.member_id == m.id]
            elif m.access_level == AccessLevel.AM:
                mine = set(s.scalars(select(Client.id).where(Client.account_manager_id == m.id)))
                rows = [r for r in rows if r.client_id in mine or r.member_id == m.id]
            client_names = dict(s.execute(select(Client.id, Client.name)).all())
            titles = dict(s.execute(select(Task.id, Task.title).where(
                Task.id.in_({r.task_id for r in rows}))).all()) if rows else {}
            who = names(s)
        if group == "person":
            agg = reports.by_key(rows, "member_id")
            label = {k: who.get(k, "Unassigned") for k in agg}
        elif group == "client":
            agg = reports.by_key(rows, "client_id")
            label = {k: client_names.get(k, "No client") for k in agg}
        else:
            agg = defaultdict(Decimal)
            for r in rows:
                agg[r.day] += r.hours
            label = {k: k.strftime("%a %d %b") for k in agg}
        groups = sorted(agg.items(), key=(lambda kv: kv[0]) if group == "day"
                        else (lambda kv: -kv[1]))
        return {"rows": rows, "start": start, "end": end, "by": group,
                "groups": [(label[k], v) for k, v in groups], "total": reports.total(rows),
                "client_names": client_names, "titles": titles, "names": who}

    @router.get("/reports", response_class=HTMLResponse)
    def reports_page(request: Request, m: TeamMember = Depends(member)):
        data = report_data(request, m)
        return render(request, "reports.html", {"me": m, **data,
                                                "export_q": str(request.url.query)})

    @router.get("/reports.csv")
    def reports_csv(request: Request, m: TeamMember = Depends(member)):
        data = report_data(request, m)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Date", "Person", "Client", "Task ID", "Task", "Hours", "Note", "Source"])
        for r in data["rows"]:
            w.writerow([r.day, data["names"].get(r.member_id, ""),
                        data["client_names"].get(r.client_id, ""), r.task_id,
                        data["titles"].get(r.task_id, ""), r.hours, r.note, r.source])
        return Response(buf.getvalue(), media_type="text/csv", headers={
            "Content-Disposition":
                f'attachment; filename="atios-time-{data["start"]}-to-{data["end"]}.csv"'})

