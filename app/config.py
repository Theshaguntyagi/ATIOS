from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://atios:atios@localhost:5433/atios"
    test_database_url: str = "postgresql+psycopg://atios:atios@localhost:5433/atios_test"
    # Per process. 2 web workers x (15 + 15) = 60, leaving room under max_connections=100
    # for the outbox, Gmail and decomposition workers (2 connections each).
    db_pool_size: int = 15
    db_max_overflow: int = 15
    redis_url: str = "redis://localhost:6379/0"

    # "dev" or "prod". In prod, SECRET_KEY is required and dev login is impossible.
    env: str = "dev"
    secret_key: str = ""
    # Local-only shortcut: /auth/dev-login?email=... Off unless explicitly enabled.
    dev_login: bool = False

    # Google sign-in. Redirect URI to register: {BASE_URL}/auth/callback
    google_client_id: str = ""
    google_client_secret: str = ""
    google_workspace_domain: str = ""  # e.g. envigo.co.in; tokens from other domains rejected

    # Attachments: S3 when S3_BUCKET is set (AWS creds from the environment), else local disk.
    s3_bucket: str = ""
    upload_dir: str = ".data/uploads"
    max_upload_mb: int = 25

    # Public URL of the app, used in links inside Slack messages.
    base_url: str = "http://localhost:8100"

    # Where alerts go: "slack" (DMs, needs SLACK_BOT_TOKEN) or "teams" (one channel via an
    # incoming-webhook/Workflows URL; alerts name the person they're for — webhooks can't DM).
    # "teams_dm": 1:1 Teams chats through Microsoft Graph, sent as a dedicated M365 service
    # account (MS_* below); alerts without a person still use TEAMS_WEBHOOK_URL (a channel).
    notify_backend: str = "slack"
    teams_webhook_url: str = ""
    ms_tenant_id: str = ""
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_refresh_token: str = ""  # the service account's, from a one-time admin sign-in

    # Slack. Empty token -> worker refuses to start (use the fake notifier in tests).
    slack_bot_token: str = ""
    # Where alerts go when no person can be resolved (e.g. request from unknown sender).
    slack_triage_channel: str = ""

    # Gmail intake: either an OAuth token file for one mailbox, or a service account with
    # domain-wide delegation impersonating GMAIL_MAILBOX.
    gmail_token_file: str = ""
    gmail_service_account_file: str = ""
    gmail_mailbox: str = ""
    # PRD: AM alert within ~10s of labelling. Without push, polling adds up to this delay.
    gmail_poll_seconds: float = 10.0
    # Gmail push (PRD 2: Pub/Sub). Topic "projects/<p>/topics/<t>" (grant
    # gmail-api-push@system.gserviceaccount.com Publisher on it) and an authenticated push
    # subscription to {BASE_URL}/webhooks/gmail signed as GMAIL_PUSH_SERVICE_ACCOUNT. The
    # poller registers/renews the watch daily; polling stays on as a fallback.
    gmail_pubsub_topic: str = ""
    gmail_push_service_account: str = ""
    gmail_push_audience: str = ""  # default: {BASE_URL}/webhooks/gmail

    # LLM via the Bifrost gateway (OpenAI-compatible /chat/completions).
    llm_base_url: str = ""  # e.g. https://bifrost.internal/v1
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 90.0
    llm_json_mode: bool = True  # send response_format={"type":"json_object"}
    llm_max_attempts: int = 3
    decompose_poll_seconds: float = 5.0

    # Jira Cloud (REST v3, basic auth with an API token). Register a webhook for
    # issue + worklog events at {BASE_URL}/webhooks/jira with this secret.
    jira_site: str = ""  # e.g. https://envigo.atlassian.net
    jira_email: str = ""
    jira_api_token: str = ""
    jira_webhook_secret: str = ""
    # Sprint custom field (Jira Software). customfield_10020 on most Cloud sites; check
    # /rest/api/3/field for "Sprint". A task without its own due date follows its sprint's end.
    jira_sprint_field: str = "customfield_10020"

    # Fireflies (GraphQL API + webhook at {BASE_URL}/webhooks/fireflies)
    fireflies_api_key: str = ""
    fireflies_webhook_secret: str = ""

    # Otter.ai via Zapier -> POST {BASE_URL}/webhooks/otter with header X-ATIOS-Token
    otter_webhook_secret: str = ""

    # Slack interactivity (Approve button): request URL {BASE_URL}/slack/interactions
    slack_signing_secret: str = ""

    # Twilio WhatsApp (webhook {BASE_URL}/webhooks/twilio). Voice notes are transcribed via the
    # LLM gateway's OpenAI-compatible /audio/transcriptions endpoint.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    transcription_model: str = "whisper-1"

    # Outbound API calls per second, per process (2.8). 429s are retried after Retry-After.
    outbound_rps: dict[str, float] = {"jira": 5, "llm": 2, "gmail": 10, "fireflies": 1,
                                      "teams": 4}
    # Optional cost estimate for the ops dashboard (USD per 1,000 tokens); 0 = don't show cost
    llm_cost_per_1k_input: float = 0.0
    llm_cost_per_1k_output: float = 0.0

    # Webhook abuse limit per source (requests per minute, per process)
    webhook_rate_per_minute: int = 120

    # Playbooks are flagged for review after this many days (PRD: bi-weekly refresh)
    playbook_review_days: int = 14

    # Retention: drop email/transcript bodies this many days after a request is closed
    retention_days: int = 180

    outbox_max_attempts: int = 8
    outbox_backoff_base_seconds: int = 30
    outbox_backoff_max_seconds: int = 3600
    outbox_poll_seconds: float = 2.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
