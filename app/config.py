from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://atios:atios@localhost:5433/atios"
    test_database_url: str = "postgresql+psycopg://atios:atios@localhost:5433/atios_test"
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

    # Public URL of the app, used in links inside Slack messages.
    base_url: str = "http://localhost:8000"

    # Slack. Empty token -> worker refuses to start (use the fake notifier in tests).
    slack_bot_token: str = ""
    # Where alerts go when no person can be resolved (e.g. request from unknown sender).
    slack_triage_channel: str = ""

    # Gmail intake: either an OAuth token file for one mailbox, or a service account with
    # domain-wide delegation impersonating GMAIL_MAILBOX.
    gmail_token_file: str = ""
    gmail_service_account_file: str = ""
    gmail_mailbox: str = ""
    gmail_poll_seconds: float = 60.0

    outbox_max_attempts: int = 8
    outbox_backoff_base_seconds: int = 30
    outbox_backoff_max_seconds: int = 3600
    outbox_poll_seconds: float = 2.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
