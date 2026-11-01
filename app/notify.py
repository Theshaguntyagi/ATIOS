"""Outbound messaging behind a tiny interface, so the worker is testable without Slack."""

from dataclasses import dataclass, field
from typing import Any, Protocol


class Notifier(Protocol):
    def send(self, destination: str, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        """destination: a Slack user ID (opens a DM) or channel ID. Raise on failure."""


class SlackNotifier:
    """Needs bot scopes: chat:write (DM by user ID), plus chat:write.public for the triage
    channel if the bot isn't a member of it."""

    def __init__(self, token: str) -> None:
        from slack_sdk import WebClient

        self._client = WebClient(token=token)

    def send(self, destination: str, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        # Raises slack_sdk.errors.SlackApiError on non-ok responses. `text` is the fallback
        # shown in notifications when blocks are present.
        self._client.chat_postMessage(channel=destination, text=text, blocks=blocks)


TEAMS_PREFIX = "teams:"  # destination form used in teams mode: "teams:<person name>" | "teams:"


class TeamsWebhookNotifier:
    """Posts to one Microsoft Teams channel via an incoming webhook / Workflows URL."""

    def __init__(self, webhook_url: str) -> None:
        import httpx2

        if not webhook_url.startswith("https://"):
            raise ValueError("TEAMS_WEBHOOK_URL must be https")
        self._url = webhook_url
        self._http = httpx2.Client(timeout=15)

    def send(self, destination: str, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        who = destination.removeprefix(TEAMS_PREFIX)
        body = f"**For {who}:** {text}" if who else text
        card = {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"type": "AdaptiveCard", "version": "1.4",
                        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "body": [{"type": "TextBlock", "text": body, "wrap": True}]},
        }]}
        resp = self._http.post(self._url, json=card)
        resp.raise_for_status()


@dataclass
class FakeNotifier:
    sent: list[tuple[str, str]] = field(default_factory=list)
    blocks: list[list[dict[str, Any]] | None] = field(default_factory=list)
    fail_with: Exception | None = None

    def send(self, destination: str, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append((destination, text))
        self.blocks.append(blocks)
