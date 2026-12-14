"""Analyzer, follow-up worker, outbox and the opt-out gate."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import agent, analyzer, channels, clock, followups, settings
from app.catalog import sync_products
from app.db import init_db, make_engine
from app.models import AppState, Conversation, Escalation, Followup, Lead, Message, Outbox, Trial, utcnow
from tests.conftest import FakeRouter, say

ANALYSIS = {
    "summary": "Wants weight loss classes, liked Elite but found it expensive.",
    "disposition": "interested_undecided", "intent": "exploring", "sentiment": "neutral",
    "objections": ["price", "made-up"], "products_discussed": ["elite", "pro"],
    "recommended_plan": {"plan": "elite", "duration_months": 6},
    "next_action": "followup", "followup_reason": "deciding between plans",
}
FOLLOWUP = {"subject": "Still thinking about Elite?", "body": "Hi Asha, a free class this week could help you decide."}


@pytest.fixture
def s():
    eng = make_engine("sqlite://")
    init_db(eng)
    with Session(eng) as session:
        sync_products(session)
        yield session


def make_lead(s, **kw) -> Lead:
    fields = dict(name="Asha Rao", email="asha@example.com", phone="+91 90000 00001", city="Pune",
                  segment="beginner", status="engaged", profile_json={},
                  consent_channels=["web", "email", "whatsapp"], preferred_channel="whatsapp")
    fields.update(kw)
    lead = Lead(**fields)
    s.add(lead)
    s.flush()
    return lead


def make_chat(s, lead) -> Conversation:
    conv = Conversation(lead_id=lead.id, channel="web")
    s.add(conv)
    s.flush()
    s.add_all([Message(conversation_id=conv.id, role="user", content="Elite looks good but pricey"),
               Message(conversation_id=conv.id, role="assistant", content="Happy to help you compare.")])
    s.flush()
    return conv


def router(**overrides):
    return FakeRouter(json_replies={"analyzer": ANALYSIS, "followup": FOLLOWUP, **overrides})


def forward(s, hours):
    clock.advance(s, hours)


def test_analyzer_writes_summary_and_schedules_first_followup(s):
    lead = make_lead(s)
    conv = make_chat(s, lead)
    r = analyzer.analyze(s, router(), conv.id)
    assert r["disposition"] == "interested_undecided"
    assert conv.summary.startswith("Wants weight loss")
    assert conv.objections == ["price"]                      # unknown labels dropped
    assert lead.profile_json["recommended_plan"]["plan"] == "elite"
    fu = s.scalar(select(Followup))
    assert fu.status == "pending" and fu.attempt_no == 1
    delta = clock.aware(fu.due_at) - utcnow()
    assert timedelta(hours=23) < delta <= timedelta(hours=24)


def test_database_facts_override_model(s):
    lead = make_lead(s)
    conv = make_chat(s, lead)
    s.add(Trial(lead_id=lead.id, conversation_id=conv.id, slot="Sat 7 AM"))
    s.flush()
    r = analyzer.analyze(s, router(analyzer={**ANALYSIS, "disposition": "not_interested"}), conv.id)
    assert r["disposition"] == "trial_booked" and lead.status != "lost"


def test_analyzer_survives_model_failure(s):
    from app.llm import LLMUnavailable
    lead = make_lead(s)
    conv = make_chat(s, lead)
    r = analyzer.analyze(s, router(analyzer=LLMUnavailable("down")), conv.id)
    assert conv.analyzed_at is not None and r["followup_due"]


def test_full_chain_three_attempts_then_lost(s):
    lead = make_lead(s)
    conv = make_chat(s, lead)
    rt = router()
    analyzer.analyze(s, rt, conv.id)

    assert followups.run_due(s, rt) == []                     # nothing due yet
    forward(s, 25)
    log = followups.run_due(s, rt)
    assert "follow-up 1 sent via whatsapp" in log[0]
    out = s.scalar(select(Outbox))
    assert out.status == "simulated" and out.body.endswith(channels.OPT_OUT_FOOTER)
    assert out.subject == FOLLOWUP["subject"]

    forward(s, 47)
    assert followups.run_due(s, rt) == []                     # attempt 2 is 48h after attempt 1
    forward(s, 2)
    assert "follow-up 2 sent" in followups.run_due(s, rt)[0]
    forward(s, 97)
    assert "follow-up 3 sent" in followups.run_due(s, rt)[0]
    assert s.scalar(select(func.count()).select_from(Followup).where(Followup.status == "pending")) == 0

    forward(s, 73)
    assert "marked lost" in followups.run_due(s, rt)[0]
    assert lead.status == "lost" and lead.profile_json["lost_reason"] == "no response"
    assert s.scalar(select(func.count()).select_from(Outbox)) == 3


def test_reply_cancels_pending_followup(s):
    lead = make_lead(s)
    analyzer.analyze(s, router(), make_chat(s, lead).id)
    agent.handle_message(s, lead.id, "ok tell me more", router=FakeRouter([say("Sure!")]))
    assert s.scalar(select(Followup.status)) == "cancelled"


def test_opt_out_gate_blocks_send_even_if_followup_exists(s):
    lead = make_lead(s, status="opted_out", opted_out_at=utcnow())
    s.add(Followup(lead_id=lead.id, due_at=utcnow(), channel="email", attempt_no=1, context_json={}))
    s.flush()
    log = followups.run_due(s, router())
    assert "BLOCKED" in log[0]
    assert s.scalar(select(Outbox.status)) == "blocked"
    assert s.scalar(select(Followup.status)) == "cancelled"


def test_stop_keyword_opts_out_and_cancels(s):
    lead = make_lead(s)
    analyzer.analyze(s, router(), make_chat(s, lead).id)
    out = agent.handle_message(s, lead.id, "STOP", router=FakeRouter())
    assert out["lead_status"] == "opted_out"
    assert s.scalar(select(func.count()).select_from(Followup).where(Followup.status == "pending")) == 0


def test_converted_lead_gets_no_followup(s):
    lead = make_lead(s)
    analyzer.analyze(s, router(), make_chat(s, lead).id)
    lead.status = "converted"
    forward(s, 25)
    assert "cancelled (converted)" in followups.run_due(s, router())[0]
    assert s.scalar(select(func.count()).select_from(Outbox)) == 0


def test_high_score_cold_lead_escalates_on_second_attempt(s):
    lead = make_lead(s, score=85)
    analyzer.analyze(s, router(), make_chat(s, lead).id)
    forward(s, 25)
    followups.run_due(s, router())
    assert s.scalar(select(func.count()).select_from(Escalation)) == 0
    forward(s, 49)
    followups.run_due(s, router())
    assert "not replying" in s.scalar(select(Escalation.reason))


def test_followup_with_price_uses_template(s):
    lead = make_lead(s)
    analyzer.analyze(s, router(), make_chat(s, lead).id)
    forward(s, 25)
    followups.run_due(s, router(followup={"subject": "Deal", "body": "Elite now only ₹999!"}))
    body = s.scalar(select(Outbox.body))
    assert "₹" not in body and body.startswith("Hi Asha, just checking in")


def test_channel_choice():
    lead = Lead(consent_channels=["web", "email"], preferred_channel="whatsapp")
    assert channels.pick_channel(lead) == "email"
    assert channels.pick_channel(Lead(consent_channels=["web"], preferred_channel="email")) is None
    assert channels.pick_channel(Lead(consent_channels=["web", "email", "sms"], preferred_channel=None), "sms") == "sms"


def test_real_email_goes_only_to_test_inbox(s, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)

    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")
    monkeypatch.setattr(settings, "TEST_INBOX", "me@test.inbox")
    monkeypatch.setattr(settings, "SMTP_USER", "")
    monkeypatch.setattr(channels.smtplib, "SMTP", FakeSMTP)
    lead = make_lead(s, preferred_channel="email")
    row = channels.send(s, lead, "email", "Hi", "Body")
    assert row.status == "delivered_test_inbox"
    assert sent[0]["To"] == "me@test.inbox" and "asha@example.com" not in str(sent[0])


def test_idle_conversation_is_closed_and_analysed(s):
    lead = make_lead(s)
    conv = make_chat(s, lead)
    forward(s, 1)
    log = followups.run_due(s, router())
    assert f"analysed conversation {conv.id}" in log[0]
    assert conv.ended_at is not None and conv.summary


def test_returning_lead_gets_previous_chat_analysed_first(s):
    lead = make_lead(s)
    conv = make_chat(s, lead)
    forward(s, 7)                                    # past the 6h session timeout
    rt = FakeRouter([say("Welcome back!")], json_replies={"analyzer": ANALYSIS})
    out = agent.handle_message(s, lead.id, "hi again", router=rt)
    assert conv.summary and out["conversation_id"] != conv.id


def test_clock_offset_persists(s):
    clock.set_offset(s, 30)
    s.flush()
    clock.set_offset.__globals__["_offset"] = timedelta(0)
    clock.load(s)
    assert clock.offset_hours() == 30 and s.get(AppState, clock.KEY).value == "30"
