from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def make_engine(url: str | None = None) -> Engine:
    s = get_settings()
    # Sync FastAPI routes run on a 40-thread pool, so the default 5+10 connections would queue
    # requests at peak (200+ people). Keep web workers x (size + overflow) under Postgres
    # max_connections (100 by default), leaving room for the background workers.
    return create_engine(url or s.database_url, pool_pre_ping=True,
                         pool_size=s.db_pool_size, max_overflow=s.db_max_overflow,
                         pool_timeout=10, pool_recycle=1800)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session] = SessionLocal) -> Iterator[Session]:
    """One transaction: commit on success, roll back on any exception."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
