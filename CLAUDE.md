# ATIOS: Automated Task Intake & Orchestration System

Turns client requests (email first) into AM-approved task dependency graphs, then auto-unblocks
tasks as work completes. Spec: docs/PRD.pdf. Decisions, scope and known PRD defects:
docs/DECISIONS.md (read it before changing architecture).

## Stack
Python 3.12 (uv), FastAPI, SQLAlchemy 2 (sync) + psycopg 3, Postgres 16, Alembic, Redis.
Later: Jinja + HTMX UI, SQLAdmin for setup data, Slack Bolt, S3, LLM via Bifrost gateway.

## Commands
- Start infra: `docker compose up -d --wait`
- Migrate: `uv run alembic upgrade head`
- Tests (need compose Postgres): `uv run pytest`
- Lint: `uv run ruff check .`
- Re-export frozen contract after changing app/contracts.py: `uv run python -m app.contracts`
- Web app: `uv run uvicorn app.main:app --reload --port 8100` (8000 is used by another project) (admin at /admin, dev login at
  /auth/dev-login?email=... when DEV_LOGIN=true)
- Outbox worker (Slack): `uv run python -m app.worker`
- Gmail poller: `uv run python -m app.gmail`
- LLM decomposition worker: `uv run python -m app.decompose`
- Demo data (no credentials needed): `uv run python -m scripts.seed_demo --reset`, then open
  `/login` and pick a person (AM, specialist, ops lead, admin each get their own workspace)
- UI: `app/static/atios.css` design system (light/dark tokens) + `app/static/atios.js`
  (Ctrl+K search, toasts, bell, board drag-drop; no JS framework) + `app/ui.py` (workspace
  per role, nav, helpers). Each page template imports `icon` from `_icons.html` itself;
  charts are inline SVG macros in `_charts.html`.
- `app/web_pages.py` search, notifications, manual intake, tasks list/board/CSV, task edits,
  calendar, clients, team, time reports. Visibility: `task_scope` / `client_scope` (specialist
  = own work, AM = own clients + own tasks, ops/admin = all; ops read-only). Keep search,
  lists and CSV exports on those helpers.
- `app/notifications.py` in-app bell; outbox events that alert a person also write a row
  (`outbox.enqueue` → `notifications.from_event`). `app/task_edits.py` details/assignee edits
  (never status) + @mentions. `app/reports.py` hours from time entries + Jira worklogs.
- POST handlers call `web.flash(request, text)` for the toast on the next page.

## Layout
- `app/state_machine.py` task lifecycle (only status writer) · `app/contracts.py` frozen payload
- `app/outbox.py` enqueue · `app/worker.py` delivery · `app/notify.py` Slack behind an interface
- `app/intake.py` ingest + client matching · `app/gmail.py` Gmail parsing/poller/client
- `app/auth.py` Google sign-in (domain + roster) · `app/admin.py` SQLAdmin (setup data only)
- `app/decompose.py` LLM -> validated draft · `app/web.py` + `app/templates/` screens
  (URLs /tasks/{id} and /requests/{id} are linked from Slack: keep them stable)
- Permissions: request actions = client's AM or admin; task actions = assignee, client's AM
  or admin. Every POST checks the session CSRF token.
- `app/audit.py` audit trail (pass `actor=` to every state_machine call: member:<id> | system:<x>)
- `app/storage.py` attachments (local / S3) · `app/metrics.py` ops dashboard + pilot metric
- `app/webhooks.py` signed inbound webhooks + Slack interactivity · `app/jira.py` ·
  `app/fireflies.py` · `app/whatsapp.py` · `app/privacy.py` (redaction + retention)
- Worker side effects: Slack messages are rendered in `worker.render`; anything else is a
  handler in `worker._handlers`. A new EventType needs one of the two, plus a test.
- `app/throttle.py` per-API rate limits + 429 retry (wrap new outbound HTTP calls in it)
- `app/playbooks.py` lessons + playbook review reminders · `app/integrations.py` /settings status
- Alerts: `notify_backend` slack (DMs) or teams (channel); resolve recipients via
  `worker._destination`, never read `slack_user_id` directly.
- Every LLM call should be recorded in `llm_calls` (decomposer sets `last_call`).
- Deploy: Dockerfile + docker-compose.prod.yml + docs/DEPLOY.md
- External services are behind Protocols with fakes in tests (Notifier, GmailClient).

## Rules (non-negotiable)
- `app/state_machine.py::transition_status` is the ONLY code that writes `tasks.status`.
  It row-locks, checks ALLOWED_TRANSITIONS, and writes outbox events in the same transaction.
- Unblocking uses the `tasks.remaining_parents` counter, changed only while the child row is
  locked (`SELECT ... FOR UPDATE`, children locked in ascending id order to avoid deadlocks).
  Edges live in `task_edges`. Never compute "all parents done" by reading sibling rows.
- Reopen (Done -> In Progress) must re-increment children and re-block Ready children.
  A task is never Ready while `remaining_parents > 0` (enforced by a DB CHECK too).
- AM edits to a staged draft (add/remove tasks or dependencies) must go through state_machine
  functions that recompute `remaining_parents` and re-run `find_cycle` on the stored edges.
  Never edit draft tasks/edges directly from a route.
- Alembic autogenerate misses CHECK constraints: write those migrations by hand.
- Side effects (Slack, Jira, email) go through the `outbox` table. Never call external APIs inside
  a status transaction.
- The LLM picks role + deliverable template only; code assigns the person from roster/capacity.
- LLM output is validated: Pydantic schema, roster enum built per request, cycle check, dangling
  temp_id check. 3 retries, then the exception queue.
- Every inbound event has an idempotency key: UNIQUE (source, external_id) on `requests`.
- `app/contracts.py` (DispatchPayload) is the frozen contract between intake and engine.
  Changing it requires agreement from both developers.
- Postgres only. No SQLite in tests: locking behavior must be real.
- Admin panel: requests, tasks, edges and outbox stay read-only (state machine bypass).
- Login requires Google `hd` == workspace domain, verified email, AND an active roster row.
- Only permissively licensed deps (MIT/BSD/Apache). No secrets in the repo.
