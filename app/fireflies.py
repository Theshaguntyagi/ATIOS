"""Fireflies meeting transcripts -> requests.

The webhook only carries a meeting id, so it enqueues FIREFLIES_FETCH; the outbox worker
fetches the transcript (GraphQL API) and ingests it. That keeps the webhook under the 10s
response limit and gives retries for free.

Unverified against a live Fireflies account: query fields follow the public GraphQL docs.
"""

from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.enums import Source
from app.intake import InboundMessage, ingest_message, match_client
from app.models import OutboxEvent
from app.throttle import call as throttled

API_URL = "https://api.fireflies.ai/graphql"
QUERY = """query Transcript($id: String!) {
  transcript(id: $id) { id title date participants sentences { text speaker_name } }
}"""


class FirefliesClient(Protocol):
    def get_transcript(self, meeting_id: str) -> dict[str, Any]:
        """{"title": str, "participants": [email, ...], "sentences": [{"speaker_name", "text"}]}"""


class FirefliesApiClient:
    def __init__(self, api_key: str) -> None:
        import httpx2

        self._http = httpx2.Client(timeout=30, headers={"Authorization": f"Bearer {api_key}"})

    def get_transcript(self, meeting_id: str) -> dict[str, Any]:
        resp = throttled("fireflies", lambda: self._http.post(
            API_URL, json={"query": QUERY, "variables": {"id": meeting_id}}))
        resp.raise_for_status()
        body = resp.json()
        if body.get("errors"):
            raise RuntimeError(f"fireflies error: {body['errors']}")
        return body["data"]["transcript"] or {}


def meeting_id_from_webhook(payload: dict[str, Any]) -> str | None:
    """Supports V2 (meeting.transcribed, meeting_id) and V1 ("Transcription completed",
    meetingId) payloads."""
    event = str(payload.get("event") or payload.get("eventType") or payload.get("event_type") or "")
    if event and event not in ("meeting.transcribed", "Transcription completed"):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    mid = data.get("meeting_id") or data.get("meetingId") or payload.get("meeting_id")
    return str(mid) if mid else None


def handle_fetch(session: Session, event: OutboxEvent, client: FirefliesClient | None) -> None:
    from app.worker import Undeliverable

    if client is None:
        raise Undeliverable("Fireflies is not configured (FIREFLIES_API_KEY)")
    mid = event.payload["meeting_id"]
    t = client.get_transcript(mid)
    participants = [str(p).strip().lower() for p in (t.get("participants") or []) if p]

    client_id, sender = None, participants[0] if participants else ""
    for p in participants:  # first participant that maps to a client wins
        client_id = match_client(session, p, Source.GMAIL)  # contacts are stored as emails
        if client_id is not None:
            sender = p
            break
    lines = [f"{s.get('speaker_name') or 'Speaker'}: {s.get('text', '')}"
             for s in (t.get("sentences") or [])]
    ingest_message(
        session,
        InboundMessage(source=Source.FIREFLIES, external_id=mid, sender=sender,
                       subject=f"Meeting: {t.get('title') or mid}", body_text="\n".join(lines)),
        client_id=client_id,
    )
