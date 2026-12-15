"""Deployment helpers, password gate, catalogue-driven tools, unit economics."""
import base64

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import economics, settings, tools
from app.catalog import sync_products
from app.db import add_missing_columns, init_db, make_engine, postgres_connect_args
from app.models import Conversation, Lead, LLMCall, Payment
from tests.conftest import fresh_engine


@pytest.mark.parametrize("given,expected", [
    ("postgres://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
    ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("sqlite:///x.db", "sqlite:///x.db"),
    # Neon hands out this shape; the query string must survive so SSL stays on
    ("postgresql://neondb_owner:npg_x@ep-a-1.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require",
     "postgresql+psycopg://neondb_owner:npg_x@ep-a-1.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"),
])
def test_database_url_normalised(given, expected):
    assert settings._db_url(given) == expected


def test_postgres_engine_options():
    direct = "postgresql+psycopg://u:p@ep-a-1.ap-southeast-1.aws.neon.tech/db?sslmode=require"
    pooled = "postgresql+psycopg://u:p@ep-a-1-pooler.ap-southeast-1.aws.neon.tech/db?sslmode=require"
    eng = make_engine(direct)
    assert eng.pool._pre_ping and eng.url.query["sslmode"] == "require"
    # PgBouncer (transaction mode) behind Neon's -pooler host cannot use server-side prepared statements
    assert postgres_connect_args(pooled) == {"prepare_threshold": None}
    assert postgres_connect_args(direct) == {}


def test_long_strings_are_clipped_not_rejected():
    """Postgres enforces VARCHAR(n); SQLite does not. Model-written text must never 500 a turn."""
    eng = fresh_engine()
    with Session(eng) as s:
        lead = Lead(name="N" * 500, city="C" * 500, status="new", profile_json={}, consent_channels=["web"])
        s.add(lead)
        s.flush()
        assert len(lead.name) == 120 and len(lead.city) == 80
        lead.segment = "a segment name that is far too long"
        s.flush()
        assert len(lead.segment) == 20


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
        assert c.get("/about").json()["public"] is True


def test_about_tells_a_visitor_what_this_is(monkeypatch):
    """GET /about is open even behind the password, names the models, and links only to URLs that are set."""
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "s3cret")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://api.example.com")
    monkeypatch.setattr(settings, "DASHBOARD_URL", "")
    from app import about
    from app.main import app
    with TestClient(app) as c:
        a = c.get("/about").json()
    assert a["public"] is False and a["models"]["chat"] == settings.config()["llm"]["primary"]["model"]
    assert len(a["scenarios"]) == 7 and all(s["try"] for s in a["scenarios"])   # the assignment's mandatory demonstration
    assert a["links"]["api_docs"] == "https://api.example.com/docs" and "dashboard" not in a["links"]
    assert a["links"]["repository"].startswith("https://github.com/")
    monkeypatch.setattr(settings, "DASHBOARD_URL", "https://dash.example.com")
    md = about.markdown()
    assert "[Dashboard](https://dash.example.com)" in md and "| A customer requesting an unauthorised discount |" in md
    with TestClient(app) as c:                                 # the chat UI carries the panel
        page = c.get("/", headers=_auth("s3cret")).text
    assert 'id="aboutBtn"' in page and 'api("/about")' in page


def test_public_base_url_comes_from_the_host(monkeypatch):
    """Railway injects RAILWAY_PUBLIC_DOMAIN per service: the api uses it for payment links, the dashboard must not
    (its own domain is not the API's). An explicit PUBLIC_BASE_URL always wins."""
    for var in ("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL", "RAILWAY_PUBLIC_DOMAIN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(settings, "APP_ROLE", "api")
    assert settings._public_base_url() == "http://localhost:8000"
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "api-production.up.railway.app")
    assert settings._public_base_url() == "https://api-production.up.railway.app"
    monkeypatch.setattr(settings, "APP_ROLE", "dashboard")
    assert settings._public_base_url() == "http://localhost:8000"
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://sales.example.com/")
    assert settings._public_base_url() == "https://sales.example.com"


def test_new_product_appears_in_tool_schemas(monkeypatch):
    data = settings.products_file()
    extra = {**data, "plans": data["plans"] + [{"plan": "corporate", "name": "Corporate", "prices": {12: 15000, 24: 26000}}]}
    monkeypatch.setattr(settings, "products_file", lambda: extra)
    spec = {s["function"]["name"]: s for s in tools.tool_specs()}
    props = spec["get_pricing"]["function"]["parameters"]["properties"]
    assert "corporate" in props["plan"]["enum"] and 24 in props["duration_months"]["enum"]


@pytest.fixture
def s():
    eng = fresh_engine()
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


def test_new_columns_are_added_to_an_existing_database():
    """A pull that adds a column must not break a database created before it (D-09 without the reset)."""
    from sqlalchemy import inspect, text
    eng = fresh_engine()
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE llm_calls DROP COLUMN prompt_version"))      # simulate the old schema
    assert "prompt_version" not in {c["name"] for c in inspect(eng).get_columns("llm_calls")}
    init_db(eng)
    assert "prompt_version" in {c["name"] for c in inspect(eng).get_columns("llm_calls")}
    assert add_missing_columns(eng) == []                                           # idempotent
    with Session(eng) as s:
        s.add(LLMCall(purpose="chat", model="m", prompt_version="p-12345678"))
        s.flush()
        assert s.scalar(select(LLMCall.prompt_version)) == "p-12345678"



def test_unit_economics_estimate_matches_formulas(s):
    a = {"usd_to_inr": 80, "infra_inr_per_month": 2000, "leads_per_month": 1000, "sdr_monthly_cost_inr": 36000,
         "sdr_conversions_per_month": 40, "sensitivity_conversion_rates_pct": [10, 5],
         "estimate": {"turns_per_conversation": 5, "chat_input_tokens_per_turn": 2000, "chat_output_tokens_per_turn": 100,
                      "tool_rounds_per_turn": 0.5, "slots_input_tokens_per_turn": 500, "slots_output_tokens_per_turn": 50,
                      "analyzer_input_tokens": 1000, "analyzer_output_tokens": 200, "overhead_pct": 10, "conversion_rate_pct": 10}}
    pricing = {"m": {"input": 1.0, "output": 10.0}}                     # USD per million tokens
    est = economics.estimate(a, pricing, "m", catalogue_avg=15000)
    # 5 turns × 1.5 chat calls × 2000 + 5 × 500 + 1000 = 18,500 in; 7.5 × 100 + 5 × 50 + 200 = 1,200 out
    assert est["input_tokens_per_conversation"] == 18500 and est["output_tokens_per_conversation"] == 1200
    assert abs(est["direct_cost_per_conversation_usd"] - (18500 * 1.0 + 1200 * 10.0) / 1e6) < 1e-9
    d = economics.compute(est, a)
    assert abs(d["llm_cost_per_conversation_inr"] - est["direct_cost_per_conversation_usd"] * 1.1 * 80) < 1e-9
    assert d["per_conversion"]["infra"] == 2000 / (1000 * 0.10) and d["membership_value_inr"] == 15000
    text = economics.render(est, d, a)
    assert text.startswith("Estimated for m") and "(assumed)" in text and "estimate" not in text.split("Assumptions used")[1]
