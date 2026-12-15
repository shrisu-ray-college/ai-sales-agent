"""Post-conversation analyzer.

Runs when a conversation ends (button, idle timeout or a new session starting).
The model reads the transcript and returns a summary, disposition, intent,
sentiment, objections and the next action. Hard facts (paid, opted out, trial
booked, payment link sent) come from the database and override the model.
Then the first follow-up is scheduled if the lead needs one.
"""
import json
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import clock, settings
from app.leads import advance_status, escalate
from app.llm import LLMUnavailable, Router, parse_json
from app.tools import plan_ids
from app.models import Conversation, Escalation, Followup, Lead, Message, Payment, ReviewItem, Trial, utcnow

OBJECTIONS = ["price", "timing", "location", "competitor", "past_failure", "discount",
              "family_approval", "time_availability", "health", "other"]
DISPOSITIONS = ["converted", "payment_link_sent", "trial_booked", "interested_undecided", "needs_time",
                "not_interested", "opted_out", "escalated", "no_engagement"]
INTENTS = ["buy_now", "exploring", "price_shopping", "not_interested", "support"]

PROMPT = """You review a sales chat between a gym membership advisor and a lead. Return JSON with keys:
- "summary": 2-3 sentences the advisor can read before the next chat: what the lead wants, what was offered, where it stands.
- "disposition": one of {dispositions}
- "intent": one of {intents}
- "sentiment": one of "positive", "neutral", "negative"
- "objections": list, each one of {objections} (empty if none)
- "products_discussed": list of plan ids from {plans}
- "recommended_plan": {{"plan": <plan id>, "duration_months": 1|3|6|12}} or null
- "next_action": one of "followup", "human", "none"
- "followup_reason": short reason if next_action is "followup", else ""

Facts recorded by the system (these are certain): {facts}

Transcript:
{transcript}"""


def _transcript(session: Session, conv_id: int) -> str:
    lines = []
    for m in session.scalars(select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)):
        if m.role == "tool":
            lines.append(f"[tool {m.tool_name} called]")
        elif m.role in ("user", "assistant"):
            lines.append(f"{'Lead' if m.role == 'user' else 'Advisor'}: {m.content}")
    return "\n".join(lines)


def _facts(session: Session, lead: Lead, conv: Conversation) -> dict:
    payments = list(session.scalars(select(Payment).where(Payment.conversation_id == conv.id)))
    return {
        "paid": any(p.status == "paid" for p in payments),
        "payment_link_sent": bool(payments),
        "trial_booked": bool(session.scalar(select(func.count()).select_from(Trial).where(Trial.conversation_id == conv.id))),
        "opted_out": lead.status == "opted_out",
        "lead_status": lead.status,
    }


def _fact_disposition(facts: dict) -> str | None:
    if facts["paid"]:
        return "converted"
    if facts["opted_out"]:
        return "opted_out"
    if facts["trial_booked"]:
        return "trial_booked"
    if facts["payment_link_sent"]:
        return "payment_link_sent"
    return None


def last_customer_message_at(session: Session, lead_id: int):
    return clock.aware(session.scalar(
        select(func.max(Message.created_at)).join(Conversation)
        .where(Conversation.lead_id == lead_id, Message.role == "user")
    ))


def schedule_first_followup(session: Session, lead: Lead, reason: str) -> Followup | None:
    """Attempt 1, due delays_hours[0] after the lead's last message, unless one is already pending."""
    cfg = settings.config()["followups"]
    if lead.status not in cfg["eligible_statuses"] or lead.opted_out_at is not None:
        return None
    pending = session.scalar(select(func.count()).select_from(Followup)
                             .where(Followup.lead_id == lead.id, Followup.status == "pending"))
    if pending:
        return None
    base = last_customer_message_at(session, lead.id) or utcnow()
    fu = Followup(lead_id=lead.id, due_at=base + timedelta(hours=cfg["delays_hours"][0]),
                  channel=lead.preferred_channel or "email", reason=reason, attempt_no=1, context_json={})
    session.add(fu)
    session.flush()
    return fu


REVIEW_ESCALATIONS = ("price could not be verified", "customer upset", "model unavailable")


def _queue_for_review(session: Session, conv: Conversation) -> None:
    """Weak conversations go to the human review queue (improvement loop)."""
    reasons = []
    if conv.sentiment == "negative":
        reasons.append("negative sentiment")
    for (reason,) in session.execute(select(Escalation.reason).where(Escalation.conversation_id == conv.id)):
        reasons += [r for r in REVIEW_ESCALATIONS if r in reason]
    if session.scalar(select(func.count()).select_from(Message).where(
            Message.conversation_id == conv.id, Message.role == "system", Message.content.like("price check failed%"))):
        reasons.append("price check fired")
    if reasons:
        session.add(ReviewItem(source="conversation", conversation_id=conv.id, reason="; ".join(dict.fromkeys(reasons)),
                               details_json={"lead_id": conv.lead_id, "summary": conv.summary}))


def analyze(session: Session, router: Router, conv_id: int) -> dict:
    conv = session.get(Conversation, conv_id)
    lead = session.get(Lead, conv.lead_id)
    if conv.ended_at is None:
        conv.ended_at = utcnow()
    facts = _facts(session, lead, conv)
    transcript = _transcript(session, conv.id)
    if "Lead:" not in transcript:
        conv.disposition, conv.analyzed_at = "no_engagement", utcnow()
        return {"conversation_id": conv.id, "disposition": "no_engagement"}

    try:
        res = router.chat(session, [{"role": "user", "content": PROMPT.format(
            dispositions=DISPOSITIONS, intents=INTENTS, objections=OBJECTIONS, plans=plan_ids(),
            facts=json.dumps(facts), transcript=transcript[-12000:])}],
            purpose="analyzer", conversation_id=conv.id, json_mode=True)
        data = parse_json(res.content)
    except (LLMUnavailable, json.JSONDecodeError):
        data = {"summary": f"Chat on {clock.aware(conv.started_at):%d %b}; automatic analysis unavailable.",
                "next_action": "followup", "followup_reason": "check in after chat"}

    disposition = _fact_disposition(facts) or (data.get("disposition") if data.get("disposition") in DISPOSITIONS else "interested_undecided")
    conv.summary = (data.get("summary") or "").strip() or None
    conv.disposition = disposition
    conv.outcome = disposition
    conv.intent = data.get("intent") if data.get("intent") in INTENTS else None
    conv.sentiment = data.get("sentiment") if data.get("sentiment") in ("positive", "neutral", "negative") else None
    conv.objections = [o for o in data.get("objections") or [] if o in OBJECTIONS]
    conv.products_discussed = [p for p in data.get("products_discussed") or [] if p in plan_ids()]
    conv.next_action = data.get("next_action") if data.get("next_action") in ("followup", "human", "none") else None
    conv.analyzed_at = utcnow()

    profile = dict(lead.profile_json or {})
    if isinstance(data.get("recommended_plan"), dict) and data["recommended_plan"].get("plan"):
        profile["recommended_plan"] = data["recommended_plan"]
    if conv.objections:
        profile["open_objection"] = conv.objections[-1]
    lead.profile_json = profile

    if disposition == "not_interested":
        advance_status(lead, "lost")
        lead.profile_json = {**profile, "lost_reason": "not interested"}
    if conv.next_action == "human":
        escalate(session, lead, conv.id, "analyzer recommends a human follow-up")

    _queue_for_review(session, conv)

    scheduled = None
    if disposition not in ("converted", "opted_out", "not_interested") and conv.next_action != "none":
        fu = schedule_first_followup(session, lead, data.get("followup_reason") or "no decision yet")
        scheduled = fu.due_at.isoformat() if fu else None
    session.flush()
    return {"conversation_id": conv.id, "disposition": disposition, "followup_due": scheduled}


def close_idle_and_analyze(session: Session, router: Router) -> list[str]:
    """Close conversations idle longer than analyzer.idle_minutes, then analyse every ended, unanalysed one."""
    idle = timedelta(minutes=settings.config()["analyzer"]["idle_minutes"])
    now = utcnow()
    for conv in session.scalars(select(Conversation).where(Conversation.ended_at.is_(None))):
        last = clock.aware(session.scalar(select(func.max(Message.created_at)).where(Message.conversation_id == conv.id)))
        if last and now - last > idle:
            conv.ended_at = last
    session.flush()
    log = []
    for conv_id in list(session.scalars(select(Conversation.id).where(
            Conversation.ended_at.is_not(None), Conversation.analyzed_at.is_(None)))):
        r = analyze(session, router, conv_id)
        log.append(f"analysed conversation {conv_id}: {r['disposition']}")
    return log
