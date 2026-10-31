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
