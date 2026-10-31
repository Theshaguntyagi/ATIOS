"""WhatsApp (Twilio) -> requests, with voice-note transcription.

Text messages become RECEIVED requests immediately. A voice note marks the request
`awaiting_media` (the decomposer skips it) and enqueues TRANSCRIBE_MEDIA; the worker downloads
the audio from Twilio, transcribes it through the LLM gateway, appends the text and releases it.

Note: WhatsApp *groups* can't be read via the Business API; the supported flow is a client or
an AM messaging/forwarding to the bot number.
"""

import re
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.enums import Source
from app.intake import InboundMessage, ingest_message
from app.models import OutboxEvent, Request
from app.outbox import EventType, enqueue
from app.throttle import call as throttled


def normalize_phone(raw: str) -> str:
    """'whatsapp:+91 98765-43210' -> '+919876543210'."""
    raw = raw.removeprefix("whatsapp:")
    digits = re.sub(r"[^\d+]", "", raw)
    return digits if digits.startswith("+") else f"+{digits}" if digits else ""


class MediaFetcher(Protocol):
    def fetch(self, url: str) -> bytes: ...


class Transcriber(Protocol):
    def transcribe(self, audio: bytes, content_type: str) -> str: ...


class TwilioMediaFetcher:
    def __init__(self, account_sid: str, auth_token: str) -> None:
        import httpx2

        self._http = httpx2.Client(auth=(account_sid, auth_token), timeout=60,
                                   follow_redirects=True)

    def fetch(self, url: str) -> bytes:
        if not url.startswith("https://api.twilio.com/"):
            raise ValueError("refusing to fetch media from a non-Twilio URL")  # SSRF guard
        resp = self._http.get(url)
        resp.raise_for_status()
        return resp.content


class GatewayTranscriber:
    """OpenAI-compatible /audio/transcriptions via the LLM gateway (Whisper)."""

    def __init__(self, settings: Settings) -> None:
        import httpx2

        self._model = settings.transcription_model
        self._http = httpx2.Client(base_url=settings.llm_base_url.rstrip("/"), timeout=120,
                                   headers={"Authorization": f"Bearer {settings.llm_api_key}"})

    def transcribe(self, audio: bytes, content_type: str) -> str:
        ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a",
               "audio/amr": "amr"}.get(content_type.split(";")[0], "ogg")
        resp = throttled("llm", lambda: self._http.post(
            "/audio/transcriptions", data={"model": self._model},
            files={"file": (f"voice.{ext}", audio, content_type)}))
        resp.raise_for_status()
        return str(resp.json().get("text", "")).strip()


def ingest_twilio(session: Session, form: dict[str, str]) -> int | None:
    sid = form.get("MessageSid") or form.get("SmsMessageSid") or ""
    if not sid:
        raise ValueError("missing MessageSid")
    sender = normalize_phone(form.get("From", ""))
    body = form.get("Body", "")
    audio = []
    for i in range(int(form.get("NumMedia", "0") or 0)):
        ctype = form.get(f"MediaContentType{i}", "")
        if ctype.startswith("audio/"):
            audio.append((form.get(f"MediaUrl{i}", ""), ctype))

    rid = ingest_message(session, InboundMessage(
        source=Source.WHATSAPP, external_id=sid, sender=sender,
        subject="WhatsApp message" + (" (voice note)" if audio else ""), body_text=body,
    ), extra={"awaiting_media": bool(audio)})
    if rid is not None:
        for url, ctype in audio:
            enqueue(session, EventType.TRANSCRIBE_MEDIA,
                    {"request_id": rid, "media_url": url, "content_type": ctype})
    return rid


def handle_transcribe(session: Session, event: OutboxEvent, media: MediaFetcher | None,
                      transcriber: Transcriber | None) -> None:
    p = event.payload
    req = session.execute(
        select(Request).where(Request.id == p["request_id"]).with_for_update()
    ).scalar_one_or_none()
    if req is None:
        return
    raw: dict[str, Any] = dict(req.raw_payload or {})
    if media is None or transcriber is None:
        # Don't strand the request: release it with a note so the AM can listen to it.
        text = "[voice note: automatic transcription is not configured; listen in Twilio]"
    else:
        text = transcriber.transcribe(media.fetch(p["media_url"]), p.get("content_type", ""))
        text = f"[voice note transcript]\n{text}" if text else "[voice note: empty transcript]"
    raw["body"] = "\n\n".join(x for x in (raw.get("body", ""), text) if x)
    raw["awaiting_media"] = False
    req.raw_payload = raw
