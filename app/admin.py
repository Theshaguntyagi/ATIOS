"""SQLAdmin panel at /admin, admins only.

Only setup data (clients, contacts, mailboxes, team) is editable. Requests, tasks, edges and
the outbox are read-only here: editing status or edges directly would bypass app.state_machine.
Bad input comes back as a form error (ValueError -> SQLAdmin shows str(e)), never a raw SQL one.
"""

from pathlib import Path
from typing import Any

from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.responses import RedirectResponse
from wtforms import SelectField
from wtforms.validators import DataRequired, NumberRange

from app.auth import SESSION_KEY, is_admin
from app.enums import AccessLevel, Source
from app.models import Client, ClientContact, Mailbox, OutboxEvent, Task, TaskEdge, TeamMember
from app.models import Request as WorkRequest
from app.whatsapp import normalize_phone

TEMPLATES = Path(__file__).parent / "templates" / "admin"


def normalize_identity(channel: str, identity: str) -> str:
    """Store contacts in the same form inbound senders are matched in."""
    if channel == Source.WHATSAPP.value:
        return normalize_phone(identity)
    if channel == Source.SLACK.value:
        return identity.strip().lstrip("#").lower()  # Slack channel id, e.g. c0123abcd
    return identity.strip().lower()


def _value(v: Any) -> Any:
    return getattr(v, "value", v)


class AdminAuth(AuthenticationBackend):
    def __init__(self, secret_key: str, factory: sessionmaker[Session]) -> None:
        super().__init__(secret_key=secret_key)
        self._factory = factory

    async def login(self, request: Request) -> bool:
        return False  # sign-in happens through /login (routes in mount_admin)

    async def logout(self, request: Request) -> bool:
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> RedirectResponse | bool:
        member_id = request.session.get(SESSION_KEY)
        if member_id is None:
            return RedirectResponse("/login", status_code=302)
        with self._factory() as s:
            if is_admin(s.get(TeamMember, member_id)):
                return True
        return RedirectResponse("/", status_code=302)  # signed in, but not an admin


class _View(ModelView):
    page_size = 25
    page_size_options = [25, 50, 100]
    unique_message = "A record with these details already exists."

    def __init__(self) -> None:
        # Readable headers everywhere ("Due date", not "due_date"); per-view labels win.
        auto = {k: ("ID" if k == "id" else k.replace("_", " ").capitalize())
                for k in sa_inspect(self.model).attrs.keys()}
        own = {getattr(k, "key", k): v for k, v in type(self).column_labels.items()}
        self.column_labels = auto | own
        super().__init__()

    async def insert_model(self, request: Request, data: dict) -> Any:
        try:
            return await super().insert_model(request, data)
        except IntegrityError as e:
            raise ValueError(self._integrity_message(e)) from None

    async def update_model(self, request: Request, pk: str, data: dict) -> Any:
        try:
            return await super().update_model(request, pk, data)
        except IntegrityError as e:
            raise ValueError(self._integrity_message(e)) from None

    def _integrity_message(self, e: IntegrityError) -> str:
        code = getattr(e.orig, "sqlstate", None)
        if code == "23505":
            return self.unique_message
        if code == "23503":
            return "This is still linked to other records, so it can't be changed that way."
        if code == "23502":
            return "A required field is missing."
        return "That value isn't allowed."


class ClientAdmin(_View, model=Client):
    icon = "fa-solid fa-building"
    unique_message = "A client with that name already exists."
    can_delete = False  # requests, tasks and time point at clients
    column_list = [Client.id, Client.name, Client.account_manager, Client.budget_hours,
                   Client.jira_sync_enabled, Client.jira_project_key]
    column_searchable_list = [Client.name]
    column_sortable_list = [Client.id, Client.name, Client.budget_hours]
    column_default_sort = (Client.name, False)
    column_labels = {Client.account_manager: "Assistant manager", Client.budget_hours: "Retainer hours",
                     Client.jira_sync_enabled: "Jira sync", Client.jira_project_key: "Jira project",
                     Client.playbook_reviewed_at: "Playbook reviewed",
                     Client.playbook_reminded_at: "Playbook reminder sent",
                     Client.created_at: "Created", Client.account_manager_id: "Assistant manager id"}
    form_columns = [Client.name, Client.account_manager, Client.budget_hours,
                    Client.jira_sync_enabled, Client.jira_project_key, Client.playbook_reviewed_at,
                    Client.playbook]
    form_args = {
        "account_manager": {"description": "Gets the draft-ready alerts for this client."},
        "budget_hours": {"validators": [NumberRange(min=0, message="Must be 0 or more hours.")],
                         "description": "Monthly retainer pool; leave empty for none."},
        "jira_project_key": {"description": "Only needed with Jira sync, e.g. ACME."},
        "playbook": {"description": 'JSON: {"rules": "...", "lessons": [...], '
                                    '"deliverable_templates": {...}}'},
    }

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        if data.get("name") is not None:
            data["name"] = data["name"].strip()
        if data.get("playbook") is None:
            data["playbook"] = {}
        if data.get("jira_sync_enabled") and not (data.get("jira_project_key") or "").strip():
            raise ValueError("Jira sync needs a Jira project key.")


class ClientContactAdmin(_View, model=ClientContact):
    name = "Client contact"
    icon = "fa-solid fa-address-book"
    unique_message = ("That contact is already registered: each email, domain, phone or "
                      "channel can belong to one client only.")
    column_list = [ClientContact.id, ClientContact.client, ClientContact.channel,
                   ClientContact.identity]
    column_searchable_list = [ClientContact.identity]
    column_sortable_list = [ClientContact.id, ClientContact.identity]
    column_labels = {ClientContact.client: "Client", ClientContact.identity: "Email / domain / id",
                     ClientContact.client_id: "Client id"}
    form_columns = [ClientContact.client, ClientContact.channel, ClientContact.identity]
    form_args = {"client": {"validators": [DataRequired(message="Pick the client.")]},
                 "identity": {"description": 'Email: exact ("jo@acme.com") or whole domain '
                                             '("@acme.com"). WhatsApp: phone. Slack: channel id.'}}

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        identity = (data.get("identity") or "").strip()
        if not identity:
            raise ValueError("Enter the email, domain, phone or channel id.")
        channel = str(_value(data.get("channel")) or "")
        data["identity"] = normalize_identity(channel, identity)
        if channel == Source.GMAIL.value and "@" not in data["identity"]:
            raise ValueError("Email contacts must be an address (jo@acme.com) "
                             "or a domain (@acme.com).")


class MailboxAdmin(_View, model=Mailbox):
    name = "Mailbox"
    name_plural = "Mailboxes"
    icon = "fa-solid fa-inbox"
    unique_message = "That mailbox is already set up."
    column_list = [Mailbox.id, Mailbox.address, Mailbox.client, Mailbox.auth,
                   Mailbox.is_active, Mailbox.last_polled_at, Mailbox.last_error]
    column_searchable_list = [Mailbox.address]
    column_sortable_list = [Mailbox.id, Mailbox.address, Mailbox.last_polled_at]
    column_labels = {Mailbox.client: "Client", Mailbox.auth: "Access", Mailbox.is_active: "Active",
                     Mailbox.last_polled_at: "Last checked", Mailbox.last_error: "Last error",
                     Mailbox.last_ingested_at: "Last new email", Mailbox.token_file: "Token file",
                     Mailbox.client_id: "Client id"}
    form_columns = [Mailbox.address, Mailbox.client, Mailbox.auth, Mailbox.token_file,
                    Mailbox.is_active]
    form_overrides = {"auth": SelectField}
    form_args = {
        "client": {"description": "Set when this mailbox belongs to one client account: "
                                  "every email in it is assigned to that client."},
        "auth": {"choices": [("delegated", "Delegated (service account)"),
                             ("token", "Token file")],
                 "description": "How ATIOS signs in to this mailbox."},
        "token_file": {"description": "Only for Token file access: path to the OAuth token."},
    }

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        address = (data.get("address") or "").strip().lower()
        if "@" not in address:
            raise ValueError("Enter the full mailbox address, e.g. acme@agency.com.")
        data["address"] = address
        if data.get("auth") not in ("delegated", "token"):
            raise ValueError('Access must be "delegated" or "token".')
        if data["auth"] == "token" and not (data.get("token_file") or "").strip():
            raise ValueError("Token file access needs the token file path.")


class TeamMemberAdmin(_View, model=TeamMember):
    name = "Team member"
    icon = "fa-solid fa-user-group"
    unique_message = "Someone with that email is already on the team."
    can_delete = False  # deactivate instead: tasks reference members
    column_list = [TeamMember.id, TeamMember.name, TeamMember.email, TeamMember.role,
                   TeamMember.access_level, TeamMember.weekly_capacity_hours,
                   TeamMember.slack_user_id, TeamMember.is_active]
    column_searchable_list = [TeamMember.name, TeamMember.email]
    column_sortable_list = [TeamMember.id, TeamMember.name, TeamMember.email, TeamMember.role,
                            TeamMember.access_level]
    column_default_sort = (TeamMember.name, False)
    column_labels = {TeamMember.access_level: "Workspace", TeamMember.slack_user_id: "Slack id",
                     TeamMember.weekly_capacity_hours: "Hours / week",
                     TeamMember.is_active: "Active"}
    form_args = {
        "email": {"description": "Their Google Workspace email; used to sign in."},
        "access_level": {"description": "member = specialist, am = assistant manager, "
                                        "ops = ops lead (read-only), admin = everything."},
        "weekly_capacity_hours": {
            "validators": [NumberRange(min=0, max=168,
                                       message="Must be 0 or more (and at most 168).")]},
        "is_active": {"description": "Untick when someone leaves: they can't sign in and get "
                                     "no new work, but their history stays."},
    }

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        email = (data.get("email") or "").strip().lower()
        if "@" not in email:
            raise ValueError("Enter a valid email address.")
        data["email"] = email
        if data.get("name") is not None:
            data["name"] = data["name"].strip()
            if not data["name"]:
                raise ValueError("Enter a name.")
        if not is_created and model.id == request.session.get(SESSION_KEY):
            if (_value(data.get("access_level")) != AccessLevel.ADMIN.value
                    or not data.get("is_active")):
                raise ValueError("You can't remove your own admin access or deactivate your own "
                                 "account. Ask another admin to do it.")


class _ReadOnly(_View):
    can_create = False
    can_edit = False
    can_delete = False
    can_export = True


class RequestAdmin(_ReadOnly, model=WorkRequest):
    name = "Request"
    icon = "fa-solid fa-envelope-open-text"
    column_list = [WorkRequest.id, WorkRequest.summary, WorkRequest.client, WorkRequest.source,
                   WorkRequest.status, WorkRequest.priority, WorkRequest.created_at]
    column_searchable_list = [WorkRequest.summary]
    column_sortable_list = [WorkRequest.id, WorkRequest.status, WorkRequest.created_at]
    column_default_sort = (WorkRequest.id, True)
    column_labels = {WorkRequest.client: "Client", WorkRequest.created_at: "Received"}
    column_formatters = {WorkRequest.summary: lambda m, a: (m.summary or "")[:80]}


class TaskAdmin(_ReadOnly, model=Task):
    icon = "fa-solid fa-list-check"
    column_list = [Task.id, Task.title, Task.request_id, Task.role, Task.assignee,
                   Task.status, Task.due_date, Task.remaining_parents]
    column_searchable_list = [Task.title]
    column_sortable_list = [Task.id, Task.title, Task.status, Task.due_date]
    column_default_sort = (Task.id, True)
    column_labels = {Task.request_id: "Request", Task.assignee: "Assignee", Task.due_date: "Due",
                     Task.remaining_parents: "Waiting on"}


class TaskEdgeAdmin(_ReadOnly, model=TaskEdge):
    name = "Task dependency"
    name_plural = "Task dependencies"
    icon = "fa-solid fa-diagram-project"
    column_list = [TaskEdge.parent_id, TaskEdge.child_id]
    column_labels = {TaskEdge.parent_id: "Task first (id)", TaskEdge.child_id: "Then task (id)"}


class OutboxAdmin(_ReadOnly, model=OutboxEvent):
    name = "Outbox event"
    icon = "fa-solid fa-paper-plane"
    column_list = [OutboxEvent.id, OutboxEvent.event_type, OutboxEvent.status,
                   OutboxEvent.attempts, OutboxEvent.last_error, OutboxEvent.created_at]
    column_sortable_list = [OutboxEvent.id, OutboxEvent.status, OutboxEvent.created_at]
    column_default_sort = (OutboxEvent.id, True)
    column_labels = {OutboxEvent.event_type: "Event", OutboxEvent.last_error: "Last error",
                     OutboxEvent.created_at: "Created"}


def mount_admin(app: Any, engine: Engine, factory: sessionmaker[Session], secret_key: str) -> Admin:
    # SQLAdmin's own username/password screens can never succeed here: send people to ATIOS
    # sign-in / sign-out instead. Registered before the mount so they win.
    app.add_route("/admin/login", lambda r: RedirectResponse("/login", status_code=302))
    app.add_route("/admin/logout", lambda r: RedirectResponse("/auth/logout", status_code=302))
    admin = Admin(app, engine, title="ATIOS setup", base_url="/admin",
                  templates_dir=str(TEMPLATES),
                  authentication_backend=AdminAuth(secret_key, factory))
    for view in (ClientAdmin, ClientContactAdmin, MailboxAdmin, TeamMemberAdmin, RequestAdmin,
                 TaskAdmin, TaskEdgeAdmin, OutboxAdmin):
        admin.add_view(view)
    return admin
