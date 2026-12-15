"""The dashboard must load on a database with no leads (first deploy, before the API has seeded)."""
import pytest
from sqlalchemy.orm import sessionmaker
from streamlit.testing.v1 import AppTest

from app import db, settings
from app.db import init_db, make_engine


@pytest.fixture
def empty_db(tmp_path, monkeypatch):
    eng = make_engine(f"sqlite:///{(tmp_path / 'empty.db').as_posix()}")
    init_db(eng)
    monkeypatch.setattr(db, "engine", eng)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=eng, expire_on_commit=False))
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "")
    return eng


def test_dashboard_loads_on_an_empty_database(empty_db):
    at = AppTest.from_file("dashboard.py", default_timeout=90).run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("No leads in this database yet" in i.value for i in at.info)
