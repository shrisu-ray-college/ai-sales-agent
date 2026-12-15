"""The three live changes from docs/DEMO.md, rehearsed through POST /admin/reload:
a price change, a stricter discount rule, and a new product with a knowledge-base section.
Files are copied to a temp directory so the real catalogue, config and KB are untouched.
"""
import base64
import shutil

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import catalog, settings, tools
from app.db import session_scope
from app.models import Product


def _auth(pw):
    return {"Authorization": "Basic " + base64.b64encode(f"x:{pw}".encode()).decode()}


@pytest.fixture
def editable_files(tmp_path, monkeypatch):
    """Point settings at copies of config.yaml, products.yaml and data/kb that the test may edit."""
    cfg = tmp_path / "config.yaml"
    prod = tmp_path / "products.yaml"
    kb = tmp_path / "kb"
    shutil.copy(settings.CONFIG_PATH, cfg)
    shutil.copy(settings.PRODUCTS_PATH, prod)
    shutil.copytree(settings.KB_DIR, kb)
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg)
    monkeypatch.setattr(settings, "PRODUCTS_PATH", prod)
    monkeypatch.setattr(settings, "KB_DIR", kb)
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "pw")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    settings.reload()
    yield cfg, prod, kb
    settings.reload()


def test_price_change_discount_rule_and_new_product_take_effect_after_reload(editable_files):
    cfg, prod, kb = editable_files
    from app.main import app

    with TestClient(app) as c:
        # 1. "Elite is now 23,999 for 12 months"
        data = yaml.safe_load(prod.read_text())
        elite = next(p for p in data["plans"] if p["plan"] == "elite")
        elite["prices"][12] = 23999
        # 3. "Add a corporate plan" (same edit, one reload)
        data["plans"].append({"plan": "corporate", "name": "Cult Corporate", "description": "Per-employee membership billed to the company.",
                              "features": ["All gyms in the city", "Monthly add/remove of employees"], "prices": {12: 15000}})
        prod.write_text(yaml.safe_dump(data, sort_keys=False))
        (kb / "faq.md").write_text((kb / "faq.md").read_text() +
                                   "\n## What is Cult Corporate?\nA per-employee membership for companies, billed monthly to the employer.\n")
        # 2. "Max discount 5%, and only on 12-month plans"
        conf = yaml.safe_load(cfg.read_text())
        conf["discount"]["max_pct_by_duration_months"] = {1: 0, 3: 0, 6: 0, 12: 5}
        cfg.write_text(yaml.safe_dump(conf, sort_keys=False))

        before = c.get("/health", headers=_auth("pw")).json()["products"]
        r = c.post("/admin/reload", headers=_auth("pw"))
        assert r.status_code == 200 and r.json()["products"] == before + 1 and r.json()["kb_chunks"] > 30

        with session_scope() as s:
            assert s.scalar(select(Product).where(Product.plan == "elite", Product.duration_months == 12)).price == 23999
            assert "corporate" in tools.plan_ids()                      # tool schemas pick up the new plan id
            specs = {t["function"]["name"]: t for t in tools.tool_specs()}
            assert "corporate" in specs["get_pricing"]["function"]["parameters"]["properties"]["plan"]["enum"]
            from app import kb as kbmod
            assert any("corporate" in ch.content.lower() for ch in kbmod.search(s, "corporate membership for companies", k=3))
        assert catalog.max_discount_pct("elite", 6) == 0 and catalog.max_discount_pct("elite", 12) == 5
        assert catalog.max_discount_pct("pt_addon", 12) == 5              # plan cap still applies
