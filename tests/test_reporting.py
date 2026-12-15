"""Metrics, daily report and generated history."""
import random
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import seed
from app import llm, metrics, report, settings
from app.catalog import sync_products
from app.models import Conversation, Lead, LLMCall, Message, Payment, Report, Trial, utcnow
from tests.conftest import FakeRouter, fresh_engine

GOOD = """## What happened
- 3 leads, 1 converted.

## Problems
- Price was raised in 50.0% of conversations.

## Recommended actions
- Sales team: offer the trial first."""


@pytest.fixture
def s():
    eng = fresh_engine()
    with Session(eng) as session:
        sync_products(session)
        yield session


def add_lead(s, seg="beginner", status="engaged", source="referral", **kw) -> Lead:
    lead = Lead(name="X Y", segment=seg, status=status, source=source, profile_json=kw.pop("profile", {}),
                consent_channels=["web", "email"], **kw)
    s.add(lead)
    s.flush()
    return lead


def add_conv(s, lead, objections=(), products=(), disposition=None) -> Conversation:
    c = Conversation(lead_id=lead.id, objections=list(objections), products_discussed=list(products), disposition=disposition)
    s.add(c)
    s.flush()
    s.add(Message(conversation_id=c.id, role="user", content="hi"))
    s.flush()
    return c


@pytest.fixture
def data(s):
    a = add_lead(s, "beginner", "lost", profile={"lost_reason": "no response"})   # booked trial, then went cold
    ca = add_conv(s, a, ["price", "timing"], ["elite"], "trial_booked")
    s.add(Trial(lead_id=a.id, conversation_id=ca.id, slot="Sat"))
    b = add_lead(s, "beginner", "converted")
    cb = add_conv(s, b, ["price"], ["elite"], "converted")
    s.add(Payment(lead_id=b.id, conversation_id=cb.id, plan="elite", duration_months=12, list_price=24999,
                  amount=24999, token="t1", status="paid", paid_at=utcnow()))
    add_lead(s, "wfh", "new", source="instagram_ad")
    s.add_all([LLMCall(purpose="chat", model="gemini-3.8-flash", ok=False, error="boom"),
               LLMCall(purpose="chat", model="openai/gpt-oss-120b", ok=True, latency_ms=400, cost_usd=0.001),
               LLMCall(purpose="chat", model="gemini-3.8-flash", ok=True, latency_ms=200, cost_usd=0.0005)])
    s.flush()


def test_funnel_counts_stage_reached_not_current_status(s, data):
    f = {r["stage"]: r["leads"] for r in metrics.funnel(s)}
    assert f == {"Leads": 3, "Engaged": 2, "Qualified": 2, "Trial booked": 1, "Converted (paid)": 1}


def test_conversion_by_segment(s, data):
    rows = {r["segment"]: r for r in metrics.conversion_by(s, "segment")}
    assert rows["beginner"]["conversion_pct"] == 50.0 and rows["wfh"]["leads"] == 1


def test_objections_lost_and_product_demand(s, data):
    obj = {r["objection"]: r for r in metrics.objections(s)}
    assert obj["price"]["conversations"] == 2 and obj["price"]["pct_of_conversations"] == 100.0
    assert metrics.lost_reasons(s) == [{"reason": "no response", "leads": 1}]
    elite = next(r for r in metrics.product_demand(s) if r["plan"] == "elite")
    assert elite["conversations"] == 2 and elite["paid"] == 1 and elite["revenue_inr"] == 24999


def test_llm_ops(s, data):
    ops = metrics.llm_ops(s)
    assert ops["calls"] == 3 and ops["failures"] == 1 and ops["failure_rate_pct"] == 33.3
    assert ops["fallback_calls"] == 1 and ops["avg_latency_ms"] == 300


def test_period_summary(s, data):
    p = metrics.period_summary(s, utcnow() - timedelta(hours=1), utcnow() + timedelta(minutes=1))
    assert p["conversions"] == 1 and p["revenue_inr"] == 24999 and p["trials_booked"] == 1


def test_unverified_numbers():
    m = {"a": 27.1, "b": {"rev": 51997}}
    assert report.unverified_numbers("27.1% and ₹51,997", m) == []
    assert report.unverified_numbers("40% of leads, ₹1,000", m) == [40.0, 1000.0]


def test_report_uses_model_narrative_when_numbers_check_out(s, data, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ROOT", tmp_path)
    good = GOOD.replace("50.0%", "100.0%")
    r = report.generate(s, FakeRouter([llm.LLMResult(content=good, model="fake")]), email=False)
    assert r.narrative_source == "model" and "## Recommended actions" in r.markdown
    assert (tmp_path / r.file_path).read_text(encoding="utf-8") == r.markdown
    assert "<table>" in r.html and s.scalar(select(func.count()).select_from(Report)) == 1


def test_report_rejects_invented_numbers_then_falls_back(s, data, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ROOT", tmp_path)
    bad = llm.LLMResult(content=GOOD.replace("50.0%", "73%"), model="fake")
    r = report.generate(s, FakeRouter([bad, bad]), email=False)
    assert r.narrative_source == "template"
    assert "## Problems" in r.markdown and "73%" not in r.markdown


def test_report_without_model(s, data, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ROOT", tmp_path)
    r = report.generate(s, FakeRouter([llm.LLMUnavailable("down")]), email=True)
    assert r.narrative_source == "template" and r.email_status == "simulated"


def test_generated_history_is_flagged_and_adds_no_model_calls(s):
    n = seed.add_history(s, random.Random(1), n=40)
    assert n == 40
    leads = list(s.scalars(select(Lead)))
    assert len(leads) == 40 and all(l.profile_json.get("_history") for l in leads)
    assert s.scalar(select(func.count()).select_from(LLMCall)) == 0
    assert metrics.overview(s)["generated_history_leads"] == 40


def test_daily_trend_buckets_by_day(s):
    from datetime import datetime, timezone
    end = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    a = Lead(name="Today", status="engaged", profile_json={}, consent_channels=["web"], created_at=end - timedelta(hours=1))
    b = Lead(name="Last week", status="engaged", profile_json={}, consent_channels=["web"], created_at=end - timedelta(days=6))
    s.add_all([a, b])
    s.flush()
    s.add(Payment(lead_id=a.id, plan="pro", duration_months=3, list_price=6499, amount=6499, token="tt", status="paid",
                  paid_at=end - timedelta(minutes=30)))
    s.add(LLMCall(purpose="chat", model="m", ok=True, cost_usd=0.002, created_at=end - timedelta(minutes=10)))
    s.add(LLMCall(purpose="chat", model="m", ok=False, cost_usd=0.0, created_at=end - timedelta(days=20)))   # outside the window
    s.flush()
    rows = metrics.daily_trend(s, days=14, end=end)
    assert len(rows) == 14 and rows[-1]["day"] == "2026-12-14" and rows[0]["day"] == "2026-12-01"
    today, week = rows[-1], rows[-7]
    assert today["new_leads"] == 1 and today["conversions"] == 1 and today["revenue_inr"] == 6499 and today["conversion_pct"] == 100.0
    assert today["model_calls"] == 1 and today["cost_usd"] == 0.002 and week["new_leads"] == 1 and week["conversions"] == 0
    assert sum(r["failed_calls"] for r in rows) == 0

