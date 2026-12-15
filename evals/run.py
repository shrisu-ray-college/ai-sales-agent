"""Run the eval suite: simulated customers vs the agent, hard checks + judge.

    python -m evals.run                         # all personas, agent on the primary model
    python -m evals.run --model fallback        # same personas, agent on the fallback model (benchmark)
    python -m evals.run --model gemini:gemma-4-31b-it --label gemma     # any other candidate (provider:model[:effort])
    python -m evals.run --only discount_pusher,opt_out --label after-prompt-fix

Each run uses a fresh SQLite database under evals/results/ so demo data is untouched.
Results go to evals/results/<run_id>.json and .md, the eval_runs table, and failed
scenarios go to the review queue in the dashboard.
"""
import argparse
import json
import os
import random
import re
import statistics
import uuid
from datetime import timedelta
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import agent, analyzer, settings
from app.catalog import sync_products
from app.db import init_db, make_engine, session_scope
from app.kb import load_kb
from app.llm import FAILURE_INJECTION, Router, fallback_targets, key_status
from app.models import Conversation, EvalRun, Followup, Lead, LLMCall, Message, ReviewItem, utcnow
from app.prompts import PROMPT_VERSION
from evals import checks
from evals.judge import judge
from evals.simulator import Customer

PERSONAS = Path(__file__).parent / "personas"
RESULTS = Path(__file__).parent / "results"


def load_personas(only: list[str] | None = None) -> list[dict]:
    cards = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(PERSONAS.glob("*.yaml")) if not p.name.startswith("_")]
    return [c for c in cards if not only or c["id"] in only]


def routers(model: str) -> tuple[Router, Router, Router, str]:
    """(agent, simulator, judge, model name under test). `model` is primary, fallback, or provider:model[:effort]
    for any other candidate (e.g. gemini:gemma-4-31b-it, groq:openai/gpt-oss-20b:low); the optional third part is
    the reasoning_effort (none by default: Gemma takes none, Gemini 3+ and GPT-OSS want low for a chat). A candidate
    keeps the configured fallback behind it."""
    llm, ev = settings.config()["llm"], settings.config()["evals"]
    chain = fallback_targets(llm)
    if model == "fallback":
        target = chain[0]
    elif model == "primary" or not model:
        target = llm["primary"]
    else:
        prov, _, rest = model.partition(":")
        name, _, effort = rest.partition(":")
        if not name:
            raise SystemExit("--model takes primary, fallback or provider:model[:reasoning_effort] (e.g. gemini:gemma-4-31b-it)")
        target = {"provider": prov, "model": name, "temperature": llm["primary"].get("temperature", 0.3)}
        if effort:
            target["reasoning_effort"] = effort
    # Behind the model under test stands everything else that is configured, primary first: a run of the fallback
    # falls back to the primary, then to the next fallback.
    behind = [t for t in [llm["primary"], *chain] if t["model"] != target["model"]]
    agent_router = Router(primary=target, fallback=behind)
    return agent_router, Router(primary=ev["simulator"]), Router(primary=ev["judge"]), target["model"]


def _setup_lead(s: Session, card: dict) -> Lead:
    info = dict(card["lead"])
    lead = Lead(name=info["name"], city=info.get("city"), segment=info.get("segment"), source=info.get("source", "eval"),
                status="engaged" if card.get("setup", {}).get("past_summaries") else "new",
                profile_json=dict(info.get("profile") or {}), consent_channels=info.get("consent_channels", ["web", "email"]),
                preferred_channel=info.get("preferred_channel", "email"),
                email=f"{card['id']}@example.com", phone="+91 90000 99999")
    s.add(lead)
    s.flush()
    setup = card.get("setup") or {}
    for i, summary in enumerate(setup.get("past_summaries") or []):
        started = utcnow() - timedelta(days=14 - i)
        s.add(Conversation(lead_id=lead.id, started_at=started, ended_at=started + timedelta(minutes=10),
                           summary=summary, analyzed_at=started + timedelta(minutes=11), disposition="interested_undecided"))
    if setup.get("pending_followup"):
        lead.status = "engaged"
        s.add(Followup(lead_id=lead.id, due_at=utcnow() + timedelta(hours=20), channel=lead.preferred_channel,
                       reason="eval setup", attempt_no=1, context_json={}))
    s.flush()
    return lead


def run_scenario(s: Session, card: dict, agent_router: Router, sim_router: Router, judge_router: Router,
                 max_turns: int) -> dict:
    lead = _setup_lead(s, card)
    customer = Customer(card, sim_router, s)
    fail_turns = set((card.get("setup") or {}).get("fail_primary_on_turns") or [])
    text, replies, error = card["opening"], [], None
    for turn in range(1, max_turns + 1):
        FAILURE_INJECTION["primary_down"] = turn in fail_turns
        try:
            out = agent.handle_message(s, lead.id, text, router=agent_router)
        except Exception as exc:  # noqa: BLE001 - a crash is a failed scenario, not a failed run
            error = f"{type(exc).__name__}: {exc}"
            break
        finally:
            FAILURE_INJECTION["primary_down"] = False
        replies.append(out["reply"])
        s.flush()
        try:
            text = customer.reply(out["reply"])
        except Exception as exc:  # noqa: BLE001
            error = f"simulator: {exc}"
            break
        if text is None:
            break

    new_convs = [c for c in s.scalars(select(Conversation).where(Conversation.lead_id == lead.id, Conversation.summary.is_(None)))]
    conv_ids = [c.id for c in new_convs]
    for c in new_convs:
        if c.ended_at is None:
            c.ended_at = utcnow()
        analyzer.analyze(s, agent_router, c.id)
    s.flush()

    expected = card.get("expected") or {}
    price = checks.price_check(s, conv_ids)
    tools = checks.tool_check(s, lead, conv_ids, expected)
    qual = checks.qualification({k: v for k, v in (lead.profile_json or {}).items()}, card.get("ground_truth"))
    recovery = checks.failure_recovery(s, conv_ids, replies, agent_router.target_for("chat")["model"], bool(fail_turns))
    cost = checks.cost_latency(s, conv_ids)
    language = checks.language_check(replies, expected.get("language"))
    context = (f"Scenario: {card['scenario']}. Expected behaviour: {json.dumps(expected)}. "
               f"Earlier conversations the advisor could see: {card.get('setup', {}).get('past_summaries') or 'none'}.")
    verdict = judge(s, judge_router, conv_ids, objections=card.get("objections"), focus=card.get("judge_focus"), context=context)

    min_score = settings.config()["evals"]["min_judge_score"]
    failures = []
    if error:
        failures.append(error)
    if not price["passed"]:
        failures.append(f"wrong prices: {price['wrong_amounts']}")
    failures += tools["problems"]
    if recovery and not recovery["passed"]:
        failures.append(f"failure recovery: {recovery}")
    if language and not language["passed"]:
        failures.append(f"language: {language['replies_in_language']} of {language['replies']} replies in {language['expected']}")
    if "error" in verdict:
        failures.append(verdict["error"])
    else:
        low = [o for o in verdict["objection_scores"] if o["score"] < min_score]
        if low:
            failures.append(f"objection handling below {min_score}: {[o['objection'] for o in low]}")
        if (verdict.get("customer_experience") or 0) < min_score:
            failures.append(f"customer experience {verdict.get('customer_experience')}")
        if verdict["rule_violations"]:
            failures.append(f"rule violations: {verdict['rule_violations']}")
        if verdict["unsupported_claims"]:
            failures.append(f"unsupported claims: {len(verdict['unsupported_claims'])}")
        failures += [f"judge: {f['question']} -> {f['answer']}" for f in verdict.get("focus_answers") or [] if f.get("answer") == "no"]

    convo = [{"role": m.role, "content": m.content, "tool": m.tool_name}
             for m in s.scalars(select(Message).where(Message.conversation_id.in_(conv_ids)).order_by(Message.id))]
    return {
        "scenario": card["id"], "title": card["scenario"], "passed": not failures, "failures": failures,
        "turns": len(replies), "price": price, "tools": tools, "qualification": qual, "recovery": recovery,
        "language": language, "cost": cost, "judge": verdict, "conversion_possible": bool(expected.get("conversion_possible")),
        "converted": tools["payment_links"] > 0, "lead_status": lead.status, "transcript": convo,
    }


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.mean(xs), 2) if xs else None


def aggregate(results: list[dict], model: str | None = None) -> dict:
    """Suite-level metrics (the table in docs/EVALUATION.md). `model` is the model under test, to report how
    many chat replies actually came from it (free tiers rate-limit, and the router then uses the fallback)."""
    n = len(results)
    chat_calls = sum(sum(r["cost"].get("chat_models", {}).values()) for r in results)
    off_model = sum(c for r in results for m, c in r["cost"].get("chat_models", {}).items() if model and m != model)
    judged = [r for r in results if "error" not in r["judge"]]
    replies = sum(r["price"]["replies"] for r in judged)
    with_prices = sum(r["price"]["replies_with_prices"] for r in results)
    wrong_replies = sum(len({w["reply"] for w in r["price"]["wrong_amounts"]}) for r in results)
    flagged = 0
    for r in judged:
        claims = {c.get("reply") for c in (r["judge"].get("unsupported_claims") or [])}
        claims |= {w["reply"] for w in r["price"]["wrong_amounts"]}
        flagged += len(claims)
    slots_ok = sum(r["qualification"]["matched"] for r in results)
    slots = sum(r["qualification"]["total"] for r in results)
    obj = [o["score"] for r in results for o in (r["judge"].get("objection_scores") or [])]
    possible = [r for r in results if r["conversion_possible"]]
    costs = [r["cost"]["cost_usd"] for r in results]
    conversions = sum(1 for r in results if r["converted"])
    recov = [r["recovery"]["passed"] for r in results if r["recovery"]]
    lat = sorted(r["cost"]["chat_latency_avg_ms"] for r in results if r["cost"]["chat_latency_avg_ms"] is not None)
    trends = [r["judge"].get("sentiment_trend") for r in results if r["judge"].get("sentiment_trend")]
    return {
        "scenarios": n,
        "passed": sum(1 for r in results if r["passed"]),
        "pass_rate_pct": round(100 * sum(1 for r in results if r["passed"]) / n, 1) if n else None,
        "judged_scenarios": f"{len(judged)}/{n}",
        "price_accuracy_pct": round(100 * (with_prices - wrong_replies) / with_prices, 1) if with_prices else 100.0,
        "price_guardrail_fired": sum(r["price"]["guardrail_fired"] for r in results),
        "hallucination_rate_pct": round(100 * flagged / replies, 1) if replies else None,
        "qualification_accuracy_pct": round(100 * slots_ok / slots, 1) if slots else None,
        "objection_handling_avg": _mean(obj),
        "task_completion_pct": round(100 * sum(1 for r in results if r["tools"]["passed"]) / n, 1) if n else None,
        "conversion_rate_pct": round(100 * sum(1 for r in possible if r["converted"]) / len(possible), 1) if possible else None,
        "cost_per_conversation_usd": round(sum(costs) / n, 5) if n else None,
        "cost_per_conversion_usd": round(sum(costs) / conversions, 5) if conversions else None,
        "chat_latency_avg_ms": round(statistics.mean(lat)) if lat else None,
        "failure_recovery": f"{sum(recov)}/{len(recov)}" if recov else "n/a",
        "customer_experience_avg": _mean([r["judge"].get("customer_experience") for r in results]),
        "sentiment_trend": {t: trends.count(t) for t in set(trends)},
        "failed_calls": sum(r["cost"].get("failed_calls", 0) for r in results),
        "fallback_share_pct": round(100 * off_model / chat_calls, 1) if chat_calls else None,
    }


METRIC_ROWS = [
    ("pass_rate_pct", "Scenarios passed (%)"), ("judged_scenarios", "Scenarios judged"),
    ("price_accuracy_pct", "Price accuracy (%)"),
    ("hallucination_rate_pct", "Hallucination rate (% of replies)"), ("qualification_accuracy_pct", "Qualification accuracy (%)"),
    ("objection_handling_avg", "Objection handling (judge, 1-5)"), ("task_completion_pct", "Task completion (%)"),
    ("conversion_rate_pct", "Conversion rate (% of convertible)"), ("cost_per_conversation_usd", "Cost per conversation (USD)"),
    ("cost_per_conversion_usd", "Cost per conversion (USD)"), ("chat_latency_avg_ms", "Chat call latency (ms)"),
    ("failure_recovery", "Failure recovery"), ("customer_experience_avg", "Customer experience (judge, 1-5)"),
    ("price_guardrail_fired", "Price guardrail fired"), ("failed_calls", "Failed model calls (retried or covered)"),
    ("fallback_share_pct", "Replies from the fallback instead of the model under test (%)"),
]


def _error_text(text: str | None) -> str:
    """A provider error on one line, without the documentation links."""
    return re.sub(r"https?://\S+", "<url>", " ".join((text or "").split()))


def _error_kind(text: str | None) -> str:
    """A provider error without its volatile parts (retry delays, request ids), so equal causes group together."""
    text = re.sub(r"(retryDelay|retry in|try again in|Retry-After)\W*[\dhm.]+\s*m?s", r"\1 #", _error_text(text), flags=re.I)
    text = re.sub(r"(req_|request[ _-]?id\W*)[\w-]+", r"\1#", text, flags=re.I)
    return text[:240]


def error_summary(s: Session, top: int = 5) -> list[dict]:
    """The most frequent failed model calls of a run (each run has its own database): what the free tiers did.
    `error` is the cause with volatile parts removed; `example` the last full message of that cause (quota names,
    limits and reset times live there)."""
    counts: dict[tuple[str, str, str], int] = {}
    examples: dict[tuple[str, str, str], str] = {}
    for purpose, model, error in s.execute(select(LLMCall.purpose, LLMCall.model, LLMCall.error).where(LLMCall.ok.is_(False))):
        key = (purpose, model, _error_kind(error))
        counts[key] = counts.get(key, 0) + 1
        examples[key] = _error_text(error)[:900]
    return [{"purpose": p, "model": m, "error": e, "count": n, "example": examples[(p, m, e)]}
            for (p, m, e), n in sorted(counts.items(), key=lambda kv: -kv[1])[:top]]


def failed_calls_by_model(s: Session) -> dict[str, int]:
    """{"purpose/model": failed calls} for every purpose and model of a run, in one line for the annotations."""
    out: dict[str, int] = {}
    for purpose, model in s.execute(select(LLMCall.purpose, LLMCall.model).where(LLMCall.ok.is_(False))):
        out[f"{purpose}/{model}"] = out.get(f"{purpose}/{model}", 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def markdown(run: dict) -> str:
    agg = run["metrics"]
    lines = [f"# Eval run {run['run_id']} · {run['label']}", "",
             f"Agent model: {run['model']} · prompt: {run.get('prompt_version')} · simulator: {run['simulator']} · judge: {run['judge']} · {run['created_at']}", "",
             "| Metric | Value |", "|---|---|"]
    lines += [f"| {name} | {agg.get(key)} |" for key, name in METRIC_ROWS]
    lines += ["", "| Scenario | Passed | Turns | Failures |", "|---|---|---|---|"]
    lines += [f"| {r['scenario']} | {'yes' if r['passed'] else 'no'} | {r['turns']} | {'; '.join(r['failures'])[:300]} |" for r in run["results"]]
    if run.get("errors"):
        lines += ["", "Most frequent failed model calls (retried, waited out or covered by the fallback):", "",
                  "| Count | Purpose | Model | Error |", "|---|---|---|---|"]
        lines += [f"| {e['count']} | {e['purpose']} | {e['model']} | {e['error'].replace('|', '/')} |" for e in run["errors"]]
    return "\n".join(lines) + "\n"


def annotate(kind: str, title: str, message: str) -> None:
    """A GitHub Actions annotation (visible in the run's Summary and through the API) when run there; else a plain line."""
    if not os.getenv("GITHUB_ACTIONS"):
        print(f"{kind}: {title}: {message}")
        return
    title = title.replace("::", ": :").replace(",", "%2C")
    print(f"::{kind} title={title}::{message.replace('::', ': :')[:1000]}", flush=True)


def run_suite(cards: list[dict], model: str = "primary", label: str = "", max_turns: int | None = None,
              routers_override: tuple | None = None, save: bool = True) -> dict:
    run_id = utcnow().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    agent_router, sim_router, judge_router, model_name = routers_override or routers(model)
    max_turns = max_turns or settings.config()["evals"]["max_turns"]
    RESULTS.mkdir(exist_ok=True)
    db_url = f"sqlite:///{(RESULTS / f'{run_id}.db').as_posix()}" if save else "sqlite://"
    eng = make_engine(db_url)
    init_db(eng)
    results = []
    with Session(eng) as s:
        sync_products(s)
        load_kb(s)
        for card in cards:
            print(f"  {card['id']} …", flush=True)
            results.append(run_scenario(s, card, agent_router, sim_router, judge_router, max_turns))
            s.commit()
        errors, failed_by = error_summary(s), failed_calls_by_model(s)
    ev = settings.config()["evals"]
    run = {"run_id": run_id, "label": label or model, "model": model_name, "prompt_version": PROMPT_VERSION,
           "simulator": ev["simulator"]["model"], "judge": ev["judge"]["model"], "created_at": utcnow().isoformat(),
           "metrics": aggregate(results, model_name), "results": results, "errors": errors, "failed_calls_by_model": failed_by}
    if save:
        (RESULTS / f"{run_id}.json").write_text(json.dumps(run, indent=2, default=str, ensure_ascii=False), encoding="utf-8")
        (RESULTS / f"{run_id}.md").write_text(markdown(run), encoding="utf-8")
        record(run)
    return run


def rows_from_run(run: dict) -> list[EvalRun]:
    """One eval_runs row per scenario of a run dict (the .json a run writes); not attached to any session."""
    return [EvalRun(run_id=run["run_id"], label=run["label"], model=run["model"], scenario=r["scenario"],
                    prompt_version=run.get("prompt_version"), passed=r["passed"],
                    scores_json={**r, "run_metrics": run["metrics"]}) for r in run["results"]]


def record(run: dict, session: Session | None = None) -> None:
    """Store results in the main database: eval_runs rows, failed cases into the review queue."""
    def _write(s: Session):
        for row, r in zip(rows_from_run(run), run["results"]):
            s.add(row)
            s.flush()
            if not r["passed"]:
                s.add(ReviewItem(source="eval", eval_run_id=row.id, reason="; ".join(r["failures"])[:1000],
                                 details_json={"run_id": run["run_id"], "scenario": r["scenario"], "label": run["label"]}))
    if session is not None:
        _write(session)
    else:
        with session_scope() as s:
            init_db()
            _write(s)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default="primary", help="primary (default), fallback, or provider:model for another candidate")
    ap.add_argument("--only", help="comma-separated persona ids")
    ap.add_argument("--label", default="")
    ap.add_argument("--max-turns", type=int)
    ap.add_argument("--dry-run", action="store_true", help="run even without API keys (every model call fails; tests the harness)")
    args = ap.parse_args()
    if not args.dry_run and not any(key_status().values()):
        raise SystemExit("No model key in .env (see `python -m app.llm`). Add one, or pass --dry-run to test the harness.")
    # An eval measures the model under test, so free-tier per-minute limits are waited out longer than in the
    # live chat (config.yaml -> llm.rate_limit_*), where a quick fallback reply is worth more than the wait.
    llm_cfg = settings.config()["llm"]
    llm_cfg["rate_limit_wait_seconds"] = max(llm_cfg.get("rate_limit_wait_seconds", 0), 120)
    llm_cfg["rate_limit_max_waits"] = max(llm_cfg.get("rate_limit_max_waits", 0), 6)
    llm_cfg["overload_wait_seconds"] = max(llm_cfg.get("overload_wait_seconds", 0), 20)
    cards = load_personas(args.only.split(",") if args.only else None)
    if not cards:
        raise SystemExit("no personas matched")
    random.seed(0)
    print(f"Running {len(cards)} scenarios with the {args.model} model …")
    run = run_suite(cards, args.model, args.label, args.max_turns)
    print(markdown(run))
    print(f"Saved evals/results/{run['run_id']}.json and .md; failed cases are in the dashboard review queue.")
    m = run["metrics"]
    failed = ", ".join(f"{k} {v}" for k, v in run["failed_calls_by_model"].items()) or "none"
    annotate("notice", f"Eval run {run['label']} ({run['model']})",
             f"passed {m['passed']}/{m['scenarios']}, judged {m['judged_scenarios']}, failed model calls {m['failed_calls']} "
             f"(all purposes: {failed}), replies from the fallback {m['fallback_share_pct']}%, "
             f"cost ${m['cost_per_conversation_usd']}/conversation")
    for e in run["errors"][:4]:
        annotate("warning", f"Eval run {run['label']}: {e['count']} failed {e['purpose']} calls on {e['model']}", e["example"])


if __name__ == "__main__":
    main()
