"""Outbound messaging behind a tiny interface, so the worker is testable without Slack."""

from dataclasses import dataclass, field
from typing import Protocol


class Notifier(Protocol):
    def send(self, destination: str, text: str) -> None:
        """destination: a Slack user ID (opens a DM) or channel ID. Raise on failure."""


class SlackNotifier:
    """Needs bot scopes: chat:write (DM by user ID), plus chat:write.public for the triage
    channel if the bot isn't a member of it."""

    def __init__(self, token: str) -> None:
        from slack_sdk import WebClient

        self._client = WebClient(token=token)

    def send(self, destination: str, text: str) -> None:
        # Raises slack_sdk.errors.SlackApiError on non-ok responses.
        self._client.chat_postMessage(channel=destination, text=text)


@dataclass
class FakeNotifier:
    sent: list[tuple[str, str]] = field(default_factory=list)
    fail_with: Exception | None = None

    def send(self, destination: str, text: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append((destination, text))
