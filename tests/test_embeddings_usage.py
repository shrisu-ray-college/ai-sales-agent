"""A provider that returns no token usage for embeddings must still be used (and not silently replaced)."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import kb, settings
from app.db import init_db, make_engine
from app.models import KBChunk, LLMCall


class FakeEmbeddings:
    def __init__(self, usage):
        self.usage = usage

    def create(self, model, input):
        data = [SimpleNamespace(embedding=[0.1] * 3072) for _ in input]       # longer than the column: must be truncated
        return SimpleNamespace(data=data, usage=self.usage)


def _patch(monkeypatch, usage):
    monkeypatch.setattr(settings, "api_key", lambda name: "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: SimpleNamespace(embeddings=FakeEmbeddings(usage)))


@pytest.mark.parametrize("usage", [None, SimpleNamespace(prompt_tokens=None), SimpleNamespace(prompt_tokens=42)])
def test_provider_embeddings_are_used_with_or_without_usage(monkeypatch, usage):
    _patch(monkeypatch, usage)
    eng = make_engine("sqlite://")
    init_db(eng)
    with Session(eng) as s:
        n = kb.load_kb(s)
        assert n > 10
        assert s.scalar(select(KBChunk.embedding_model).limit(1)) == settings.config()["embeddings"]["model"]
        assert len(s.scalar(select(KBChunk.embedding).limit(1))) == settings.config()["embeddings"]["dim"]
        tokens = s.scalar(select(LLMCall.input_tokens).where(LLMCall.purpose == "embed"))
        assert tokens == (42 if usage is not None and usage.prompt_tokens else 0)
