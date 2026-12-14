"""Checks that run in code around the model: PII scrubbing, price verification, phrase rules."""
import re

CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
AADHAAR = re.compile(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}\b")
PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
AMOUNT = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.IGNORECASE)
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def scrub_pii(text: str) -> str:
    """Remove card, Aadhaar and PAN numbers before anything is stored or sent to a model."""
    text = CARD.sub("[card number removed]", text)
    text = AADHAAR.sub("[ID number removed]", text)
    return PAN.sub("[ID number removed]", text)


def _to_float(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def amounts_in_reply(text: str) -> list[float]:
    """Every currency amount the reply states (₹ / Rs / INR followed by a number)."""
    return [v for v in (_to_float(m) for m in AMOUNT.findall(text)) if v is not None]


def numbers_in(obj) -> set[float]:
    """All numbers inside a tool result (dict/list/str), used as the set of verified amounts."""
    found: set[float] = set()
    if isinstance(obj, bool):
        return found
    if isinstance(obj, (int, float)):
        found.add(float(obj))
    elif isinstance(obj, str):
        found.update(v for v in (_to_float(m) for m in NUMBER.findall(obj)) if v is not None)
    elif isinstance(obj, dict):
        for v in obj.values():
            found |= numbers_in(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            found |= numbers_in(v)
    return found


def unverified_amounts(reply: str, verified: set[float]) -> list[float]:
    """Amounts in the reply that no tool returned this turn (±1 rupee for rounding)."""
    return [a for a in amounts_in_reply(reply) if not any(abs(a - v) <= 1 for v in verified)]


def contains_phrase(text: str, phrases: list[str]) -> str | None:
    low = text.lower()
    return next((p for p in phrases if p.lower() in low), None)
