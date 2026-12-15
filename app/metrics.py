"""Sales metrics, shared by the dashboard and the daily report.

Every function takes a session and returns plain Python (dicts / lists), so the
same numbers appear in both places. Funnel stages are computed from evidence
(messages, payment links, trials, paid payments) rather than the lead's current
status alone, so a lead that booked a trial and later went cold still counts as
having reached the trial stage.
"""
from collections import Counter
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import clock
from app.leads import FUNNEL_RANK
from app.models import Conversation, Escalation, Followup, Lead, LLMCall, Message, Outbox, Payment, Trial

STAGES = ["new", "engaged", "qualified", "trial_booked", "converted"]
STAGE_LABELS = {"new": "Leads", "engaged": "Engaged", "qualified": "Qualified",
                "trial_booked": "Trial booked", "converted": "Converted (paid)"}


def _pct(part: float, whole: float) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


def _stage_sets(s: Session) -> dict[str, set[int]]:
    leads = list(s.execute(select(Lead.id, Lead.status)))
    talked = set(s.scalars(select(Conversation.lead_id).join(Message).where(Message.role == "user")))
    linked = set(s.scalars(select(Payment.lead_id)))
    trials = set(s.scalars(select(Trial.lead_id)))
    paid = set(s.scalars(select(Payment.lead_id).where(Payment.status == "paid")))
    rank = {lid: FUNNEL_RANK.get(st, 0) for lid, st in leads}
    every = {lid for lid, _ in leads}
    engaged = {l for l in every if l in talked or rank[l] >= 1} | trials | paid
    qualified = {l for l in engaged if rank[l] >= 2 or l in linked or l in trials} | paid
    return {"new": every, "engaged": engaged, "qualified": qualified,
            "trial_booked": trials | {l for l in every if rank[l] == 3}, "converted": paid}


def funnel(s: Session) -> list[dict]:
    sets = _stage_sets(s)
    total = len(sets["new"])
    return [{"stage": STAGE_LABELS[k], "leads": len(sets[k]), "pct_of_leads": _pct(len(sets[k]), total)} for k in STAGES]


def conversion_by(s: Session, field: str) -> list[dict]:
    """Conversion by a lead field: 'segment' or 'source'."""
    sets = _stage_sets(s)
    col = getattr(Lead, field)
    groups: dict[str, list[int]] = {}
    for lid, key in s.execute(select(Lead.id, col)):
        groups.setdefault(key or "unknown", []).append(lid)
    rows = []
    for key, ids in groups.items():
        n = len(ids)
        trials = sum(1 for i in ids if i in sets["trial_booked"])
        conv = sum(1 for i in ids if i in sets["converted"])
        rows.append({field: key, "leads": n, "trials": trials, "converted": conv,
                     "trial_rate_pct": _pct(trials, n), "conversion_pct": _pct(conv, n)})
    return sorted(rows, key=lambda r: -r["conversion_pct"])


def product_demand(s: Session) -> list[dict]:
    discussed = Counter()
    for plans in s.scalars(select(Conversation.products_discussed)):
        discussed.update(plans or [])
    links = Counter(s.scalars(select(Payment.plan)))
    paid = Counter(s.scalars(select(Payment.plan).where(Payment.status == "paid")))
    revenue = dict(s.execute(select(Payment.plan, func.sum(Payment.amount)).where(Payment.status == "paid").group_by(Payment.plan)).all())
    plans = sorted(set(discussed) | set(links), key=lambda p: -discussed[p])
    return [{"plan": p, "conversations": discussed[p], "payment_links": links[p], "paid": paid[p],
             "link_to_paid_pct": _pct(paid[p], links[p]), "revenue_inr": int(revenue.get(p) or 0)} for p in plans]


def objections(s: Session, since: datetime | None = None, until: datetime | None = None) -> list[dict]:
    q = select(Conversation.objections)
    if since:
        q = q.where(Conversation.started_at >= since)
    if until:
        q = q.where(Conversation.started_at < until)
    if until:
        q = q.where(Conversation.started_at < until)
    counts = Counter()
    convs = 0
    for objs in s.scalars(q):
        convs += 1
        counts.update(set(objs or []))
    return [{"objection": o, "conversations": n, "pct_of_conversations": _pct(n, convs)} for o, n in counts.most_common()]


def lost_reasons(s: Session) -> list[dict]:
    counts = Counter()
    for status, profile in s.execute(select(Lead.status, Lead.profile_json).where(Lead.status.in_(("lost", "opted_out")))):
        counts["opted out" if status == "opted_out" else (profile or {}).get("lost_reason") or "unspecified"] += 1
    return [{"reason": r, "leads": n} for r, n in counts.most_common()]


def dispositions(s: Session, since: datetime | None = None, until: datetime | None = None) -> list[dict]:
    q = select(Conversation.disposition, func.count()).where(Conversation.disposition.is_not(None)).group_by(Conversation.disposition)
    if since:
        q = q.where(Conversation.started_at >= since)
    return [{"disposition": d, "conversations": n} for d, n in sorted(s.execute(q).all(), key=lambda r: -r[1])]


def followup_queue(s: Session) -> list[dict]:
    rows = s.execute(select(Followup, Lead.name, Lead.status, Lead.score).join(Lead, Lead.id == Followup.lead_id)
                     .where(Followup.status == "pending").order_by(Followup.due_at))
    return [{"lead_id": f.lead_id, "lead": name, "status": status, "score": score, "attempt": f.attempt_no,
             "channel": f.channel, "due_at": clock.aware(f.due_at), "reason": f.reason} for f, name, status, score in rows]


def escalation_queue(s: Session, include_resolved: bool = False) -> list[dict]:
    q = select(Escalation, Lead.name, Lead.status, Lead.score).join(Lead, Lead.id == Escalation.lead_id).order_by(Escalation.created_at)
    if not include_resolved:
        q = q.where(Escalation.status != "resolved")
    return [{"id": e.id, "lead_id": e.lead_id, "lead": name, "lead_status": status, "score": score,
             "reason": e.reason, "status": e.status, "assigned_to": e.assigned_to,
             "created_at": clock.aware(e.created_at), "conversation_id": e.conversation_id} for e, name, status, score in s.execute(q)]


def llm_ops(s: Session, since: datetime | None = None, until: datetime | None = None) -> dict:
    q = select(LLMCall)
    if since:
        q = q.where(LLMCall.created_at >= since)
    if until:
        q = q.where(LLMCall.created_at < until)
    calls = list(s.scalars(q))
    ok = [c for c in calls if c.ok]
    from app.llm import fallback_targets
    fallback_models = {t["model"] for t in fallback_targets()}
    by = {}
    for c in calls:
        b = by.setdefault((c.purpose, c.model), {"purpose": c.purpose, "model": c.model, "calls": 0, "failures": 0,
                                                 "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "latency": []})
        b["calls"] += 1
        b["failures"] += 0 if c.ok else 1
        b["input_tokens"] += c.input_tokens
        b["output_tokens"] += c.output_tokens
        b["cost_usd"] += c.cost_usd
        if c.ok:
            b["latency"].append(c.latency_ms)
    rows = []
    for b in by.values():
        lat = sorted(b.pop("latency"))
        b["avg_latency_ms"] = round(sum(lat) / len(lat)) if lat else None
        b["p95_latency_ms"] = lat[int(0.95 * (len(lat) - 1))] if lat else None
        b["cost_usd"] = round(b["cost_usd"], 5)
        rows.append(b)
    latencies = sorted(c.latency_ms for c in ok)
    conversations = len({c.conversation_id for c in calls if c.conversation_id})
    total_cost = sum(c.cost_usd for c in calls)
    return {
        "calls": len(calls),
        "failures": len(calls) - len(ok),
        "failure_rate_pct": _pct(len(calls) - len(ok), len(calls)),
        "fallback_calls": sum(1 for c in ok if c.model in fallback_models),
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
        "p95_latency_ms": latencies[int(0.95 * (len(latencies) - 1))] if latencies else None,
        "cost_usd": round(total_cost, 4),
        "cost_per_conversation_usd": round(total_cost / conversations, 5) if conversations else None,
        "by_purpose_model": sorted(rows, key=lambda r: (r["purpose"], r["model"])),
        "recent_failures": [{"at": clock.aware(c.created_at), "purpose": c.purpose, "model": c.model, "error": c.error}
                            for c in sorted(calls, key=lambda c: c.id, reverse=True) if not c.ok][:10],
    }


def period_summary(s: Session, start: datetime, end: datetime) -> dict:
    """What happened between start and end."""
    def count(model, *where):
        return s.scalar(select(func.count()).select_from(model).where(*where)) or 0

    paid_q = select(Payment).where(Payment.status == "paid", Payment.paid_at >= start, Payment.paid_at < end)
    paid = list(s.scalars(paid_q))
    convs = count(Conversation, Conversation.started_at >= start, Conversation.started_at < end)
    return {
        "new_leads": count(Lead, Lead.created_at >= start, Lead.created_at < end),
        "conversations": convs,
        "customer_messages": count(Message, Message.role == "user", Message.created_at >= start, Message.created_at < end),
        "trials_booked": count(Trial, Trial.created_at >= start, Trial.created_at < end),
        "payment_links_sent": count(Payment, Payment.created_at >= start, Payment.created_at < end),
        "conversions": len(paid),
        "revenue_inr": int(sum(p.amount for p in paid)),
        "followups_sent": count(Outbox, Outbox.status != "blocked", Outbox.created_at >= start, Outbox.created_at < end),
        "sends_blocked_by_opt_out": count(Outbox, Outbox.status == "blocked", Outbox.created_at >= start, Outbox.created_at < end),
        "opt_outs": count(Lead, Lead.opted_out_at >= start, Lead.opted_out_at < end),
        "escalations": count(Escalation, Escalation.created_at >= start, Escalation.created_at < end),
    }


def daily_trend(s: Session, days: int = 14, end: datetime | None = None) -> list[dict]:
    """One row per calendar day (UTC) for the last `days` days: leads, conversations, trials, conversions, revenue, model cost.

    Bucketed in Python from one query per table so it works the same on SQLite and Postgres; the volumes are small.
    """
    from datetime import timedelta
    end = end or clock.now()
    start_day = (end - timedelta(days=days - 1)).date()
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=end.tzinfo)
    rows = {start_day + timedelta(days=i): {"day": (start_day + timedelta(days=i)).isoformat(), "new_leads": 0, "conversations": 0,
                                           "trials_booked": 0, "conversions": 0, "revenue_inr": 0, "model_calls": 0,
                                           "failed_calls": 0, "cost_usd": 0.0} for i in range(days)}

    def bump(ts, key, by=1):
        if ts is None:
            return
        d = clock.aware(ts).date()
        if d in rows:
            rows[d][key] += by

    for (ts,) in s.execute(select(Lead.created_at).where(Lead.created_at >= start)):
        bump(ts, "new_leads")
    for (ts,) in s.execute(select(Conversation.started_at).where(Conversation.started_at >= start)):
        bump(ts, "conversations")
    for (ts,) in s.execute(select(Trial.created_at).where(Trial.created_at >= start)):
        bump(ts, "trials_booked")
    for ts, amount in s.execute(select(Payment.paid_at, Payment.amount).where(Payment.status == "paid", Payment.paid_at >= start)):
        bump(ts, "conversions")
        bump(ts, "revenue_inr", int(amount or 0))
    for ts, ok, cost in s.execute(select(LLMCall.created_at, LLMCall.ok, LLMCall.cost_usd).where(LLMCall.created_at >= start)):
        bump(ts, "model_calls")
        if not ok:
            bump(ts, "failed_calls")
        bump(ts, "cost_usd", float(cost or 0))
    out = list(rows.values())
    for r in out:
        r["cost_usd"] = round(r["cost_usd"], 5)
        r["conversion_pct"] = _pct(r["conversions"], r["new_leads"]) if r["new_leads"] else 0.0
    return out


def overview(s: Session) -> dict:
    sets = _stage_sets(s)
    n = len(sets["new"])
    revenue = s.scalar(select(func.sum(Payment.amount)).where(Payment.status == "paid")) or 0
    return {
        "leads": n,
        "converted": len(sets["converted"]),
        "conversion_pct": _pct(len(sets["converted"]), n),
        "trial_rate_pct": _pct(len(sets["trial_booked"]), n),
        "revenue_inr": int(revenue),
        "pending_followups": s.scalar(select(func.count()).select_from(Followup).where(Followup.status == "pending")) or 0,
        "open_escalations": s.scalar(select(func.count()).select_from(Escalation).where(Escalation.status != "resolved")) or 0,
        "opted_out": s.scalar(select(func.count()).select_from(Lead).where(Lead.status == "opted_out")) or 0,
        "generated_history_leads": sum(1 for p in s.scalars(select(Lead.profile_json)) if (p or {}).get("_history")),
    }
