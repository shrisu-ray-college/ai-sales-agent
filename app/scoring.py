"""Transparent rule-based lead score, 0-100. No historical data yet, so no ML (see D-05)."""
from app.models import Lead

SLOT_POINTS = {"goal": 8, "budget_inr_per_month": 8, "location": 6, "timeline": 6, "preferred_time": 6}
URGENT = ("today", "tomorrow", "this week", "asap", "now", "immediately", "this month")
STATUS_POINTS = {"new": 0, "engaged": 5, "qualified": 25, "trial_booked": 35, "escalated": 10}


def score_lead(lead: Lead, customer_messages: int, last_sentiment: str = "neutral") -> int:
    if lead.status == "converted":
        return 100
    if lead.status in ("opted_out", "lost"):
        return 0
    p = lead.profile_json or {}
    score = sum(pts for slot, pts in SLOT_POINTS.items() if p.get(slot))
    if any(w in str(p.get("timeline", "")).lower() for w in URGENT):
        score += 12
    score += STATUS_POINTS.get(lead.status, 0)
    score += min(customer_messages, 5) * 2
    if last_sentiment in ("negative", "angry"):
        score -= 10
    return max(0, min(100, score))
