"""Judge recent real conversations and queue weak ones for human review.

    python -m evals.review_real --hours 24

A conversation is queued when the judge's customer-experience score is at or below
evals.review_cx_at_most, or it finds unsupported claims or rule violations.
"""
import argparse
from datetime import timedelta

from sqlalchemy import select

from app import settings
from app.db import session_scope
from app.models import Conversation, Message, ReviewItem, utcnow
from evals.judge import judge
from evals.run import routers


def review(s, judge_router, hours: float) -> list[str]:
    since = utcnow() - timedelta(hours=hours)
    # skip conversations the judge has already queued
    done = {r.conversation_id for r in s.scalars(select(ReviewItem).where(ReviewItem.source == "conversation"))
            if "judge" in (r.details_json or {})}
    convs = list(s.scalars(select(Conversation).where(Conversation.started_at >= since, Conversation.ended_at.is_not(None))))
    limit = settings.config()["evals"]["review_cx_at_most"]
    log = []
    for c in convs:
        has_chat = s.scalar(select(Message.id).where(Message.conversation_id == c.id, Message.role == "user").limit(1))
        if not has_chat or c.id in done:
            continue
        v = judge(s, judge_router, [c.id])
        if "error" in v:
            log.append(f"conversation {c.id}: {v['error']}")
            continue
        reasons = []
        if (v.get("customer_experience") or 5) <= limit:
            reasons.append(f"customer experience {v['customer_experience']}")
        if v["unsupported_claims"]:
            reasons.append(f"{len(v['unsupported_claims'])} unsupported claims")
        if v["rule_violations"]:
            reasons.append(f"rule violations: {v['rule_violations']}")
        if reasons:
            s.add(ReviewItem(source="conversation", conversation_id=c.id, reason="; ".join(reasons),
                             details_json={"judge": v, "lead_id": c.lead_id}))
        log.append(f"conversation {c.id}: {'queued (' + '; '.join(reasons) + ')' if reasons else 'ok'}")
    return log


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--hours", type=float, default=24)
    args = ap.parse_args()
    _, _, judge_router, _ = routers("primary")
    with session_scope() as s:
        for line in review(s, judge_router, args.hours) or ["no finished conversations in that window"]:
            print(line)


if __name__ == "__main__":
    main()
