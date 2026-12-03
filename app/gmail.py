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
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.enums import Source
from app.intake import Attachment, InboundMessage, ingest_message
from app.models import Mailbox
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


def poll_once(factory: sessionmaker[Session], gmail: GmailClient,
              mailbox: str | None = None, client_id: int | None = None) -> PollStats:
    """Ingest every labelled message in one mailbox.

    mailbox: when set, it's recorded on the request and prefixes the idempotency key (Gmail
    message ids are only unique within a mailbox). client_id: the mailbox's client account;
    when set it wins over sender matching."""
    stats = PollStats()
    for message_id in gmail.list_to_process():
        stats.seen += 1
        try:
            msg = gmail.get_message(message_id)
            if mailbox:
                msg = replace(msg, external_id=f"{mailbox}:{msg.external_id}")
            with factory.begin() as session:
                kwargs: dict[str, Any] = {"extra": {"mailbox": mailbox}} if mailbox else {}
                if client_id is not None:
                    kwargs["client_id"] = client_id
                request_id = ingest_message(session, msg, **kwargs)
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

    def watch(self, topic: str) -> dict[str, Any]:
        """Push changes to the ATIOS/Process label to Pub/Sub. Expires after 7 days: renew
        daily (users.watch is idempotent per mailbox)."""
        throttle("gmail").acquire()
        return self._svc.users().watch(userId="me", body={
            "topicName": topic, "labelIds": [self._labels[PROCESS_LABEL]],
            "labelFilterBehavior": "INCLUDE"}).execute(num_retries=3)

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


def poll_mailboxes(
    factory: sessionmaker[Session], connect: Callable[[Mailbox], GmailClient],
    cache: dict[str, GmailClient] | None = None, only: set[str] | None = None,
) -> dict[str, PollStats]:
    """Poll every active mailbox in the DB (or just `only`, e.g. the ones a Gmail push named).
    One failing mailbox never stops the others; its error is recorded on the mailbox row
    (shown on /settings)."""
    cache = {} if cache is None else cache
    with factory() as s:
        q = select(Mailbox).where(Mailbox.is_active.is_(True)).order_by(Mailbox.id)
        if only:
            q = q.where(Mailbox.address.in_(sorted(only)))
        boxes = list(s.scalars(q))
    results: dict[str, PollStats] = {}
    for box in boxes:
        error: str | None = None
        stats = PollStats()
        try:
            client = cache.get(box.address)
            if client is None:
                client = cache[box.address] = connect(box)
            stats = poll_once(factory, client, mailbox=box.address, client_id=box.client_id)
            if stats.errors:
                error = f"{stats.errors} message(s) failed; see logs"
        except Exception as exc:
            cache.pop(box.address, None)  # reconnect next time
            error = f"{type(exc).__name__}: {exc}"[:1000]
            log.exception("mailbox %s failed", box.address)
        results[box.address] = stats
        with factory.begin() as s:
            row = s.get(Mailbox, box.id)
            row.last_polled_at = datetime.now(UTC)
            row.last_error = error
            if stats.ingested:
                row.last_ingested_at = row.last_polled_at
    return results


def renew_watches(factory: sessionmaker[Session], connect: Callable[[Mailbox], GmailClient],
                  cache: dict[str, GmailClient], topic: str) -> dict[str, str | None]:
    """(Re)register the Pub/Sub watch on every active mailbox. Returns address -> error."""
    with factory() as s:
        boxes = list(s.scalars(select(Mailbox).where(Mailbox.is_active.is_(True))))
    out: dict[str, str | None] = {}
    for box in boxes:
        try:
            client = cache.get(box.address) or cache.setdefault(box.address, connect(box))
            client.watch(topic)  # type: ignore[attr-defined]
            out[box.address] = None
        except Exception as exc:  # noqa: BLE001 - polling still covers this mailbox
            out[box.address] = f"watch failed: {type(exc).__name__}: {exc}"[:1000]
            log.warning("gmail watch for %s failed: %s", box.address, exc)
    return out


def connector(settings: Any) -> Callable[[Mailbox], GmailClient]:
    def connect(box: Mailbox) -> GmailClient:
        if box.auth == "token":
            if not box.token_file:
                raise RuntimeError("auth=token but no token_file set")
            return GmailApiClient.from_authorized_user(box.token_file)
        if not settings.gmail_service_account_file:
            raise RuntimeError("auth=delegated needs GMAIL_SERVICE_ACCOUNT_FILE")
        return GmailApiClient.from_service_account(settings.gmail_service_account_file,
                                                   box.address)
    return connect


def ensure_env_mailbox(factory: sessionmaker[Session], settings: Any) -> None:
    """Backward compatible single-mailbox setup from env vars (GMAIL_MAILBOX / TOKEN_FILE)."""
    address = (settings.gmail_mailbox or "").strip().lower()
    if not address and settings.gmail_token_file:
        address = "env-token-mailbox"
    if not address:
        return
    with factory.begin() as s:
        if s.scalar(select(Mailbox).where(Mailbox.address == address)) is None:
            s.add(Mailbox(address=address,
                          auth="token" if settings.gmail_token_file else "delegated",
                          token_file=settings.gmail_token_file or None))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from app.config import get_settings
    from app.db import SessionLocal
    from app.wake import GMAIL, Waiter

    s = get_settings()
    ensure_env_mailbox(SessionLocal, s)
    connect, cache = connector(s), {}
    waiter = Waiter(s.database_url, GMAIL)
    last_watch = 0.0
    only: set[str] | None = None  # None = every mailbox (the polling fallback)
    log.info("gmail poller started (push %s)", "on" if s.gmail_pubsub_topic else "off")
    while True:
        try:
            if s.gmail_pubsub_topic and time.monotonic() - last_watch > 24 * 3600:
                renew_watches(SessionLocal, connect, cache, s.gmail_pubsub_topic)
                last_watch = time.monotonic()
            for address, stats in poll_mailboxes(SessionLocal, connect, cache, only).items():
                if stats.seen:
                    log.info("poll %s: %s", address, stats)
        except Exception:
            log.exception("gmail poll failed")
        woken = waiter.wait(s.gmail_poll_seconds)  # a Gmail push wakes us at once
        only = {a for a in woken if a} or None


if __name__ == "__main__":
    main()
