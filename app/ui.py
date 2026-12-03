"""View helpers for the server-rendered UI: workspaces, navigation, chain layout, formatting.

Each role gets its own workspace (accent colour, sidebar, home page):
  member → Specialist (teal) · am → Assistant manager (blue) · ops → Ops lead (amber)
  admin → Admin (slate; sees every section).
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from markupsafe import Markup, escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.enums import AccessLevel, RequestStatus, TaskStatus
from app.models import Client, Task, TaskEdge, TeamMember
from app.models import Request as WorkRequest

WORKSPACES = {
    "spec": "Specialist",
    "am": "Assistant manager",
    "ops": "Ops lead",
    "admin": "Admin",
}
OPEN = (TaskStatus.BLOCKED, TaskStatus.READY, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW)
STATUS_LABELS = {
    TaskStatus.DRAFT: "Draft", TaskStatus.BLOCKED: "Waiting", TaskStatus.READY: "Ready to start",
    TaskStatus.IN_PROGRESS: "In progress", TaskStatus.IN_REVIEW: "In review",
    TaskStatus.DONE: "Done",
}
SOURCE_LABELS = {"gmail": "Email", "fireflies": "Meeting transcript", "otter": "Otter transcript",
                 "whatsapp": "WhatsApp", "slack": "Slack message", "manual": "Manual"}
SOURCE_ICONS = {"gmail": "mail", "fireflies": "video", "otter": "video", "whatsapp": "mic",
                "slack": "chat", "manual": "file"}
ROLE_LABELS = {"copywriter": "Copywriter", "designer": "Designer", "developer": "Developer",
               "qa": "QA", "account_manager": "Assistant manager"}


def workspace_for(m: TeamMember) -> str:
    return {AccessLevel.MEMBER: "spec", AccessLevel.AM: "am", AccessLevel.OPS: "ops",
            AccessLevel.ADMIN: "admin"}[m.access_level]


@dataclass
class NavItem:
    label: str
    href: str
    icon: str
    badge: int | None = None
    section: str | None = None  # a small heading shown above this item


def needs_attention_count(s: Session, m: TeamMember) -> int:
    q = (select(func.count()).select_from(WorkRequest)
         .outerjoin(Client, WorkRequest.client_id == Client.id)
         .where(WorkRequest.status.in_((RequestStatus.DRAFTED, RequestStatus.FAILED,
                                         RequestStatus.RECEIVED))))
    if m.access_level != AccessLevel.ADMIN:
        q = q.where(Client.account_manager_id == m.id)
    return s.scalar(q) or 0


def ready_count(s: Session, m: TeamMember) -> int:
    return s.scalar(select(func.count()).select_from(Task).where(
        Task.assignee_id == m.id, Task.status == TaskStatus.READY)) or 0


def nav_for(s: Session, m: TeamMember) -> list[NavItem]:
    ws = workspace_for(m)
    if ws == "spec":
        return [NavItem("My queue", "/", "check-square", ready_count(s, m) or None),
                NavItem("Board", "/tasks?view=board", "columns"),
                NavItem("Calendar", "/calendar", "calendar"),
                NavItem("Done this week", "/done", "check"),
                NavItem("Team", "/team", "users", section="Workspace")]
    if ws == "ops":
        return [NavItem("Overview", "/", "chart"),
                NavItem("All tasks", "/tasks", "list"),
                NavItem("Calendar", "/calendar", "calendar"),
                NavItem("Clients", "/clients", "briefcase", section="Workspace"),
                NavItem("Team", "/team", "users"),
                NavItem("Time reports", "/reports", "clock"),
                NavItem("AI quality", "/ops/ai", "star")]
    items = [NavItem("Inbox", "/", "inbox", needs_attention_count(s, m) or None),
             NavItem("In flight", "/inflight", "arrow-right"),
             NavItem("All tasks", "/tasks", "list"),
             NavItem("My tasks", "/queue", "check-square", ready_count(s, m) or None),
             NavItem("Calendar", "/calendar", "calendar"),
             NavItem("Clients", "/clients", "briefcase", section="Workspace"),
             NavItem("Team", "/team", "users"),
             NavItem("Time reports", "/reports", "clock"),
             NavItem("Ops dashboard", "/ops", "chart", section="Insights"),
             NavItem("AI lessons", "/ops/ai", "star")]
    if ws == "admin":
        items += [NavItem("Integrations", "/settings", "plug", section="Admin"),
                  NavItem("Setup data", "/admin/", "settings")]
    return items


def active_href(nav: list[NavItem], path: str, query: str = "") -> str:
    """The nav item for this URL: exact match first, then the longest path prefix."""
    full = f"{path}?{query}" if query else path
    hrefs = [i.href for i in nav]
    if full in hrefs:
        return full
    if path in hrefs:
        return path
    best = ""
    for h in hrefs:
        base = h.split("?")[0]
        if base != "/" and (path == base or path.startswith(base + "/")) and len(h) > len(best):
            best = h
    return best or "/"


def initials(name: str) -> str:
    parts = [p for p in name.replace("(", " ").split() if p[:1].isalpha()]
    return ("".join(p[0] for p in parts[:2]) or "?").upper()


def ago(when: datetime | None, now: datetime | None = None) -> str:
    if when is None:
        return "—"
    now = now or datetime.now(UTC)
    secs = int((now - when).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        return f"{secs // 3600} h ago"
    days = secs // 86400
    return "yesterday" if days == 1 else f"{days} days ago"


def due_text(d: Any, today: Any = None) -> tuple[str, bool]:
    """('Due tomorrow', urgent?)"""
    if d is None:
        return "No due date", False
    from datetime import date

    today = today or date.today()
    delta = (d - today).days
    if delta < 0:
        return f"{-delta} day{'s' if delta != -1 else ''} late", True
    if delta == 0:
        return "Due today", True
    if delta == 1:
        return "Due tomorrow", True
    return f"Due {d.strftime('%a %d %b')}", False


def greeting(now: datetime | None = None) -> str:
    hour = (now or datetime.now()).hour
    return "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"


def hours(v: Any) -> str:
    if v is None:
        return "—"
    s = f"{float(v):.2f}".rstrip("0").rstrip(".")
    return f"{s} h"


def chain_levels(tasks: list[Task], edges: list[TaskEdge]) -> list[list[Task]]:
    """Group tasks into columns by dependency depth (column 0 = can start first)."""
    parents: dict[int, list[int]] = defaultdict(list)
    for e in edges:
        parents[e.child_id].append(e.parent_id)
    by_id = {t.id: t for t in tasks}
    depth: dict[int, int] = {}

    def d(tid: int, seen: frozenset[int] = frozenset()) -> int:
        if tid in depth:
            return depth[tid]
        if tid in seen:  # defensive; graphs are validated acyclic
            return 0
        ps = [p for p in parents.get(tid, []) if p in by_id]
        depth[tid] = 0 if not ps else 1 + max(d(p, seen | {tid}) for p in ps)
        return depth[tid]

    for t in tasks:
        d(t.id)
    levels: list[list[Task]] = [[] for _ in range((max(depth.values()) + 1) if depth else 0)]
    for t in sorted(tasks, key=lambda t: t.id):
        levels[depth[t.id]].append(t)
    return levels


def avc(member_id: int | None) -> str:
    """A stable avatar colour class per person."""
    return f"c{(member_id or 0) % 6}"


def with_mentions(text: str) -> Markup:
    """Escape a comment and highlight @Name / @First Last mentions."""
    safe = str(escape(text))
    return Markup(re.sub(r"(?<![\w@])@([A-Z][\w-]*(?: [A-Z][a-z]+(?![\w'&]))?)",
                         r'<span class="mention">@\1</span>', safe))


def pct(part: Any, whole: Any) -> int:
    try:
        return max(0, round(100 * float(part) / float(whole))) if whole else 0
    except (TypeError, ValueError):
        return 0


NOTIF_ICONS = {"ready": "zap", "draft": "inbox", "failed": "alert", "reopened": "refresh",
               "jira": "alert", "playbook": "star", "assigned": "user", "mention": "at",
               "comment": "chat", "status": "check"}


def template_globals() -> dict[str, Any]:
    return {"STATUS_LABELS": STATUS_LABELS, "SOURCE_LABELS": SOURCE_LABELS,
            "SOURCE_ICONS": SOURCE_ICONS, "ROLE_LABELS": ROLE_LABELS, "WORKSPACES": WORKSPACES,
            "NOTIF_ICONS": NOTIF_ICONS, "initials": initials, "ago": ago, "hours": hours,
            "due_text": due_text, "avc": avc, "with_mentions": with_mentions, "pct": pct}
