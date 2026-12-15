"""Judge recent real conversations and queue weak ones for human review.

    python -m evals.review_real --hours 24 --limit 20

A conversation is queued when the judge's customer-experience score is at or below
evals.review_cx_at_most, or it finds unsupported claims or rule violations. --limit caps the
judge calls (newest conversations first): the judge model's free tier allows few requests a day.
"""
import argparse
from datetime import timedelta

from sqlalchemy import select

from app import settings
from app.db import session_scope
from app.models import Conversation, Message, ReviewItem, utcnow
from evals.judge import judge
from evals.run import routers


def review(s, judge_router, hours: float, limit: int | None = None) -> list[str]:
    since = utcnow() - timedelta(hours=hours)
    # skip conversations the judge has already queued
    done = {r.conversation_id for r in s.scalars(select(ReviewItem).where(ReviewItem.source == "conversation"))
            if "judge" in (r.details_json or {})}
    convs = list(s.scalars(select(Conversation).where(Conversation.started_at >= since, Conversation.ended_at.is_not(None))
                           .order_by(Conversation.started_at.desc())))
    cx_at_most = settings.config()["evals"]["review_cx_at_most"]
    log, judged = [], 0
    for c in convs:
        has_chat = s.scalar(select(Message.id).where(Message.conversation_id == c.id, Message.role == "user").limit(1))
        if not has_chat or c.id in done:
            continue
        if limit is not None and judged >= limit:
            log.append(f"stopped after {limit} conversations (--limit); the rest wait for the next run")
            break
        judged += 1
        v = judge(s, judge_router, [c.id])
        if "error" in v:
            log.append(f"conversation {c.id}: {v['error']}")
            continue
        reasons = []
        if (v.get("customer_experience") or 5) <= cx_at_most:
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
    ap.add_argument("--limit", type=int, help="judge at most this many conversations, newest first")
    args = ap.parse_args()
    _, _, judge_router, _ = routers("primary")
    with session_scope() as s:
        for line in review(s, judge_router, args.hours, args.limit) or ["no finished conversations in that window"]:
            print(line)


if __name__ == "__main__":
    main()
