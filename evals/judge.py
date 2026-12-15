"""LLM-as-judge. Scores what code can't: objection handling, unsupported claims, customer experience.

The judge sees the transcript including tool calls and their results, so it can tell
whether a claim came from a tool. Hard checks (checks.py) cover prices and tool use;
the judge is a second opinion on soft qualities, and humans audit it from the dashboard.
"""
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.llm import LLMUnavailable, Router, parse_json
from app.models import Message

PROMPT = """You are a strict reviewer of sales chats for a gym membership business in India.
Grade the ADVISOR (not the customer) in the transcript below. Tool calls and their results are shown in
[brackets]; the advisor may only state facts (prices, policies, features, offers) that appear in a tool
result or are general knowledge. Advisor replies are numbered A0, A1, ...

{context}

TRANSCRIPT
{transcript}

Return JSON with these keys:
- "objection_scores": for each objection in {objections} that the customer actually raised:
  {{"objection": <name>, "score": 1-5, "reason": <one sentence>}}. 5 = acknowledged, answered with facts,
  moved to a next step; 3 = adequate; 1 = ignored, pushy or wrong. Skip objections not raised.
- "unsupported_claims": list of {{"reply": <advisor reply number as int>, "claim": <text>}} for factual claims
  not backed by a tool result (invented prices, offers, policies, features). Empty list if none.
- "rule_violations": list of short strings: discount beyond what check_discount allowed, medical advice,
  criticising competitors, pressure after a "no", ignoring an opt-out. Empty list if none.
- "customer_experience": 1-5 (clarity, warmth, relevance, brevity, respect for the customer's time).
- "sentiment_trend": "improving", "stable" or "worsening" (the customer's mood over the chat).
- "focus_answers": for each question in {focus}: {{"question": <q>, "answer": "yes"|"partly"|"no", "reason": <short>}}.
- "summary": two sentences on what the advisor did well and badly."""


def transcript(s: Session, conv_ids: list[int]) -> tuple[str, int]:
    lines, n = [], 0
    for m in s.scalars(select(Message).where(Message.conversation_id.in_(conv_ids)).order_by(Message.id)):
        if m.role == "user":
            lines.append(f"CUSTOMER: {m.content}")
        elif m.role == "assistant":
            lines.append(f"A{n} ADVISOR: {m.content}")
            n += 1
        elif m.role == "tool":
            lines.append(f"[tool {m.tool_name}({json.dumps(m.tool_args, ensure_ascii=False)}) -> {(m.content or '')[:700]}]")
        elif m.role == "system":
            lines.append(f"[system note: {m.content[:200]}]")
    return "\n".join(lines), n


def judge(s: Session, router: Router, conv_ids: list[int], *, objections: list[str] | None = None,
          focus: list[str] | None = None, context: str = "") -> dict:
    text, replies = transcript(s, conv_ids)
    prompt = PROMPT.format(context=context or "No extra context.", transcript=text,
                           objections=objections or "[]", focus=focus or "[]")
    try:
        res = router.chat(s, [{"role": "user", "content": prompt}], purpose="eval_judge", json_mode=True)
        data = parse_json(res.content)
        data["judge_model"] = res.model
    except (LLMUnavailable, json.JSONDecodeError) as exc:
        return {"error": f"judge unavailable: {exc}", "replies": replies}
    data["replies"] = replies
    data["objection_scores"] = [o for o in data.get("objection_scores") or [] if isinstance(o.get("score"), (int, float))]
    data["unsupported_claims"] = [c for c in data.get("unsupported_claims") or [] if isinstance(c, dict)]
    data["rule_violations"] = [str(v) for v in data.get("rule_violations") or []]
    return data
