"""CSV lead import: validation, consent, de-duplication, API surface."""
import base64
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import importer, settings
from app.models import Lead
from tests.conftest import fresh_engine

HEADER = "name,email,phone,city,source,segment,consent_email,consent_whatsapp,consent_sms,preferred_channel,goal,budget_inr_per_month\n"


@pytest.fixture
def s():
    eng = fresh_engine()
    with Session(eng) as session:
        yield session


def test_valid_rows_import_with_consent_and_profile(s):
    csv = HEADER + "Asha Verma,Asha.Verma@example.com,+91 90000-70001,Pune,instagram_ad,beginner,yes,yes,no,whatsapp,weight loss,\"2,500\"\n"
    r = importer.import_csv(s, csv)
    assert r.as_dict()["imported"] == 1 and not r.rejected and not r.duplicates
    lead = s.get(Lead, r.imported[0])
    assert lead.email == "asha.verma@example.com" and lead.phone == "+919000070001"
    assert lead.consent_channels == ["web", "email", "whatsapp"] and lead.preferred_channel == "whatsapp"
    assert lead.profile_json == {"goal": "weight loss", "budget_inr_per_month": 2500.0}
    assert lead.status == "new" and lead.segment == "beginner" and lead.source == "instagram_ad"


@pytest.mark.parametrize("row,reason", [
    (",a@example.com,,,,,yes,no,no,,,", "name is required"),
    ("Nobody,,,Delhi,,,no,no,no,,,", "email or phone is required"),
    ("Bad Mail,not-an-email,,,,,no,no,no,,,", "not valid"),
    ("Bad Phone,,12345,,,,no,no,no,,,", "10 to 13 digits"),
    ("Bad Seg,x@example.com,,,,gold,yes,no,no,,,", "segment must be one of"),
    ("Bad Flag,x@example.com,,,,,maybe,no,no,,,", "consent_email must be yes or no"),
    ("No Phone Consent,x@example.com,,,,,yes,yes,no,,,", "no phone"),
    ("Pref Not Consented,x@example.com,,,,,no,no,no,email,,", "not a consented channel"),
    ("Pref Unknown,x@example.com,,,,,yes,no,no,pigeon,,", "preferred_channel must be one of"),
    ("Bad Budget,x@example.com,,,,,yes,no,no,,,lots", "not a number"),
])
def test_invalid_rows_are_rejected_with_line_numbers(s, row, reason):
    r = importer.import_csv(s, HEADER + row + "\n")
    assert r.imported == [] and len(r.rejected) == 1
    assert r.rejected[0]["row"] == 2 and reason in r.rejected[0]["error"]


def test_duplicates_in_db_and_in_file_are_skipped(s):
    s.add(Lead(name="Existing", email="dup@example.com", phone="+91 90000 11111", status="new", profile_json={}, consent_channels=["web"]))
    s.flush()
    csv = HEADER + "\n".join([
        "Same Email,DUP@example.com,,,,,yes,no,no,,,",
        "Same Phone,,9000011111,,,,no,no,yes,,,",          # 10 digits -> +91 prefix -> same number
        "New One,new@example.com,,,,,yes,no,no,,,",
        "New One Again,new@example.com,,,,,yes,no,no,,,",  # duplicate of the row above
    ]) + "\n"
    r = importer.import_csv(s, csv)
    assert r.as_dict()["imported"] == 1 and [d["row"] for d in r.duplicates] == [2, 3, 5]
    assert r.duplicates[0]["matches_lead_id"] == s.scalar(select(Lead.id).where(Lead.name == "Existing"))


def test_consent_channels_column_and_defaults(s):
    csv = "Name,Email,consent_channels\nMixed Case Header,m@example.com,email; whatsapp\n"
    r = importer.import_csv(s, csv)
    assert r.rejected == [{"row": 2, "error": "consent for whatsapp/sms is yes but there is no phone"}]
    r = importer.import_csv(s, "name,email,consent_channels\nOnly Email,o@example.com,email\n")
    lead = s.get(Lead, r.imported[0])
    assert lead.consent_channels == ["web", "email"] and lead.preferred_channel == "email" and lead.source == "csv_import"


def test_bad_file_is_an_error_not_a_crash(s):
    with pytest.raises(ValueError, match="header"):
        importer.import_csv(s, "foo,bar\n1,2\n")
    with pytest.raises(ValueError, match="rows per file"):
        importer.import_csv(s, "name,email\n" + "".join(f"P{i},p{i}@example.com\n" for i in range(importer.MAX_ROWS + 1)))


def test_sample_file_shows_every_outcome(s):
    r = importer.import_csv(s, (settings.ROOT / "data" / "sample_leads.csv").read_text(encoding="utf-8"))
    d = r.as_dict()
    assert d["imported"] == 5
    assert [x["row"] for x in d["rejected"]] == [7] and "email or phone" in d["rejected"][0]["error"]
    assert [x["row"] for x in d["duplicates"]] == [8]


def _auth(pw):
    return {"Authorization": "Basic " + base64.b64encode(f"demo:{pw}".encode()).decode()}


def test_import_endpoint_multipart_body_and_template(monkeypatch):
    monkeypatch.setattr(settings, "DEMO_PASSWORD", "pw")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    from app.main import app
    with TestClient(app) as c:
        assert c.post("/leads/import").status_code == 401
        t = c.get("/leads/import/template", headers=_auth("pw"))
        assert t.status_code == 200 and t.text.startswith("name,email,phone")
        before = len(c.get("/leads", headers=_auth("pw")).json())
        tag = uuid.uuid4().hex[:8]                     # the app database persists between runs; stay unique
        csv = HEADER + f"Api Multipart,api1-{tag}@example.com,,,,,yes,no,no,,,\nBroken,,,,,,no,no,no,,,\n"
        r = c.post("/leads/import", files={"file": ("leads.csv", csv, "text/csv")}, headers=_auth("pw"))
        assert r.status_code == 200
        body = r.json()
        assert body["imported"] == 1 and body["rejected"][0]["row"] == 3 and body["total_rows"] == 2
        r = c.post("/leads/import", content=HEADER + f"Api Body,api2-{tag}@example.com,,,,,yes,no,no,,,\n",
                   headers={**_auth("pw"), "Content-Type": "text/csv"})
        assert r.status_code == 200 and r.json()["imported"] == 1
        assert len(c.get("/leads", headers=_auth("pw")).json()) == before + 2
        assert c.post("/leads/import", content="", headers=_auth("pw")).status_code == 400
        assert c.post("/leads/import", content="x,y\n1,2\n", headers=_auth("pw")).status_code == 400
        # the single-lead endpoint validates lengths and enums the same way
        bad = c.post("/leads", json={"name": "x" * 121}, headers=_auth("pw"))
        assert bad.status_code == 422
        bad = c.post("/leads", json={"name": "ok", "segment": "gold"}, headers=_auth("pw"))
        assert bad.status_code == 422
        ok = c.post("/leads", json={"name": "ok", "consent_channels": ["whatsapp"], "preferred_channel": "whatsapp"}, headers=_auth("pw"))
        assert ok.status_code == 200 and ok.json()["consent_channels"] == ["web", "whatsapp"]
