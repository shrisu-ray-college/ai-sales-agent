"""Database engine, sessions and schema creation.

Runs on Postgres + pgvector (docker compose / deploy) or SQLite (quick local runs).
"""
import logging
import warnings
from contextlib import contextmanager

from sqlalchemy import String, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app import settings
from app.models import Base


def postgres_connect_args(url: str) -> dict:
    """Neon's pooled endpoint (host contains "-pooler.") is PgBouncer in transaction mode, which
    cannot track psycopg's server-side prepared statements; turn them off there."""
    return {"prepare_threshold": None} if "-pooler." in url else {}


def make_engine(url: str | None = None):
    url = settings._db_url(url or settings.DATABASE_URL)
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    # pool_pre_ping: hosted Postgres (Neon) suspends when idle and drops connections; a ping
    # before each checkout replaces dead ones instead of failing the first request after a pause.
    return create_engine(url, pool_pre_ping=True, pool_recycle=300, connect_args=postgres_connect_args(url))


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


@event.listens_for(Session, "before_flush")
def clip_strings(session, _flush_context, _instances) -> None:
    """Clip every String(n) value to n characters before it is written.

    SQLite ignores VARCHAR lengths; Postgres raises StringDataRightTruncation, which
    would turn a chat turn into a 500 whenever the model writes a long trial slot,
    follow-up subject or tool name. Human input is validated at the API instead
    (pydantic max_length); this is the safety net for model-generated text.
    """
    for obj in list(session.new) + list(session.dirty):
        for attr in inspect(obj).mapper.column_attrs:
            col = attr.columns[0]
            if isinstance(col.type, String) and col.type.length:
                value = getattr(obj, attr.key, None)
                if isinstance(value, str) and len(value) > col.type.length:
                    setattr(obj, attr.key, value[: col.type.length])


def add_missing_columns(eng) -> list[str]:
    """Additive, forward-only migration: add columns that the models have and the database lacks.

    Covers the common schema change (a new column) without Alembic, so an existing database keeps
    working after a pull or a deploy. Columns are added nullable; renames, drops and type changes
    still need a reset (python seed.py) or a real migration tool. Returns "table.column" strings.
    """
    insp = inspect(eng)
    added = []
    with eng.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Did not recognize type 'vector'")   # pgvector column, fine
                existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in existing:
                    conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(eng.dialect)}"))
                    added.append(f"{table.name}.{col.name}")
    if added:
        logging.getLogger("sales_agent").warning("added missing columns: %s", ", ".join(added))
    return added


def init_db(eng=None) -> None:
    eng = eng or engine
    if eng.dialect.name == "postgresql":
        with eng.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(eng)       # new tables
    add_missing_columns(eng)            # new columns on existing tables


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
