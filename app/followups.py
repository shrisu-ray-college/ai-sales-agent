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
from app.llm import LLMUnavailable, Router, parse_json
from app.models import Conversation, Followup, Lead, Trial, utcnow

PROMPT = """Write follow-up message number {attempt} of {max_attempts} from {brand}'s membership advisor to a lead
who has not replied. Channel: {channel} ({style}).

Lead first name: {first_name}
Last conversation summary: {summary}
Open objection: {objection}
Recommended plan: {plan}
Free trial: {trial}

Rules: warm and short; refer to what they discussed; address the open objection in one line if there is one;
one clear next step; no prices, numbers of rupees or discounts; no pressure.
If they attended the trial: ask how the session went and offer to help pick a plan (do not offer another trial).
If they missed the trial: no blame, offer to rebook at a time that suits them.
Otherwise the next step is to book a free trial, or just reply.
If this is the last message, say it is the last check-in and they can reply any time.
Do not add an opt-out line (it is added automatically).
Return JSON: {{"subject": "...", "body": "..."}}"""

TEMPLATES = {
    1: "Hi {first_name}, just checking in from {brand}. Would you like to try a free session this week? Reply here and I'll book a slot that suits you.",
    2: "Hi {first_name}, still happy to help you get started. A free trial session is the easiest way to see if it fits, with no commitment. Want me to book one?",
    3: "Hi {first_name}, this is my last check-in. Whenever you're ready to start, just reply here and I'll help you pick a plan. Take care!",
}
TRIAL_TEMPLATES = {   # by trial outcome and attempt; attempt 3 uses the generic last check-in
    "attended": {
        1: "Hi {first_name}, hope you enjoyed your session at {brand}! How did it go? If you'd like, reply here and I'll help you pick the plan that fits what you want to do next.",
        2: "Hi {first_name}, following up after your session at {brand}. If you've decided how you'd like to continue, reply here and I'll set the plan up; if not, happy to answer any questions.",
    },
    "no_show": {
        1: "Hi {first_name}, we missed you at your {brand} trial session, no problem at all. Reply with a day and time that suits you and I'll rebook it.",
        2: "Hi {first_name}, the offer to rebook your free {brand} session is still open. Reply with a day and time and I'll take care of it.",
    },
}
TRIAL_WORDING = {"booked": "booked for {slot}, not yet held", "attended": "attended on {slot}", "no_show": "missed (booked for {slot})",
                 "cancelled": "cancelled"}
STYLE = {"whatsapp": "chat message, under 60 words, no subject needed", "sms": "under 300 characters",
         "email": "short email, under 120 words, with a subject line"}


def latest_trial(session: Session, lead_id: int) -> Trial | None:
    return session.scalar(select(Trial).where(Trial.lead_id == lead_id).order_by(Trial.created_at.desc(), Trial.id.desc()))


def _context(session: Session, lead: Lead) -> dict:
    conv = session.scalar(select(Conversation).where(Conversation.lead_id == lead.id, Conversation.summary.is_not(None))
                          .order_by(Conversation.started_at.desc()))
    profile = lead.profile_json or {}
    plan = profile.get("recommended_plan")
    trial = latest_trial(session, lead.id)
    return {
        "summary": conv.summary if conv else "no summary",
        "objection": profile.get("open_objection") or (profile.get("objections") or ["none"])[-1],
        "plan": f"{plan.get('plan')} {plan.get('duration_months') or ''} months".strip() if isinstance(plan, dict) else "not decided",
        "trial": TRIAL_WORDING.get(trial.status, trial.status).format(slot=trial.slot) if trial else "none booked",
        "trial_status": trial.status if trial else None,
        "last_channel": conv.channel if conv else None,
    }


TRIAL_OUTCOMES = ("attended", "no_show", "cancelled")


def set_trial_outcome(session: Session, trial: Trial, status: str, followup_in_hours: int | None = None) -> Followup | None:
    """Record attended / no_show / cancelled and line up the matching follow-up.

    Attended → a follow-up next day that asks how it went and moves to a plan. No-show → a follow-up in two
    hours offering to rebook. Cancelled → nothing new. Any pending generic follow-up is replaced so the lead
    does not get "want to try a free session?" after they have just been to one.
    """
    if status not in TRIAL_OUTCOMES:
        raise ValueError(f"status must be one of {TRIAL_OUTCOMES}")
    trial.status, trial.outcome_at = status, utcnow()
    lead = session.get(Lead, trial.lead_id)
    delay = {"attended": 24, "no_show": 2}.get(status) if followup_in_hours is None else followup_in_hours
    if delay is None or lead.status in ("converted", "lost", "opted_out"):
        return None
    for fu in session.scalars(select(Followup).where(Followup.lead_id == lead.id, Followup.status == "pending")):
        fu.status = "cancelled"
        fu.context_json = {**(fu.context_json or {}), "stopped": f"replaced: trial {status}"}
    fu = Followup(lead_id=lead.id, due_at=utcnow() + timedelta(hours=delay), channel=lead.preferred_channel or "email",
                  reason=f"trial {status}", attempt_no=1, context_json={"trial_id": trial.id, "trial_status": status})
    session.add(fu)
    session.flush()
    return fu


def compose(session: Session, router: Router, lead: Lead, fu: Followup, channel: str, ctx: dict) -> tuple[str, str, str]:
    """Returns (subject, body, source) where source is 'model' or 'template'."""
    cfg = settings.config()
    brand = cfg["business"]["brand"]
    first = lead.name.split()[0]
    max_attempts = cfg["followups"]["max_attempts"]
    try:
        res = router.chat(session, [{"role": "user", "content": PROMPT.format(
            attempt=fu.attempt_no, max_attempts=max_attempts, brand=brand, channel=channel,
            style=STYLE.get(channel, "short"), first_name=first, **{k: ctx[k] for k in ("summary", "objection", "plan", "trial")})}],
            purpose="followup", json_mode=True)
        data = parse_json(res.content)
        subject, body = str(data.get("subject") or f"{brand}: checking in"), str(data.get("body") or "")
        if body and not amounts_in_reply(subject + " " + body):
            return subject, body, "model"
    except (LLMUnavailable, json.JSONDecodeError):
        pass
    template = TRIAL_TEMPLATES.get(ctx.get("trial_status") or "", {}).get(fu.attempt_no) or TEMPLATES.get(min(fu.attempt_no, 3))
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
