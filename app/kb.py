"""Knowledge base: markdown files in data/kb -> chunks -> embeddings -> kb_chunks.

Each "## " section of a markdown file is one chunk. Embeddings come from the provider
in config.yaml -> embeddings when its key is set; otherwise a local hashing embedding
is used so the app still works offline (lower quality, fine for a demo KB of a few dozen chunks).

The embeddings provider is never allowed to take the agent down: if it fails while
loading, the KB is embedded locally (and re-embedded on the next /admin/reload); if
it fails while searching, chunks are ranked by keyword overlap instead.
"""
import hashlib
import logging
import math
import re
import time

from sqlalchemy import Float, bindparam, delete, select
from sqlalchemy.orm import Session

from app import settings
from app.models import KBChunk, LLMCall

LOCAL_MODEL = "local-hash-v1"
log = logging.getLogger("sales_agent")


def chunk_markdown(text: str) -> list[str]:
    parts = re.split(r"(?m)^(?=## )", text)
    return [p.strip() for p in parts if p.strip().startswith("## ")]


def _local_embed(text: str, dim: int) -> list[float]:
    vec = [0.0] * dim
    for token in re.findall(r"[a-z0-9]+", text.lower()):
        h = int(hashlib.md5(token.encode()).hexdigest(), 16)
        vec[h % dim] += 1.0 if (h >> 1) % 2 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _fit(vec: list[float], dim: int) -> list[float]:
    """Truncate (and re-normalise) or zero-pad a provider vector to the column width."""
    if len(vec) == dim:
        return vec
    vec = vec[:dim] + [0.0] * (dim - len(vec))
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def embed(texts: list[str], session: Session | None = None) -> tuple[list[list[float]], str]:
    from app import llm

    cfg = settings.config()["embeddings"]
    dim = cfg["dim"]
    key = settings.api_key(llm.provider(cfg["provider"])["key_env"])
    if not key:
        return [_local_embed(t, dim) for t in texts], LOCAL_MODEL

    from openai import OpenAI

    client = OpenAI(api_key=key, base_url=llm.provider(cfg["provider"])["base_url"], max_retries=1)
    start = time.perf_counter()
    resp = client.embeddings.create(model=cfg["model"], input=texts)
    if session is not None:
        # some providers (Gemini's OpenAI-compatible endpoint) return no usage block for embeddings
        tokens = getattr(resp.usage, "prompt_tokens", None) or 0
        price = settings.config()["llm"]["pricing_per_million"].get(cfg["model"], {}).get("input", 0)
        session.add(LLMCall(
            purpose="embed", model=cfg["model"], input_tokens=tokens,
            latency_ms=int((time.perf_counter() - start) * 1000),
            cost_usd=tokens * price / 1_000_000,
        ))
    return [_fit(d.embedding, dim) for d in resp.data], cfg["model"]


def load_kb(session: Session) -> int:
    """Re-embed every markdown file in data/kb. Returns number of chunks."""
    rows = []
    for path in sorted(settings.KB_DIR.glob("*.md")):
        for chunk in chunk_markdown(path.read_text(encoding="utf-8")):
            rows.append((path.stem, chunk))
    try:
        vectors, model = embed([c for _, c in rows], session) if rows else ([], LOCAL_MODEL)
    except Exception as exc:  # noqa: BLE001 - provider error must not stop seeding/startup
        log.warning("embeddings provider failed (%s: %s); using local embeddings until the next reload", type(exc).__name__, exc)
        dim = settings.config()["embeddings"]["dim"]
        vectors, model = [_local_embed(c, dim) for _, c in rows], LOCAL_MODEL
    session.execute(delete(KBChunk))
    for (source, content), vec in zip(rows, vectors):
        session.add(KBChunk(source=source, content=content, embedding_model=model, embedding=vec))
    session.flush()
    return len(rows)


def cosine_distance_pg(qvec: list[float]):
    """pgvector's <=> operator. Written out because the Embedding wrapper type hides pgvector's helpers."""
    from pgvector.sqlalchemy import Vector

    return KBChunk.embedding.op("<=>", return_type=Float)(bindparam("qvec", qvec, type_=Vector(len(qvec))))


def keyword_search(session: Session, query: str, k: int = 3) -> list[KBChunk]:
    """Fallback ranking by query-word overlap, used when the query cannot be embedded."""
    words = set(re.findall(r"[a-z0-9]+", query.lower())) - {"the", "a", "an", "is", "i", "to", "of", "my", "can", "do"}
    chunks = list(session.scalars(select(KBChunk)))
    scored = sorted(chunks, key=lambda c: -sum(1 for w in words if w in c.content.lower()))
    return scored[:k]


def search(session: Session, query: str, k: int = 3) -> list[KBChunk]:
    """Top-k chunks by cosine similarity."""
    model = session.scalar(select(KBChunk.embedding_model).limit(1))
    if model is None:
        return []
    if model == LOCAL_MODEL:
        qvec = _local_embed(query, settings.config()["embeddings"]["dim"])
    else:
        try:
            qvec = embed([query], session)[0][0]
        except Exception as exc:  # noqa: BLE001 - fall back to keywords rather than fail the turn
            log.warning("query embedding failed (%s: %s); using keyword search", type(exc).__name__, exc)
            return keyword_search(session, query, k)

    if session.bind.dialect.name == "postgresql":
        return list(session.scalars(select(KBChunk).order_by(cosine_distance_pg(qvec)).limit(k)))

    def cosine(v):
        dot = sum(a * b for a, b in zip(qvec, v))
        na = math.sqrt(sum(a * a for a in v)) or 1.0
        return dot / na

    chunks = list(session.scalars(select(KBChunk)))
    return sorted(chunks, key=lambda c: cosine(c.embedding), reverse=True)[:k]
