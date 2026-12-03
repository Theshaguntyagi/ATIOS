"""Tests run against the real compose Postgres (atios_test DB). Start it with:
    docker compose up -d --wait
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.enums import Priority, Role, Source
from app.models import Base, Client, Request, TeamMember

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    url = get_settings().test_database_url
    eng = create_engine(url, pool_size=10, max_overflow=10)
    try:
        with eng.connect() as conn:
            conn.execute(text("select 1"))
    except OperationalError as exc:  # pragma: no cover
        pytest.exit(f"Test Postgres not reachable at {url}: run `docker compose up -d --wait` ({exc})")

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["url"] = url
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def _dispose_app_engines(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every create_app() makes its own engine; close them after each test so idle pooled
    connections don't pile up past Postgres' max_connections over the whole suite."""
    import app.main as main

    made: list[Engine] = []
    real = main.make_engine

    def tracking(url: str | None = None) -> Engine:
        eng = real(url)
        made.append(eng)
        return eng

    monkeypatch.setattr(main, "make_engine", tracking)
    yield
    for eng in made:
        eng.dispose()


@pytest.fixture
def factory(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(bind=engine, expire_on_commit=False)
    # Tests commit for real (concurrency needs it), so clean up by truncation.
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def seed(factory: sessionmaker[Session]) -> dict[str, int]:
    """One client, one designer, one developer, one received request."""
    with factory.begin() as s:
        client = Client(name="Acme")
        designer = TeamMember(email="d@x.com", name="Dee", role=Role.DESIGNER)
        dev = TeamMember(email="v@x.com", name="Vee", role=Role.DEVELOPER)
        s.add_all([client, designer, dev])
        s.flush()
        req = Request(client_id=client.id, source=Source.GMAIL, external_id="msg-1")
        s.add(req)
        s.flush()
        return {"client": client.id, "designer": designer.id, "dev": dev.id, "request": req.id}


def new_request(factory: sessionmaker[Session], external_id: str) -> int:
    with factory.begin() as s:
        req = Request(source=Source.GMAIL, external_id=external_id)
        s.add(req)
        s.flush()
        return req.id


def payload(request_id: int, deps: dict[str, list[str]], **overrides) -> dict:
    """Build a DispatchPayload dict from {temp_id: [parent temp_ids]}."""
    return {
        "request_id": request_id,
        "summary": "Landing page refresh",
        "priority": Priority.HIGH,
        "tasks": [
            {"temp_id": tid, "title": f"Task {tid}", "role": Role.DESIGNER, "depends_on": parents}
            for tid, parents in deps.items()
        ],
        **overrides,
    }
