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


TEAMS_DM_PREFIX = "teams-dm:"  # destination form in teams_dm mode: "teams-dm:<work email>"
GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPES = ("offline_access https://graph.microsoft.com/Chat.Create "
                "https://graph.microsoft.com/ChatMessage.Send "
                "https://graph.microsoft.com/User.ReadBasic.All")


def slack_text_to_html(text: str) -> str:
    """Our alert text uses Slack mrkdwn (*bold*, bare links, newlines); Teams chats take HTML."""
    import html
    import re

    out = html.escape(text)
    out = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", out)
    out = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', out)
    return out.replace("\n", "<br>")


class TeamsGraphNotifier:
    """Direct messages in Microsoft Teams through Microsoft Graph (PRD 2: "Microsoft Graph API
    ... individual direct messages").

    Graph only lets a *user* send chat messages (ChatMessage.Send has no application-only
    form), so ATIOS posts as a dedicated Microsoft 365 service account ("ATIOS Alerts"). An
    admin signs that account in once with the scopes above and puts its refresh token in
    MS_REFRESH_TOKEN. For each person ATIOS creates (or reuses: Graph returns the existing one)
    the 1:1 chat between the service account and that person's work email, then posts there.
    Destinations without a person ("teams:") go to the channel webhook, if one is set.
    Unverified against a live tenant."""

    def __init__(self, tenant_id: str, client_id: str, client_secret: str, refresh_token: str,
                 channel: "TeamsWebhookNotifier | None" = None, http: Any = None) -> None:
        import httpx2

        self._tenant, self._client_id, self._secret = tenant_id, client_id, client_secret
        self._refresh = refresh_token
        self._channel = channel
        self._http = http or httpx2.Client(timeout=20)
        self._token: str | None = None
        self._token_expires = 0.0
        self._me: str | None = None
        self._chats: dict[str, str] = {}  # email -> chat id

    def _access_token(self) -> str:
        import time

        if self._token and time.monotonic() < self._token_expires - 60:
            return self._token
        resp = self._http.post(
            f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token",
            data={"grant_type": "refresh_token", "client_id": self._client_id,
                  "client_secret": self._secret, "refresh_token": self._refresh,
                  "scope": GRAPH_SCOPES})
        resp.raise_for_status()
        data = resp.json()
        self._token = data["access_token"]
        self._refresh = data.get("refresh_token") or self._refresh  # tokens rotate
        self._token_expires = time.monotonic() + int(data.get("expires_in", 3600))
        return self._token

    def _graph(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        from app.throttle import call as throttled

        headers = {"Authorization": f"Bearer {self._access_token()}"}
        resp = throttled("teams", lambda: self._http.request(
            method, GRAPH + path, json=body, headers=headers))
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def _chat_with(self, email: str) -> str:
        key = email.lower()
        if key not in self._chats:
            if self._me is None:
                self._me = self._graph("GET", "/me?$select=id")["id"]
            member = "#microsoft.graph.aadUserConversationMember"
            chat = self._graph("POST", "/chats", {"chatType": "oneOnOne", "members": [
                {"@odata.type": member, "roles": ["owner"],
                 "user@odata.bind": f"{GRAPH}/users('{self._me}')"},
                {"@odata.type": member, "roles": ["owner"],
                 "user@odata.bind": f"{GRAPH}/users('{key}')"},
            ]})
            self._chats[key] = chat["id"]
        return self._chats[key]

    def send(self, destination: str, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        if destination.startswith(TEAMS_DM_PREFIX):
            chat_id = self._chat_with(destination.removeprefix(TEAMS_DM_PREFIX))
            self._graph("POST", f"/chats/{chat_id}/messages",
                        {"body": {"contentType": "html", "content": slack_text_to_html(text)}})
            return
        if self._channel is None:
            raise RuntimeError("no Teams channel webhook (TEAMS_WEBHOOK_URL) for this alert")
        self._channel.send(destination, text, blocks)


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
