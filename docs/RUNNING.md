# Running ATIOS and checking it against the PRD

All commands are PowerShell, run from the project folder:
```powershell
cd "$HOME\atios"
```

## 1. Start the database (every time after a restart)
Docker Desktop must be running.
```powershell
docker compose up -d --wait
uv run alembic upgrade head
```

## 2. Try it with demo data (no credentials needed)
```powershell
uv run python -m scripts.seed_demo --reset   # sample team, client, emails, AI draft
uv run uvicorn app.main:app --reload --port 8100   # keep this window open
```
`.env` must contain `DEV_LOGIN=true`. Open **http://localhost:8100/login** and click a person.
Each role lands in its own workspace (own colour, sidebar and home page):

| Person | Workspace | What to try |
|---|---|---|
| Amy Mehta | Assistant manager (blue) | Inbox → **Review** the Diwali draft → edit → **Approve & dispatch**. In flight, Clients & AI lessons |
| Cy Fernandes | Specialist (teal) | My queue → **Start** the newsletter → attach a file, log time → **Mark done** |
| Dee Kapoor | Specialist (teal) | Newsletter design appears in her queue once Cy marks his task done |
| Omar Lal | Ops lead (amber) | Dashboard: team load, budget burn, past-due work, AI draft approval rate |
| Shagun Tyagi | Admin (slate) | Inbox incl. the unknown-sender request (set its client), Integrations, Setup data |

### Walkthrough matching the PRD flows
1. **AM flow (PRD §3):** as Amy, click **Review** on the Diwali draft in the Inbox, change a
   title or hours, click **Approve & dispatch**.
2. **Specialist flow:** as Cy, open the newsletter task → **Start** → attach a file → **Mark done**.
3. **Auto-unblock (PRD §4):** as Dee, the design task has moved from "Coming up" to "Ready".
4. **Exception flow (PRD §6):** as Shagun (Admin), the unknown-sender request asks for a client;
   pick one and the request becomes eligible for the AI.
5. **Ops dashboard (PRD §3, Ops lead):** sign in as Omar.

### Everything else to try
| Where | What |
|---|---|
| **Ctrl+K** (or `/`) anywhere | Search tasks, requests, clients, people and pages; arrow keys + Enter |
| Bell (top bar) | Drafts ready, tasks ready, @mentions, comments, hand-offs; "Mark all read" |
| **+ New request** (AM/Admin) | Add a request that came by phone/meeting; let the AI break it down or do it yourself |
| All tasks → **Board** | Drag cards between columns (illegal moves are refused); filters; **Export CSV** |
| Task page → **Edit details** (AM/Admin) | Reassign (new person is notified), due date, estimate, brief |
| Task comments | Type `@Dee` to notify Dee (Slack/Teams + bell) |
| Calendar | Month view of due dates, overdue in red |
| Clients → a client | Retainer ring, hours per week, open work, requests, who worked on it, contacts, playbook |
| Team → a person | Load vs capacity, hours per day, current work, recent activity |
| Time reports | By person / client / day for any date range, **Export CSV** |
| Moon icon | Dark mode (remembered per browser) |

## 3. Compare with the PRD
```powershell
uv run python -m scripts.prd_check
```
Runs all tests and writes **`docs/PRD_COMPARISON.md`**: every PRD requirement, its status
(Built / Different / Partial / Not built / Process), what ATIOS does, where to see it, and
the tests that prove it. Re-run any time; it fails loudly if a mapped test fails.

## 4. Run the tests only
```powershell
uv run pytest
uv run ruff check .
```

## 5. Background workers (only once credentials are in `.env`)
Each in its own window:
```powershell
uv run python -m app.worker      # Slack/Teams alerts, Jira issues, Fireflies, voice notes
uv run python -m app.gmail       # reads every mailbox for the ATIOS/Process label
uv run python -m app.decompose   # AI breakdown of new requests
```
Check `/settings` (as admin) to see which integrations are connected and their last errors.

## 6. Load real setup data
```powershell
uv run python -m scripts.setup_import path\to\filled.xlsx           # check only
uv run python -m scripts.setup_import path\to\filled.xlsx --apply   # load
```
Template: `docs/ATIOS_setup_template.xlsx`.

## 7. AI quality check on real emails
```powershell
uv run python -m scripts.eval docs\eval\emails docs\eval\playbook.json
```

## 8. Production
See `docs/DEPLOY.md`.

## Troubleshooting
| Symptom | Fix |
|---|---|
| `connection timeout` to localhost:5433 | `docker compose up -d --wait` (Docker stopped, e.g. after sleep) |
| Tests say `atios_test` doesn't exist | `docker compose down -v` then `docker compose up -d --wait` |
| Demo shows nothing to review | `uv run python -m scripts.seed_demo --reset` |
| Dev login returns 404 | Add `DEV_LOGIN=true` to `.env` and restart the app |
