"""Lead state changes shared by tools, the agent and the API.

Status only moves forward through the funnel, except for the terminal states
lost and opted_out, which can be set at any time. Converted is set only by a paid
payment, never by the model.
"""
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import Escalation, Followup, Lead, utcnow

FUNNEL_RANK = {"new": 0, "engaged": 1, "qualified": 2, "trial_booked": 3, "converted": 4}


def advance_status(lead: Lead, new_status: str) -> None:
    """Move a lead forward in the funnel; never backwards, never out of a terminal state."""
    if lead.status in ("opted_out", "converted"):
        return
    if new_status in ("lost", "opted_out"):
        lead.status = new_status
        return
    current = FUNNEL_RANK.get(lead.status, -1)   # lost/escalated leads who come back re-enter the funnel
    if FUNNEL_RANK.get(new_status, -1) > current:
        lead.status = new_status


def cancel_pending_followups(session: Session, lead_id: int) -> int:
    res = session.execute(
        update(Followup)
        .where(Followup.lead_id == lead_id, Followup.status == "pending")
        .values(status="cancelled")
    )
    return res.rowcount or 0


def opt_out(session: Session, lead: Lead) -> int:
    """Opt a lead out of all outbound contact. Returns number of follow-ups cancelled."""
    lead.status = "opted_out"
    lead.opted_out_at = utcnow()
    return cancel_pending_followups(session, lead.id)


def can_send_outbound(lead: Lead, channel: str) -> bool:
    """The single gate every outbound message must pass."""
    return lead.opted_out_at is None and lead.status != "opted_out" and channel in (lead.consent_channels or [])


def escalate(session: Session, lead: Lead, conversation_id: int | None, reason: str) -> Escalation:
    """Open a handoff to the human team. Re-uses an open escalation for the same conversation."""
    existing = session.scalar(
        select(Escalation).where(
            Escalation.lead_id == lead.id,
            Escalation.conversation_id == conversation_id,
            Escalation.status == "open",
        )
    )
    if existing:
        if reason not in existing.reason:
            existing.reason = f"{existing.reason}; {reason}"
        return existing
    esc = Escalation(lead_id=lead.id, conversation_id=conversation_id, reason=reason)
    session.add(esc)
    session.flush()
    return esc
