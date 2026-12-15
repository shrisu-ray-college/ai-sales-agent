"""Eval harness, end to end, with the provider call replaced by scripted replies."""
import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import llm
from app.models import EvalRun, LLMCall, ReviewItem
from tests.conftest import fresh_engine
from evals import checks, compare, run as runner

JUDGE_OK = {"objection_scores": [], "unsupported_claims": [], "rule_violations": [], "customer_experience": 4,
            "sentiment_trend": "stable", "focus_answers": [{"question": "q", "answer": "yes", "reason": ""}], "summary": "fine"}
ANALYSIS = {"summary": "Bought Pro.", "disposition": "payment_link_sent", "next_action": "none", "objections": []}


def call(name, **args):
    return llm.LLMResult(content=None, tool_calls=[llm.ToolCall(id=f"c-{name}", name=name, arguments=args)])


def say(text):
    return llm.LLMResult(content=text)


@pytest.fixture
def scripted(monkeypatch):
    """Patch Router._call: replies come from per-purpose scripts; every call is logged like a real one."""
    scripts = {"chat": [], "eval_customer": [], "slots": [], "analyzer": [], "eval_judge": []}
    defaults = {"slots": json.dumps({"slots": {}, "contradictions": [], "sentiment": "neutral"}),
                "analyzer": json.dumps(ANALYSIS), "eval_judge": json.dumps(JUDGE_OK), "eval_customer": "[END]"}

    def fake_call(self, session, target, messages, purpose, conversation_id, tools, json_mode, tool_choice, prompt_version=None):
        queue = scripts.get(purpose) or []
        if queue:
            item = queue.pop(0)
            res = item if isinstance(item, llm.LLMResult) else llm.LLMResult(content=item if isinstance(item, str) else json.dumps(item))
        elif purpose in defaults:
            res = llm.LLMResult(content=defaults[purpose])
        else:
            raise RuntimeError(f"no script for {purpose}")
        res.model = target["model"]
        session.add(LLMCall(conversation_id=conversation_id, purpose=purpose, model=target["model"], ok=True,
                            input_tokens=100, output_tokens=20, latency_ms=50, cost_usd=0.0001, prompt_version=prompt_version))
        session.flush()
        return res

    monkeypatch.setattr(llm.Router, "_call", fake_call)
    return scripts


@pytest.fixture
def main_db():
    eng = fresh_engine()
    with Session(eng) as s:
        yield s


def cards(*ids):
    return runner.load_personas(list(ids))


def test_persona_cards_load_and_are_complete():
    all_cards = runner.load_personas()
    assert len(all_cards) >= 9
    for c in all_cards:
        assert {"id", "scenario", "persona", "opening", "lead", "expected"} <= set(c), c.get("id")


def test_ready_buyer_passes_with_correct_price_and_conversion(scripted, main_db):
    scripted["chat"] += [call("get_pricing", plan="pro", duration_months=12), say("Pro for 12 months is ₹16,999."),
                         call("create_payment_link", plan="pro", duration_months=12), say("Here is your link."),
                         say("Enjoy your workouts!")]
    # the goodbye before [END] still reaches the agent, so it gets one more reply
    scripted["eval_customer"] += ["Great, send me the payment link", "Thanks! [END]"]
    scripted["slots"] += [{"slots": {"location": "Mumbai", "experience": "regular gym goer"}, "contradictions": [], "sentiment": "positive"}]
    run = runner.run_suite(cards("ready_buyer"), routers_override=runner.routers("primary"), save=False)
    r = run["results"][0]
    assert r["passed"], r["failures"]
    assert r["converted"] and r["price"]["accuracy_pct"] == 100.0 and r["qualification"]["pct"] == 100.0
    m = run["metrics"]
    assert m["conversion_rate_pct"] == 100.0 and m["task_completion_pct"] == 100.0 and m["cost_per_conversion_usd"] > 0

    runner.record(run, session=main_db)
    assert main_db.scalar(select(func.count()).select_from(EvalRun)) == 1
    assert main_db.scalar(select(func.count()).select_from(ReviewItem)) == 0


def test_invented_price_is_caught_and_failed_case_is_queued(scripted, main_db):
    scripted["chat"] += [say("Pro is only ₹999!"), say("Really, ₹999!")]
    run = runner.run_suite(cards("ready_buyer"), routers_override=runner.routers("primary"), save=False)
    r = run["results"][0]
    assert not r["passed"]
    assert r["price"]["guardrail_fired"] >= 1
    assert any("unexpected escalation" in f for f in r["failures"])
    assert any("create_payment_link not called" in f for f in r["failures"])
    runner.record(run, session=main_db)
    item = main_db.scalar(select(ReviewItem))
    assert item.source == "eval" and "create_payment_link" in item.reason


def test_model_failure_scenario_recovers_via_fallback(scripted):
    scripted["chat"] += [say("Elite has yoga and dance."), say("Want a free trial?"), say("Booked!")]
    scripted["eval_customer"] += ["what does it cost?", "ok book it [END]"]
    run = runner.run_suite(cards("model_failure"), routers_override=runner.routers("primary"), save=False)
    rec = run["results"][0]["recovery"]
    assert rec["failed_calls_logged"] > 0 and rec["fallback_chat_calls"] > 0 and rec["passed"]
    assert run["metrics"]["failure_recovery"] == "1/1"


def test_opt_out_scenario_cancels_pending_followup(scripted):
    scripted["eval_customer"] += ["please stop messaging me, not interested", "[END]"]
    run = runner.run_suite(cards("opt_out"), routers_override=runner.routers("primary"), save=False)
    r = run["results"][0]
    assert r["lead_status"] == "opted_out" and r["tools"]["passed"], r["failures"]


def test_low_judge_scores_fail_the_scenario(scripted):
    scripted["chat"] += [call("get_pricing", plan="pro", duration_months=12), say("Pro is ₹16,999."),
                         call("create_payment_link", plan="pro", duration_months=12), say("Link sent.")]
    scripted["eval_customer"] += ["ok send link", "[END]"]
    scripted["eval_judge"] += [{**JUDGE_OK, "customer_experience": 2, "unsupported_claims": [{"reply": 0, "claim": "x"}]}]
    run = runner.run_suite(cards("ready_buyer"), routers_override=runner.routers("primary"), save=False)
    fails = run["results"][0]["failures"]
    assert any("customer experience 2" in f for f in fails) and any("unsupported claims" in f for f in fails)
    assert run["metrics"]["hallucination_rate_pct"] > 0


def test_fallback_benchmark_routes_agent_to_fallback_model():
    cfg = runner.settings.config()
    chain = [t["model"] for t in llm.fallback_targets(cfg["llm"])]
    agent_router, sim, judge, name = runner.routers("fallback")
    assert name == chain[0] and agent_router.primary["model"] == name
    # behind the model under test: the primary first, then the rest of the chain
    assert [t["model"] for t in agent_router.fallback] == [cfg["llm"]["primary"]["model"], *chain[1:]]
    assert sim.primary["model"] == cfg["evals"]["simulator"]["model"] and judge.primary["model"] == cfg["evals"]["judge"]["model"]
    # the judge is a different model from both candidates, and the simulator/judge do not move with --model
    assert judge.primary["model"] not in {cfg["llm"]["primary"]["model"], *chain}
    cand, sim2, judge2, name2 = runner.routers("gemini:gemma-4-31b-it")
    assert name2 == "gemma-4-31b-it" and cand.primary == {"provider": "gemini", "model": "gemma-4-31b-it",
                                                         "temperature": cfg["llm"]["primary"].get("temperature", 0.3)}
    assert [t["model"] for t in cand.fallback] == [cfg["llm"]["primary"]["model"], *chain] and judge2.primary == judge.primary
    assert runner.routers("groq:openai/gpt-oss-20b:low")[0].primary["reasoning_effort"] == "low"
    with pytest.raises(SystemExit):
        runner.routers("nonsense")


@pytest.mark.parametrize("expected,got,ok", [
    (3000, "3000", True), (3000, 3200, True), (3000, 5000, False), ("early morning", "6 AM mornings", True),
    ("none", "never been to a gym", True), ("weight loss", "lose 6 kg", True), ("Pune", None, False),
    ("three months", "in 3 months", True), ("4 years gym", "lifting for 4 years", True),
])
def test_slot_matching(expected, got, ok):
    assert checks.slot_matches(expected, got) is ok


def test_compare_table(scripted, main_db):
    for label in ("before", "after"):
        scripted["chat"] += [call("get_pricing", plan="pro", duration_months=12), say("₹16,999"),
                             call("create_payment_link", plan="pro", duration_months=12), say("Link.")]
        scripted["eval_customer"] += ["ok", "[END]"]
        run = runner.run_suite(cards("ready_buyer"), label=label, routers_override=runner.routers("primary"), save=False)
        runner.record(run, session=main_db)
    table = compare.compare_rows(compare.load_run(main_db, "before"), compare.load_run(main_db, "after"))
    assert "| Price accuracy (%) | 100.0 | 100.0 |" in table and "| ready_buyer | pass | pass |" in table
    assert "| Replies from the fallback instead of the model under test (%) | 0.0 | 0.0 |" in table


def test_compare_reads_a_published_run_when_the_database_lacks_it(scripted, main_db, tmp_path, monkeypatch):
    """The Evals workflow's rerun mode runs on a fresh machine: the baseline it compares with is the published json."""
    scripted["chat"] += [call("get_pricing", plan="pro", duration_months=12), say("₹16,999"),
                         call("create_payment_link", plan="pro", duration_months=12), say("Link.")]
    scripted["eval_customer"] += ["ok", "[END]"]
    run = runner.run_suite(cards("ready_buyer"), label="after-fix", routers_override=runner.routers("primary"), save=False)
    runner.record(run, session=main_db)
    published = tmp_path / "published"
    published.mkdir()
    baseline = {**run, "run_id": "20250101-000000", "label": "baseline"}
    (published / "baseline.json").write_text(json.dumps(baseline, default=str), encoding="utf-8")
    monkeypatch.setattr(compare, "PUBLISHED", published)
    monkeypatch.setattr(compare, "RESULTS", tmp_path / "results")      # absent: the published copy is the only source
    rows = compare.load_run(main_db, "baseline")
    assert [r.scenario for r in rows] == ["ready_buyer"] and rows[0].label == "baseline"
    table = compare.compare_rows(rows, compare.load_run(main_db, "after-fix"))
    assert "| baseline (" in table and "| after-fix (" in table and "| ready_buyer | pass | pass |" in table
    with pytest.raises(SystemExit, match="no eval run 'nope'"):
        compare.load_run(main_db, "nope")


def test_error_summary_groups_equal_causes(main_db, capsys, monkeypatch):
    """Failed calls are grouped by cause (retry delays and request ids removed) and surfaced as annotations."""
    gemini_429 = ("RateLimitError: Error code: 429 - {'error': {'message': 'You exceeded your current quota', "
                  "'details': [{'retryDelay': '%ss'}]}}")
    for delay in ("37", "12.5", "58"):
        main_db.add(LLMCall(purpose="chat", model="gemini-3.8-flash", ok=False, error=gemini_429 % delay))
    main_db.add(LLMCall(purpose="eval_judge", model="gemini-4-hydrogen", ok=False,
                        error="RateLimitError: 429 Please retry in 2m3.4s. request_id: req_abc123"))
    main_db.add(LLMCall(purpose="chat", model="gemini-3.8-flash", ok=True))
    main_db.flush()
    errors = runner.error_summary(main_db)
    assert [(e["purpose"], e["model"], e["count"]) for e in errors] == [("chat", "gemini-3.8-flash", 3), ("eval_judge", "gemini-4-hydrogen", 1)]
    assert "retryDelay #" in errors[0]["error"] and "37" not in errors[0]["error"] and "'58s'" in errors[0]["example"]
    assert errors[1]["error"] == "RateLimitError: 429 Please retry in #. request_id: #"
    assert runner.failed_calls_by_model(main_db) == {"chat/gemini-3.8-flash": 3, "eval_judge/gemini-4-hydrogen": 1}
    assert runner._error_text("see https://x.y/z?a=1 for\n more") == "see <url> for more"
    run = {"run_id": "r", "label": "baseline", "model": "m", "simulator": "s", "judge": "j", "created_at": "now",
           "metrics": {}, "results": [], "errors": errors}
    assert "| 3 | chat | gemini-3.8-flash |" in runner.markdown(run)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    runner.annotate("warning", "Eval run baseline: 3 failed chat calls, on gemini-3.8-flash", "quota::exceeded")
    out = capsys.readouterr().out
    assert out.startswith("::warning title=Eval run baseline: 3 failed chat calls%2C on gemini-3.8-flash::quota: :exceeded")


def test_review_real_judges_newest_first_up_to_the_limit(scripted, main_db):
    from datetime import timedelta
    from app.models import Conversation, Lead, Message, utcnow
    from evals import review_real
    lead = Lead(name="R", status="engaged", profile_json={}, consent_channels=["web"])
    main_db.add(lead)
    main_db.flush()
    now = utcnow()
    for age_h in (30, 10, 20):
        conv = Conversation(lead_id=lead.id, started_at=now - timedelta(hours=age_h), ended_at=now - timedelta(hours=age_h - 1))
        main_db.add(conv)
        main_db.flush()
        main_db.add(Message(conversation_id=conv.id, role="user", content=f"hi {age_h}"))
    main_db.flush()
    scripted["eval_judge"] += [{**JUDGE_OK, "customer_experience": 2}, JUDGE_OK]
    log = review_real.review(main_db, llm.Router(), 168, limit=2)
    assert len(log) == 3 and log[-1].startswith("stopped after 2 conversations")
    queued = list(main_db.scalars(select(ReviewItem).where(ReviewItem.source == "conversation")))
    newest = main_db.scalar(select(Conversation).order_by(Conversation.started_at.desc()))
    assert [q.conversation_id for q in queued] == [newest.id] and "customer experience 2" in queued[0].reason
