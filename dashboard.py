"""Sales dashboard (Streamlit). Reads the same database as the API through app/metrics.py.

Run:  streamlit run dashboard.py
"""
from datetime import timedelta

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import select

import secrets

from app import about, clock, followups, importer, metrics, report, settings
from app.db import init_db, session_scope
from app.llm import router
from app.models import (Conversation, Escalation, EvalRun, Followup, Lead, LLMCall, Message, Outbox, Payment, Report,
                        ReviewItem, Trial, utcnow)

BLUE = "#257de0"     # single-series bars: one hue, no legend
INK, MUTED, GRID = "#191919", "#666666", "#e7e7e7"

st.set_page_config(page_title="Sales dashboard", layout="wide")

if settings.DEMO_PASSWORD and not st.session_state.get("authed"):
    given = st.text_input("Password", type="password")
    if given and secrets.compare_digest(given, settings.DEMO_PASSWORD):
        st.session_state.authed = True
        st.rerun()
    if given:
        st.error("Wrong password")
    st.stop()

try:
    init_db()
except Exception:  # noqa: BLE001 - the API creates the schema; a race on first deploy is harmless
    pass


def _room(values: pd.Series) -> alt.Scale:
    """Leave space right of the longest bar for its value label."""
    top = float(values.max() or 1)
    return alt.Scale(domain=[0, top * 1.25], nice=False)


def hbar(df: pd.DataFrame, value: str, label: str, title: str, fmt: str = ",.0f", suffix: str = "") -> None:
    """Horizontal single-series bar chart with value labels at the bar end and a hover tooltip."""
    if df.empty:
        st.caption(f"{title}: no data yet")
        return
    base = alt.Chart(df).encode(
        y=alt.Y(f"{label}:N", sort="-x", title=None, axis=alt.Axis(labelColor=INK, labelLimit=180, ticks=False, domain=False)),
        x=alt.X(f"{value}:Q", title=None, scale=_room(df[value]),
                axis=alt.Axis(labelColor=MUTED, gridColor=GRID, domain=False, ticks=False, tickCount=5)),
        tooltip=[alt.Tooltip(f"{label}:N"), alt.Tooltip(f"{value}:Q", format=fmt)],
    )
    bars = base.mark_bar(color=BLUE, cornerRadiusEnd=4, height={"band": 0.6})
    text = base.mark_text(align="left", dx=4, color=INK).encode(text=alt.Text(f"{value}:Q", format=fmt))
    chart = (bars + text).properties(title=alt.TitleParams(title + suffix, color=INK, anchor="start", fontSize=14),
                                     height=alt.Step(30))
    st.altair_chart(chart.configure_view(strokeWidth=0), use_container_width=True)


def trend(df: pd.DataFrame, fields: list[tuple[str, str]], title: str, fmt: str = ",.0f") -> None:
    """Daily line chart: one line per (column, label); the x axis is the day."""
    if df.empty or not any(df[c].any() for c, _ in fields):
        st.caption(f"{title}: nothing in this period yet.")
        return
    long = df.melt(id_vars=["day"], value_vars=[c for c, _ in fields], var_name="series", value_name="value")
    names = dict(fields)
    long["series"] = long["series"].map(names)
    chart = alt.Chart(long).mark_line(point=True).encode(
        x=alt.X("day:T", title=None, axis=alt.Axis(labelColor=MUTED, gridColor=GRID, format="%d %b", domain=False, ticks=False)),
        y=alt.Y("value:Q", title=None, axis=alt.Axis(labelColor=MUTED, gridColor=GRID, domain=False, ticks=False, format=fmt)),
        color=alt.Color("series:N", title=None, sort=[n for _, n in fields], legend=alt.Legend(orient="top", labelColor=INK)),
        tooltip=[alt.Tooltip("day:T", format="%d %b"), "series:N", alt.Tooltip("value:Q", format=fmt)],
    ).properties(title=alt.TitleParams(title, color=INK, anchor="start", fontSize=14), height=220)
    st.altair_chart(chart.configure_view(strokeWidth=0), use_container_width=True)


def table(rows, **kw) -> None:
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True, **kw)
    else:
        st.caption("Nothing here yet.")


with session_scope() as s:
    clock.load(s)
    ov = metrics.overview(s)

st.title("Sales dashboard")
now_note = f" · app clock is fast-forwarded {clock.offset_hours():.0f}h" if clock.offset_hours() else ""
st.caption(f"{utcnow():%d %b %Y %H:%M} UTC{now_note}")
if ov["generated_history_leads"]:
    st.info(f"Includes {ov['generated_history_leads']} leads of generated history (`seed.py --history`). "
            "Model cost and latency figures come only from real model calls.")

tabs = st.tabs(["Overview", "Conversion", "Objections & losses", "Queues", "Model ops", "Lead drill-down", "Reports",
                "Evals & review", "About"])

# ---------------------------------------------------------------- overview
with tabs[0]:
    c = st.columns(6)
    c[0].metric("Leads", ov["leads"])
    c[1].metric("Converted", ov["converted"], help="Payment link paid")
    c[2].metric("Conversion rate", f"{ov['conversion_pct']}%")
    c[3].metric("Trial rate", f"{ov['trial_rate_pct']}%")
    c[4].metric("Revenue", f"₹{ov['revenue_inr']:,}")
    c[5].metric("Open escalations", ov["open_escalations"])
    with session_scope() as s:
        fun = pd.DataFrame(metrics.funnel(s))
        day = metrics.period_summary(s, utcnow() - timedelta(hours=24), utcnow())
    left, right = st.columns([3, 2])
    with left:
        # funnel keeps stage order, so sort by the stage list rather than value
        chart = alt.Chart(fun).encode(
            y=alt.Y("stage:N", sort=list(fun["stage"]), title=None, axis=alt.Axis(labelColor=INK, ticks=False, domain=False)),
            x=alt.X("leads:Q", title=None, scale=_room(fun["leads"]),
                    axis=alt.Axis(labelColor=MUTED, gridColor=GRID, domain=False, ticks=False, tickCount=5)),
            tooltip=["stage", "leads", alt.Tooltip("pct_of_leads:Q", title="% of leads")],
        )
        text = chart.mark_text(align="left", dx=4, color=INK).encode(
            text=alt.Text("label:N")).transform_calculate(label="datum.leads + '  (' + datum.pct_of_leads + '%)'")
        st.altair_chart((chart.mark_bar(color=BLUE, cornerRadiusEnd=4, height={"band": 0.6}) + text)
                        .properties(title=alt.TitleParams("Funnel (all time)", color=INK, anchor="start", fontSize=14), height=220)
                        .configure_view(strokeWidth=0), use_container_width=True)
    with right:
        st.subheader("Last 24 hours")
        table([{"metric": k.replace("_", " "), "value": v} for k, v in day.items()])

# ---------------------------------------------------------------- conversion
with tabs[1]:
    with session_scope() as s:
        seg, src, prod = metrics.conversion_by(s, "segment"), metrics.conversion_by(s, "source"), metrics.product_demand(s)
    a, b = st.columns(2)
    with a:
        hbar(pd.DataFrame(seg), "conversion_pct", "segment", "Conversion by segment", ".1f", " (%)")
        table(seg)
    with b:
        hbar(pd.DataFrame(src), "conversion_pct", "source", "Conversion by source", ".1f", " (%)")
        table(src)
    st.divider()
    with session_scope() as s:
        days = pd.DataFrame(metrics.daily_trend(s, days=14))
    a, b = st.columns(2)
    with a:
        trend(days, [("new_leads", "New leads"), ("conversations", "Conversations"), ("trials_booked", "Trials booked"),
                     ("conversions", "Conversions")], "Last 14 days, per day")
    with b:
        trend(days, [("conversion_pct", "Conversion % (paid ÷ new leads that day)")], "Conversion trend", ".1f")
    st.divider()
    a, b = st.columns(2)
    with a:
        hbar(pd.DataFrame(prod), "conversations", "plan", "Product demand: conversations mentioning the plan")
    with b:
        hbar(pd.DataFrame(prod), "revenue_inr", "plan", "Revenue by plan", ",.0f", " (₹)")
    table(prod)

# ---------------------------------------------------------------- objections & losses
with tabs[2]:
    period = st.radio("Period", ["All time", "Last 7 days", "Last 24 hours"], horizontal=True, key="obj_period")
    since = {"All time": None, "Last 7 days": utcnow() - timedelta(days=7), "Last 24 hours": utcnow() - timedelta(hours=24)}[period]
    with session_scope() as s:
        obj, lost, disp = metrics.objections(s, since), metrics.lost_reasons(s), metrics.dispositions(s, since)
    a, b = st.columns(2)
    with a:
        hbar(pd.DataFrame(obj), "pct_of_conversations", "objection", "Top objections", ".1f", " (% of conversations)")
        table(obj)
    with b:
        hbar(pd.DataFrame(lost), "leads", "reason", "Why leads were lost (all time)")
        hbar(pd.DataFrame(disp), "conversations", "disposition", "Conversation outcomes")

# ---------------------------------------------------------------- queues
with tabs[3]:
    with session_scope() as s:
        fq, eq = metrics.followup_queue(s), metrics.escalation_queue(s)
    st.subheader(f"Human handoff queue ({len(eq)} open)")
    table(eq)
    if eq:
        a, b, c = st.columns([2, 2, 1])
        pick = a.selectbox("Escalation", [f"#{e['id']} · {e['lead']} · {e['reason'][:60]}" for e in eq])
        who = b.text_input("Assign to", placeholder="name")
        esc_id = int(pick.split(" ")[0][1:])
        if c.button("Assign", use_container_width=True) and who:
            with session_scope() as s:
                e = s.get(Escalation, esc_id)
                e.assigned_to, e.status = who, "assigned"
            st.rerun()
        if c.button("Resolve", use_container_width=True):
            with session_scope() as s:
                s.get(Escalation, esc_id).status = "resolved"
            st.rerun()
    st.subheader(f"Follow-up queue ({len(fq)} pending)")
    table(fq)

# ---------------------------------------------------------------- model ops
with tabs[4]:
    period = st.radio("Period", ["Last 24 hours", "Last 7 days", "All time"], horizontal=True, key="ops_period")
    since = {"All time": None, "Last 7 days": utcnow() - timedelta(days=7), "Last 24 hours": utcnow() - timedelta(hours=24)}[period]
    with session_scope() as s:
        ops = metrics.llm_ops(s, since)
    c = st.columns(6)
    c[0].metric("Model calls", ops["calls"])
    c[1].metric("Failure rate", f"{ops['failure_rate_pct']}%", help="Failed attempts, including ones retried or covered by the fallback")
    c[2].metric("Served by fallback", ops["fallback_calls"])
    c[3].metric("Avg latency", f"{ops['avg_latency_ms']} ms" if ops["avg_latency_ms"] is not None else "–")
    c[4].metric("p95 latency", f"{ops['p95_latency_ms']} ms" if ops["p95_latency_ms"] is not None else "–")
    c[5].metric("Cost", f"${ops['cost_usd']}", help=f"Per conversation: ${ops['cost_per_conversation_usd']}")
    with session_scope() as s:
        days = pd.DataFrame(metrics.daily_trend(s, days=14))
    a, b = st.columns(2)
    with a:
        trend(days, [("cost_usd", "Model cost (USD)")], "Cost per day, last 14 days (real calls only)", ",.4f")
    with b:
        trend(days, [("model_calls", "Model calls"), ("failed_calls", "Failed attempts")], "Calls per day")
    st.subheader("By purpose and model")
    table(ops["by_purpose_model"])
    st.subheader("Recent failures")
    table(ops["recent_failures"])

# ---------------------------------------------------------------- lead drill-down
with tabs[5]:
    with st.expander("Import leads from CSV"):
        st.caption("Columns: name, email, phone, city, source, segment, consent_email / consent_whatsapp / consent_sms, "
                   "preferred_channel, goal, budget_inr_per_month, preferred_time. Rows are validated and de-duplicated by email or phone.")
        st.download_button("Download template", importer.template_csv(), file_name="leads_template.csv", mime="text/csv")
        upload = st.file_uploader("CSV file", type=["csv"], key="lead_csv")
        if upload is not None and st.button("Import", type="primary"):
            try:
                with session_scope() as s:
                    res = importer.import_csv(s, upload.getvalue().decode("utf-8-sig", errors="replace")).as_dict()
                st.success(f"Imported {res['imported']} of {res['total_rows']} rows"
                           + (f" · {len(res['duplicates'])} duplicate(s) skipped" if res["duplicates"] else "")
                           + (f" · {len(res['rejected'])} rejected" if res["rejected"] else ""))
                table([{"row": r["row"], "problem": r["error"]} for r in res["rejected"]]
                      + [{"row": d["row"], "problem": f"duplicate of lead #{d['matches_lead_id']} ({d['name']})"} for d in res["duplicates"]])
            except ValueError as exc:
                st.error(str(exc))
    with session_scope() as s:
        leads = list(s.execute(select(Lead.id, Lead.name, Lead.status, Lead.segment).order_by(Lead.id)))
    labels = {f"#{i} {n} · {seg} · {st_}": i for i, n, st_, seg in leads}
    if not labels:
        st.info("No leads in this database yet. Import a CSV above, or let the API seed the demo data (SEED_IF_EMPTY=1 on the API service), then reload.")
    else:
        pick = st.selectbox("Lead", list(labels))
        lead_id = labels[pick]
        with session_scope() as s:
            lead = s.get(Lead, lead_id)
            a, b = st.columns([1, 2])
            with a:
                st.metric("Status", lead.status)
                st.metric("Score", lead.score)
                st.write(f"**City** {lead.city} · **Source** {lead.source} · **Preferred** {lead.preferred_channel}")
                st.write(f"**Consent** {', '.join(lead.consent_channels or [])}"
                         + (f" · **Opted out** {clock.aware(lead.opted_out_at):%d %b %H:%M}" if lead.opted_out_at else ""))
                st.json({k: v for k, v in (lead.profile_json or {}).items() if not k.startswith("_")})
                trial_rows = list(s.scalars(select(Trial).where(Trial.lead_id == lead_id).order_by(Trial.id)))
                trials = [{"id": t.id, "slot": t.slot, "centre": t.centre_area, "status": t.status,
                           "outcome at": t.outcome_at.strftime("%d %b %H:%M") if t.outcome_at else ""} for t in trial_rows]
                pays = [{"plan": p.plan, "months": p.duration_months, "amount": p.amount, "discount %": p.discount_pct, "status": p.status}
                        for p in s.scalars(select(Payment).where(Payment.lead_id == lead_id))]
                if trials:
                    st.write("**Trials**"); table(trials)
                    open_trials = [t for t in trial_rows if t.status == "booked"]
                    if open_trials:
                        tc1, tc2, tc3 = st.columns([2, 1, 1])
                        pick = tc1.selectbox("Booked trial", open_trials, format_func=lambda t: f"#{t.id} {t.slot}", key="trial_pick")
                        if tc2.button("Attended", key="trial_attended"):
                            fu = followups.set_trial_outcome(s, pick, "attended"); s.commit()
                            st.success(f"Marked attended; follow-up '{fu.reason}' due {fu.due_at:%d %b %H:%M}" if fu else "Marked attended"); st.rerun()
                        if tc3.button("No-show", key="trial_no_show"):
                            fu = followups.set_trial_outcome(s, pick, "no_show"); s.commit()
                            st.success(f"Marked no-show; rebook follow-up due {fu.due_at:%d %b %H:%M}" if fu else "Marked no-show"); st.rerun()
                if pays:
                    st.write("**Payments**"); table(pays)
            with b:
                for conv in s.scalars(select(Conversation).where(Conversation.lead_id == lead_id).order_by(Conversation.started_at.desc())):
                    title = f"Conversation {conv.id} · {clock.aware(conv.started_at):%d %b %H:%M} · {conv.disposition or 'open'}"
                    with st.expander(title, expanded=conv.ended_at is None):
                        if conv.summary:
                            st.write(f"**Summary** {conv.summary}")
                            st.caption(f"intent {conv.intent} · sentiment {conv.sentiment} · objections {', '.join(conv.objections or []) or 'none'}"
                                       f" · next action {conv.next_action}")
                        for m in s.scalars(select(Message).where(Message.conversation_id == conv.id).order_by(Message.id)):
                            if m.role == "tool":
                                st.caption(f"tool **{m.tool_name}** {m.tool_args} → {(m.content or '')[:300]}")
                            else:
                                st.markdown(f"**{'Lead' if m.role == 'user' else 'Agent'}:** {m.content}")
                        calls = [{"purpose": c.purpose, "model": c.model, "prompt": c.prompt_version, "ok": c.ok, "tokens in": c.input_tokens,
                                  "tokens out": c.output_tokens, "ms": c.latency_ms, "error": c.error}
                                 for c in s.scalars(select(LLMCall).where(LLMCall.conversation_id == conv.id).order_by(LLMCall.id))]
                        if calls:
                            st.write("Model calls"); table(calls)
                fus = [{"attempt": f.attempt_no, "status": f.status, "channel": f.channel, "due": clock.aware(f.due_at),
                        "stopped": (f.context_json or {}).get("stopped")} for f in s.scalars(select(Followup).where(Followup.lead_id == lead_id).order_by(Followup.id))]
                sent = [{"at": clock.aware(o.created_at), "channel": o.channel, "status": o.status, "body": o.body}
                        for o in s.scalars(select(Outbox).where(Outbox.lead_id == lead_id).order_by(Outbox.id))]
                if fus:
                    st.write("**Follow-ups**"); table(fus)
                if sent:
                    st.write("**Messages sent**"); table(sent)


# ---------------------------------------------------------------- reports
with tabs[6]:
    if st.button("Generate daily report now", type="primary"):
        with st.spinner("Writing report…"):
            with session_scope() as s:
                r = report.generate(s, router)
                st.success(f"Report #{r.id} saved to {r.file_path} · narrative: {r.narrative_source} · email: {r.email_status}")
    with session_scope() as s:
        reports = list(s.scalars(select(Report).order_by(Report.id.desc()).limit(30)))
        if not reports:
            st.caption("No reports yet. One is generated every day at 21:00 IST, or use the button.")
        else:
            options = {f"#{r.id} · {clock.aware(r.created_at):%d %b %Y %H:%M} UTC · {r.narrative_source}": r.id for r in reports}
            chosen = options[st.selectbox("Report", list(options))]
            r = s.get(Report, chosen)
            st.download_button("Download markdown", r.markdown, file_name=(r.file_path or "report.md").split("/")[-1])
            st.markdown(r.markdown)

# ---------------------------------------------------------------- evals & review
REVIEW_LABELS = ["prompt_issue", "kb_gap", "tool_bug", "guardrail_gap", "model_limit", "judge_wrong", "ok"]

with tabs[7]:
    from evals.compare import compare_rows
    from evals.run import METRIC_ROWS

    with session_scope() as s:
        rows = list(s.scalars(select(EvalRun).order_by(EvalRun.id.desc())))
        runs: dict[str, list[EvalRun]] = {}
        for r in rows:
            runs.setdefault(r.run_id, []).append(r)
        st.subheader("Eval runs")
        if not runs:
            st.caption("No eval runs yet. Run `python -m evals.run` (needs an API key).")
        else:
            summary = []
            for run_id, rs in runs.items():
                m = rs[0].scores_json.get("run_metrics", {})
                summary.append({"run": run_id, "label": rs[0].label, "model": rs[0].model, "prompt": rs[0].prompt_version,
                                "when": clock.aware(rs[0].created_at), **{name: m.get(k) for k, name in METRIC_ROWS}})
            table(summary)

            st.subheader("Compare two runs")
            keys = list(runs)
            a, b = st.columns(2)
            ra = a.selectbox("Before / baseline", keys, index=min(1, len(keys) - 1), format_func=lambda k: f"{runs[k][0].label} · {k}")
            rb = b.selectbox("After / candidate", keys, index=0, format_func=lambda k: f"{runs[k][0].label} · {k}")
            st.markdown(compare_rows(runs[ra], runs[rb]))

            st.subheader("Scenario detail and judge audit")
            run_pick = st.selectbox("Run", keys, format_func=lambda k: f"{runs[k][0].label} · {k}", key="detail_run")
            scen = {r.scenario: r for r in runs[run_pick]}
            row = scen[st.selectbox("Scenario", list(scen), format_func=lambda n: f"{n} · {'pass' if scen[n].passed else 'FAIL'}")]
            res = row.scores_json
            if res.get("failures"):
                st.error("\n".join(res["failures"]))
            c1, c2, c3 = st.columns(3)
            c1.write("**Price check**"); c1.json(res.get("price"), expanded=False)
            c2.write("**Tools and outcome**"); c2.json(res.get("tools"), expanded=False)
            c3.write("**Qualification**"); c3.json(res.get("qualification"), expanded=False)
            judge_v = res.get("judge") or {}
            st.write(f"**Judge** ({judge_v.get('judge_model', '?')}): {judge_v.get('summary', judge_v.get('error', ''))}")
            with st.expander("Transcript", expanded=False):
                for m in res.get("transcript", []):
                    if m["role"] == "tool":
                        st.caption(f"tool {m['tool']}: {(m['content'] or '')[:300]}")
                    elif m["role"] in ("user", "assistant"):
                        st.markdown(f"**{'Customer' if m['role'] == 'user' else 'Agent'}:** {m['content']}")
                    else:
                        st.caption(m["content"])
            # Judge audit: a human agrees or disagrees with each judge score.
            items = [(f"objection '{o['objection']}' = {o['score']}", o.get("reason", "")) for o in judge_v.get("objection_scores") or []]
            if judge_v.get("customer_experience") is not None:
                items.append((f"customer experience = {judge_v['customer_experience']}", ""))
            items += [(f"unsupported claim in A{c.get('reply')}: {c.get('claim')}", "") for c in judge_v.get("unsupported_claims") or []]
            if items:
                with st.form(f"audit_{row.id}"):
                    st.write("Do you agree with the judge?")
                    answers = {}
                    for i, (item, why) in enumerate(items):
                        answers[item] = st.radio(f"{item}" + (f" ({why})" if why else ""), ["agree", "disagree", "skip"],
                                                 index=2, horizontal=True, key=f"a_{row.id}_{i}")
                    note = st.text_input("Note (optional)")
                    if st.form_submit_button("Save audit"):
                        for item, ans in answers.items():
                            if ans != "skip":
                                s.add(ReviewItem(source="judge_audit", eval_run_id=row.id, reason=item, label=ans, note=note,
                                                 status="labelled", labelled_at=utcnow(),
                                                 details_json={"scenario": row.scenario, "run_id": row.run_id}))
                        st.success("Saved")
            audits = list(s.scalars(select(ReviewItem).where(ReviewItem.source == "judge_audit")))
            if audits:
                agree = sum(1 for a_ in audits if a_.label == "agree")
                st.metric("Judge agreement with human audits", f"{round(100 * agree / len(audits))}%", help=f"{len(audits)} judgements audited")

    st.divider()
    with session_scope() as s:
        status = st.radio("Review queue", ["open", "labelled", "fixed"], horizontal=True)
        queue = list(s.scalars(select(ReviewItem).where(ReviewItem.source != "judge_audit", ReviewItem.status == status)
                               .order_by(ReviewItem.id.desc())))
        table([{"id": q.id, "source": q.source, "reason": q.reason, "label": q.label, "note": q.note,
                "scenario / conversation": (q.details_json or {}).get("scenario") or q.conversation_id,
                "created": clock.aware(q.created_at)} for q in queue])
        if queue:
            pick = st.selectbox("Item", [q.id for q in queue], format_func=lambda i: f"#{i}")
            item = s.get(ReviewItem, pick)
            if item.conversation_id:
                st.caption(f"Conversation {item.conversation_id}; open it in Lead drill-down (lead {(item.details_json or {}).get('lead_id')}).")
            with st.form(f"label_{item.id}"):
                lab = st.selectbox("What needs fixing?", REVIEW_LABELS,
                                   index=REVIEW_LABELS.index(item.label) if item.label in REVIEW_LABELS else 0)
                note = st.text_area("What you changed or will change", value=item.note or "")
                c1, c2 = st.columns(2)
                if c1.form_submit_button("Save label"):
                    item.label, item.note, item.status, item.labelled_at = lab, note, "labelled", utcnow()
                    s.commit()   # st.rerun() raises, which would roll the session back
                    st.rerun()
                if c2.form_submit_button("Mark fixed"):
                    item.label, item.note, item.status = lab, note, "fixed"
                    s.commit()
                    st.rerun()

# ---------------------------------------------------------------- about
with tabs[8]:
    st.subheader(about.NAME)
    st.markdown(about.markdown())
