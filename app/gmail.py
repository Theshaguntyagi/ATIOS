"""Gmail label poller. Run with `uv run python -m app.gmail`.

An AM applies the label ATIOS/Process to a client email. Every POLL interval we:
  1. list messages carrying that label,
  2. fetch + ingest each one (own transaction, idempotent on message id),
  3. only AFTER commit, swap the label to ATIOS/Processed.
If step 3 fails, the next poll re-ingests nothing (dedup) and retries the label swap.
"""

import base64
import html
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy.orm import Session, sessionmaker

from app.enums import Source
from app.intake import Attachment, InboundMessage, ingest_message
from app.throttle import throttle

log = logging.getLogger("atios.gmail")

PROCESS_LABEL = "ATIOS/Process"
PROCESSED_LABEL = "ATIOS/Processed"
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


class GmailClient(Protocol):
    def list_to_process(self) -> list[str]: ...
    def get_message(self, message_id: str) -> InboundMessage: ...
    def mark_processed(self, message_id: str) -> None: ...


# ---------------------------------------------------------------- parsing (pure)


def parse_gmail_message(data: dict[str, Any]) -> InboundMessage:
    """Gmail API `users.messages.get(format=full)` JSON -> InboundMessage."""
    payload = data.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    plain: list[str] = []
    rich: list[str] = []
    attachments: list[Attachment] = []

    def walk(part: dict[str, Any]) -> None:
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        if part.get("filename"):
            attachments.append(Attachment(part["filename"], mime, int(body.get("size", 0))))
        elif mime == "text/plain" and body.get("data"):
            plain.append(_b64(body["data"]))
        elif mime == "text/html" and body.get("data"):
            rich.append(_html_to_text(_b64(body["data"])))
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    received = None
    if data.get("internalDate"):
        received = datetime.fromtimestamp(int(data["internalDate"]) / 1000, tz=UTC)
    return InboundMessage(
        source=Source.GMAIL,
        external_id=data["id"],
        thread_id=data.get("threadId"),
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        body_text="\n".join(plain) if plain else "\n".join(rich),
        received_at=received,
        attachments=attachments,
    )


def _b64(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", "", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", markup)
    return html.unescape(re.sub(r"<[^>]+>", "", markup)).strip()


# ---------------------------------------------------------------- polling


@dataclass
class PollStats:
    seen: int = 0
    ingested: int = 0
    duplicates: int = 0
    errors: int = 0


def poll_once(factory: sessionmaker[Session], gmail: GmailClient) -> PollStats:
    stats = PollStats()
    for message_id in gmail.list_to_process():
        stats.seen += 1
        try:
            msg = gmail.get_message(message_id)
            with factory.begin() as session:
                request_id = ingest_message(session, msg)
        except Exception:
            stats.errors += 1
            log.exception("failed to ingest gmail message %s", message_id)
            continue  # label untouched -> retried next poll
        if request_id is None:
            stats.duplicates += 1
        else:
            stats.ingested += 1
            log.info("gmail %s -> request %s", message_id, request_id)
        try:
            gmail.mark_processed(message_id)
        except Exception:
            log.exception("label swap failed for %s; will retry next poll", message_id)
    return stats


# ---------------------------------------------------------------- real client


class GmailApiClient:
    """Thin wrapper over the Gmail API for one mailbox."""

    def __init__(self, credentials: Any) -> None:
        from googleapiclient.discovery import build

        self._svc = build("gmail", "v1", credentials=credentials, cache_discovery=False)
        self._labels = self._ensure_labels()

    @classmethod
    def from_service_account(cls, key_file: str, mailbox: str) -> "GmailApiClient":
        """Domain-wide delegation: needs a Workspace super-admin to authorize the scope."""
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_file(key_file, scopes=SCOPES)
        return cls(creds.with_subject(mailbox))

    @classmethod
    def from_authorized_user(cls, token_file: str) -> "GmailApiClient":
        """OAuth refresh token for one mailbox (e.g. a shared intake inbox)."""
        from google.oauth2.credentials import Credentials

        return cls(Credentials.from_authorized_user_file(token_file, SCOPES))

    def _ensure_labels(self) -> dict[str, str]:
        users = self._svc.users()
        existing = {
            lb["name"]: lb["id"] for lb in users.labels().list(userId="me").execute(num_retries=3)["labels"]
        }
        for name in (PROCESS_LABEL, PROCESSED_LABEL):
            if name not in existing:
                created = users.labels().create(userId="me", body={"name": name}).execute(num_retries=3)
                existing[name] = created["id"]
        return existing

    def list_to_process(self) -> list[str]:
        ids: list[str] = []
        req = self._svc.users().messages().list(
            userId="me", labelIds=[self._labels[PROCESS_LABEL]], maxResults=100
        )
        while req is not None:
            throttle("gmail").acquire()
            resp = req.execute(num_retries=3)
            ids += [m["id"] for m in resp.get("messages", [])]
            req = self._svc.users().messages().list_next(req, resp)
        return ids

    def get_message(self, message_id: str) -> InboundMessage:
        throttle("gmail").acquire()
        data = (
            self._svc.users().messages().get(userId="me", id=message_id, format="full").execute(num_retries=3)
        )
        return parse_gmail_message(data)

    def mark_processed(self, message_id: str) -> None:
        throttle("gmail").acquire()
        self._svc.users().messages().modify(
            userId="me",
            id=message_id,
            body={
                "addLabelIds": [self._labels[PROCESSED_LABEL]],
                "removeLabelIds": [self._labels[PROCESS_LABEL]],
            },
        ).execute(num_retries=3)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from app.config import get_settings
    from app.db import SessionLocal

    s = get_settings()
    if s.gmail_service_account_file and s.gmail_mailbox:
        gmail = GmailApiClient.from_service_account(s.gmail_service_account_file, s.gmail_mailbox)
    elif s.gmail_token_file:
        gmail = GmailApiClient.from_authorized_user(s.gmail_token_file)
    else:
        raise SystemExit("Set GMAIL_TOKEN_FILE, or GMAIL_SERVICE_ACCOUNT_FILE + GMAIL_MAILBOX")
    while True:
        try:
            stats = poll_once(SessionLocal, gmail)
            if stats.seen:
                log.info("poll: %s", stats)
        except Exception:
            log.exception("gmail poll failed")
        time.sleep(s.gmail_poll_seconds)


if __name__ == "__main__":
    main()
