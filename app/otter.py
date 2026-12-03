"""Otter.ai meeting transcripts -> requests (PRD 2: "Fireflies.ai or Otter.ai").

Otter has no general public transcript API, so the supported route is Otter's own Zapier
integration: trigger "New Recording" (or "New Transcript"), action "Webhooks by Zapier -> POST"
to {BASE_URL}/webhooks/otter with header `X-ATIOS-Token: <OTTER_WEBHOOK_SECRET>` and the
recording's fields as JSON. Zapier can't compute an HMAC, so the shared token (compared in
constant time) plus replay protection on the recording id is the authentication.

Accepted payload (field names as Zapier exposes them; alternatives tried in order):
  id | otid | speech_id            recording id (idempotency key)
  title                             meeting title
  transcript | text                 full text, or
  segments | transcript_segments    [{"speaker": ..., "text": ...}]
  attendees | participants          emails used to match the client (first match wins)
Unverified against a live Otter workspace.
"""

from typing import Any

from sqlalchemy.orm import Session

from app.enums import Source
from app.intake import InboundMessage, ingest_message, match_client


def _first(payload: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if payload.get(k) not in (None, "", []):
            return payload[k]
    return None


def recording_id(payload: dict[str, Any]) -> str | None:
    rid = _first(payload, "id", "otid", "speech_id")
    return str(rid) if rid is not None else None


def transcript_text(payload: dict[str, Any]) -> str:
    segments = _first(payload, "segments", "transcript_segments")
    if isinstance(segments, list):
        lines = []
        for seg in segments:
            if isinstance(seg, dict) and str(seg.get("text") or "").strip():
                lines.append(f"{seg.get('speaker') or 'Speaker'}: {str(seg['text']).strip()}")
        if lines:
            return "\n".join(lines)
    return str(_first(payload, "transcript", "text") or "").strip()


def _emails(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [v for chunk in value.split(",") for v in chunk.split(";")]
    out = []
    for v in value or []:
        if isinstance(v, dict):
            v = v.get("email") or ""
        v = str(v).strip().lower()
        if "@" in v:
            out.append(v)
    return out


def ingest(session: Session, payload: dict[str, Any]) -> tuple[str, int | None]:
    """Create a request from one Otter recording. Returns (result, request id)."""
    rid = recording_id(payload)
    if rid is None:
        return "ignored: no recording id", None
    body = transcript_text(payload)
    if not body:
        return "ignored: empty transcript", None
    people = _emails(_first(payload, "attendees", "participants"))
    client_id, sender = None, people[0] if people else ""
    for p in people:
        client_id = match_client(session, p, Source.GMAIL)  # contacts are stored as emails
        if client_id is not None:
            sender = p
            break
    request_id = ingest_message(
        session,
        InboundMessage(source=Source.OTTER, external_id=rid, sender=sender,
                       subject=f"Meeting: {payload.get('title') or rid}", body_text=body),
        client_id=client_id,
    )
    return ("duplicate", None) if request_id is None else ("queued", request_id)
