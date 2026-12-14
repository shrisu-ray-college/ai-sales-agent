"""Sliding-window rate limit for /chat, in memory, per process.

Two limits from config.yaml → rate_limit: per lead (one customer cannot loop the agent) and
total (a leaked password cannot burn the model budget). Each is a one-minute sliding window
of timestamps; a limit of 0 disables it. Memory is bounded: windows are pruned on every check
and empty ones are dropped.
"""
import threading
import time
from collections import deque

from app import settings

WINDOW_SECONDS = 60
_lock = threading.Lock()
_per_lead: dict[int, deque] = {}
_total: deque = deque()


def _prune(q: deque, now: float) -> None:
    while q and now - q[0] >= WINDOW_SECONDS:
        q.popleft()


def check(lead_id: int, now: float | None = None) -> float | None:
    """Record one request. Returns None when allowed, else the seconds until a slot frees up."""
    cfg = settings.config().get("rate_limit") or {}
    per_lead, total = int(cfg.get("chat_per_lead_per_minute") or 0), int(cfg.get("chat_total_per_minute") or 0)
    now = time.monotonic() if now is None else now
    with _lock:
        _prune(_total, now)
        q = _per_lead.setdefault(lead_id, deque())
        _prune(q, now)
        if total and len(_total) >= total:
            return round(WINDOW_SECONDS - (now - _total[0]), 1)
        if per_lead and len(q) >= per_lead:
            return round(WINDOW_SECONDS - (now - q[0]), 1)
        q.append(now)
        _total.append(now)
        for key in [k for k, v in _per_lead.items() if not v]:
            del _per_lead[key]
        return None


def reset() -> None:
    with _lock:
        _per_lead.clear()
        _total.clear()
