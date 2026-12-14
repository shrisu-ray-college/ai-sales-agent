from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import kb
from app.catalog import max_discount_pct, sync_products
from app.db import init_db, make_engine
from app.models import KBChunk, Product


def _session():
    eng = make_engine("sqlite://")
    init_db(eng)
    return Session(eng)


def test_products_sync_matches_yaml():
    with _session() as s:
        n = sync_products(s)
        assert n == 16
        elite12 = s.scalar(select(Product).where(Product.plan == "elite", Product.duration_months == 12))
        assert elite12.price == 24999
        assert elite12.max_discount_pct == 15


def test_discount_rules():
    assert max_discount_pct("elite", 1) == 0
    assert max_discount_pct("pro", 6) == 10
    assert max_discount_pct("pt_addon", 12) == 5   # plan cap wins over duration rule


def test_kb_chunks_and_search(monkeypatch):
    monkeypatch.setattr(kb.settings, "OPENAI_API_KEY", "")
    with _session() as s:
        n = kb.load_kb(s)
        assert n == s.scalar(select(func.count()).select_from(KBChunk)) and n > 10
        top = kb.search(s, "can I pause my membership", k=3)
        assert any("pause" in c.content.lower() for c in top)


def test_kb_has_no_prices():
    for path in kb.settings.KB_DIR.glob("*.md"):
        assert "₹" not in path.read_text(encoding="utf-8"), path.name
