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

    cfg = llm.settings.config()["llm"]
    chain = llm.fallback_targets(cfg)
    primary, fallback = cfg["primary"]["provider"], chain[0]["provider"]
    assert primary != fallback                       # the fallback is on another provider (D-04)
    assert [t["provider"] for t in chain] == ["groq", "deepseek"]
    for t in chain:
        monkeypatch.setattr(llm.settings, llm.provider(t["provider"])["key_env"], "k")

    def fake_call(self, session, target, *a):
        seen.append(target["provider"])
        if target["provider"] in (primary, fallback):
            raise RuntimeError("503 from provider")
        return llm.LLMResult(content="hello", model=target["model"])

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    res = llm.Router().chat(s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert res.used_fallback and res.content == "hello" and res.model == "deepseek-flash"
    assert seen == [primary] * (1 + cfg["max_retries"]) + ["groq", "deepseek"]     # the chain, in order
    # a fallback without a key is skipped; the first one is kept so the error names it
    monkeypatch.setattr(llm.settings, "DEEPSEEK_API_KEY", "")
    assert [t["provider"] for t in llm.Router().fallbacks(cfg)] == ["groq"]
    monkeypatch.setattr(llm.settings, "GROQ_API_KEY", "")
    assert [t["provider"] for t in llm.Router().fallbacks(cfg)] == ["groq"]
    assert s.scalar(select(func.count()).select_from(LLMCall).where(LLMCall.ok.is_(False))) == 4   # 3 primary + groq


class _RateLimited(Exception):
    """Shaped like openai.RateLimitError: status_code, response.headers, body."""
    status_code = 429

    def __init__(self, retry_after=None, body=None):
        super().__init__("429 Too Many Requests")
        self.response = type("R", (), {"headers": {"retry-after": retry_after} if retry_after else {}})()
        self.body = body


def test_router_waits_out_a_short_rate_limit_before_falling_back(s, monkeypatch):
    slept, calls = [], []
    monkeypatch.setattr(llm.time, "sleep", lambda n: slept.append(n))

    def fake_call(self, session, target, *a):
        calls.append(target["model"])
        if len(calls) == 1:
            raise _RateLimited(retry_after="7")
        return llm.LLMResult(content="ok", model=target["model"])

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    res = llm.Router(primary={"provider": "gemini", "model": "m1"}, fallback={"provider": "groq", "model": "m2"}).chat(
        s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert not res.used_fallback and calls == ["m1", "m1"] and slept == [7.5]


def test_router_switches_at_once_when_the_wait_is_long(s, monkeypatch):
    """A daily quota (Retry-After of an hour, or Gemini's retryDelay) is not worth waiting for."""
    slept, calls = [], []
    monkeypatch.setattr(llm.time, "sleep", lambda n: slept.append(n))

    def fake_call(self, session, target, *a):
        calls.append(target["model"])
        if target["model"] == "m1":
            raise _RateLimited(body={"error": {"details": [{"retryDelay": "3600s"}]}})
        return llm.LLMResult(content="ok", model=target["model"])

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    res = llm.Router(primary={"provider": "gemini", "model": "m1"}, fallback={"provider": "groq", "model": "m2"}).chat(
        s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert res.used_fallback and calls == ["m1", "m1", "m1", "m2"]
    assert all(n < 5 for n in slept)                 # only the normal backoff, never the hour


def test_side_jobs_go_to_the_model_configured_for_their_purpose(s, monkeypatch):
    """Slot extraction and the analysis run on llm.by_purpose's lite model, even for an eval router whose primary is
    the model under test; chat stays on the primary; the fallback covers both."""
    cfg = llm.settings.config()["llm"]
    assert cfg["by_purpose"]["slots"]["model"] == cfg["by_purpose"]["analyzer"]["model"] != cfg["primary"]["model"]
    calls = []

    def fake_call(self, session, target, messages, purpose, *a):
        calls.append((purpose, target["model"]))
        if purpose == "analyzer" and target["model"] != "fb":
            raise RuntimeError("boom")
        return llm.LLMResult(content="{}", model=target["model"])

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    monkeypatch.setattr(llm.time, "sleep", lambda n: None)
    router = llm.Router(primary={"provider": "groq", "model": "under-test"}, fallback={"provider": "gemini", "model": "fb"})
    lite = cfg["by_purpose"]["slots"]["model"]
    assert router.target_for("slots")["model"] == lite and router.target_for("chat")["model"] == "under-test"
    assert llm.Router().target_for("report")["model"] == cfg["primary"]["model"]
    for purpose in ("chat", "slots", "analyzer"):
        router.chat(s, [{"role": "user", "content": "hi"}], purpose=purpose)
    assert calls == [("chat", "under-test"), ("slots", lite)] + [("analyzer", lite)] * (1 + cfg["max_retries"]) + [("analyzer", "fb")]


def test_gemini_thought_signatures_round_trip_on_tool_calls(s, monkeypatch):
    """Gemini 3+ signs a step's function call (tool_calls[].extra_content.google.thought_signature) and rejects the
    next request unless it comes back; a call another model made gets Google's documented dummy instead."""
    from openai.types.chat import ChatCompletionMessageToolCall
    requests = []

    class FakeCompletions:
        def create(self, **kwargs):
            requests.append(kwargs)
            usage = type("U", (), {"prompt_tokens": 1, "completion_tokens": 1})()
            tc = ChatCompletionMessageToolCall.model_validate({
                "id": "c1", "type": "function", "function": {"name": "get_pricing", "arguments": "{\"plan\": \"pro\"}"},
                "extra_content": {"google": {"thought_signature": "sig-123"}}})
            msg = type("M", (), {"content": None, "tool_calls": [tc]})()
            return type("Resp", (), {"usage": usage, "choices": [type("C", (), {"message": msg})()]})()

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    import openai
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "g")
    gemini = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
    res = llm.Router(primary=gemini, fallback=gemini).chat(s, [{"role": "user", "content": "price?"}], purpose="chat")
    assert res.tool_calls[0].extra == {"extra_content": {"google": {"thought_signature": "sig-123"}}}
    assert res.as_message()["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig-123"}}
    # the next request to Gemini carries it; a signature-less call from another model gets the dummy
    history = [{"role": "user", "content": "price?"}, res.as_message(),
               {"role": "tool", "tool_call_id": "c1", "content": "{}"},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "book_trial", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "c2", "content": "{}"}]
    llm.Router(primary=gemini, fallback=gemini).chat(s, history, purpose="chat")
    sent = requests[-1]["messages"]
    assert sent[1]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig-123"}}
    assert sent[3]["tool_calls"][0]["extra_content"] == llm.SKIP_SIGNATURE
    assert "extra_content" not in history[3]["tool_calls"][0]           # the caller's messages are not changed
    # other providers get the plain OpenAI shape
    monkeypatch.setattr(llm.settings, "GROQ_API_KEY", "k")
    llm.Router(primary={"provider": "groq", "model": "m"}, fallback=gemini).chat(s, history, purpose="chat")
    assert "extra_content" not in requests[-1]["messages"][3]["tool_calls"][0]


def test_router_waits_out_a_capacity_error_before_falling_back(s, monkeypatch):
    """Gemini's 503 'experiencing high demand' is a short wait (config overload_wait_seconds), not a fallback."""
    slept, calls = [], []
    monkeypatch.setattr(llm.time, "sleep", lambda n: slept.append(n))

    class Overloaded(Exception):
        status_code = 503

    def fake_call(self, session, target, *a):
        calls.append(target["model"])
        if len(calls) == 1:
            raise Overloaded("Error code: 503 - This model is currently experiencing high demand.")
        return llm.LLMResult(content="ok", model=target["model"])

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    res = llm.Router(primary={"provider": "gemini", "model": "m1"}, fallback={"provider": "groq", "model": "m2"}).chat(
        s, [{"role": "user", "content": "hi"}], purpose="chat")
    wait = llm.settings.config()["llm"]["overload_wait_seconds"]
    assert not res.used_fallback and calls == ["m1", "m1"] and slept == [wait + 0.5]
    assert llm._overloaded(Overloaded("x")) and llm._overloaded(RuntimeError("503 UNAVAILABLE")) and not llm._overloaded(RuntimeError("400 bad"))


def test_retry_after_parsing():
    assert llm._retry_after(_RateLimited(retry_after="12")) == 12.0
    assert llm._retry_after(_RateLimited(body="{'error': {'details': [{'retryDelay': '42.5s'}]}}")) == 42.5
    assert llm._retry_after(_RateLimited()) == 20.0            # a 429 without a hint: a short default wait
    assert llm._retry_after(RuntimeError("503")) is None


def test_providers_come_from_config_and_builtins(monkeypatch):
    assert llm.provider("groq")["base_url"].startswith("https://api.groq.com") and llm.provider("groq")["key_env"] == "GROQ_API_KEY"
    assert llm.provider("gemini")["base_url"].startswith("https://generativelanguage.googleapis.com")
    assert llm.provider("openai")["base_url"] is None
    assert llm.provider("acme") == {"base_url": None, "key_env": "ACME_API_KEY"}    # unknown name: conventional env var
    monkeypatch.setenv("ACME_API_KEY", "k")
    assert llm._api_key("acme") == "k"
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(llm.settings, "GROQ_API_KEY", "")
    status = llm.key_status()
    assert status["gemini"] is True and status["groq"] is False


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
    for name in ("OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY"):   # no network: "missing API key" fails fast
        monkeypatch.setattr(llm.settings, name, "")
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


def test_call_sends_provider_base_url_and_reasoning_effort(s, monkeypatch):
    """The request is shaped from the target: provider base URL, per-target temperature and reasoning effort."""
    seen = {}

    class FakeCompletions:
        def create(self, **kwargs):
            seen.update(kwargs)
            usage = type("U", (), {"prompt_tokens": 10, "completion_tokens": 5})()
            msg = type("M", (), {"content": "hi", "tool_calls": None})()
            return type("Resp", (), {"usage": usage, "choices": [type("C", (), {"message": msg})()]})()

    class FakeOpenAI:
        def __init__(self, **kwargs):
            seen["client"] = kwargs
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    import openai
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(llm.settings, "GROQ_API_KEY", "gk")
    target = {"provider": "groq", "model": "openai/gpt-oss-120b", "reasoning_effort": "low", "temperature": 0.7}
    res = llm.Router(primary=target, fallback=target).chat(s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert res.content == "hi" and res.model == "openai/gpt-oss-120b"
    assert seen["client"]["base_url"] == "https://api.groq.com/openai/v1" and seen["client"]["api_key"] == "gk"
    assert seen["temperature"] == 0.7 and seen["extra_body"] == {"reasoning_effort": "low"}
    row = s.scalar(select(LLMCall).where(LLMCall.model == "openai/gpt-oss-120b"))
    assert row.ok and row.input_tokens == 10 and row.cost_usd > 0          # priced from config.yaml
    gemma = {"provider": "gemini", "model": "gemma-4-26b-a4b-it", "extra_body": {"google": {"thinking_config": {"thinking_level": "minimal"}}}}
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "gem")
    seen.clear()
    llm.Router(primary=gemma, fallback=target).chat(s, [{"role": "user", "content": "hi"}], purpose="chat")
    assert seen["extra_body"] == {"google": {"thinking_config": {"thinking_level": "minimal"}}}   # no reasoning_effort for Gemma
    assert seen["client"]["base_url"].startswith("https://generativelanguage.googleapis.com")
