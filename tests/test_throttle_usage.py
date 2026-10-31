from dataclasses import dataclass, field

import httpx2
import pytest
from sqlalchemy import select

from app import throttle as throttle_mod
from app.config import Settings
from app.decompose import GatewayDecomposer
from app.decompose import process_one as decompose_one
from app.metrics import llm_usage
from app.models import LlmCall
from app.throttle import Throttle, call
from tests.test_decompose import (
    GOOD,
    world,  # noqa: F401  (fixture)
)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_token_bucket_spaces_calls():
    clock = FakeClock()
    t = Throttle(2, burst=2, clock=clock.now, sleep=clock.sleep)
    waits = [t.acquire() for _ in range(5)]
    assert waits[:2] == [0, 0]  # burst
    assert all(w == pytest.approx(0.5) for w in waits[2:])  # then 2 per second
    assert clock.t == pytest.approx(1.5)


@dataclass
class Resp:
    status_code: int
    headers: dict = field(default_factory=dict)


def test_call_retries_429_with_retry_after(monkeypatch):
    monkeypatch.setattr(throttle_mod, "throttle", lambda name: Throttle(1000))
    replies = [Resp(429, {"retry-after": "3"}), Resp(429, {"retry-after": "999"}), Resp(200)]
    slept = []
    r = call("jira", lambda: replies.pop(0), sleep=slept.append)
    assert r.status_code == 200 and slept == [3.0, 30.0]  # capped at 30s


def test_call_gives_up_after_max_retries(monkeypatch):
    monkeypatch.setattr(throttle_mod, "throttle", lambda name: Throttle(1000))
    r = call("jira", lambda: Resp(429), max_retries=2, sleep=lambda s: None)
    assert r.status_code == 429


@dataclass
class MeteredLLM:
    replies: list
    last_call: dict | None = None

    def complete(self, messages):
        self.last_call = {"model": "m", "prompt_tokens": 1200, "completion_tokens": 300,
                          "latency_ms": 850, "ok": True}
        return self.replies.pop(0)


def test_every_llm_call_is_recorded_and_summarised(factory, world):  # noqa: F811
    decompose_one(factory, MeteredLLM(["not json", GOOD]))
    with factory() as s:
        rows = s.scalars(select(LlmCall)).all()
        assert len(rows) == 2 and all(r.request_id == world["request"] for r in rows)
        u = llm_usage(s, cost_in=0.003, cost_out=0.015)
    assert (u["calls"], u["requests"], u["calls_per_request"]) == (2, 1, 2.0)
    assert (u["prompt_tokens"], u["completion_tokens"]) == (2400, 600)
    assert u["cost_usd"] == round(2.4 * 0.003 + 0.6 * 0.015, 2)


def test_gateway_records_usage_and_latency():
    def handler(request):
        return httpx2.Response(200, json={"choices": [{"message": {"content": "{}"}}],
                                          "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    d = GatewayDecomposer(Settings(llm_base_url="http://llm.test/v1", llm_model="m"))
    d._http = httpx2.Client(base_url="http://llm.test/v1", transport=httpx2.MockTransport(handler))
    d.complete([{"role": "user", "content": "x"}])
    assert d.last_call["prompt_tokens"] == 10 and d.last_call["ok"] is True
    assert d.last_call["latency_ms"] >= 0
