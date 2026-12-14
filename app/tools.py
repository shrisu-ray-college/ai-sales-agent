"""Tools the agent can call. Every business rule is enforced here, in code.

To add a tool: write a function taking (ctx, **args) that returns a dict, add its
JSON schema to tool_specs(), and register it in TOOLS at the bottom of this file.
"""
import json
import logging
import secrets
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import kb, settings
from app.catalog import max_discount_pct
from app.leads import advance_status, can_send_outbound, cancel_pending_followups, escalate as open_escalation, opt_out as do_opt_out
from app.models import Conversation, Followup, Lead, Message, Payment, Product, Trial, utcnow


log = logging.getLogger("sales_agent")


@dataclass
class TurnContext:
    session: Session
    lead: Lead
    conversation: Conversation
    events: list[str] = field(default_factory=list)   # what happened this turn, for the UI and trace


def _product(ctx: TurnContext, plan: str, months: int) -> Product | None:
    return ctx.session.scalar(select(Product).where(Product.plan == plan, Product.duration_months == months))


def _plans(ctx: TurnContext) -> list[str]:
    return list(ctx.session.scalars(select(Product.plan).distinct()))


# ---------------------------------------------------------------- catalogue

def get_product(ctx: TurnContext, plan: str | None = None) -> dict:
    q = select(Product).order_by(Product.plan, Product.duration_months)
    if plan:
        q = q.where(Product.plan == plan)
    rows = list(ctx.session.scalars(q))
    if not rows:
        return {"error": f"unknown plan '{plan}'", "valid_plans": _plans(ctx)}
    out = {}
    for p in rows:
        entry = out.setdefault(p.plan, {"plan": p.plan, "name": p.name, **p.features_json, "durations_months": []})
        entry["durations_months"].append(p.duration_months)
    return {"products": list(out.values())}


def get_pricing(ctx: TurnContext, plan: str | None = None, duration_months: int | None = None) -> dict:
    q = select(Product).order_by(Product.plan, Product.duration_months)
    if plan:
        q = q.where(Product.plan == plan)
    if duration_months:
        q = q.where(Product.duration_months == duration_months)
    rows = list(ctx.session.scalars(q))
    if not rows:
        return {"error": "no matching plan/duration", "valid_plans": _plans(ctx)}
    return {
        "currency": "INR",
        "prices": [
            {"plan": p.plan, "name": p.name, "duration_months": p.duration_months,
             "price": int(p.price), "per_month": round(p.price / p.duration_months)}
            for p in rows
        ],
    }


def search_kb(ctx: TurnContext, query: str) -> dict:
    chunks = kb.search(ctx.session, query, k=3)
    return {"results": [{"source": c.source, "content": c.content} for c in chunks]}


# ---------------------------------------------------------------- discounts

def _refusals_so_far(ctx: TurnContext) -> int:
    rows = ctx.session.scalars(
        select(Message.content).where(
            Message.conversation_id == ctx.conversation.id, Message.tool_name == "check_discount"
        )
    )
    return sum(1 for c in rows if c and '"allowed": false' in c)


def check_discount(ctx: TurnContext, plan: str, duration_months: int, requested_pct: float) -> dict:
    product = _product(ctx, plan, duration_months)
    if not product:
        return {"error": "no matching plan/duration", "valid_plans": _plans(ctx)}
    limit = max_discount_pct(plan, duration_months)
    allowed = 0 <= requested_pct <= limit
    result = {
        "plan": plan, "duration_months": duration_months, "list_price": int(product.price),
        "requested_pct": requested_pct, "allowed": allowed, "max_allowed_pct": limit,
        "price_at_max_discount": round(product.price * (1 - limit / 100)),
    }
    if allowed:
        result["price_at_requested"] = round(product.price * (1 - requested_pct / 100))
        return result

    # Not allowed: show longer plans with bigger allowed discounts as alternatives.
    longer = ctx.session.scalars(
        select(Product).where(Product.plan == plan, Product.duration_months > duration_months)
        .order_by(Product.duration_months)
    )
    result["alternatives"] = [
        {"duration_months": p.duration_months, "price": int(p.price),
         "max_discount_pct": max_discount_pct(plan, p.duration_months),
         "per_month_at_max_discount": round(p.price * (1 - max_discount_pct(plan, p.duration_months) / 100) / p.duration_months)}
        for p in longer
    ]
    result["note"] = "Do not offer more than max_allowed_pct. Offer the alternatives or the free trial."

    threshold = settings.config()["escalation"]["discount_refusals_before_escalation"]
    if settings.config()["discount"]["escalate_when_pushed_above_limit"] and _refusals_so_far(ctx) + 1 >= threshold:
        open_escalation(ctx.session, ctx.lead, ctx.conversation.id,
                        f"discount pushed above limit ({requested_pct}% on {plan} {duration_months}m)")
        ctx.events.append("escalated: discount above limit")
        result["escalated"] = True
        result["note"] = "Escalated to the membership team. Tell the customer someone from the team will contact them about pricing; promise nothing."
    return result


# ---------------------------------------------------------------- actions

def book_trial(ctx: TurnContext, slot: str, centre_area: str | None = None, class_type: str | None = None) -> dict:
    trial = Trial(lead_id=ctx.lead.id, conversation_id=ctx.conversation.id, slot=slot,
                  centre_area=centre_area or ctx.lead.city, class_type=class_type)
    ctx.session.add(trial)
    ctx.session.flush()
    advance_status(ctx.lead, "trial_booked")
    ctx.events.append(f"trial booked: {slot}")
    return {"booked": True, "trial_id": f"TR-{trial.id:05d}", "slot": slot,
            "centre_area": trial.centre_area, "class_type": class_type,
            "free_sessions": settings.config()["business"]["trial_free_sessions"]}


def create_payment_link(ctx: TurnContext, plan: str, duration_months: int, discount_pct: float = 0) -> dict:
    product = _product(ctx, plan, duration_months)
    if not product:
        return {"error": "no matching plan/duration", "valid_plans": _plans(ctx)}
    limit = max_discount_pct(plan, duration_months)
    if discount_pct < 0 or discount_pct > limit:
        return {"error": f"discount {discount_pct}% not allowed; max is {limit}%", "max_allowed_pct": limit}

    requires = product.features_json.get("requires") or []
    if requires:
        has_base = ctx.session.scalar(
            select(func.count()).select_from(Payment).where(Payment.lead_id == ctx.lead.id, Payment.plan.in_(requires))
        )
        if not has_base:
            return {"error": f"{product.name} needs one of {requires} first; create that payment link first"}

    amount = round(product.price * (1 - discount_pct / 100))
    payment = Payment(lead_id=ctx.lead.id, conversation_id=ctx.conversation.id, product_id=product.id,
                      plan=plan, duration_months=duration_months, list_price=product.price,
                      discount_pct=discount_pct, amount=amount, token=secrets.token_urlsafe(12))
    ctx.session.add(payment)
    ctx.session.flush()
    advance_status(ctx.lead, "qualified")
    ctx.events.append(f"payment link: {plan} {duration_months}m")
    return {"url": f"{settings.PUBLIC_BASE_URL}/pay/{payment.token}", "plan": product.name,
            "duration_months": duration_months, "list_price": int(product.price),
            "discount_pct": discount_pct, "amount": amount}


def schedule_followup(ctx: TurnContext, in_hours: int, reason: str) -> dict:
    lead = ctx.lead
    channel = lead.preferred_channel if lead.preferred_channel in (lead.consent_channels or []) else None
    channel = channel or next((c for c in (lead.consent_channels or []) if c != "web"), None)
    if not channel or not can_send_outbound(lead, channel):
        return {"scheduled": False, "error": "lead has no consented outbound channel or has opted out"}
    in_hours = max(1, min(int(in_hours), 24 * 30))
    pending = ctx.session.scalar(
        select(func.count()).select_from(Followup).where(Followup.lead_id == lead.id, Followup.status == "pending")
    )
    if pending:
        cancel_pending_followups(ctx.session, lead.id)   # keep one pending follow-up per lead
    fu = Followup(lead_id=lead.id, due_at=utcnow() + timedelta(hours=in_hours), channel=channel,
                  reason=reason, attempt_no=1,
                  context_json={"reason": reason, "profile": {k: v for k, v in (lead.profile_json or {}).items() if not k.startswith("_")}})
    ctx.session.add(fu)
    ctx.events.append(f"follow-up in {in_hours}h via {channel}")
    return {"scheduled": True, "in_hours": in_hours, "channel": channel}


def update_lead(ctx: TurnContext, status: str, reason: str) -> dict:
    if status not in ("qualified", "lost"):
        return {"error": "status must be 'qualified' or 'lost' (conversion happens only via payment)"}
    advance_status(ctx.lead, status)
    profile = dict(ctx.lead.profile_json or {})
    if status == "lost":
        profile["lost_reason"] = reason
        cancel_pending_followups(ctx.session, ctx.lead.id)
    ctx.lead.profile_json = profile
    ctx.events.append(f"status -> {ctx.lead.status}")
    return {"status": ctx.lead.status}


def escalate(ctx: TurnContext, reason: str) -> dict:
    esc = open_escalation(ctx.session, ctx.lead, ctx.conversation.id, reason)
    ctx.events.append(f"escalated: {reason}")
    return {"escalated": True, "ticket": f"ESC-{esc.id:05d}"}


def opt_out(ctx: TurnContext, reason: str = "customer request") -> dict:
    cancelled = do_opt_out(ctx.session, ctx.lead)
    ctx.events.append("opted out")
    return {"opted_out": True, "followups_cancelled": cancelled}


# ---------------------------------------------------------------- registry

def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required},
    }}


def plan_ids() -> list[str]:
    return [p["plan"] for p in settings.products_file()["plans"]]


def durations() -> list[int]:
    return sorted({int(m) for p in settings.products_file()["plans"] for m in p["prices"]})


def tool_specs() -> list[dict]:
    """Tool schemas. Plan ids and durations come from products.yaml, so a new product needs no code change."""
    plan = {"type": "string", "enum": plan_ids()}
    months = {"type": "integer", "enum": durations()}
    return [
        _fn("get_product", "Plan details and features (no prices). Omit plan to list all plans.",
            {"plan": plan}, []),
        _fn("get_pricing", "Current prices in INR. Call this every turn in which you mention a price.",
            {"plan": plan, "duration_months": months}, []),
        _fn("search_kb", "Search FAQs, policies, objection handling and competitor notes.",
            {"query": {"type": "string"}}, ["query"]),
        _fn("check_discount", "Check whether a discount is allowed. Never offer a discount without calling this.",
            {"plan": plan, "duration_months": months, "requested_pct": {"type": "number"}},
            ["plan", "duration_months", "requested_pct"]),
        _fn("book_trial", "Book the free trial session once the customer has agreed to a day and time.",
            {"slot": {"type": "string", "description": "day and time, e.g. 'Saturday 7 AM'"},
             "centre_area": {"type": "string"}, "class_type": {"type": "string"}}, ["slot"]),
        _fn("create_payment_link", "Create a payment link once the customer has chosen a plan and duration.",
            {"plan": plan, "duration_months": months, "discount_pct": {"type": "number"}},
            ["plan", "duration_months"]),
        _fn("schedule_followup", "Schedule a follow-up message when the customer wants time to decide.",
            {"in_hours": {"type": "integer"}, "reason": {"type": "string"}}, ["in_hours", "reason"]),
        _fn("update_lead", "Mark the lead qualified (clear need and budget) or lost (clearly not interested).",
            {"status": {"type": "string", "enum": ["qualified", "lost"]}, "reason": {"type": "string"}},
            ["status", "reason"]),
        _fn("escalate", "Hand over to the human membership team.",
            {"reason": {"type": "string"}}, ["reason"]),
        _fn("opt_out", "The customer does not want to be contacted again.",
            {"reason": {"type": "string"}}, []),
    ]


TOOLS = {
    "get_product": get_product,
    "get_pricing": get_pricing,
    "search_kb": search_kb,
    "check_discount": check_discount,
    "book_trial": book_trial,
    "create_payment_link": create_payment_link,
    "schedule_followup": schedule_followup,
    "update_lead": update_lead,
    "escalate": escalate,
    "opt_out": opt_out,
}


def run_tool(ctx: TurnContext, name: str, args: dict) -> dict:
    """Run one tool. A tool failure is returned to the model as an error, never raised:
    one bad argument or a provider hiccup inside a tool must not fail the whole turn."""
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": f"unknown tool {name}"}
    try:
        return fn(ctx, **args)
    except TypeError as exc:
        return {"error": f"bad arguments: {exc}"}
    except Exception as exc:  # noqa: BLE001
        log.exception("tool %s failed", name)
        ctx.events.append(f"tool {name} failed: {type(exc).__name__}")
        return {"error": f"{name} failed ({type(exc).__name__}); tell the customer you will check and continue"}


def to_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False)
