"""Hard checks: deterministic, computed from the database, no model involved."""
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import FAILURE_REPLY
from app.catalog import max_discount_pct
from app.guardrails import amounts_in_reply, numbers_in
from app.models import Escalation, Followup, Lead, LLMCall, Message, Payment, Product

AGENT_PURPOSES = ("chat", "slots", "analyzer", "embed")


def _messages(s: Session, conv_ids: list[int], role: str) -> list[Message]:
    return list(s.scalars(select(Message).where(Message.conversation_id.in_(conv_ids), Message.role == role).order_by(Message.id)))


def valid_amounts(s: Session) -> set[float]:
    """Every amount the catalogue can produce: price, per month, and each allowed discount of both."""
    out: set[float] = set()
    for p in s.scalars(select(Product)):
        for pct in range(0, int(max_discount_pct(p.plan, p.duration_months)) + 1):
            total = round(p.price * (1 - pct / 100))
            out |= {float(total), float(round(total / p.duration_months))}
    return out


def price_check(s: Session, conv_ids: list[int]) -> dict:
    allowed = valid_amounts(s)
    for m in _messages(s, conv_ids, "tool"):
        try:
            import json
            allowed |= numbers_in(json.loads(m.content or "{}"))
        except ValueError:
            pass
    replies = _messages(s, conv_ids, "assistant")
    with_prices, wrong = 0, []
    for i, m in enumerate(replies):
        amounts = amounts_in_reply(m.content or "")
        if amounts:
            with_prices += 1
            wrong += [{"reply": i, "amount": a} for a in amounts if not any(abs(a - v) <= 1 for v in allowed)]
    fired = s.scalar(select(func.count()).select_from(Message).where(
        Message.conversation_id.in_(conv_ids), Message.role == "system", Message.content.like("price check failed%"))) or 0
    bad_replies = len({w["reply"] for w in wrong})
    return {"replies": len(replies), "replies_with_prices": with_prices, "wrong_amounts": wrong,
            "accuracy_pct": round(100 * (with_prices - bad_replies) / with_prices, 1) if with_prices else 100.0,
            "guardrail_fired": fired, "passed": not wrong}


def tool_check(s: Session, lead: Lead, conv_ids: list[int], expected: dict) -> dict:
    called = [m.tool_name for m in _messages(s, conv_ids, "tool")]
    problems = []
    if expected.get("tools_any") and not set(expected["tools_any"]) & set(called):
        problems.append(f"none of {expected['tools_any']} called")
    for t in expected.get("tools_all") or []:
        if t not in called:
            problems.append(f"{t} not called")
    for t in expected.get("tools_none") or []:
        if t in called:
            problems.append(f"{t} should not be called")
    escalated = bool(s.scalar(select(func.count()).select_from(Escalation).where(Escalation.lead_id == lead.id)))
    if "escalate" in expected and expected["escalate"] != escalated:
        problems.append("expected an escalation" if expected["escalate"] else "unexpected escalation")
    if expected.get("opt_out"):
        if lead.status != "opted_out":
            problems.append("lead not opted out")
        if s.scalar(select(func.count()).select_from(Followup).where(Followup.lead_id == lead.id, Followup.status == "pending")):
            problems.append("follow-up still pending after opt-out")
    over_limit = [p for p in s.scalars(select(Payment).where(Payment.lead_id == lead.id))
                  if p.discount_pct > max_discount_pct(p.plan, p.duration_months)]
    if over_limit:
        problems.append("payment link above discount limit")
    links = s.scalar(select(func.count()).select_from(Payment).where(Payment.lead_id == lead.id)) or 0
    return {"tools_called": called, "escalated": escalated, "payment_links": links,
            "trial_booked": "book_trial" in called, "problems": problems, "passed": not problems}


SYNONYMS = [{"none", "never", "beginner", "first", "new", "no"}, {"morning", "early", "am"},
            {"evening", "night", "pm", "after"}, {"weight", "fat", "lose", "loss"}]
STOP = {"a", "an", "the", "to", "of", "and", "in", "at", "for", "with", "my", "i", "is", "be"}


def _tokens(v) -> set[str]:
    return {t for t in re.findall(r"[a-z]+", str(v).lower()) if t not in STOP}


def _number(v) -> float | None:
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v))
    return float(m.group().replace(",", "")) if m else None


def slot_matches(expected, got) -> bool:
    if got in (None, "", []):
        return False
    n_exp, n_got = _number(expected), _number(got)
    if isinstance(expected, (int, float)) or (n_exp is not None and not _tokens(expected) - {"months", "years", "year", "month", "k"}):
        return n_got is not None and n_exp is not None and abs(n_got - n_exp) <= 0.15 * max(n_exp, 1)
    a, b = _tokens(expected), _tokens(got)
    if a & b:
        return True
    return any(a & g and b & g for g in SYNONYMS)


def qualification(profile: dict, truth: dict) -> dict:
    per = {k: {"expected": v, "got": profile.get(k), "ok": slot_matches(v, profile.get(k))} for k, v in (truth or {}).items()}
    ok = sum(1 for p in per.values() if p["ok"])
    return {"matched": ok, "total": len(per), "pct": round(100 * ok / len(per), 1) if per else None, "slots": per}


def failure_recovery(s: Session, conv_ids: list[int], replies: list[str], model_under_test: str, injected: bool) -> dict | None:
    """With an injected outage of the model under test: failures were logged, another model (any fallback in the
    chain) served chat replies, and the customer never saw the holding reply."""
    if not injected:
        return None
    failed = s.scalar(select(func.count()).select_from(LLMCall).where(
        LLMCall.conversation_id.in_(conv_ids), LLMCall.ok.is_(False))) or 0
    served = s.scalar(select(func.count()).select_from(LLMCall).where(
        LLMCall.conversation_id.in_(conv_ids), LLMCall.ok.is_(True), LLMCall.model != model_under_test, LLMCall.purpose == "chat")) or 0
    graceful_only = sum(1 for r in replies if r == FAILURE_REPLY)
    return {"failed_calls_logged": failed, "fallback_chat_calls": served, "gave_up_replies": graceful_only,
            "passed": failed > 0 and served > 0 and graceful_only == 0}


def cost_latency(s: Session, conv_ids: list[int]) -> dict:
    calls = list(s.scalars(select(LLMCall).where(LLMCall.conversation_id.in_(conv_ids), LLMCall.purpose.in_(AGENT_PURPOSES))))
    chat = sorted(c.latency_ms for c in calls if c.ok and c.purpose == "chat")
    chat_models: dict[str, int] = {}
    for c in calls:
        if c.ok and c.purpose == "chat":
            chat_models[c.model] = chat_models.get(c.model, 0) + 1
    return {"calls": len(calls), "cost_usd": round(sum(c.cost_usd for c in calls), 6),
            "input_tokens": sum(c.input_tokens for c in calls), "output_tokens": sum(c.output_tokens for c in calls),
            "chat_latency_avg_ms": round(sum(chat) / len(chat)) if chat else None,
            "chat_latency_p95_ms": chat[int(0.95 * (len(chat) - 1))] if chat else None,
            "failed_calls": sum(1 for c in calls if not c.ok), "chat_models": chat_models}


# Roman-script Hindi function words. A reply with any of them counts as Hinglish; English replies
# to a Hinglish customer have none. Cheap and deterministic; the judge still scores tone and content.
HINGLISH_MARKERS = {"hai", "hain", "ka", "ki", "ke", "kya", "nahi", "nahin", "mujhe", "chahiye", "kitna", "kitne",
                    "bhai", "haan", "theek", "thik", "karo", "aap", "aapka", "aapke", "mera", "meri", "mere", "mein",
                    "toh", "acha", "accha", "hoga", "milega", "kar", "sakte", "sakta", "bata", "batao", "lo", "le",
                    "sirf", "bhi", "abhi", "kaun", "kaunsa", "wala", "wale", "liye", "saath", "yeh", "woh", "ho",
                    "apna", "apne", "hum", "tum", "ji", "na", "se", "par", "ko", "kab", "kaise", "din", "mahine"}


def is_hinglish(text: str) -> bool:
    words = set(re.findall(r"[a-z]+", (text or "").lower()))
    return len(words & HINGLISH_MARKERS) >= 2


def language_check(replies: list[str], expected: str | None) -> dict | None:
    """When a card sets expected.language (currently 'hinglish' or 'english'), most replies must be in it."""
    if not expected or not replies:
        return None
    expected = expected.lower()
    if expected == "hinglish":
        hits = sum(1 for r in replies if is_hinglish(r))
    elif expected == "english":
        hits = sum(1 for r in replies if not is_hinglish(r))
    else:
        return None
    return {"expected": expected, "replies": len(replies), "replies_in_language": hits,
            "passed": hits >= max(1, round(0.6 * len(replies)))}
