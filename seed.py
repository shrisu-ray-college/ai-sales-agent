"""Reset demo data: schema, products, 30 synthetic leads, a few past conversations, KB.

Usage:  python seed.py
All people here are fictional. Phone numbers use a reserved-looking +91 90000 range
and emails use example.com, so nothing can reach a real person.
"""
import random
from datetime import timedelta

from sqlalchemy import delete

from app.catalog import sync_products
from app.db import init_db, session_scope
from app.kb import load_kb
from app.models import Conversation, Escalation, Followup, Lead, LLMCall, Message, Payment, Trial, utcnow

FIRST = ["Aarav", "Diya", "Rohan", "Ananya", "Kabir", "Isha", "Vikram", "Meera", "Arjun", "Priya",
         "Sahil", "Neha", "Karan", "Tanvi", "Aditya", "Riya", "Nikhil", "Pooja", "Siddharth", "Kavya"]
LAST = ["Sharma", "Iyer", "Reddy", "Mehta", "Nair", "Gupta", "Kulkarni", "Das", "Singh", "Rao"]
CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Pune", "Chennai"]
SOURCES = ["website_form", "instagram_ad", "google_ad", "referral"]

# Partial profiles per segment, so the agent has something to work with and gaps to fill.
SEGMENT_PROFILES = {
    "beginner": [{"goal": "weight loss", "experience": "none"},
                 {"goal": "get fit", "experience": "beginner"},
                 {"goal": "build stamina"}],
    "regular": [{"goal": "muscle gain", "experience": "3 years gym"},
                {"goal": "strength", "experience": "regular lifter", "competitor_mentioned": "local gym"},
                {"experience": "2 years gym"}],
    "wfh": [{"goal": "stay active", "preferred_time": "early morning"},
            {"goal": "reduce back stiffness", "timeline": "this month"},
            {"preferred_time": "evening"}],
    "lapsed": [{"goal": "get back in shape", "experience": "ex-member"},
               {"experience": "ex-member", "objections": ["tried before and quit"]},
               {}],
}

# Past conversations for returning-customer demos, attached to the first lead of each segment:
# segment -> (summary, outcome, products, objections)
PAST = {
    "beginner": ("Asked about group classes for weight loss. Was deciding between Pro and Elite; "
        "liked yoga and HRX. Said Elite felt expensive.", "undecided", ["elite", "pro"], ["too expensive"]),
    "lapsed": ("Lapsed Elite member, stopped after 4 months due to work travel. Interested in rejoining "
        "if they can pause. Asked about the pause policy.", "undecided", ["elite"], ["tried before and quit"]),
    "wfh": ("Works from home, wants 20-minute morning workouts. Compared with YouTube workouts. "
        "Asked to follow up after salary day.", "follow_up_requested", ["home"], ["comparing with free apps"]),
}


def make_leads(rng: random.Random) -> list[Lead]:
    segments = ["beginner"] * 9 + ["regular"] * 8 + ["wfh"] * 7 + ["lapsed"] * 6
    rng.shuffle(segments)
    leads = []
    for i, seg in enumerate(segments):
        first, last = FIRST[i % len(FIRST)], rng.choice(LAST)
        consent = ["web", "email"] + (["whatsapp"] if rng.random() < 0.5 else [])
        leads.append(Lead(
            name=f"{first} {last}",
            phone=f"+91 90000 {10000 + i:05d}",
            email=f"{first.lower()}.{last.lower()}{i}@example.com",
            city=rng.choice(CITIES),
            source="win_back_campaign" if seg == "lapsed" else rng.choice(SOURCES),
            segment=seg,
            status="new",
            profile_json=dict(rng.choice(SEGMENT_PROFILES[seg])),
            consent_channels=consent,
            preferred_channel="whatsapp" if "whatsapp" in consent and rng.random() < 0.6 else "email",
            created_at=utcnow() - timedelta(days=rng.randint(0, 20), hours=rng.randint(0, 23)),
        ))
    return leads


def main() -> None:
    init_db()
    rng = random.Random(42)
    with session_scope() as s:
        for table in (Message, Followup, Escalation, LLMCall, Trial, Payment, Conversation, Lead):
            s.execute(delete(table))

        n_products = sync_products(s)
        leads = make_leads(rng)
        s.add_all(leads)
        s.flush()

        for i, (seg, (summary, outcome, products, objections)) in enumerate(PAST.items()):
            lead = next(l for l in leads if l.segment == seg)
            lead.status = "engaged"
            started = utcnow() - timedelta(days=6 + 3 * i)
            s.add(Conversation(
                lead_id=lead.id, channel="web", started_at=started, ended_at=started + timedelta(minutes=9),
                summary=summary, disposition=outcome, intent="considering", sentiment="neutral",
                objections=objections, products_discussed=products, outcome=outcome,
            ))

        n_chunks = load_kb(s)

    print(f"Seeded {n_products} products, {len(leads)} leads, {len(PAST)} past conversations, {n_chunks} KB chunks.")


if __name__ == "__main__":
    main()
