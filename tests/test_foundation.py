from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import kb
from app.catalog import max_discount_pct, sync_products
from app.models import KBChunk, Product
from tests.conftest import fresh_engine


def _session():
    eng = fresh_engine()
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


def test_kb_load_falls_back_to_local_embeddings_when_provider_fails(monkeypatch):
    """A bad/unreachable OpenAI key must not crash seeding or the first start on a new database."""
    monkeypatch.setattr(kb.settings, "OPENAI_API_KEY", "sk-invalid")

    def boom(texts, session=None):
        raise RuntimeError("401 invalid api key")

    monkeypatch.setattr(kb, "embed", boom)
    with _session() as s:
        n = kb.load_kb(s)
        assert n > 10
        assert s.scalar(select(KBChunk.embedding_model).limit(1)) == kb.LOCAL_MODEL
        assert any("pause" in c.content.lower() for c in kb.search(s, "pause membership"))


def test_kb_search_falls_back_to_keywords_when_query_embedding_fails(monkeypatch):
    monkeypatch.setattr(kb.settings, "OPENAI_API_KEY", "")
    with _session() as s:
        kb.load_kb(s)
        # pretend the chunks were embedded by the provider, then make the provider fail for the query
        s.execute(kb.KBChunk.__table__.update().values(embedding_model="text-embedding-3-small"))
        monkeypatch.setattr(kb, "embed", lambda texts, session=None: (_ for _ in ()).throw(RuntimeError("timeout")))
        top = kb.search(s, "can I pause my membership", k=3)
        assert top and any("pause" in c.content.lower() for c in top)
