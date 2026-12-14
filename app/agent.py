"""The agent: one turn = customer message in, reply out.

Order of a turn:
  1. Store the (PII-scrubbed) message.
  2. Hard rules in code: opt-out phrases, "talk to a human", medical topics.
  3. Slot extraction -> profile update, contradictions, sentiment-based escalation.
  4. Tool-calling loop with the model (router handles retries and fallback).
  5. Price check: every amount in the reply must come from a tool this turn;
     otherwise regenerate once, then fall back to a safe reply and escalate.
  6. Store the reply, update score.
"""
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import analyzer, clock, settings, slots, tools
from app.guardrails import contains_phrase, numbers_in, scrub_pii, unverified_amounts
from app.leads import advance_status, cancel_pending_followups
from app.llm import LLMUnavailable, Router, router as default_router
from app.models import Conversation, Lead, Message, Outbox, utcnow
from app.prompts import PROMPT_VERSION, build_system_prompt
from app.scoring import score_lead

OPT_OUT_REPLY = ("Understood. You won't receive any more messages from us. "
                 "If you ever want to come back, just message here. Take care!")
HUMAN_REPLY = ("Sure. I've asked someone from our membership team to contact you; they usually reply "
               "within a few working hours. Anything I can help with meanwhile?")
FAILURE_REPLY = ("Sorry, I'm having trouble on my side right now. I've passed your message to our "
                 "membership team and someone will get back to you shortly.")
PRICE_FALLBACK_REPLY = ("Let me confirm the exact price for you. I've asked our membership team to "
                        "share it with you shortly.")


def get_or_start_conversation(session: Session, lead: Lead, channel: str = "web") -> Conversation:
    conv = session.scalar(
        select(Conversation).where(Conversation.lead_id == lead.id, Conversation.ended_at.is_(None))
        .order_by(Conversation.started_at.desc())
    )
    if conv:
        last = session.scalar(select(func.max(Message.created_at)).where(Message.conversation_id == conv.id))
        last = clock.aware(last or conv.started_at)
        timeout = timedelta(hours=settings.config()["memory"]["session_timeout_hours"])
        if utcnow() - last <= timeout:
            return conv
        conv.ended_at = last
    conv = Conversation(lead_id=lead.id, channel=channel)
    session.add(conv)
    session.flush()
    return conv


def _roll_over_stale(session: Session, lead: Lead, router: Router) -> None:
    """If the lead's open conversation has gone stale, close and analyse it now so its
    summary is in memory for the conversation that is about to start."""
    conv = session.scalar(select(Conversation).where(Conversation.lead_id == lead.id, Conversation.ended_at.is_(None)))
    if conv is None:
        return
    last = clock.aware(session.scalar(select(func.max(Message.created_at)).where(Message.conversation_id == conv.id))
                       or conv.started_at)
    if utcnow() - last > timedelta(hours=settings.config()["memory"]["session_timeout_hours"]):
        conv.ended_at = last
        analyzer.analyze(session, router, conv.id)


def _past_summaries(session: Session, lead: Lead, current_id: int) -> list[str]:
    n = settings.config()["memory"]["past_summaries"]
    rows = session.scalars(
        select(Conversation).where(Conversation.lead_id == lead.id, Conversation.id != current_id,
                                   Conversation.summary.is_not(None))
        .order_by(Conversation.started_at.desc()).limit(n)
    )
    out = [f"{c.started_at:%d %b}: {c.summary}" for c in rows]
    last_out = session.scalar(select(Outbox).where(Outbox.lead_id == lead.id, Outbox.status != "blocked")
                              .order_by(Outbox.id.desc()))
    if last_out:
        out.insert(0, f"{last_out.created_at:%d %b}: we sent a follow-up via {last_out.channel}: \"{last_out.body[:300]}\"")
    return out


def _history(session: Session, conv_id: int) -> list[dict]:
    n = settings.config()["memory"]["last_n_messages"]
    rows = list(session.scalars(
        select(Message).where(Message.conversation_id == conv_id, Message.role.in_(("user", "assistant")))
        .order_by(Message.id.desc()).limit(n)
    ))
    return [{"role": m.role, "content": m.content or ""} for m in reversed(rows)]


def _tool_loop(ctx: tools.TurnContext, router: Router, messages: list[dict],
               verified: set[float], meta: dict) -> str:
    max_rounds = settings.config()["llm"]["max_tool_rounds"]
    for _ in range(max_rounds):
        res = router.chat(ctx.session, messages, purpose="chat", conversation_id=ctx.conversation.id,
                          tools=tools.tool_specs(), prompt_version=PROMPT_VERSION)
        meta["model"], meta["used_fallback"] = res.model, meta["used_fallback"] or res.used_fallback
        if not res.tool_calls:
            return res.content or ""
        messages.append(res.as_message())
        for tc in res.tool_calls:
            result = tools.run_tool(ctx, tc.name, tc.arguments)
            verified |= numbers_in(result)
            out = tools.to_json(result)
            ctx.session.add(Message(conversation_id=ctx.conversation.id, role="tool", content=out,
                                    tool_name=tc.name, tool_args=tc.arguments))
            ctx.session.flush()
            meta["tools"].append(tc.name)
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})
    # Too many tool rounds: ask for a final answer with no more tools.
    messages.append({"role": "system", "content": "Answer the customer now without calling more tools."})
    res = router.chat(ctx.session, messages, purpose="chat", conversation_id=ctx.conversation.id,
                      tools=tools.tool_specs(), tool_choice="none", prompt_version=PROMPT_VERSION)
    meta["model"] = res.model
    return res.content or ""


def _generate(ctx: tools.TurnContext, router: Router, system: str, meta: dict) -> str:
    messages = [{"role": "system", "content": system}, *_history(ctx.session, ctx.conversation.id)]
    verified: set[float] = set()
    for attempt in range(2):
        reply = _tool_loop(ctx, router, messages, verified, meta)
        bad = unverified_amounts(reply, verified)
        if not bad:
            return reply
        ctx.events.append(f"price check failed: {bad}")
        ctx.session.add(Message(conversation_id=ctx.conversation.id, role="system",
                                content=f"price check failed: {bad} in draft: {reply[:300]}"))
        if attempt == 0:
            messages.append({"role": "assistant", "content": reply})
            messages.append({"role": "system", "content": (
                f"Your last reply stated amounts {bad} that no tool returned in this turn. "
                "Rewrite it. Call get_pricing (or check_discount) for any price you state, "
                "or leave the amount out. Do not repeat the customer's numbers as prices.")})
    tools.escalate(ctx, "price could not be verified")
    return PRICE_FALLBACK_REPLY


def handle_message(session: Session, lead_id: int, text: str, router: Router | None = None,
                   channel: str = "web") -> dict:
    router = router or default_router
    cfg = settings.config()
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise KeyError(f"lead {lead_id} not found")

    _roll_over_stale(session, lead, router)
    conv = get_or_start_conversation(session, lead, channel)
    text = scrub_pii(text.strip())
    last_assistant = session.scalar(
        select(Message.content).where(Message.conversation_id == conv.id, Message.role == "assistant")
        .order_by(Message.id.desc()).limit(1)
    ) or ""
    session.add(Message(conversation_id=conv.id, role="user", content=text))
    session.flush()
    cancel_pending_followups(session, lead.id)   # they replied: any scheduled chase is no longer needed
    advance_status(lead, "engaged")
    ctx = tools.TurnContext(session=session, lead=lead, conversation=conv)
    meta = {"model": None, "used_fallback": False, "tools": []}

    # 1. Hard rules, decided in code.
    reply, notes, sentiment = None, [], "neutral"
    exact = text.lower().strip(" .!")
    if exact in [p.lower() for p in cfg["opt_out_exact"]] or contains_phrase(text, cfg["opt_out_phrases"]):
        tools.opt_out(ctx, reason="customer asked to stop")
        reply = OPT_OUT_REPLY
    elif contains_phrase(text, cfg["escalation"]["human_request_phrases"]):
        tools.escalate(ctx, "customer asked for a human")
        reply = HUMAN_REPLY
    else:
        if med := contains_phrase(text, cfg["escalation"]["medical_keywords"]):
            tools.escalate(ctx, f"medical topic: {med}")
            notes.append("The customer mentioned a medical topic. It has been escalated; tell them a trainer "
                         "from the team will call. Give no medical advice.")

        # 2. Profile slots, contradictions, sentiment.
        ex = slots.extract(session, router, lead.profile_json or {}, text, last_assistant, conv.id)
        sentiment = ex["sentiment"]
        profile = slots.merge(lead.profile_json or {}, ex["slots"])
        sig = profile.get("_signals") or {}
        if sig.get("conversation_id") != conv.id:
            sig = {"conversation_id": conv.id, "angry": 0}
        if sentiment == "angry":
            sig["angry"] += 1
        profile["_signals"] = sig
        lead.profile_json = profile

        if sig["angry"] >= cfg["escalation"]["angry_messages_before_escalation"]:
            tools.escalate(ctx, "customer upset repeatedly")
            notes.append("The customer is upset. It has been escalated to the team; apologise briefly and say "
                         "someone will contact them. Do not push a sale.")
        budget_cap = cfg["escalation"].get("budget_above_inr")
        budget = profile.get("budget_inr_per_month")
        if budget_cap and isinstance(budget, (int, float)) and budget > budget_cap:
            tools.escalate(ctx, f"high budget lead ({budget}/month)")

        # 3-4. Model + tools + price check.
        system = build_system_prompt(
            brand=cfg["business"]["brand"], channel=conv.channel, lead=lead,
            past_summaries=_past_summaries(session, lead, conv.id),
            contradictions=ex["contradictions"], notes=notes, tz=cfg["business"]["timezone"],
        )
        try:
            reply = _generate(ctx, router, system, meta)
        except LLMUnavailable:
            tools.escalate(ctx, "model unavailable after fallback")
            reply = FAILURE_REPLY

    session.add(Message(conversation_id=conv.id, role="assistant", content=reply))
    customer_msgs = session.scalar(
        select(func.count()).select_from(Message).join(Conversation)
        .where(Conversation.lead_id == lead.id, Message.role == "user")
    )
    lead.score = score_lead(lead, customer_msgs, sentiment)
    session.flush()
    return {
        "reply": reply,
        "conversation_id": conv.id,
        "lead_status": lead.status,
        "score": lead.score,
        "model": meta["model"],
        "used_fallback": meta["used_fallback"],
        "tools": meta["tools"],
        "events": ctx.events,
        "prompt_version": PROMPT_VERSION,
    }


def end_conversation(session: Session, lead_id: int) -> int | None:
    conv = session.scalar(
        select(Conversation).where(Conversation.lead_id == lead_id, Conversation.ended_at.is_(None))
    )
    if conv is None:
        return None
    conv.ended_at = utcnow()
    return conv.id
