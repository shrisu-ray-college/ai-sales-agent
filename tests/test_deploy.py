"""Deployment helpers, password gate, catalogue-driven tools, unit economics."""
import base64

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import economics, settings, tools
from app.catalog import sync_products
from app.db import init_db, make_engine
from app.models import Conversation, Lead, LLMCall, Payment


@pytest.mark.parametrize("given,expected", [
    ("postgres://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
    ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("sqlite:///x.db", "sqlite:///x.db"),
])
def test_database_url_normalised(given, expected):
    assert settings._db_url(given) == expected


def _auth(pw):
    return {"Authorization": "Basic " + base64.b64encode(f"demo:{pw}".encode()).decode()}


def test_demo_password_protects_everything_but_health(monkeypatch):
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "s3cret")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
        r = c.get("/leads")
        assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]
        assert c.get("/leads", headers=_auth("wrong")).status_code == 401
        assert c.get("/leads", headers=_auth("s3cret")).status_code == 200
        assert c.post("/admin/reset", headers=_auth("nope")).status_code == 401


def test_no_password_means_open(monkeypatch):
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/leads").status_code == 200


def test_new_product_appears_in_tool_schemas(monkeypatch):
    data = settings.products_file()
    extra = {**data, "plans": data["plans"] + [{"plan": "corporate", "name": "Corporate", "prices": {12: 15000, 24: 26000}}]}
    monkeypatch.setattr(settings, "products_file", lambda: extra)
    spec = {s["function"]["name"]: s for s in tools.tool_specs()}
    props = spec["get_pricing"]["function"]["parameters"]["properties"]
    assert "corporate" in props["plan"]["enum"] and 24 in props["duration_months"]["enum"]


@pytest.fixture
def s():
    eng = make_engine("sqlite://")
    init_db(eng)
    with Session(eng) as session:
        sync_products(session)
        yield session


def test_unit_economics_from_measured_calls(s):
    a = {"usd_to_inr": 80, "infra_inr_per_month": 2000, "leads_per_month": 1000, "sdr_monthly_cost_inr": 36000,
         "sdr_conversions_per_month": 40, "sensitivity_conversion_rates_pct": [10, 5]}
    for i in range(4):                                   # 4 leads chatted, 1 paid
        lead = Lead(name=f"L{i}", status="engaged", profile_json={}, consent_channels=["web"])
        s.add(lead)
        s.flush()
        conv = Conversation(lead_id=lead.id)
        s.add(conv)
        s.flush()
        s.add_all([LLMCall(conversation_id=conv.id, purpose="chat", model="m", input_tokens=1000, output_tokens=100, cost_usd=0.001),
                   LLMCall(conversation_id=conv.id, purpose="slots", model="m", input_tokens=300, output_tokens=50, cost_usd=0.0005)])
        if i == 0:
            s.add(Payment(lead_id=lead.id, plan="elite", duration_months=12, list_price=24999, amount=24999, token="t", status="paid"))
    s.add(LLMCall(purpose="report", model="m", cost_usd=0.002))   # overhead, spread over conversations
    s.flush()

    m = economics.measure(s)
    assert m["conversations"] == 4 and m["conversion_rate"] == 0.25 and m["calls_per_conversation"] == 2
    assert m["direct_cost_per_conversation_usd"] == pytest.approx(0.0015)
    assert m["overhead_cost_per_conversation_usd"] == pytest.approx(0.0005)
    d = economics.compute(m, a)
    assert d["llm_cost_per_conversation_inr"] == pytest.approx(0.16)
    assert d["per_conversion"]["llm"] == pytest.approx(0.64)
    assert d["per_conversion"]["infra"] == pytest.approx(8.0)          # 2000 / (1000 × 0.25)
    assert d["sdr_cost_per_conversion_inr"] == 900
    assert d["break_even_conversions_per_month"] == pytest.approx(2000 / (900 - 0.64))
    assert d["sensitivity"][5]["llm"] == pytest.approx(3.2)
    text = economics.render(m, d, a)
    assert "₹0.64" in text and "at 5% conversion" in text


def test_unit_economics_without_data(s):
    m = economics.measure(s)
    text = economics.render(m, economics.compute(m, settings.config()["economics"]), settings.config()["economics"])
    assert "not measured yet" in text and "Human SDR cost per conversion" in text
