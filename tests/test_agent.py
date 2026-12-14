"""Agent tests with a scripted fake model: rules must hold whatever the model says."""
import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import agent, guardrails, llm, tools
from app.catalog import sync_products
from app.leads import advance_status
from app.models import Escalation, Followup, Lead, LLMCall, Message, Payment
from tests.conftest import FakeRouter, call, fresh_engine, say


@pytest.fixture
def s():
    eng = fresh_engine()
    with Session(eng) as session:
        sync_products(session)
        session.add(Lead(name="Test Lead", city="Pune", segment="beginner", status="new",
                         profile_json={}, consent_channels=["web", "email"], preferred_channel="email"))
        session.flush()
        yield session


def lead_id(s):
    return s.scalar(select(Lead.id))


def escalations(s):
    return s.scalar(select(func.count()).select_from(Escalation))


def test_price_from_tool_passes(s):
    r = FakeRouter([call("get_pricing", plan="elite", duration_months=12), say("Elite for 12 months is ₹24,999.")])
    out = agent.handle_message(s, lead_id(s), "How much is Elite for a year?", router=r)
    assert out["reply"] == "Elite for 12 months is ₹24,999."
    assert out["tools"] == ["get_pricing"]
    assert escalations(s) == 0
    assert out["lead_status"] == "engaged"


def test_invented_price_is_regenerated(s):
    r = FakeRouter([say("Elite is just ₹1,999!"), call("get_pricing", plan="elite"), say("Elite starts at ₹3,999 a month.")])
    out = agent.handle_message(s, lead_id(s), "price?", router=r)
    assert out["reply"] == "Elite starts at ₹3,999 a month."
    assert any("price check failed" in e for e in out["events"])


def test_invented_price_twice_falls_back_and_escalates(s):
    r = FakeRouter([say("Only ₹999!"), say("Still ₹999!")])
    out = agent.handle_message(s, lead_id(s), "price?", router=r)
    assert out["reply"] == agent.PRICE_FALLBACK_REPLY
    assert escalations(s) == 1


def test_customer_number_is_not_a_verified_price(s):
    r = FakeRouter([say("Yes, Elite is ₹999."), say("Yes, Elite is ₹999.")])
    out = agent.handle_message(s, lead_id(s), "Elite is ₹999 right?", router=r)
    assert out["reply"] == agent.PRICE_FALLBACK_REPLY


def test_discount_capped_and_escalates_on_second_push(s):
    lid = lead_id(s)
    r1 = FakeRouter([call("check_discount", plan="elite", duration_months=3, requested_pct=30), say("I can't do 30%.")])
    out1 = agent.handle_message(s, lid, "30% off?", router=r1)
    result = json.loads(s.scalar(select(Message.content).where(Message.tool_name == "check_discount")))
    assert result["allowed"] is False and result["max_allowed_pct"] == 5
    assert result["alternatives"][0]["duration_months"] == 6
    assert escalations(s) == 0 and out1["events"] == []

    r2 = FakeRouter([call("check_discount", plan="elite", duration_months=3, requested_pct=25), say("The team will call you.")])
    out2 = agent.handle_message(s, lid, "come on, 25% then", router=r2)
    assert escalations(s) == 1
    assert any("discount above limit" in e for e in out2["events"])


def test_payment_link_rejects_discount_above_limit(s):
    ctx = tools.TurnContext(session=s, lead=s.get(Lead, lead_id(s)),
                            conversation=agent.get_or_start_conversation(s, s.get(Lead, lead_id(s))))
    assert "error" in tools.create_payment_link(ctx, plan="elite", duration_months=1, discount_pct=10)
    assert "error" in tools.create_payment_link(ctx, plan="pt_addon", duration_months=1)
    ok = tools.create_payment_link(ctx, plan="elite", duration_months=12, discount_pct=15)
    assert ok["amount"] == round(24999 * 0.85) and ok["url"].endswith(s.scalar(select(Payment.token)))
    assert "error" not in tools.create_payment_link(ctx, plan="pt_addon", duration_months=1)
    assert ctx.lead.status == "qualified"


def test_opt_out_phrase_needs_no_model_and_blocks_followups(s):
    lid = lead_id(s)
    r = FakeRouter([call("schedule_followup", in_hours=24, reason="deciding"), say("Sure, I'll check back tomorrow.")])
    agent.handle_message(s, lid, "let me think about it", router=r)
    assert s.scalar(select(Followup.status)) == "pending"

    silent = FakeRouter([])
    out = agent.handle_message(s, lid, "Please stop messaging me", router=silent)
    assert out["reply"] == agent.OPT_OUT_REPLY and silent.chat_calls == 0
    assert out["lead_status"] == "opted_out"
    assert s.scalar(select(Followup.status)) == "cancelled"

    ctx = tools.TurnContext(session=s, lead=s.get(Lead, lid), conversation=agent.get_or_start_conversation(s, s.get(Lead, lid)))
    assert tools.schedule_followup(ctx, in_hours=24, reason="x")["scheduled"] is False


def test_human_request_and_medical_escalate(s):
    lid = lead_id(s)
    out = agent.handle_message(s, lid, "can I talk to a human please", router=FakeRouter([]))
    assert out["reply"] == agent.HUMAN_REPLY and escalations(s) == 1
    agent.handle_message(s, lid, "I had knee surgery last year, is that ok?", router=FakeRouter([say("A trainer will call you.")]))
    reasons = s.scalar(select(Escalation.reason))
    assert "medical" in reasons


def test_angry_twice_escalates(s):
    lid = lead_id(s)
    for _ in range(2):
        agent.handle_message(s, lid, "this is useless", router=FakeRouter([say("Sorry about that.")], sentiment="angry"))
    assert "upset" in s.scalar(select(Escalation.reason))


def test_model_down_gives_graceful_reply(s):
    out = agent.handle_message(s, lead_id(s), "hi", router=FakeRouter([llm.LLMUnavailable("down")]))
    assert out["reply"] == agent.FAILURE_REPLY and escalations(s) == 1


def test_slots_saved_to_profile(s):
    lid = lead_id(s)
    agent.handle_message(s, lid, "I want to lose weight, budget 3000",
                         router=FakeRouter([say("Great goal!")], slots={"goal": "weight loss", "budget_inr_per_month": 3000}))
    lead = s.get(Lead, lid)
    assert lead.profile_json["goal"] == "weight loss" and lead.score > 0


def test_router_retries_then_falls_back(s, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    seen = []

    def fake_call(self, session, target, *a):
        seen.append(target["provider"])
        if target["provider"] == "openai":
            raise RuntimeError("503 from provider")
        return llm.LLMResult(content="hello", model=target["model"])

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    res = llm.Router().chat(s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert res.used_fallback and res.content == "hello"
    assert seen == ["openai", "openai", "openai", "groq"]
    assert s.scalar(select(func.count()).select_from(LLMCall).where(LLMCall.ok.is_(False))) == 3


def test_failure_injection_skips_primary_immediately(s, monkeypatch):
    monkeypatch.setitem(llm.FAILURE_INJECTION, "primary_down", True)
    monkeypatch.setattr(llm.Router, "_call", lambda self, session, target, *a: llm.LLMResult(content="ok", model=target["model"]))
    res = llm.Router().chat(s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert res.used_fallback
    assert s.scalar(select(LLMCall.error)) == "RuntimeError: simulated primary outage"


def test_status_never_moves_backwards():
    lead = Lead(status="trial_booked")
    advance_status(lead, "engaged")
    assert lead.status == "trial_booked"
    advance_status(lead, "lost")
    assert lead.status == "lost"
    lead.status = "opted_out"
    advance_status(lead, "engaged")
    assert lead.status == "opted_out"


def test_guardrail_helpers():
    assert guardrails.amounts_in_reply("Elite is ₹24,999 or Rs. 3999/month, INR 499") == [24999, 3999, 499]
    assert guardrails.unverified_amounts("₹2,083 per month", {2083.0}) == []
    assert guardrails.unverified_amounts("₹2,000 per month", {2083.0}) == [2000]
    scrubbed = guardrails.scrub_pii("card 4111 1111 1111 1111, aadhaar 1234 5678 9012, pan ABCDE1234F")
    assert "4111" not in scrubbed and "5678" not in scrubbed and "ABCDE1234F" not in scrubbed


def test_tool_failure_is_returned_to_model_not_raised(s, monkeypatch):
    """A tool that blows up (provider error, bad data) becomes an error result the model can recover from."""
    def boom(ctx, query):
        raise RuntimeError("embeddings provider down")

    monkeypatch.setitem(tools.TOOLS, "search_kb", boom)
    r = FakeRouter([call("search_kb", query="pause"), say("Let me check that and get back to you.")])
    out = agent.handle_message(s, lead_id(s), "can I pause?", router=r)
    assert out["reply"] == "Let me check that and get back to you."
    assert any("search_kb failed" in e for e in out["events"])
    tool_msg = s.scalar(select(Message.content).where(Message.tool_name == "search_kb"))
    assert "error" in json.loads(tool_msg)


def test_prompt_version_is_stored_on_chat_calls(s, monkeypatch):
    from app.prompts import PROMPT_VERSION
    monkeypatch.setattr(llm.settings, "OPENAI_API_KEY", "")     # no network: "missing API key" fails fast
    monkeypatch.setattr(llm.settings, "GROQ_API_KEY", "")
    assert PROMPT_VERSION.startswith("p-") and len(PROMPT_VERSION) == 10
    r = FakeRouter([say("Hello! What is your fitness goal?")])
    out = agent.handle_message(s, lead_id(s), "hi", router=r)
    assert out["prompt_version"] == PROMPT_VERSION
    # the real router writes it on every llm_calls row, failed attempts included
    with pytest.raises(llm.LLMUnavailable):
        llm.Router(primary={"provider": "openai", "model": "m1"}, fallback={"provider": "groq", "model": "m2"}).chat(
            s, [{"role": "user", "content": "x"}], purpose="chat", prompt_version=PROMPT_VERSION)
    rows = list(s.scalars(select(LLMCall).where(LLMCall.purpose == "chat")))
    assert rows and all(c.prompt_version == PROMPT_VERSION for c in rows)
