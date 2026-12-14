"""Database engine, sessions and schema creation.

Runs on Postgres + pgvector (docker compose / deploy) or SQLite (quick local runs).
"""
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import settings
from app.models import Base


def make_engine(url: str | None = None):
    url = url or settings.DATABASE_URL
    kwargs = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {"pool_pre_ping": True}
    return create_engine(url, **kwargs)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db(eng=None) -> None:
    eng = eng or engine
    if eng.dialect.name == "postgresql":
        with eng.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(eng)


def reset_db(eng=None) -> None:
    """Drop and recreate every table (demo reset; also picks up schema changes)."""
    eng = eng or engine
    Base.metadata.drop_all(eng)
    init_db(eng)


@contextmanager
def session_scope():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
