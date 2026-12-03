"""Wake background workers immediately instead of waiting for their next poll (PRD 3: AM alert
within ~10 s of labelling).

Writers call `signal()` inside their transaction; Postgres delivers NOTIFY only on COMMIT, so
a worker is never woken for a row it can't see yet (and a rolled-back write wakes nobody).
Workers block in `Waiter.wait(timeout)` instead of `time.sleep(timeout)`: they wake the moment
something arrives, and the timeout keeps the old polling as a fallback (missed notifications,
restarts, rows written by other code paths).
"""

import logging
import time

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

log = logging.getLogger("atios.wake")

GMAIL = "atios_gmail"  # payload: mailbox address ("" = all)
DECOMPOSE = "atios_decompose"  # a request is waiting for the AI
OUTBOX = "atios_outbox"  # a side effect is due


def signal(session: Session, channel: str, payload: str = "") -> None:
    session.execute(text("SELECT pg_notify(:c, :p)"), {"c": channel, "p": payload[:7000]})


def _libpq_url(sqlalchemy_url: str) -> str:
    return make_url(sqlalchemy_url).set(drivername="postgresql").render_as_string(
        hide_password=False)


class Waiter:
    """A dedicated autocommit connection LISTENing on some channels. Falls back to a plain
    sleep (and reconnects later) if the database is unreachable."""

    def __init__(self, database_url: str, *channels: str) -> None:
        self._url = _libpq_url(database_url)
        self._channels = channels
        self._conn = None

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self._url, autocommit=True)
        for ch in self._channels:
            conn.execute(f"LISTEN {ch}")  # channel names are our constants, not user input
        return conn

    def wait(self, timeout: float) -> list[str]:
        """Block until a notification arrives or `timeout` seconds pass. Returns payloads
        (several may arrive together); [] on timeout."""
        try:
            if self._conn is None or self._conn.closed:
                self._conn = self._connect()
            got = [n.payload for n in self._conn.notifies(timeout=timeout, stop_after=1)]
            # drain anything else that arrived at the same moment, without blocking
            got += [n.payload for n in self._conn.notifies(timeout=0)]
            return got
        except Exception as exc:  # noqa: BLE001 - never let waking break the worker loop
            log.warning("wake listener unavailable (%s); sleeping instead", exc)
            self.close()
            time.sleep(timeout)
            return []

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
