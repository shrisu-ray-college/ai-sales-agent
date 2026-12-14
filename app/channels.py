"""Outbound messages. Every channel goes through send(), which applies the opt-out
and consent gate and records the attempt in the outbox, including blocked ones.

Channels are simulated (the outbox is what a real WhatsApp/SMS provider would
receive). Email can optionally be delivered for real, but only to TEST_INBOX:
a lead's own address is never used. To add a real channel, add a function with
the same signature as _deliver_email and register it in DELIVERERS.
"""
import smtplib
from email.message import EmailMessage

from sqlalchemy.orm import Session

from app import settings
from app.leads import can_send_outbound
from app.models import Lead, Outbox

OUTBOUND_CHANNELS = ("email", "whatsapp", "sms")
OPT_OUT_FOOTER = "Reply STOP to stop these messages."


def send_test_inbox_email(subject: str, text: str, html: str | None = None) -> tuple[str, str | None]:
    """Email TEST_INBOX (and only TEST_INBOX). Returns (status, error)."""
    if not (settings.SMTP_HOST and settings.TEST_INBOX):
        return "simulated", None
    msg = EmailMessage()
    msg["From"] = settings.SMTP_USER or settings.TEST_INBOX
    msg["To"] = settings.TEST_INBOX
    msg["Subject"] = subject
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=20) as smtp:
            smtp.starttls()
            if settings.SMTP_USER:
                smtp.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            smtp.send_message(msg)
        return "delivered_test_inbox", None
    except (OSError, smtplib.SMTPException) as exc:
        return "failed", f"{type(exc).__name__}: {exc}"


def _deliver_email(lead: Lead, subject: str, body: str) -> tuple[str, str | None]:
    return send_test_inbox_email(f"[demo for {lead.name}] {subject}", body)


DELIVERERS = {"email": _deliver_email}


def address_for(lead: Lead, channel: str) -> str | None:
    return lead.email if channel == "email" else lead.phone


def send(session: Session, lead: Lead, channel: str, subject: str, body: str,
         followup_id: int | None = None) -> Outbox:
    body = f"{body.rstrip()}\n\n{OPT_OUT_FOOTER}"
    row = Outbox(lead_id=lead.id, followup_id=followup_id, channel=channel,
                 to_address=address_for(lead, channel), subject=subject, body=body)
    if channel not in OUTBOUND_CHANNELS or not can_send_outbound(lead, channel):
        row.status, row.error = "blocked", "opted out or no consent for this channel"
    else:
        deliver = DELIVERERS.get(channel)
        row.status, row.error = deliver(lead, subject, body) if deliver else ("simulated", None)
    session.add(row)
    session.flush()
    return row


def pick_channel(lead: Lead, last_channel: str | None = None) -> str | None:
    """Preferred and consented; else the channel they last used; else any consented outbound channel."""
    consented = [c for c in (lead.consent_channels or []) if c in OUTBOUND_CHANNELS]
    for candidate in (lead.preferred_channel, last_channel):
        if candidate in consented:
            return candidate
    return consented[0] if consented else None
