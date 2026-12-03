"""Edit a staged draft inside Slack (PRD 5, Phase 2: "Account Manager Slack Staging / Approval
Modal"; in this organisation AM = assistant manager).

The draft-ready DM has an "Edit in Slack" button. It opens a modal listing every task with its
title, role, estimated hours and assignee, plus "remove" and "approve after saving". The
submission is turned into the same DraftRow list the web page uses and goes through
state_machine.replace_draft (validated DispatchPayload: cycle and dangling-dependency checks)
and, if ticked, dispatch_request. Dependencies themselves are edited on the web page; removing
a task here reconnects its dependents to its own parents so the chain stays intact.

Assignees are picked with Slack's users_select (scales to any team size; a static select is
capped at 100 options) and mapped back to the active ATIOS member with that Slack user id.
"""

import json
from dataclasses import replace
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import member_actor
from app.enums import RequestStatus, Role
from app.models import Client, Task, TaskEdge, TeamMember
from app.models import Request as WorkRequest
from app.state_machine import InvalidRequestState, dispatch_request, replace_draft

CALLBACK_ID = "atios_edit_draft"
MAX_TASKS = 15  # Slack modals hold at most 100 blocks; each task uses 6
ROLE_LABELS = {"copywriter": "Copywriter", "designer": "Designer", "developer": "Developer",
               "qa": "QA", "account_manager": "Assistant manager"}


def _option(value: str, label: str) -> dict[str, Any]:
    return {"text": {"type": "plain_text", "text": label[:75]}, "value": value}


def member_for_slack_user(s: Session, slack_user_id: str) -> TeamMember | None:
    return s.scalar(select(TeamMember).where(TeamMember.slack_user_id == slack_user_id,
                                             TeamMember.is_active.is_(True)))


def check_access(s: Session, slack_user_id: str, request_id: int) -> tuple[TeamMember | None, str]:
    """(member, "") when this Slack user may edit the draft, else (None, reason)."""
    from app.web import can_manage_request  # same rule as the web route

    member = member_for_slack_user(s, slack_user_id)
    if member is None:
        return None, "Your Slack account isn't linked to an active ATIOS team member."
    req = s.get(WorkRequest, request_id)
    if req is None:
        return None, f"Request #{request_id} no longer exists."
    client = s.get(Client, req.client_id) if req.client_id else None
    if not can_manage_request(member, client):
        return None, "Only the client's assistant manager or an admin can edit this draft."
    if req.status != RequestStatus.DRAFTED:
        return None, f"Request #{request_id} is already {req.status.value}; nothing to edit."
    return member, ""


def _draft(s: Session, request_id: int) -> tuple[list[Task], list[TaskEdge]]:
    tasks = list(s.scalars(select(Task).where(Task.request_id == request_id).order_by(Task.id)))
    ids = [t.id for t in tasks]
    edges = list(s.scalars(select(TaskEdge).where(TaskEdge.child_id.in_(ids)))) if ids else []
    return tasks, edges


def build_view(s: Session, request_id: int, base_url: str) -> dict[str, Any]:
    req = s.get(WorkRequest, request_id)
    tasks, _ = _draft(s, request_id)
    link = f"{base_url.rstrip('/')}/requests/{request_id}"
    title = {"type": "plain_text", "text": f"Draft #{request_id}"[:24]}
    if len(tasks) > MAX_TASKS:
        return {"type": "modal", "title": title, "close": {"type": "plain_text", "text": "Close"},
                "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text":
                            f"This draft has {len(tasks)} tasks, more than fit in Slack. "
                            f"Edit it in ATIOS: {link}"}}]}
    slack_ids = dict(s.execute(select(TeamMember.id, TeamMember.slack_user_id)).all())
    roles = [_option(r.value, ROLE_LABELS.get(r.value, r.value)) for r in Role]
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text":
        f"*{(req.summary or 'Request')[:200]}*\nChange titles, roles, hours or assignees. "
        f"To change dependencies, use <{link}|the ATIOS page>."}}]
    for i, t in enumerate(tasks):
        role_opt = _option(t.role.value, ROLE_LABELS.get(t.role.value, t.role.value))
        assignee: dict[str, Any] = {"type": "users_select", "action_id": "v",
                                    "placeholder": {"type": "plain_text", "text": "Unassigned"}}
        if t.assignee_id and slack_ids.get(t.assignee_id):
            assignee["initial_user"] = slack_ids[t.assignee_id]
        hours: dict[str, Any] = {"type": "number_input", "is_decimal_allowed": True,
                                 "action_id": "v", "min_value": "0", "max_value": "1000"}
        if t.estimated_hours is not None:
            hours["initial_value"] = f"{t.estimated_hours.normalize()}"
        blocks += [
            {"type": "divider"},
            {"type": "input", "block_id": f"{i}_title", "label":
             {"type": "plain_text", "text": f"Task {i + 1}"},
             "element": {"type": "plain_text_input", "action_id": "v", "initial_value": t.title,
                         "max_length": 300}},
            {"type": "input", "block_id": f"{i}_role", "label": {"type": "plain_text",
             "text": "Role"}, "element": {"type": "static_select", "action_id": "v",
                                         "options": roles, "initial_option": role_opt}},
            {"type": "input", "block_id": f"{i}_hours", "optional": True, "label":
             {"type": "plain_text", "text": "Estimated hours"}, "element": hours},
            {"type": "input", "block_id": f"{i}_assignee", "optional": True, "label":
             {"type": "plain_text", "text": "Assignee"}, "element": assignee},
            {"type": "input", "block_id": f"{i}_remove", "optional": True, "label":
             {"type": "plain_text", "text": " "}, "element": {"type": "checkboxes",
             "action_id": "v", "options": [_option("remove", "Remove this task")]}},
        ]
    blocks += [{"type": "divider"},
               {"type": "input", "block_id": "approve", "optional": True,
                "label": {"type": "plain_text", "text": "When you save"},
                "element": {"type": "checkboxes", "action_id": "v", "options":
                            [_option("approve", "Approve & dispatch the plan")]}}]
    return {"type": "modal", "callback_id": CALLBACK_ID, "title": title,
            "submit": {"type": "plain_text", "text": "Save"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "private_metadata": json.dumps({"request_id": request_id,
                                            "temp_ids": [t.temp_id for t in tasks]}),
            "blocks": blocks}


def _value(values: dict[str, Any], block: str) -> dict[str, Any]:
    return (values.get(block) or {}).get("v") or {}


def _drop_removed(rows: list, removed: set[str]) -> list:
    """Remove tasks and reconnect each dependent to the removed task's own parents."""
    parents = {r.temp_id: [d.strip() for d in r.depends_on.split(",") if d.strip()] for r in rows}

    def resolve(dep: str, seen: frozenset[str] = frozenset()) -> list[str]:
        if dep not in removed:
            return [dep]
        if dep in seen:
            return []
        out: list[str] = []
        for p in parents.get(dep, []):
            out += resolve(p, seen | {dep})
        return out

    kept = []
    for r in rows:
        if r.temp_id in removed:
            continue
        deps: list[str] = []
        for d in parents[r.temp_id]:
            deps += [x for x in resolve(d) if x not in deps]
        kept.append(replace(r, depends_on=", ".join(deps)))
    return kept


def apply_submission(s: Session, slack_user_id: str, view: dict[str, Any]) -> dict[str, Any]:
    """Handle view_submission. Returns Slack's response body: {"response_action": "clear"}
    on success, or {"response_action": "errors", "errors": {block_id: message}}."""
    from app.contracts import DispatchPayload
    from app.web import format_errors, payload_from_rows, rows_from_tasks

    meta = json.loads(view.get("private_metadata") or "{}")
    rid = int(meta.get("request_id") or 0)
    member, reason = check_access(s, slack_user_id, rid)
    first_block = "0_title"
    if member is None:
        return {"response_action": "errors", "errors": {first_block: reason}}
    tasks, edges = _draft(s, rid)
    if [t.temp_id for t in tasks] != meta.get("temp_ids"):
        return {"response_action": "errors", "errors": {first_block:
                "This draft changed since you opened it. Close and open it again."}}
    values = (view.get("state") or {}).get("values") or {}
    rows, removed, errors = rows_from_tasks(tasks, edges), set(), {}
    for i, row in enumerate(rows):
        if _value(values, f"{i}_remove").get("selected_options"):
            removed.add(row.temp_id)
            continue
        title = str(_value(values, f"{i}_title").get("value") or "").strip()
        if not title:
            errors[f"{i}_title"] = "A task needs a title (or tick Remove)."
        role = (_value(values, f"{i}_role").get("selected_option") or {}).get("value", row.role)
        hours = _value(values, f"{i}_hours").get("value")
        slack_user = _value(values, f"{i}_assignee").get("selected_user")
        assignee_id = ""
        if slack_user:
            who = member_for_slack_user(s, slack_user)
            if who is None:
                errors[f"{i}_assignee"] = "That person isn't linked to an active ATIOS member."
            else:
                assignee_id = str(who.id)
        rows[i] = replace(row, title=title, role=role, estimated_hours=str(hours or ""),
                          assignee_id=assignee_id)
    if len(removed) == len(rows):
        errors["0_remove"] = "Keep at least one task (or reject the request in ATIOS)."
    if errors:
        return {"response_action": "errors", "errors": errors}
    req = s.get(WorkRequest, rid)
    try:
        payload = DispatchPayload.model_validate(payload_from_rows(
            rid, req.summary or "Request", req.priority.value if req.priority else "medium",
            _drop_removed(rows, removed)))
        replace_draft(s, payload, actor=member_actor(member.id))
        if _value(values, "approve").get("selected_options"):
            from app import notifications

            dispatch_request(s, rid, actor=member_actor(member.id))
            notifications.resolve(s, f"/requests/{rid}")  # same as the web Approve
    except (ValidationError, ValueError, InvalidRequestState) as exc:
        return {"response_action": "errors",
                "errors": {first_block: "; ".join(format_errors(exc))[:2000]}}
    return {"response_action": "clear"}
