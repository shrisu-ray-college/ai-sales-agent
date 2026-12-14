"""Follow-up worker. Runs every few minutes (and on "fast-forward").

For each follow-up that is due:
  - stop if the lead converted, was lost, replied since it was scheduled, or is no longer eligible;
  - escalate high-score leads that ignored the first follow-up;
  - write the message (model, with a fixed template if the model fails or states a price);
  - send through channels.send(), which blocks opted-out leads and records the outbox;
  - schedule the next attempt, up to max_attempts.
Leads whose last attempt goes unanswered for mark_lost_after_hours are marked lost (no response).
"""
import json
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import channels, clock, settings
from app.analyzer import close_idle_and_analyze, last_customer_message_at
from app.guardrails import amounts_in_reply
from app.leads import advance_status, escalate
from app.llm import LLMUnavailable, Router
from app.models import Conversation, Followup, Lead, utcnow

PROMPT = """Write follow-up message number {attempt} of {max_attempts} from {brand}'s membership advisor to a lead
who has not replied. Channel: {channel} ({style}).

Lead first name: {first_name}
Last conversation summary: {summary}
Open objection: {objection}
Recommended plan: {plan}

Rules: warm and short; refer to what they discussed; address the open objection in one line if there is one;
one clear next step (book a free trial, or just reply); no prices, numbers of rupees or discounts;
no pressure; if this is the last message, say it is the last check-in and they can reply any time.
Do not add an opt-out line (it is added automatically).
Return JSON: {{"subject": "...", "body": "..."}}"""

TEMPLATES = {
    1: "Hi {first_name}, just checking in from {brand}. Would you like to try a free session this week? Reply here and I'll book a slot that suits you.",
    2: "Hi {first_name}, still happy to help you get started. A free trial session is the easiest way to see if it fits, with no commitment. Want me to book one?",
    3: "Hi {first_name}, this is my last check-in. Whenever you're ready to start, just reply here and I'll help you pick a plan. Take care!",
}
STYLE = {"whatsapp": "chat message, under 60 words, no subject needed", "sms": "under 300 characters",
         "email": "short email, under 120 words, with a subject line"}


def _context(session: Session, lead: Lead) -> dict:
    conv = session.scalar(select(Conversation).where(Conversation.lead_id == lead.id, Conversation.summary.is_not(None))
                          .order_by(Conversation.started_at.desc()))
    profile = lead.profile_json or {}
    plan = profile.get("recommended_plan")
    return {
        "summary": conv.summary if conv else "no summary",
        "objection": profile.get("open_objection") or (profile.get("objections") or ["none"])[-1],
        "plan": f"{plan.get('plan')} {plan.get('duration_months') or ''} months".strip() if isinstance(plan, dict) else "not decided",
        "last_channel": conv.channel if conv else None,
    }


def compose(session: Session, router: Router, lead: Lead, fu: Followup, channel: str, ctx: dict) -> tuple[str, str, str]:
    """Returns (subject, body, source) where source is 'model' or 'template'."""
    cfg = settings.config()
    brand = cfg["business"]["brand"]
    first = lead.name.split()[0]
    max_attempts = cfg["followups"]["max_attempts"]
    try:
        res = router.chat(session, [{"role": "user", "content": PROMPT.format(
            attempt=fu.attempt_no, max_attempts=max_attempts, brand=brand, channel=channel,
            style=STYLE.get(channel, "short"), first_name=first, **{k: ctx[k] for k in ("summary", "objection", "plan")})}],
            purpose="followup", json_mode=True)
        data = json.loads(res.content or "{}")
        subject, body = str(data.get("subject") or f"{brand}: checking in"), str(data.get("body") or "")
        if body and not amounts_in_reply(subject + " " + body):
            return subject, body, "model"
    except (LLMUnavailable, json.JSONDecodeError):
        pass
    template = TEMPLATES.get(min(fu.attempt_no, 3))
    return f"{brand}: checking in", template.format(first_name=first, brand=brand), "template"


def _stop_reason(session: Session, lead: Lead, fu: Followup) -> str | None:
    if lead.status == "converted":
        return "converted"
    if lead.status == "lost":
        return "lost"
    if lead.status not in settings.config()["followups"]["eligible_statuses"] and lead.status != "opted_out":
        return f"status {lead.status}"
    replied = last_customer_message_at(session, lead.id)
    if replied and replied > clock.aware(fu.created_at):
        return "lead replied"
    return None


def process(session: Session, router: Router, fu: Followup) -> str:
    cfg = settings.config()["followups"]
    lead = session.get(Lead, fu.lead_id)
    stop = _stop_reason(session, lead, fu)
    if stop:
        fu.status = "cancelled"
        fu.context_json = {**(fu.context_json or {}), "stopped": stop}
        return f"lead {lead.id}: follow-up {fu.attempt_no} cancelled ({stop})"

    ctx = _context(session, lead)
    channel = channels.pick_channel(lead, ctx["last_channel"]) or fu.channel
    if fu.attempt_no >= 2 and lead.score >= cfg["escalate_cold_lead_score_at_least"]:
        escalate(session, lead, None, f"high-score lead (score {lead.score}) not replying to follow-ups")

    subject, body, source = compose(session, router, lead, fu, channel, ctx)
    out = channels.send(session, lead, channel, subject, body, followup_id=fu.id)
    now = utcnow()
    fu.channel = channel
    fu.context_json = {**ctx, "source": source, "outbox_id": out.id}
    if out.status == "blocked":
        fu.status = "cancelled"
        fu.context_json["stopped"] = "blocked by opt-out/consent gate"
        return f"lead {lead.id}: follow-up {fu.attempt_no} BLOCKED by opt-out gate"

    fu.status, fu.sent_at = "sent", now
    if fu.attempt_no < cfg["max_attempts"]:
        delays = cfg["delays_hours"]
        gap = delays[fu.attempt_no] - delays[fu.attempt_no - 1]
        session.add(Followup(lead_id=lead.id, due_at=now + timedelta(hours=gap), channel=channel,
                             reason=f"no reply to follow-up {fu.attempt_no}", attempt_no=fu.attempt_no + 1,
                             context_json={}))
    return f"lead {lead.id}: follow-up {fu.attempt_no} sent via {channel} ({out.status}, {source})"


def mark_unresponsive_lost(session: Session) -> list[str]:
    cfg = settings.config()["followups"]
    cutoff = utcnow() - timedelta(hours=cfg["mark_lost_after_hours"])
    log = []
    last_attempts = session.scalars(select(Followup).where(
        Followup.status == "sent", Followup.attempt_no == cfg["max_attempts"], Followup.sent_at <= cutoff))
    for fu in last_attempts:
        lead = session.get(Lead, fu.lead_id)
        if lead.status not in cfg["eligible_statuses"]:
            continue
        replied = last_customer_message_at(session, lead.id)
        if replied and replied > clock.aware(fu.sent_at):
            continue
        advance_status(lead, "lost")
        lead.profile_json = {**(lead.profile_json or {}), "lost_reason": "no response"}
        fu.status = "done"
        log.append(f"lead {lead.id}: marked lost (no response after {cfg['max_attempts']} follow-ups)")
    return log


def run_due(session: Session, router: Router) -> list[str]:
    log = close_idle_and_analyze(session, router)
    session.flush()
    due = list(session.scalars(select(Followup).where(Followup.status == "pending", Followup.due_at <= utcnow())
                               .order_by(Followup.due_at)))
    for fu in due:
        log.append(process(session, router, fu))
        session.flush()
    log += mark_unresponsive_lost(session)
    return log


def pending_count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Followup).where(Followup.status == "pending"))
