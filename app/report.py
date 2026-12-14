"""Daily sales report.

1. Metrics are computed in code (app/metrics.py); every table in the report comes
   straight from them.
2. The model writes three short sections (What happened / Problems / Recommended
   actions) from those metrics plus summaries of conversations that did not convert.
3. Every percentage and rupee amount in that narrative must exist in the metrics;
   otherwise it is regenerated once, then replaced by a rule-based narrative.
4. The report is saved to reports/, stored in the reports table, and emailed to
   TEST_INBOX when SMTP is configured.
"""
import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import markdown as md_lib
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import channels, clock, metrics, settings
from app.guardrails import amounts_in_reply, numbers_in
from app.llm import LLMUnavailable, Router
from app.models import Conversation, Lead, Report, utcnow

PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")

PROMPT = """You are the sales operations analyst for {brand} (gym memberships, India). Write the narrative part of
today's sales report for the sales manager. The manager must be able to act on it tomorrow morning.

Metrics for the last 24 hours and all time (JSON, computed from the database):
{metrics}

Summaries of conversations in the last 24 hours that did not convert:
{samples}

Write markdown with exactly these three sections and nothing else:
## What happened
## Problems
## Recommended actions

Rules:
- 3 to 5 bullets per section, one or two sentences each.
- Use only numbers that appear in the metrics. Never calculate new percentages or amounts.
- Problems: name the biggest leaks in the funnel and why (objections, lost reasons, segments that underperform,
  failing follow-ups, model failures). If data is thin, say so instead of guessing.
- Recommended actions: concrete, with who does it (sales team, marketing, ops) and which leads or segment it
  targets. Prefer actions that can be done tomorrow. Point to the escalation queue when it is not empty.
- Plain, direct language. No preamble, no closing line."""


def _ist(dt: datetime) -> str:
    tz = ZoneInfo(settings.config()["business"]["timezone"])
    return clock.aware(dt).astimezone(tz).strftime("%d %b %Y %H:%M IST")


def collect(s: Session, start: datetime, end: datetime) -> dict:
    ops = metrics.llm_ops(s, since=start, until=end)      # bounded both ways so a report for a past day stays honest
    escalations = metrics.escalation_queue(s)
    return {
        "period": metrics.period_summary(s, start, end),
        "overall": metrics.overview(s),
        "funnel": metrics.funnel(s),
        "by_segment": metrics.conversion_by(s, "segment"),
        "by_source": metrics.conversion_by(s, "source"),
        "objections_24h": metrics.objections(s, since=start, until=end),
        "objections_all_time": metrics.objections(s),
        "dispositions_24h": metrics.dispositions(s, since=start, until=end),
        "lost_reasons": metrics.lost_reasons(s),
        "product_demand": metrics.product_demand(s),
        "followups_pending": len(metrics.followup_queue(s)),
        "escalations_open": len(escalations),
        "escalation_reasons": [e["reason"] for e in escalations][:8],
        "llm_24h": {k: v for k, v in ops.items() if k not in ("by_purpose_model", "recent_failures")},
    }


def _samples(s: Session, start: datetime, limit: int = 8) -> str:
    rows = s.execute(
        select(Conversation.summary, Conversation.disposition, Conversation.objections, Lead.segment)
        .join(Lead, Lead.id == Conversation.lead_id)
        .where(Conversation.started_at >= start, Conversation.summary.is_not(None),
               Conversation.disposition.not_in(("converted",)))
        .order_by(Conversation.started_at.desc()).limit(limit)
    )
    lines = [f"- [{seg}, {disp}, objections: {', '.join(objs or []) or 'none'}] {summ}" for summ, disp, objs, seg in rows]
    return "\n".join(lines) or "none"


def unverified_numbers(text: str, data: dict) -> list[float]:
    allowed = numbers_in(json.loads(json.dumps(data, default=str)))
    found = [float(x) for x in PERCENT.findall(text)] + amounts_in_reply(text)
    return [n for n in found if not any(abs(n - a) <= 0.5 for a in allowed)]


MIN_CONVERSATIONS_FOR_DAILY_PATTERN = 10


def _n(count: int, word: str, plural: str | None = None) -> str:
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def template_narrative(m: dict) -> str:
    """Rule-based narrative used when the model is unavailable or its numbers don't check out."""
    p, o = m["period"], m["overall"]
    happened = [
        f"{_n(p['new_leads'], 'new lead')}, {_n(p['conversations'], 'conversation')} and {_n(p['customer_messages'], 'customer message')} in the last 24 hours.",
        f"{_n(p['trials_booked'], 'trial')} booked, {_n(p['payment_links_sent'], 'payment link')} sent, {_n(p['conversions'], 'conversion')} worth ₹{p['revenue_inr']:,}.",
        f"{_n(p['followups_sent'], 'follow-up')} sent; {_n(p['opt_outs'], 'lead')} opted out; {_n(p['escalations'], 'new escalation')}.",
        f"All time: {_n(o['leads'], 'lead')}, {o['conversion_pct']}% converted, {o['trial_rate_pct']}% booked a trial.",
    ]
    problems, actions = [], []
    daily = p["conversations"] >= MIN_CONVERSATIONS_FOR_DAILY_PATTERN and m["objections_24h"]
    obj = m["objections_24h"] if daily else m["objections_all_time"]
    if obj:
        top = obj[0]
        scope = "today" if daily else "all time (too few conversations today for a daily pattern)"
        problems.append(f"Most common objection, {scope}: {top['objection']} ({top['pct_of_conversations']}% of conversations).")
        actions.append({
            "price": "Sales team: lead with the per-month cost of 6- and 12-month plans and offer the free trial before any discount talk.",
            "timing": "Sales team: offer a trial slot this week to leads who said 'next month', instead of waiting.",
            "location": "Marketing: highlight Cult Home for leads far from a centre.",
            "competitor": "Sales team: use the competitor notes and push the trial so leads compare in person.",
            "past_failure": "Sales team: offer short plans plus a fixed class schedule to lapsed members.",
            "discount": "Ops: review whether the 3-month discount cap is losing deals; refused requests are in the escalation queue.",
        }.get(top["objection"], f"Sales team: review the playbook answer for '{top['objection']}'."))
    if m["lost_reasons"]:
        lr = m["lost_reasons"][0]
        problems.append(f"Top lost reason: {lr['reason']} ({_n(lr['leads'], 'lead')}).")
    segs = [r for r in m["by_segment"] if r["leads"] >= 3]
    if len(segs) >= 2:
        worst = min(segs, key=lambda r: r["conversion_pct"])
        problems.append(f"Weakest segment: {worst['segment']} at {worst['conversion_pct']}% conversion.")
        actions.append(f"Marketing: review the pitch and offer for the {worst['segment']} segment.")
    if m["llm_24h"]["failure_rate_pct"] > 5:
        problems.append(f"Model call failure rate was {m['llm_24h']['failure_rate_pct']}% in the last 24 hours.")
        actions.append("Ops: check the primary model provider and API keys; the fallback handled what it could.")
    if m["escalations_open"]:
        actions.append(f"Sales team: work through the {_n(m['escalations_open'], 'open escalation')} first thing tomorrow.")
    if not problems:
        problems.append("Not enough activity in the last 24 hours to identify a pattern.")
    if not actions:
        actions.append("No specific action; keep monitoring.")
    bullets = lambda xs: "\n".join(f"- {x}" for x in xs)  # noqa: E731
    return f"## What happened\n{bullets(happened)}\n\n## Problems\n{bullets(problems)}\n\n## Recommended actions\n{bullets(actions)}"


def write_narrative(s: Session, router: Router, m: dict, start: datetime) -> tuple[str, str]:
    """Returns (narrative_markdown, source)."""
    messages = [{"role": "user", "content": PROMPT.format(
        brand=settings.config()["business"]["brand"],
        metrics=json.dumps(m, default=str, ensure_ascii=False), samples=_samples(s, start))}]
    for _ in range(2):
        try:
            res = router.chat(s, messages, purpose="report")
        except LLMUnavailable:
            break
        text = (res.content or "").strip()
        bad = unverified_numbers(text, m)
        if text and "## Recommended actions" in text and not bad:
            return text, "model"
        messages += [{"role": "assistant", "content": text},
                     {"role": "user", "content": f"These numbers are not in the metrics: {bad}. Rewrite using only numbers from the metrics, keeping the three sections."}]
    return template_narrative(m), "template"


def _table(rows: list[dict], cols: list[str] | None = None) -> str:
    if not rows:
        return "_none_\n"
    cols = cols or list(rows[0].keys())
    out = ["| " + " | ".join(c.replace("_", " ") for c in cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join(str(r.get(c, "")) for c in cols) + " |")
    return "\n".join(out) + "\n"


def render_markdown(m: dict, narrative: str, start: datetime, end: datetime, source: str) -> str:
    p = m["period"]
    glance = [{"metric": k.replace("_", " "), "last 24h": (f"₹{v:,}" if k == "revenue_inr" else v)} for k, v in p.items()]
    llm = m["llm_24h"]
    return f"""# Daily sales report

Period: {_ist(start)} to {_ist(end)} · narrative written by: {source}

## At a glance (last 24 hours)
{_table(glance)}
{narrative}

## Funnel (all time)
{_table(m['funnel'])}
## Conversion by segment
{_table(m['by_segment'])}
## Conversion by source
{_table(m['by_source'])}
## Objections (last 24 hours)
{_table(m['objections_24h'])}
## Lost reasons (all time)
{_table(m['lost_reasons'])}
## Product demand (all time)
{_table(m['product_demand'])}
## Queues
- Follow-ups pending: {m['followups_pending']}
- Open escalations: {m['escalations_open']}
{"".join(f"  - {r}" + chr(10) for r in m['escalation_reasons'])}
## Model usage (last 24 hours)
- Calls: {llm['calls']} · failures: {llm['failures']} ({llm['failure_rate_pct']}%) · served by fallback: {llm['fallback_calls']}
- Average latency: {llm['avg_latency_ms']} ms · p95: {llm['p95_latency_ms']} ms
- Cost: ${llm['cost_usd']} · per conversation: ${llm['cost_per_conversation_usd']}
"""


def to_html(markdown_text: str) -> str:
    body = md_lib.markdown(markdown_text, extensions=["tables"])
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
body{{font-family:system-ui,Segoe UI,sans-serif;color:#191919;max-width:760px;margin:24px auto;padding:0 16px;line-height:1.5}}
h1{{font-size:22px}} h2{{font-size:17px;margin-top:28px;border-bottom:1px solid #e7e7e7;padding-bottom:4px}}
table{{border-collapse:collapse;font-size:14px;margin:8px 0}} th,td{{border:1px solid #e7e7e7;padding:4px 8px;text-align:left}}
th{{background:#f9f9f9;color:#666}} li{{margin:3px 0}}
</style></head><body>{body}</body></html>"""


def generate(s: Session, router: Router, end: datetime | None = None, hours: int = 24, email: bool = True) -> Report:
    end = end or utcnow()
    start = end - timedelta(hours=hours)
    m = collect(s, start, end)
    narrative, source = write_narrative(s, router, m, start)
    text = render_markdown(m, narrative, start, end, source)
    html = to_html(text)

    tz = ZoneInfo(settings.config()["business"]["timezone"])
    stamp = clock.aware(end).astimezone(tz).strftime("%Y-%m-%d_%H%M")
    path = settings.ROOT / "reports" / f"daily_{stamp}.md"
    try:
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        file_path = path.relative_to(settings.ROOT).as_posix()
    except OSError as exc:                  # read-only or foreign-owned filesystem: the database copy is the record
        print(f"report file not written ({exc}); stored in the database only")
        file_path = None

    status = None
    if email:
        status, _err = channels.send_test_inbox_email(f"Daily sales report · {_ist(end)}", text, html)
    report = Report(period_start=start, period_end=end, markdown=text, html=html, narrative_source=source,
                    metrics_json=json.loads(json.dumps(m, default=str)), email_status=status,
                    file_path=file_path)
    s.add(report)
    s.flush()
    return report
