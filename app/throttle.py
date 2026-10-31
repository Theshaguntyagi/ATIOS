"""Outbound throttling (2.8): a token bucket per external API, plus 429 handling.

Per process, thread-safe. Limits are deliberately conservative defaults; tune in config.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

from app.config import get_settings

MAX_RETRY_AFTER_SECONDS = 30.0


class Throttle:
    def __init__(self, rate_per_second: float, burst: int | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.rate = rate_per_second
        self.capacity = float(burst or max(1, int(rate_per_second)))
        self._tokens = self.capacity
        self._clock, self._sleep = clock, sleep
        self._last = clock()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Block until a call is allowed. Returns seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return waited
                wait = (1 - self._tokens) / self.rate
            self._sleep(wait)
            waited += wait


_throttles: dict[str, Throttle] = {}
_lock = threading.Lock()


def throttle(service: str) -> Throttle:
    with _lock:
        if service not in _throttles:
            rates = get_settings().outbound_rps
            _throttles[service] = Throttle(float(rates.get(service, 2.0)))
        return _throttles[service]


def call(service: str, send: Callable[[], Any], max_retries: int = 3,
         sleep: Callable[[float], None] = time.sleep) -> Any:
    """Throttle, send, and on HTTP 429 wait for Retry-After (capped) and retry.
    `send` returns an httpx-style response with .status_code and .headers."""
    for attempt in range(max_retries + 1):
        throttle(service).acquire()
        resp = send()
        if getattr(resp, "status_code", 200) != 429 or attempt == max_retries:
            return resp
        try:
            delay = float(resp.headers.get("retry-after", "") or 2 ** attempt)
        except ValueError:
            delay = 2.0 ** attempt
        sleep(min(delay, MAX_RETRY_AFTER_SECONDS))
    return resp  # pragma: no cover
