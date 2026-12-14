"""Lead import from CSV: validation, consent, de-duplication.

Used by POST /leads/import and the dashboard's upload widget. One CSV in, a report
out: how many leads were created, which rows were duplicates of existing leads (or of
earlier rows in the same file) and which rows were rejected, each with its line number
and reason. Valid rows are imported even when others are rejected, so an operator can
fix the bad lines and upload only those again.

Columns (header names are case-insensitive; order does not matter):
  name*            full name
  email, phone     at least one is required; phone is stored as digits with a leading +
  city, source     free text; source defaults to csv_import
  segment          beginner | regular | wfh | lapsed (optional)
  consent_email, consent_whatsapp, consent_sms
                   yes/no (also y/n, true/false, 1/0). Web chat consent is implied.
  consent_channels alternative to the three columns: "email;whatsapp"
  preferred_channel email | whatsapp | sms; must be a consented channel
  goal, experience, budget_inr_per_month, location, timeline, preferred_time
                   optional profile facts the agent starts with
"""
import csv
import io
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CHANNELS, SEGMENTS, Lead

MAX_ROWS = 1000
MAX_BYTES = 1_000_000
TRUE_WORDS = {"yes", "y", "true", "1", "t"}
FALSE_WORDS = {"no", "n", "false", "0", "f", ""}
OUTBOUND = [c for c in CHANNELS if c != "web"]
PROFILE_COLUMNS = ("goal", "experience", "budget_inr_per_month", "location", "timeline", "preferred_time")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LIMITS = {"name": 120, "email": 200, "phone": 32, "city": 80, "source": 40}

TEMPLATE_HEADER = ["name", "email", "phone", "city", "source", "segment", "consent_email", "consent_whatsapp",
                   "consent_sms", "preferred_channel", "goal", "budget_inr_per_month", "preferred_time"]
TEMPLATE_ROW = ["Asha Verma", "asha.verma@example.com", "+91 90000 70001", "Pune", "instagram_ad", "beginner",
                "yes", "yes", "no", "whatsapp", "weight loss", "2500", "early morning"]


class RowError(ValueError):
    pass


@dataclass
class ImportResult:
    imported: list[int] = field(default_factory=list)                # new lead ids
    duplicates: list[dict] = field(default_factory=list)             # {"row", "name", "matches"}
    rejected: list[dict] = field(default_factory=list)               # {"row", "error"}
    total_rows: int = 0

    def as_dict(self) -> dict:
        return {"imported": len(self.imported), "lead_ids": self.imported, "duplicates": self.duplicates,
                "rejected": self.rejected, "total_rows": self.total_rows}


def normalise_phone(raw: str) -> str | None:
    """'+91 90000-70001' -> '+919000070001'. Returns None when there is no usable number."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return None
    if len(digits) < 10 or len(digits) > 13:
        raise RowError(f"phone '{raw}' must have 10 to 13 digits")
    if len(digits) == 10:
        digits = "91" + digits
    return "+" + digits


def _flag(value: str | None, column: str) -> bool:
    v = (value or "").strip().lower()
    if v in TRUE_WORDS:
        return True
    if v in FALSE_WORDS:
        return False
    raise RowError(f"{column} must be yes or no, got '{value}'")


def parse_row(raw: dict) -> dict:
    """Validate one CSV row and return Lead constructor kwargs. Raises RowError."""
    row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k is not None}
    name = row.get("name", "")
    if not name:
        raise RowError("name is required")
    email = row.get("email", "").lower() or None
    if email and not EMAIL_RE.match(email):
        raise RowError(f"email '{email}' is not valid")
    phone = normalise_phone(row.get("phone", ""))
    if not email and not phone:
        raise RowError("email or phone is required")
    for col, limit in LIMITS.items():
        if row.get(col) and len(row[col]) > limit:
            raise RowError(f"{col} is longer than {limit} characters")
    segment = row.get("segment", "").lower() or None
    if segment and segment not in SEGMENTS:
        raise RowError(f"segment must be one of {', '.join(SEGMENTS)}, got '{segment}'")

    if row.get("consent_channels"):
        consented = [c.strip().lower() for c in re.split(r"[;,|/ ]+", row["consent_channels"]) if c.strip()]
        unknown = [c for c in consented if c not in CHANNELS]
        if unknown:
            raise RowError(f"unknown consent channel(s): {', '.join(unknown)}")
    else:
        consented = [c for c in OUTBOUND if _flag(row.get(f"consent_{c}"), f"consent_{c}")]
    if "email" in consented and not email:
        raise RowError("consent_email is yes but there is no email")
    if ("whatsapp" in consented or "sms" in consented) and not phone:
        raise RowError("consent for whatsapp/sms is yes but there is no phone")
    consent_channels = ["web"] + [c for c in OUTBOUND if c in consented]

    preferred = row.get("preferred_channel", "").lower() or None
    if preferred:
        if preferred not in OUTBOUND:
            raise RowError(f"preferred_channel must be one of {', '.join(OUTBOUND)}, got '{preferred}'")
        if preferred not in consent_channels:
            raise RowError(f"preferred_channel {preferred} is not a consented channel")
    else:
        preferred = next((c for c in OUTBOUND if c in consent_channels), None)

    profile = {}
    for col in PROFILE_COLUMNS:
        if row.get(col):
            profile[col] = row[col]
    if "budget_inr_per_month" in profile:
        try:
            profile["budget_inr_per_month"] = float(re.sub(r"[^\d.]", "", profile["budget_inr_per_month"]))
        except ValueError as exc:
            raise RowError(f"budget_inr_per_month '{row['budget_inr_per_month']}' is not a number") from exc

    return {"name": name, "email": email, "phone": phone, "city": row.get("city") or None,
            "source": row.get("source") or "csv_import", "segment": segment, "status": "new",
            "consent_channels": consent_channels, "preferred_channel": preferred, "profile_json": profile}


def _existing_contacts(session: Session) -> tuple[dict[str, int], dict[str, int]]:
    emails, phones = {}, {}
    for lid, email, phone in session.execute(select(Lead.id, Lead.email, Lead.phone)):
        if email:
            emails[email.lower()] = lid
        if phone:
            digits = re.sub(r"\D", "", phone)
            if digits:
                phones[digits] = lid
    return emails, phones


def import_csv(session: Session, text: str) -> ImportResult:
    """Parse and import a CSV document. Never raises for bad rows; raises ValueError for a bad file."""
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError(f"file is larger than {MAX_BYTES // 1000} kB")
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip().lower() for h in (reader.fieldnames or [])]
    if "name" not in headers:
        raise ValueError("the first line must be a header row that includes 'name'")
    rows = list(reader)
    if len(rows) > MAX_ROWS:
        raise ValueError(f"at most {MAX_ROWS} rows per file")

    emails, phones = _existing_contacts(session)
    result = ImportResult(total_rows=len(rows))
    for i, raw in enumerate(rows, start=2):                      # line 1 is the header
        if not any((v or "").strip() for v in raw.values()):
            result.total_rows -= 1
            continue                                             # blank line
        try:
            data = parse_row(raw)
        except RowError as exc:
            result.rejected.append({"row": i, "error": str(exc)})
            continue
        key_email, key_phone = data["email"], re.sub(r"\D", "", data["phone"] or "")
        match = emails.get(key_email) if key_email else None
        match = match or (phones.get(key_phone) if key_phone else None)
        if match:
            result.duplicates.append({"row": i, "name": data["name"], "matches_lead_id": match})
            continue
        lead = Lead(**data)
        session.add(lead)
        session.flush()
        if key_email:
            emails[key_email] = lead.id
        if key_phone:
            phones[key_phone] = lead.id
        result.imported.append(lead.id)
    return result


def template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TEMPLATE_HEADER)
    w.writerow(TEMPLATE_ROW)
    return buf.getvalue()
