"""FastAPI app: chat API, lead lookup, trace, simulated payments, admin toggles."""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import agent, settings
from app.catalog import sync_products
from app.db import init_db, session_scope
from app.leads import cancel_pending_followups
from app.llm import FAILURE_INJECTION
from app.models import Conversation, Escalation, Lead, LLMCall, Message, Payment, Product, Trial, utcnow

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with session_scope() as s:
        sync_products(s)
    yield


app = FastAPI(title="Sales Agent", lifespan=lifespan)


# ---------------------------------------------------------------- chat

class ChatIn(BaseModel):
    lead_id: int
    message: str = Field(min_length=1, max_length=2000)


@app.post("/chat")
def chat(body: ChatIn):
    with session_scope() as s:
        try:
            return agent.handle_message(s, body.lead_id, body.message)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc


@app.post("/chat/{lead_id}/end")
def end_chat(lead_id: int):
    with session_scope() as s:
        return {"ended_conversation_id": agent.end_conversation(s, lead_id)}


# ---------------------------------------------------------------- leads

class LeadIn(BaseModel):
    name: str
    email: str | None = None
    phone: str | None = None
    city: str | None = None
    source: str = "website_form"
    segment: str | None = None
    consent_channels: list[str] = ["web", "email"]
    preferred_channel: str = "email"


def _lead_dict(lead: Lead) -> dict:
    return {
        "id": lead.id, "name": lead.name, "city": lead.city, "segment": lead.segment,
        "source": lead.source, "status": lead.status, "score": lead.score,
        "profile": {k: v for k, v in (lead.profile_json or {}).items() if not k.startswith("_")},
        "consent_channels": lead.consent_channels, "preferred_channel": lead.preferred_channel,
        "opted_out": lead.opted_out_at is not None,
    }


@app.get("/leads")
def list_leads():
    with session_scope() as s:
        return [_lead_dict(l) for l in s.scalars(select(Lead).order_by(Lead.id))]


@app.post("/leads")
def create_lead(body: LeadIn):
    with session_scope() as s:
        lead = Lead(**body.model_dump(), status="new", profile_json={})
        s.add(lead)
        s.flush()
        return _lead_dict(lead)


@app.get("/leads/{lead_id}")
def get_lead(lead_id: int):
    with session_scope() as s:
        lead = s.get(Lead, lead_id)
        if not lead:
            raise HTTPException(404, "lead not found")
        convs = s.scalars(select(Conversation).where(Conversation.lead_id == lead_id).order_by(Conversation.started_at))
        out = _lead_dict(lead)
        out["conversations"] = []
        for c in convs:
            msgs = s.scalars(select(Message).where(Message.conversation_id == c.id).order_by(Message.id))
            out["conversations"].append({
                "id": c.id, "started_at": c.started_at.isoformat(), "ended": c.ended_at is not None,
                "summary": c.summary,
                "messages": [{"role": m.role, "content": m.content, "tool_name": m.tool_name} for m in msgs],
            })
        return out


@app.get("/conversations/{conv_id}/trace")
def trace(conv_id: int):
    """Why did the agent say that? Every message, tool call and model call, in order."""
    with session_scope() as s:
        msgs = s.scalars(select(Message).where(Message.conversation_id == conv_id).order_by(Message.id))
        calls = s.scalars(select(LLMCall).where(LLMCall.conversation_id == conv_id).order_by(LLMCall.id))
        return {
            "messages": [{"at": m.created_at.isoformat(), "role": m.role, "content": m.content,
                          "tool_name": m.tool_name, "tool_args": m.tool_args} for m in msgs],
            "llm_calls": [{"at": c.created_at.isoformat(), "purpose": c.purpose, "model": c.model, "ok": c.ok,
                           "error": c.error, "input_tokens": c.input_tokens, "output_tokens": c.output_tokens,
                           "latency_ms": c.latency_ms, "cost_usd": round(c.cost_usd, 6)} for c in calls],
        }


# ---------------------------------------------------------------- simulated payment

def _payment(s, token: str) -> Payment:
    p = s.scalar(select(Payment).where(Payment.token == token))
    if not p:
        raise HTTPException(404, "payment link not found")
    return p


@app.get("/pay/{token}", response_class=HTMLResponse)
def pay_page(token: str):
    with session_scope() as s:
        p = _payment(s, token)
        lead = s.get(Lead, p.lead_id)
        done = p.status == "paid"
        button = "<p><b>Paid. Welcome aboard!</b></p>" if done else (
            f"<form method='post' action='/pay/{token}'><button>Pay ₹{p.amount:,.0f} (simulated)</button></form>")
        return f"""<!doctype html><meta name=viewport content='width=device-width'>
<body style='font-family:system-ui;max-width:420px;margin:40px auto'>
<h2>Membership payment</h2><p>{lead.name}</p>
<p>Plan: {p.plan} · {p.duration_months} months<br>List price: ₹{p.list_price:,.0f}<br>
Discount: {p.discount_pct:g}%<br><b>Amount: ₹{p.amount:,.0f}</b></p>{button}
<p style='color:#888;font-size:12px'>Demo only. No real payment is taken.</p></body>"""


@app.post("/pay/{token}", response_class=HTMLResponse)
def pay(token: str):
    with session_scope() as s:
        p = _payment(s, token)
        if p.status != "paid":
            p.status, p.paid_at = "paid", utcnow()
            lead = s.get(Lead, p.lead_id)
            if lead.status != "opted_out":
                lead.status = "converted"
                lead.score = 100
            cancel_pending_followups(s, lead.id)
    return pay_page(token)


# ---------------------------------------------------------------- admin

class FailureIn(BaseModel):
    primary_down: bool


@app.post("/admin/failure")
def set_failure(body: FailureIn):
    FAILURE_INJECTION["primary_down"] = body.primary_down
    return FAILURE_INJECTION


@app.get("/admin/failure")
def get_failure():
    return FAILURE_INJECTION


@app.post("/admin/reload")
def reload_config():
    """Re-read config.yaml and products.yaml, resync product prices."""
    settings.reload()
    with session_scope() as s:
        n = sync_products(s)
    return {"ok": True, "products": n}


@app.get("/health")
def health():
    with session_scope() as s:
        count = lambda m: s.scalar(select(func.count()).select_from(m))  # noqa: E731
        return {"ok": True, "products": count(Product), "leads": count(Lead), "trials": count(Trial),
                "payments": count(Payment), "open_escalations": s.scalar(
                    select(func.count()).select_from(Escalation).where(Escalation.status == "open")),
                "keys": {"openai": bool(settings.OPENAI_API_KEY), "groq": bool(settings.GROQ_API_KEY)}}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
