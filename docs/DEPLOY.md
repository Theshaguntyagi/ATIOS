# Deploying ATIOS (single server)

One Linux VM (e.g. EC2 t3.medium, Ubuntu) with Docker. Caddy terminates TLS automatically.

## 1. Server
1. Point a DNS A record (e.g. `atios.yourcompany.com`) at the server. Open ports 80 and 443.
2. Install Docker + compose plugin. Clone the repo.
3. `cp .env.prod.example .env.prod` and fill it in (see "Credentials" below).
4. If using Gmail with a token file: put it in `./secrets/` (mounted read-only).

## 2. Start
```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
# add optional processes once configured:
docker compose -f docker-compose.prod.yml --env-file .env.prod --profile gmail --profile ai up -d
```
`migrate` runs `alembic upgrade head` before `web` and the workers start.

## 3. Load your team, accounts and mailboxes
Ops fills in `docs/ATIOS_setup_template.xlsx` (Team, Accounts, Mailboxes, Contacts,
Deliverables). Check it, then load it:
```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod exec web \
  python -m scripts.setup_import /app/secrets/setup.xlsx            # check only
docker compose -f docker-compose.prod.yml --env-file .env.prod exec web \
  python -m scripts.setup_import /app/secrets/setup.xlsx --apply
```
**One mailbox per client account:** list each mailbox with its client on the Mailboxes tab;
every email in it is assigned to that account. With many mailboxes, use `auth=delegated`
(one service account with domain-wide delegation for `gmail.modify`, granted once by the
Workspace super-admin) instead of a token file per mailbox. The poller reads all active
mailboxes each minute; per-mailbox status and errors are on `/settings`.

## 3b. First admin (only if not loaded from the sheet)
```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod exec web python -c "
from app.db import SessionLocal; from app.models import TeamMember; from app.enums import Role, AccessLevel
with SessionLocal.begin() as s: s.add(TeamMember(email='you@yourcompany.com', name='You',
    role=Role.ACCOUNT_MANAGER, access_level=AccessLevel.ADMIN))"
```
Sign in with Google, then add clients, contacts and the team at `/admin`.

## 4. Register webhooks / callbacks (all on BASE_URL)
| Service | URL | Secret |
|---|---|---|
| Google OAuth redirect | `/auth/callback` | — |
| Slack interactivity request URL (also add a **message shortcut** with callback ID `send_to_atios`, name "Send to ATIOS") | `/slack/interactions` | SLACK_SIGNING_SECRET |
| Jira webhook (issue updated/created, worklog created/updated/deleted). Register via the REST API with a secret so it's signed. | `/webhooks/jira` | JIRA_WEBHOOK_SECRET |
| Fireflies webhook (V2, `meeting.transcribed`) | `/webhooks/fireflies` | FIREFLIES_WEBHOOK_SECRET |
| Twilio WhatsApp "when a message comes in" | `/webhooks/twilio` | TWILIO_AUTH_TOKEN |
| Otter.ai: Zapier zap "New recording" → Webhooks POST (JSON), header `X-ATIOS-Token` | `/webhooks/otter` | OTTER_WEBHOOK_SECRET |
| Gmail push: Pub/Sub **authenticated push** subscription on GMAIL_PUBSUB_TOPIC (the Gmail poller registers and renews the watch itself) | `/webhooks/gmail` | GMAIL_PUSH_SERVICE_ACCOUNT |

Slack: the draft alert has **Approve & dispatch**, **Edit in Slack** (a modal to change task
titles, roles, hours and assignees, remove tasks, and approve) and **Review first**. The modal
needs SLACK_BOT_TOKEN and interactivity; drafts over 15 tasks link to the web page instead.

Teams direct messages (`NOTIFY_BACKEND=teams_dm`): register an Entra app (delegated
`Chat.Create`, `ChatMessage.Send`, `User.ReadBasic.All`, admin consent, "Allow public client
flows" on), put its tenant/client/secret in `.env`, then run `uv run python -m scripts.ms_token`
and sign in as the sending account (e.g. `atios@yourcompany.com`). People are messaged by their
roster email. TEAMS_WEBHOOK_URL is the triage channel.

After setting up, open `/settings` as an admin: it shows which integrations are configured,
the exact URLs above for your domain, last activity and last error, and can send you a test
alert. Map Slack channels to clients in `/admin` (contact channel `slack`, identity = channel
ID) so "Send to ATIOS" requests are matched automatically.

## 5. Operations
- Logs: `docker compose -f docker-compose.prod.yml logs -f web worker`
- Backups: `docker compose ... exec postgres pg_dump -U atios atios | gzip > atios-$(date +%F).sql.gz` (daily cron, copy off-box).
- Upgrade: `git pull && docker compose ... up -d --build` (migrations run automatically).
- Retention: the worker purges bodies of closed requests older than RETENTION_DAYS hourly.
- Size: tested with 220 people, 1,500 requests and ~4,900 tasks on 2 web workers: 203 people
  browsing at ~10 pages/s gave p50 19 ms / p95 73 ms, no errors. Reproduce with
  `DATABASE_URL=.../atios_scale uv run python -m scripts.seed_scale` (refuses any database
  not named *scale*). Keep web workers × (DB_POOL_SIZE + DB_MAX_OVERFLOW) under Postgres
  `max_connections`; each background worker holds 2 connections (one is its LISTEN wake-up).
- Speed: new requests and outbox events wake the AI and alert workers instantly (Postgres
  LISTEN/NOTIFY); polling stays on as a fallback. `/ops` shows request → AM alert time
  against the 10-second target.

## Credentials checklist
- Google OAuth client (Web app, consent screen *Internal*), Workspace domain
- Slack app: bot token with scopes `chat:write`, `chat:write.public` and `commands` (needed for the "Send to ATIOS" message shortcut; reinstall the app after adding it), signing secret, interactivity on
- LLM gateway (Bifrost): base URL, model, key; transcription model name if not `whisper-1`
- Gmail: token file for the intake mailbox, or service account + delegation
- Jira: site URL, bot user email, API token; webhook secret; per-client project keys in /admin
- Fireflies: API key + webhook secret
- Otter.ai: a Zapier account (Otter has no public webhook API) + OTTER_WEBHOOK_SECRET
- Gmail push (optional): GCP Pub/Sub topic + push subscription + its service account
- Teams DMs (optional): Entra app + sending account (see above)
- Twilio: account SID + auth token, WhatsApp sender
- S3 bucket (optional) + IAM role with s3:GetObject/PutObject on it
