"""Load team, client accounts, mailboxes, contacts and playbooks from one Excel file.

    uv run python -m scripts.setup_import --template docs/ATIOS_setup_template.xlsx
    uv run python -m scripts.setup_import path/to/filled.xlsx            # check only
    uv run python -m scripts.setup_import path/to/filled.xlsx --apply    # write to the DB

Safe to re-run: rows are matched by natural keys (email, client name, mailbox address,
channel+identity, client+template) and updated in place. Nothing is written if any row has a
problem. Playbook lessons already in ATIOS are kept.
"""

import sys
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.admin import normalize_identity
from app.enums import AccessLevel, Role, Source
from app.models import Client, ClientContact, Mailbox, TeamMember
from app.playbooks import template_problems

ROLES = [r.value for r in Role]
LEVELS = [a.value for a in AccessLevel]
CHANNELS = ["gmail", "whatsapp", "slack"]

SHEETS: dict[str, list[tuple[str, str]]] = {  # sheet -> [(column, help)]
    "Team": [("email*", "work email, used for Google sign-in"), ("name*", ""),
             ("role*", "/".join(ROLES)), ("access", "admin / am / member (default member)"),
             ("slack_user_id", "Slack member ID, e.g. U04ABC123"),
             ("weekly_hours", "capacity, default 40"), ("active", "yes/no, default yes")],
    "Accounts": [("client*", "client account name"), ("account_manager_email*", "from Team"),
                 ("budget_hours", "retainer hours, optional"),
                 ("jira_project_key", "only if dev work is tracked in Jira"),
                 ("rules", "brand / operating rules the AI must follow")],
    "Mailboxes": [("address*", "mailbox ATIOS reads, e.g. acme@agency.com"),
                  ("client", "client account it belongs to; blank = shared (match by sender)"),
                  ("auth", "delegated (service account, default) or token"),
                  ("token_file", "only for auth=token"), ("active", "yes/no, default yes")],
    "Contacts": [("client*", ""), ("channel*", "gmail / whatsapp / slack"),
                 ("identity*", "jo@acme.com, @acme.com (whole domain), +919876543210, or "
                               "Slack channel ID")],
    "Deliverables": [("client*", ""), ("template*", "e.g. banner, landing_page"),
                     ("hours", "standard hours (single-step deliverables)"),
                     ("step_key", "chains only: short id per step"), ("step_title", ""),
                     ("step_role", "/".join(ROLES)), ("step_hours", ""),
                     ("depends_on", "step keys, comma separated"),
                     ("requires_jira", "yes/no")],
}
EXAMPLES: dict[str, list[list[Any]]] = {
    "Team": [["amy@agency.com", "Amy", "account_manager", "am", "U01AMY", 40, "yes"],
             ["dee@agency.com", "Dee", "designer", "member", "U01DEE", 40, "yes"]],
    "Accounts": [["Acme Retail", "amy@agency.com", 120, "ACME",
                  "Brand colours navy and gold. Every page gets mobile QA."]],
    "Mailboxes": [["acme@agency.com", "Acme Retail", "delegated", "", "yes"]],
    "Contacts": [["Acme Retail", "gmail", "@acme.example"]],
    "Deliverables": [["Acme Retail", "banner", 4, "", "", "", "", "", ""],
                     ["Acme Retail", "landing_page", "", "copy", "Write copy", "copywriter", 3,
                      "", "no"],
                     ["Acme Retail", "landing_page", "", "build", "Build page", "developer", 6,
                      "copy", "yes"]],
}


# ---------------------------------------------------------------- template


def write_template(path: Path) -> None:
    wb = Workbook()
    info = wb.active
    info.title = "Instructions"
    lines = [
        "ATIOS setup sheet",
        "Fill one row per item on each tab. Columns marked * are required.",
        "Row 2 on each tab explains the column; rows 3+ are EXAMPLES: replace them with real data.",
        "Accounts = your client accounts. Mailboxes: one per client account if each account has "
        "its own mailbox (every email in it goes to that account), or one shared mailbox.",
        "Deliverables: one row per simple deliverable (with hours), or one row per step for a "
        "multi-step chain (same template name, step_key/step_title/step_role).",
        "Send the file back; it is checked first and nothing is loaded if a row has a problem.",
    ]
    for i, line in enumerate(lines, start=1):
        info.cell(row=i, column=1, value=line).font = Font(bold=i == 1, size=14 if i == 1 else 11)
    info.column_dimensions["A"].width = 120

    head_fill = PatternFill("solid", start_color="1F2937")
    help_fill = PatternFill("solid", start_color="F3F4F6")
    for sheet, cols in SHEETS.items():
        ws = wb.create_sheet(sheet)
        for j, (name, hint) in enumerate(cols, start=1):
            h = ws.cell(row=1, column=j, value=name)
            h.font, h.fill = Font(bold=True, color="FFFFFF"), head_fill
            c = ws.cell(row=2, column=j, value=hint)
            c.font, c.fill = Font(italic=True, color="6B7280", size=9), help_fill
            c.alignment = Alignment(wrap_text=True, vertical="top")
            ws.column_dimensions[h.column_letter].width = max(16, min(45, len(hint) + 4))
        for row in EXAMPLES[sheet]:
            ws.append(row)
        ws.freeze_panes = "A3"
        names = [n.rstrip("*") for n, _ in cols]

        def dropdown(col: str, options: list[str], ws=ws, names=names) -> None:
            letter = ws.cell(row=1, column=names.index(col) + 1).column_letter
            dv = DataValidation(type="list", formula1='"' + ",".join(options) + '"',
                                allow_blank=True)
            ws.add_data_validation(dv)
            dv.add(f"{letter}3:{letter}500")

        if sheet == "Team":
            dropdown("role", ROLES)
            dropdown("access", LEVELS)
        if sheet == "Contacts":
            dropdown("channel", CHANNELS)
        if sheet == "Deliverables":
            dropdown("step_role", ROLES)
        if sheet == "Mailboxes":
            dropdown("auth", ["delegated", "token"])
    wb.save(path)


# ---------------------------------------------------------------- reading + validation


@dataclass
class Plan:
    team: list[dict[str, Any]] = field(default_factory=list)
    accounts: list[dict[str, Any]] = field(default_factory=list)
    mailboxes: list[dict[str, Any]] = field(default_factory=list)
    contacts: list[dict[str, Any]] = field(default_factory=list)
    templates: dict[str, dict[str, Any]] = field(default_factory=dict)  # client -> templates
    errors: list[str] = field(default_factory=list)


def _rows(wb: Any, sheet: str) -> list[tuple[int, dict[str, Any]]]:
    if sheet not in wb.sheetnames:
        return []
    ws = wb[sheet]
    header = [str(c.value or "").strip().rstrip("*") for c in ws[1]]
    out = []
    for idx, row in enumerate(ws.iter_rows(min_row=3, values_only=True), start=3):
        values = {h: (str(v).strip() if v is not None else "") for h, v in zip(header, row,
                                                                                 strict=False) if h}
        if any(values.values()):
            out.append((idx, values))
    return out


def _yes(v: str, default: bool = True) -> bool:
    return default if not v else v.lower() in ("yes", "y", "true", "1")


def _num(v: str, where: str, errors: list[str]) -> Decimal | None:
    if not v:
        return None
    try:
        n = Decimal(v)
    except InvalidOperation:
        errors.append(f"{where}: '{v}' is not a number")
        return None
    if n < 0:
        errors.append(f"{where}: must not be negative")
    return n


def read(path: Path) -> Plan:
    wb = load_workbook(path, data_only=True)
    p = Plan()
    emails: set[str] = set()
    for i, r in _rows(wb, "Team"):
        where = f"Team row {i}"
        email = r.get("email", "").lower()
        if "@" not in email:
            p.errors.append(f"{where}: email is missing or invalid")
            continue
        if email in emails:
            p.errors.append(f"{where}: {email} is listed twice")
        emails.add(email)
        if r.get("role") not in ROLES:
            p.errors.append(f"{where}: role must be one of {', '.join(ROLES)}")
        access = r.get("access") or "member"
        if access not in LEVELS:
            p.errors.append(f"{where}: access must be admin, am or member")
        if not r.get("name"):
            p.errors.append(f"{where}: name is required")
        p.team.append({"email": email, "name": r.get("name", ""), "role": r.get("role"),
                       "access": access, "slack": r.get("slack_user_id") or None,
                       "hours": _num(r.get("weekly_hours", ""), where, p.errors) or Decimal(40),
                       "active": _yes(r.get("active", ""))})

    clients: set[str] = set()
    for i, r in _rows(wb, "Accounts"):
        where = f"Accounts row {i}"
        name = r.get("client", "")
        if not name:
            p.errors.append(f"{where}: client is required")
            continue
        if name in clients:
            p.errors.append(f"{where}: client '{name}' is listed twice")
        clients.add(name)
        am = r.get("account_manager_email", "").lower()
        if not am:
            p.errors.append(f"{where}: account_manager_email is required")
        p.accounts.append({"name": name, "am": am, "rules": r.get("rules", ""),
                           "budget": _num(r.get("budget_hours", ""), where, p.errors),
                           "jira": r.get("jira_project_key") or None})

    def known_client(name: str, where: str) -> bool:
        if name not in clients:
            p.errors.append(f"{where}: client '{name}' is not on the Accounts tab")
            return False
        return True

    seen_boxes: set[str] = set()
    for i, r in _rows(wb, "Mailboxes"):
        where = f"Mailboxes row {i}"
        addr = r.get("address", "").lower()
        if "@" not in addr:
            p.errors.append(f"{where}: address is missing or invalid")
            continue
        if addr in seen_boxes:
            p.errors.append(f"{where}: {addr} is listed twice")
        seen_boxes.add(addr)
        client = r.get("client", "")
        if client:
            known_client(client, where)
        auth = r.get("auth") or "delegated"
        if auth not in ("delegated", "token"):
            p.errors.append(f"{where}: auth must be delegated or token")
        if auth == "token" and not r.get("token_file"):
            p.errors.append(f"{where}: auth=token needs token_file")
        p.mailboxes.append({"address": addr, "client": client or None, "auth": auth,
                            "token_file": r.get("token_file") or None,
                            "active": _yes(r.get("active", ""))})

    for i, r in _rows(wb, "Contacts"):
        where = f"Contacts row {i}"
        channel = r.get("channel", "").lower()
        if channel not in CHANNELS:
            p.errors.append(f"{where}: channel must be gmail, whatsapp or slack")
            continue
        if not known_client(r.get("client", ""), where) or not r.get("identity"):
            if not r.get("identity"):
                p.errors.append(f"{where}: identity is required")
            continue
        p.contacts.append({"client": r["client"], "channel": channel,
                           "identity": normalize_identity(channel, r["identity"])})

    steps: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for i, r in _rows(wb, "Deliverables"):
        where = f"Deliverables row {i}"
        client, name = r.get("client", ""), r.get("template", "")
        if not name:
            p.errors.append(f"{where}: template is required")
            continue
        if not known_client(client, where):
            continue
        tpls = p.templates.setdefault(client, {})
        if r.get("step_key"):
            step = {"key": r["step_key"], "title": r.get("step_title", ""),
                    "role": r.get("step_role", ""),
                    "depends_on": [d.strip() for d in r.get("depends_on", "").split(",")
                                   if d.strip()],
                    "requires_jira": _yes(r.get("requires_jira", ""), default=False)}
            hours = _num(r.get("step_hours", ""), where, p.errors)
            if hours is not None:
                step["hours"] = float(hours)
            steps[(client, name)].append(step)
            tpls.setdefault(name, {})
        else:
            hours = _num(r.get("hours", ""), where, p.errors)
            tpls[name] = {"hours": float(hours)} if hours is not None else {}
    for (client, name), chain in steps.items():
        p.templates[client][name] = {**p.templates[client].get(name, {}), "tasks": chain}
    for client, tpls in p.templates.items():
        for name, problem in template_problems(tpls).items():
            p.errors.append(f"Deliverables: {client} / {name}: {problem}")
    return p


# ---------------------------------------------------------------- applying


def apply(session: Session, p: Plan) -> dict[str, int]:
    counts = defaultdict(int)
    members = {m.email.lower(): m for m in session.scalars(select(TeamMember))}
    for t in p.team:
        m = members.get(t["email"])
        if m is None:
            m = TeamMember(email=t["email"])
            session.add(m)
            members[t["email"]] = m
            counts["team added"] += 1
        else:
            counts["team updated"] += 1
        m.name, m.role, m.access_level = t["name"], Role(t["role"]), AccessLevel(t["access"])
        m.slack_user_id, m.weekly_capacity_hours, m.is_active = t["slack"], t["hours"], t["active"]
    session.flush()

    clients = {c.name: c for c in session.scalars(select(Client))}
    for a in p.accounts:
        am = members.get(a["am"])
        if am is None:
            raise ValueError(f"assistant manager {a['am']} for {a['name']} is not on the Team tab "
                             "or in ATIOS")
        c = clients.get(a["name"])
        if c is None:
            c = Client(name=a["name"], playbook={})
            session.add(c)
            clients[a["name"]] = c
            counts["accounts added"] += 1
        else:
            counts["accounts updated"] += 1
        c.account_manager_id, c.budget_hours = am.id, a["budget"]
        c.jira_project_key = a["jira"]
        c.jira_sync_enabled = bool(a["jira"])
        playbook = dict(c.playbook or {})  # keeps lessons
        if a["rules"]:
            playbook["rules"] = a["rules"]
        if a["name"] in p.templates:
            playbook["deliverable_templates"] = p.templates[a["name"]]
        c.playbook = playbook
    session.flush()

    boxes = {b.address: b for b in session.scalars(select(Mailbox))}
    for mb in p.mailboxes:
        b = boxes.get(mb["address"])
        if b is None:
            b = Mailbox(address=mb["address"])
            session.add(b)
            counts["mailboxes added"] += 1
        else:
            counts["mailboxes updated"] += 1
        b.client_id = clients[mb["client"]].id if mb["client"] else None
        b.auth, b.token_file, b.is_active = mb["auth"], mb["token_file"], mb["active"]

    existing = {(c.channel.value, c.identity): c for c in session.scalars(select(ClientContact))}
    for ct in p.contacts:
        key = (ct["channel"], ct["identity"])
        row = existing.get(key)
        if row is None:
            session.add(ClientContact(client_id=clients[ct["client"]].id,
                                      channel=Source(ct["channel"]), identity=ct["identity"]))
            counts["contacts added"] += 1
        elif row.client_id != clients[ct["client"]].id:
            row.client_id = clients[ct["client"]].id
            counts["contacts moved"] += 1
    return dict(counts)


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--template":
        write_template(Path(args[1]))
        print(f"template written to {args[1]}")
        return
    if not args or args[0].startswith("--"):
        raise SystemExit(__doc__)
    plan = read(Path(args[0]))
    print(f"Team {len(plan.team)} · Accounts {len(plan.accounts)} · Mailboxes "
          f"{len(plan.mailboxes)} · Contacts {len(plan.contacts)} · Templates "
          f"{sum(len(t) for t in plan.templates.values())}")
    if plan.errors:
        print(f"\n{len(plan.errors)} problem(s); nothing was loaded:")
        for e in plan.errors:
            print(f"  - {e}")
        raise SystemExit(1)
    if "--apply" not in args:
        print("\nLooks good. Re-run with --apply to load it.")
        return
    from app.db import SessionLocal

    with SessionLocal.begin() as s:
        counts = apply(s, plan)
    print("Loaded: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


if __name__ == "__main__":
    main()
