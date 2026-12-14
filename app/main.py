"""FastAPI app: chat API, lead lookup, trace, simulated payments, follow-ups, admin toggles."""
import base64
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import agent, analyzer, clock, followups, report, settings
from app.catalog import sync_products
from app.db import init_db, session_scope
from app.leads import cancel_pending_followups
from app.llm import FAILURE_INJECTION, router
from app.models import Conversation, Escalation, Followup, Lead, LLMCall, Message, Outbox, Payment, Product, Report, Trial, utcnow

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("sales_agent")


def followup_job() -> list[str]:
    with session_scope() as s:
        out = followups.run_due(s, router)
    for line in out:
        log.info(line)
    return out


def report_job() -> dict:
    with session_scope() as s:
        r = report.generate(s, router)
        out = {"id": r.id, "narrative_source": r.narrative_source, "email_status": r.email_status, "file": r.file_path}
    log.info("daily report %s", out)
    return out


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with session_scope() as s:
        empty = not s.scalar(select(func.count()).select_from(Lead))
    if empty and settings.SEED_IF_EMPTY:
        import seed

        seed.main(history=settings.SEED_HISTORY)
    with session_scope() as s:
        sync_products(s)
        clock.load(s)
    scheduler = None
    if settings.SCHEDULER_ENABLED:
        from apscheduler.schedulers.background import BackgroundScheduler

        scheduler = BackgroundScheduler(timezone="UTC")
        minutes = settings.config()["followups"]["worker_interval_minutes"]
        scheduler.add_job(followup_job, "interval", minutes=minutes, id="followups", max_instances=1, coalesce=True)
        scheduler.add_job(report_job, "cron", hour=settings.config()["reports"]["daily_hour_ist"], minute=0,
                          timezone=settings.config()["business"]["timezone"], id="daily_report", coalesce=True)
        scheduler.start()
    yield
    if scheduler:
        scheduler.shutdown(wait=False)


app = FastAPI(title="Sales Agent", lifespan=lifespan)
OPEN_PATHS = {"/health"}


@app.middleware("http")
async def demo_password(request: Request, call_next):
    """HTTP Basic auth on every route when DEMO_PASSWORD is set (any user name)."""
    if settings.DEMO_PASSWORD and request.url.path not in OPEN_PATHS:
        ok = False
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(given, settings.DEMO_PASSWORD)
            except (ValueError, UnicodeDecodeError):
                ok = False
        if not ok:
            return Response("Password required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="sales demo"'})
    return await call_next(request)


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
    """End the open conversation and analyse it straight away (summary, disposition, first follow-up)."""
    with session_scope() as s:
        conv_id = agent.end_conversation(s, lead_id)
        if conv_id is None:
            return {"ended_conversation_id": None}
        return {"ended_conversation_id": conv_id, **analyzer.analyze(s, router, conv_id)}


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
        out["followups"] = [
            {"id": f.id, "attempt": f.attempt_no, "status": f.status, "channel": f.channel, "reason": f.reason,
             "due_at": f.due_at.isoformat(), "sent_at": f.sent_at.isoformat() if f.sent_at else None,
             "stopped": (f.context_json or {}).get("stopped")}
            for f in s.scalars(select(Followup).where(Followup.lead_id == lead_id).order_by(Followup.id))
        ]
        out["outbox"] = [
            {"at": o.created_at.isoformat(), "channel": o.channel, "to": o.to_address, "subject": o.subject,
             "body": o.body, "status": o.status}
            for o in s.scalars(select(Outbox).where(Outbox.lead_id == lead_id).order_by(Outbox.id))
        ]
        out["conversations"] = []
        for c in convs:
            msgs = s.scalars(select(Message).where(Message.conversation_id == c.id).order_by(Message.id))
            out["conversations"].append({
                "id": c.id, "started_at": c.started_at.isoformat(), "ended": c.ended_at is not None,
                "summary": c.summary, "disposition": c.disposition, "objections": c.objections,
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


class FastForwardIn(BaseModel):
    hours: float = Field(gt=0, le=24 * 30)


@app.post("/admin/fast-forward")
def fast_forward(body: FastForwardIn):
    """Move the app clock forward and run the follow-up worker, as if that much time had passed."""
    with session_scope() as s:
        offset = clock.advance(s, body.hours)
    return {"clock_offset_hours": offset, "now": utcnow().isoformat(), "log": followup_job()}


@app.post("/admin/run-followups")
def run_followups():
    return {"now": utcnow().isoformat(), "log": followup_job()}


@app.get("/admin/clock")
def get_clock():
    return {"clock_offset_hours": clock.offset_hours(), "now": utcnow().isoformat()}


@app.post("/admin/reset")
def reset_demo(history: bool = False):
    """Fresh demo database: drop everything and reseed (optionally with generated history)."""
    import seed

    seed.main(history=history)
    FAILURE_INJECTION["primary_down"] = False
    return {"ok": True, "clock_offset_hours": clock.offset_hours()}


@app.post("/admin/report")
def generate_report():
    """Generate the daily report now (covers the last 24 hours of app time)."""
    return report_job()


@app.get("/reports")
def list_reports():
    with session_scope() as s:
        return [{"id": r.id, "created_at": r.created_at.isoformat(), "period_end": r.period_end.isoformat(),
                 "narrative_source": r.narrative_source, "email_status": r.email_status, "file": r.file_path,
                 "url": f"/reports/{r.id}"} for r in s.scalars(select(Report).order_by(Report.id.desc()))]


@app.get("/reports/{report_id}", response_class=HTMLResponse)
def show_report(report_id: int):
    with session_scope() as s:
        r = s.get(Report, report_id)
        if not r:
            raise HTTPException(404, "report not found")
        return r.html


@app.get("/outbox")
def outbox(limit: int = 50):
    with session_scope() as s:
        rows = s.scalars(select(Outbox).order_by(Outbox.id.desc()).limit(limit))
        return [{"id": o.id, "lead_id": o.lead_id, "at": o.created_at.isoformat(), "channel": o.channel,
                 "to": o.to_address, "subject": o.subject, "body": o.body, "status": o.status} for o in rows]


@app.post("/admin/reload")
def reload_config():
    """Re-read config.yaml and products.yaml, resync prices, and re-embed the knowledge base."""
    from app.kb import load_kb

    settings.reload()
    with session_scope() as s:
        n = sync_products(s)
        chunks = load_kb(s)
    return {"ok": True, "products": n, "kb_chunks": chunks}


@app.get("/health")
def health():
    with session_scope() as s:
        count = lambda m: s.scalar(select(func.count()).select_from(m))  # noqa: E731
        return {"ok": True, "products": count(Product), "leads": count(Lead), "trials": count(Trial),
                "payments": count(Payment), "pending_followups": followups.pending_count(s),
                "clock_offset_hours": clock.offset_hours(), "open_escalations": s.scalar(
                    select(func.count()).select_from(Escalation).where(Escalation.status == "open")),
                "keys": {"openai": bool(settings.OPENAI_API_KEY), "groq": bool(settings.GROQ_API_KEY)}}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
