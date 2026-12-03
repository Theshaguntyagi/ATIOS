# ATIOS — Decisions Log

## 1. Build approach
- **Built from scratch.** Plane/OpenProject were evaluated; rejected to keep full IP ownership and
  the option to commercialize. (Plane via API would have been ~2x faster; trade-off accepted.)
- **Postgres, not MongoDB.** The core is a relational dependency graph with multi-row atomic
  updates (status + children + outbox). Flexible data uses JSONB.
- **Python end to end** (FastAPI), replacing the PRD's Fastify/BullMQ/Node gateway.

## 2. Sprint 1 scope (15 days, 2 developers)
In: Gmail label intake (polling), LLM decomposition + graph validation, exception queue, AM
approval screen, state machine + unblock engine, My Tasks, task detail, attachments, Slack DMs,
Jira sync, Fireflies, interactive Slack approval, audit log, comments, eval set.
Deferred to sprint 2: WhatsApp/Whisper, budget burn + ops dashboard, Teams, Gmail Pub/Sub,
prompt feedback/refresh jobs, formal PII policy.

Scope is frozen. New requests go to sprint 2.

## 3. Work split
| Days | Shagun: intake + AI | Prasad: engine + UI + integrations |
|---|---|---|
| 1–2 | Gmail poller, dedup, client matching | Schema, Google login, roles, SQLAdmin |
| 3–5 | LLM decomposition, graph validation, exception queue | State machine, unblock engine, outbox |
| 6–7 | Fireflies ingestion | Approval screen, My Tasks, task detail, attachments |
| 8–9 | Eval on 30 real emails, prompt tuning | Slack DMs + interactive approval modal |
| 10–11 | Jira inbound webhooks | Jira outbound (idempotent), audit log, comments |
| 12–13 | Together: end-to-end test, deploy | |
| 14–15 | Together: onboard 1 AM + 2–3 specialists | |

**Already built on day 0–1 (don't duplicate):** schema, state machine, outbox + Slack worker,
Gmail intake, Google login + roles, SQLAdmin, LLM decomposition, approval screen, My Tasks,
task detail, exception queue + triage.

**Also built (day 1):** audit log, comments, attachments, time logging, Jira sync, Fireflies,
WhatsApp + voice notes, Slack Approve button, webhook security, ops dashboard, budget burn,
pilot edit-rate metric, PII redaction + retention, eval script, Docker deployment.
All external integrations are tested against fakes only until real credentials exist.
**Day 2:** hour-based assignment vs capacity, reusable task-chain templates, AI token/cost
tracking, outbound throttling, Slack "Send to ATIOS" intake (Zoom via Fireflies), AI-quality
page + per-client lessons fed into prompts, playbook review reminders, integrations settings
page, Teams channel alerts.
**Settings page is read-only for secrets by design:** they stay in the server environment.
**Teams** is supported as a single channel (incoming webhook can't DM); Slack remains default.

**Original remaining split (now mostly done; use for verification with real credentials):**
| Shagun | Prasad |
|---|---|
| Eval on 30 real emails, prompt tuning, Fireflies | Jira outbound (idempotent) + inbound webhooks with worklog deltas |
| Attachments (S3 behind a storage interface) | Interactive Slack approval modal, audit log, comments |
| Together: deploy (EC2 + Docker Compose), pilot onboarding | |

## 4. Frozen contract
`app/contracts.py::DispatchPayload` is the validated task graph handed from intake/AI to the
engine. JSON schema: `docs/dispatch_payload.schema.json`. Changes need both developers' sign-off.

## 5. PRD defects (fixed in this design)
1. **Unblock race:** two parents finishing concurrently can both see the other as not Done, so
   the child stays Blocked. Fix: atomic `remaining_parents` counter.
2. **Worklog double-count:** `worklog_updated` re-adds full time spent; deletes are ignored.
   Fix: store hours per Jira worklog ID, apply deltas, handle deletes.
3. **Reopen not handled:** Done -> reopened leaves downstream tasks unblocked. Fix: re-increment,
   re-block Ready children, alert in-progress children.
4. **Non-idempotent Jira creation:** retries create duplicates. Fix: idempotency key + lookup.
5. **LLM-invented assignees:** free-string email. Fix: roster enum; code assigns people.
6. **No graph validation:** cycles, dangling temp_ids. Fix: topological check before staging.
7. **Approval rule contradiction:** "AM approves all" vs ">3 tasks or >20h". Decision: always
   approve in v1.
8. **LLM-estimated hours:** feed budget/SLA. Fix: estimates from templates/history.
9. **Outdated models** (Claude 3.5 Sonnet / GPT-4o). Fix: route through Bifrost, current models.
10. **Airtable option:** dropped; Postgres only.
11. **Fireflies webhook sends meeting ID, not transcript** (verify): follow-up fetch needed.
    WhatsApp groups can't be ingested via Business API: AM-forward flow only.
12. **Client data to LLM:** strip unneeded PII, log IDs only, check client DPAs.
13. **Status enum missing "In Review"** in PRD code. Fixed: included.

## 6. Delivery and runtime decisions
- **Outbox is at-least-once.** One event per transaction, claimed with `FOR UPDATE SKIP LOCKED`.
  A crash after Slack accepts a message but before commit resends it. Acceptable for alerts.
- Failures retry with exponential backoff (30s doubling, capped at 1h), dead-lettered as
  `failed` after 8 attempts. Undeliverable by design (no recipient, no Slack ID) -> `skipped`.
- Recipients are resolved at send time: assignee -> client's AM -> triage channel.
- No Redis queue for the pilot: the worker polls Postgres (`python -m app.worker`).
- **LLM:** never sees or picks people (code assigns least-loaded member per role). The client
  email is untrusted data in a delimited user message; no tools. Up to 3 attempts with the
  validation error fed back; then FAILED + AM alert. Temporary gateway errors (timeouts,
  408/425/429/5xx) leave it RECEIVED for retry; permanent ones (other 4xx), empty/null replies
  after retries, and unexpected errors FAIL the request, so one bad email can't block the queue.
  The sender address is not sent to the LLM; the body still is (signatures may contain names).
- **AM draft edits** replace the whole draft graph via `replace_draft` (revalidated contract).
- **UI:** server-rendered Jinja forms, no JS build. Session CSRF token on every POST.
- **Jira is one-way for status** (Jira -> ATIOS); ATIOS only creates issues. Jira jumps are
  applied by walking legal transitions (`system_transition`); a status ATIOS can't reach
  (task still Blocked) is audited and alerted to the AM, never forced.
- Once a task has a Jira key, its status can only change in Jira (ATIOS buttons are hidden and
  the route returns 409). Known gap: between "task Ready" and "issue linked" (seconds, while the
  outbox creates the issue) an ATIOS click is still accepted.
- Unverified until real credentials: Jira `/search/jql` (and its index delay, which could let a
  retry create a duplicate), Fireflies V2 payload and GraphQL fields, gateway
  `/audio/transcriptions`.
- **Worklogs** are stored per Jira worklog id (update = replace, delete = remove), fixing the
  PRD double-count. Budget burn = Jira worklogs + hours logged on non-Jira tasks in ATIOS.
- **Webhooks** verify raw-body signatures; unconfigured endpoints return 503; deliveries are
  de-duplicated by id. Rate limit is per process (fine for one server).
- **Attachments** are only served through an authorized route as downloads (nosniff, sandbox).
- Dependency licenses: Authlib (BSD), SQLAdmin (BSD), itsdangerous (BSD), slack_sdk (MIT),
  google-api-python-client / google-auth (Apache-2.0), FastAPI (MIT), SQLAlchemy (MIT),
  psycopg (LGPL-3.0, used unmodified as a library), Alembic (MIT), Pydantic (MIT).

## 7. Pilot success metric
At least 60% of drafts approved with zero or minor edits; AM minutes per request measured
before vs after.

## 8. Remaining PRD items (Dec 2026)
- AM = **assistant manager** in this organisation (the PRD says account manager).
- Jira sprint dates: a task follows its issue's due date, else the end of its latest open
  sprint. A later date shifts every not-done downstream task by the same number of days
  (`app/schedule.py`, rows locked in id order, audited) and alerts the AM and assignees.
  An earlier date never pulls downstream work in.
- Otter.ai has no public webhook API: transcripts arrive through a Zapier zap to
  `/webhooks/otter` (shared-token header), matched to a client by attendee emails.
- Teams direct messages need delegated Graph permissions (application permissions can't
  create chats), so ATIOS sends as one service account via a refresh token.
- 10-second alert: Gmail push (Pub/Sub) wakes the poller, and Postgres LISTEN/NOTIFY wakes
  the AI and outbox workers on commit; polling remains the fallback. The AI call itself is
  the remaining latency; `/ops` reports p50/p90 and % within 10 s.
- Slack staging modal edits titles, roles, hours, assignees, removals and approval.
  Dependencies are edited on the web page (Slack modals have no graph editor); removing a
  task reconnects its dependents to its parents. Same `replace_draft` path and permissions
  as the web.
- **Not built: WhatsApp groups.** Neither the WhatsApp Business Platform (Cloud API) nor
  Twilio can join or read group chats; only 1:1 business conversations. Clients who use
  groups should message the agency's WhatsApp number directly (already supported).
- Scale: checked with 220 people / ~4,900 tasks (`scripts/seed_scale.py`). List pages
  aggregate in SQL and cap rendered rows; DB pool is configurable.
