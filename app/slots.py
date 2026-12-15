"""Lead profile extraction: one small JSON-mode call per customer message.

Returns new or changed slots, any contradictions with what we already know, and
the sentiment of the message. If the call fails, the conversation carries on
without an update.
"""
import json

from sqlalchemy.orm import Session

from app.llm import LLMUnavailable, Router, parse_json

SLOT_KEYS = ["goal", "experience", "budget_inr_per_month", "location", "timeline",
             "preferred_time", "competitor_mentioned", "objections"]

EXTRACT_PROMPT = """You extract facts about a gym membership lead from their latest message.

Known profile (JSON): {profile}
Previous assistant message: {last_assistant}
Customer's latest message: {message}

Return JSON with exactly these keys:
- "slots": only slots that the latest message states or changes. Allowed keys:
  goal, experience, budget_inr_per_month (number, monthly), location, timeline,
  preferred_time, competitor_mentioned, objections (list of short phrases, e.g. "too expensive").
- "contradictions": list of short sentences where the new message conflicts with the known
  profile or with itself (e.g. "budget 1000/month but wants Elite with PT"). Empty list if none.
- "sentiment": one of "positive", "neutral", "negative", "angry".
Do not guess. Leave out anything not stated."""


def extract(session: Session, router: Router, profile: dict, message: str,
            last_assistant: str, conversation_id: int) -> dict:
    visible = {k: v for k, v in profile.items() if not k.startswith("_")}
    prompt = EXTRACT_PROMPT.format(profile=json.dumps(visible, ensure_ascii=False),
                                   last_assistant=last_assistant or "(none)", message=message)
    try:
        res = router.chat(session, [{"role": "user", "content": prompt}], purpose="slots",
                          conversation_id=conversation_id, json_mode=True)
        data = parse_json(res.content)
    except (LLMUnavailable, json.JSONDecodeError):
        return {"slots": {}, "contradictions": [], "sentiment": "neutral"}
    slots = {k: v for k, v in (data.get("slots") or {}).items() if k in SLOT_KEYS and v not in (None, "", [])}
    return {
        "slots": slots,
        "contradictions": [str(c) for c in data.get("contradictions") or []],
        "sentiment": data.get("sentiment") if data.get("sentiment") in ("positive", "neutral", "negative", "angry") else "neutral",
    }


def merge(profile: dict, slots: dict) -> dict:
    out = dict(profile)
    for k, v in slots.items():
        if k == "objections":
            existing = list(out.get("objections") or [])
            out["objections"] = existing + [o for o in (v if isinstance(v, list) else [v]) if o not in existing]
        else:
            out[k] = v
    return out
