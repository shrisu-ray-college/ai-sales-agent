"""/chat rate limit: per lead and total, sliding minute, configurable."""
import pytest
from fastapi.testclient import TestClient

from app import ratelimit, settings


@pytest.fixture(autouse=True)
def _clean():
    ratelimit.reset()
    yield
    ratelimit.reset()


def _limits(monkeypatch, per_lead, total):
    cfg = {**settings.config(), "rate_limit": {"chat_per_lead_per_minute": per_lead, "chat_total_per_minute": total}}
    monkeypatch.setattr(settings, "config", lambda: cfg)


def test_per_lead_window_slides(monkeypatch):
    _limits(monkeypatch, 3, 0)
    assert [ratelimit.check(1, now=t) for t in (0, 1, 2)] == [None, None, None]
    assert ratelimit.check(1, now=3) == 57.0            # 4th within the minute: wait until the first expires
    assert ratelimit.check(2, now=3) is None            # another lead is unaffected
    assert ratelimit.check(1, now=60.5) is None         # first slot expired


def test_total_limit_and_disabled(monkeypatch):
    _limits(monkeypatch, 0, 2)
    assert ratelimit.check(1, now=0) is None and ratelimit.check(2, now=0) is None
    assert ratelimit.check(3, now=1) == 59.0
    _limits(monkeypatch, 0, 0)
    assert all(ratelimit.check(1, now=2) is None for _ in range(50))


def test_chat_returns_429_with_retry_after(monkeypatch):
    _limits(monkeypatch, 2, 0)
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    from app.main import app
    with TestClient(app) as c:
        lead = c.post("/leads", json={"name": "Rate Limited", "email": "rl@example.com"}).json()["id"]
        for _ in range(2):
            assert c.post("/chat", json={"lead_id": lead, "message": "hi"}).status_code == 200
        r = c.post("/chat", json={"lead_id": lead, "message": "hi"})
        assert r.status_code == 429 and "Retry-After" in r.headers and "try again" in r.json()["detail"]
