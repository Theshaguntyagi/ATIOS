"""SQLAdmin panel at /admin, admins only.

Only setup data (clients, contacts, team) is editable. Requests, tasks, edges and the outbox
are read-only here: editing status or edges directly would bypass app.state_machine.
"""

from typing import Any

from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.responses import RedirectResponse

from app.auth import SESSION_KEY, is_admin
from app.enums import Source
from app.models import Client, ClientContact, Mailbox, OutboxEvent, Task, TaskEdge, TeamMember
from app.models import Request as WorkRequest
from app.whatsapp import normalize_phone


def normalize_identity(channel: str, identity: str) -> str:
    """Store contacts in the same form inbound senders are matched in."""
    if channel == Source.WHATSAPP.value:
        return normalize_phone(identity)
    if channel == Source.SLACK.value:
        return identity.strip().lstrip("#").lower()  # Slack channel id, e.g. c0123abcd
    return identity.strip().lower()


class AdminAuth(AuthenticationBackend):
    def __init__(self, secret_key: str, factory: sessionmaker[Session]) -> None:
        super().__init__(secret_key=secret_key)
        self._factory = factory

    async def login(self, request: Request) -> bool:
        return False  # sign-in happens through /auth/login

    async def logout(self, request: Request) -> bool:
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> RedirectResponse | bool:
        member_id = request.session.get(SESSION_KEY)
        if member_id is not None:
            with self._factory() as s:
                if is_admin(s.get(TeamMember, member_id)):
                    return True
        return RedirectResponse("/auth/login", status_code=302)


class ClientAdmin(ModelView, model=Client):
    column_list = [Client.id, Client.name, Client.account_manager_id, Client.jira_sync_enabled]
    column_searchable_list = [Client.name]


class ClientContactAdmin(ModelView, model=ClientContact):
    name = "Client contact"
    column_list = [ClientContact.id, ClientContact.client_id, ClientContact.channel,
                   ClientContact.identity]
    column_searchable_list = [ClientContact.identity]
    form_args = {"identity": {"description": 'Exact email ("jo@acme.com") or whole domain ("@acme.com")'}}

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        if data.get("identity"):
            channel = str(getattr(data.get("channel"), "value", data.get("channel")) or "")
            data["identity"] = normalize_identity(channel, data["identity"])


class TeamMemberAdmin(ModelView, model=TeamMember):
    name = "Team member"
    column_list = [TeamMember.id, TeamMember.name, TeamMember.email, TeamMember.role,
                   TeamMember.access_level, TeamMember.slack_user_id, TeamMember.is_active]
    column_searchable_list = [TeamMember.name, TeamMember.email]
    can_delete = False  # deactivate instead: tasks reference members

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        if data.get("email"):
            data["email"] = data["email"].strip().lower()


class MailboxAdmin(ModelView, model=Mailbox):
    name = "Mailbox"
    column_list = [Mailbox.id, Mailbox.address, Mailbox.client_id, Mailbox.auth,
                   Mailbox.is_active, Mailbox.last_polled_at, Mailbox.last_error]
    form_excluded_columns = [Mailbox.last_polled_at, Mailbox.last_ingested_at, Mailbox.last_error]
    form_args = {
        "client_id": {"description": "Set when this mailbox belongs to one client account: "
                                     "every email in it is assigned to that client."},
        "auth": {"description": '"delegated" (service account) or "token" (token_file)'},
    }

    async def on_model_change(self, data: dict[str, Any], model: Any, is_created: bool,
                              request: Request) -> None:
        if data.get("address"):
            data["address"] = data["address"].strip().lower()
        if data.get("auth") not in (None, "delegated", "token"):
            raise ValueError('auth must be "delegated" or "token"')


class _ReadOnly(ModelView):
    can_create = False
    can_edit = False
    can_delete = False
    can_export = True


class RequestAdmin(_ReadOnly, model=WorkRequest):
    name = "Request"
    column_list = [WorkRequest.id, WorkRequest.source, WorkRequest.client_id, WorkRequest.status,
                   WorkRequest.priority, WorkRequest.created_at]
    column_default_sort = (WorkRequest.id, True)


class TaskAdmin(_ReadOnly, model=Task):
    column_list = [Task.id, Task.request_id, Task.title, Task.role, Task.assignee_id,
                   Task.status, Task.remaining_parents]
    column_default_sort = (Task.id, True)


class TaskEdgeAdmin(_ReadOnly, model=TaskEdge):
    name = "Task dependency"
    column_list = [TaskEdge.parent_id, TaskEdge.child_id]


class OutboxAdmin(_ReadOnly, model=OutboxEvent):
    name = "Outbox event"
    column_list = [OutboxEvent.id, OutboxEvent.event_type, OutboxEvent.status,
                   OutboxEvent.attempts, OutboxEvent.last_error, OutboxEvent.created_at]
    column_default_sort = (OutboxEvent.id, True)


def mount_admin(app: Any, engine: Engine, factory: sessionmaker[Session], secret_key: str) -> Admin:
    admin = Admin(app, engine, title="ATIOS admin",
                  authentication_backend=AdminAuth(secret_key, factory))
    for view in (ClientAdmin, ClientContactAdmin, MailboxAdmin, TeamMemberAdmin, RequestAdmin,
                 TaskAdmin,
                 TaskEdgeAdmin, OutboxAdmin):
        admin.add_view(view)
    return admin
