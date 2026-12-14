"""Reset demo data: schema, products, 30 synthetic leads, a few past conversations, KB.

Usage:  python seed.py              # fresh demo
        python seed.py --history    # plus 14 days of generated funnel history for the dashboard
All people here are fictional. Phone numbers use a reserved-looking +91 90000 range
and emails use example.com, so nothing can reach a real person.
"""
import random
from datetime import timedelta

from app.catalog import sync_products
from app import clock
from app.db import reset_db, session_scope
from app.kb import load_kb
from app.models import Conversation, Escalation, Followup, Lead, Message, Outbox, Payment, Product, Trial, utcnow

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
        "liked yoga and HRX. Said Elite felt expensive.", "undecided", ["elite", "pro"], ["price"]),
    "lapsed": ("Lapsed Elite member, stopped after 4 months due to work travel. Interested in rejoining "
        "if they can pause. Asked about the pause policy.", "undecided", ["elite"], ["past_failure"]),
    "wfh": ("Works from home, wants 20-minute morning workouts. Compared with YouTube workouts. "
        "Asked to follow up after salary day.", "follow_up_requested", ["home"], ["competitor"]),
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


# Generated history: outcome odds per segment. Illustrative assumptions, not real data.
HISTORY_PROFILE = {
    #           trial  convert  plans                    objection weights
    "beginner": (0.45, 0.18, ["elite", "pro"],          {"price": 5, "timing": 3, "past_failure": 1, "time_availability": 1}),
    "regular":  (0.25, 0.22, ["pro", "elite", "pt_addon"], {"competitor": 4, "price": 3, "discount": 3}),
    "wfh":      (0.10, 0.25, ["home", "pro"],           {"time_availability": 4, "location": 2, "price": 2}),
    "lapsed":   (0.20, 0.12, ["elite", "pro"],          {"past_failure": 5, "timing": 2, "price": 2}),
}
SOURCE_LIFT = {"referral": 1.6, "website_form": 1.1, "google_ad": 1.0, "instagram_ad": 0.7, "win_back_campaign": 1.0}


def add_history(s, rng: random.Random, days: int = 14, n: int = 120) -> int:
    """Generate past leads with conversations, trials, payments and follow-ups.

    Each generated lead has profile_json["_history"] = True and the dashboard says how
    many there are. No llm_calls rows are generated: cost and latency stay measured.
    """
    prices = {(p.plan, p.duration_months): p.price for p in s.query(Product)}
    for i in range(n):
        seg = rng.choices(list(HISTORY_PROFILE), weights=[35, 30, 20, 15])[0]
        p_trial, p_conv, plans, obj_w = HISTORY_PROFILE[seg]
        source = "win_back_campaign" if seg == "lapsed" else rng.choice(SOURCES)
        lift = SOURCE_LIFT[source]
        created = utcnow() - timedelta(days=rng.uniform(0.5, days))
        first, last = rng.choice(FIRST), rng.choice(LAST)
        lead = Lead(name=f"{first} {last}", phone=f"+91 90000 {50000 + i:05d}",
                    email=f"{first.lower()}.{last.lower()}.h{i}@example.com", city=rng.choice(CITIES),
                    source=source, segment=seg, status="engaged", consent_channels=["web", "email"],
                    preferred_channel="email", created_at=created, profile_json={"_history": True})
        s.add(lead)
        s.flush()
        engaged = rng.random() < 0.85
        if not engaged:
            lead.status, lead.score = "new", 0
            continue

        started = created + timedelta(minutes=rng.randint(2, 90))
        objs = sorted(set(rng.choices(list(obj_w), weights=list(obj_w.values()), k=rng.choice([0, 1, 1, 2]))))
        plan = rng.choice(plans)
        months = rng.choices([1, 3, 6, 12], weights=[2, 3, 3, 2])[0]
        trial = rng.random() < p_trial
        converted = rng.random() < min(0.9, p_conv * lift * (1.4 if trial else 0.8)) and plan != "pt_addon"
        link = converted or rng.random() < 0.15
        conv = Conversation(lead_id=lead.id, channel="web", started_at=started,
                            ended_at=started + timedelta(minutes=rng.randint(4, 18)),
                            objections=objs, products_discussed=sorted({plan, rng.choice(plans)}),
                            sentiment=rng.choice(["positive", "neutral", "neutral", "negative"]),
                            intent=rng.choice(["exploring", "price_shopping", "buy_now"]))
        s.add(conv)
        s.flush()
        s.add_all([Message(conversation_id=conv.id, role="user", content="(generated history)", created_at=started),
                   Message(conversation_id=conv.id, role="assistant", content="(generated history)", created_at=started)])
        if trial:
            s.add(Trial(lead_id=lead.id, conversation_id=conv.id, slot="weekday 7 AM", centre_area=lead.city,
                        created_at=started))
        if link:
            price = prices[(plan, months)]
            s.add(Payment(lead_id=lead.id, conversation_id=conv.id, plan=plan, duration_months=months,
                          list_price=price, amount=price, token=f"hist-{i}", created_at=started,
                          status="paid" if converted else "pending",
                          paid_at=started + timedelta(hours=rng.randint(1, 48)) if converted else None))

        if converted:
            lead.status, lead.score, disp = "converted", 100, "converted"
        else:
            lead.status = "trial_booked" if trial else ("qualified" if link else "engaged")
            disp = "trial_booked" if trial else ("payment_link_sent" if link else rng.choice(["interested_undecided", "needs_time"]))
            # follow-ups for leads that did not convert
            sent = rng.randint(1, 3)
            for k in range(sent):
                at = conv.ended_at + timedelta(hours=[24, 72, 168][k])
                if at > utcnow():
                    s.add(Followup(lead_id=lead.id, due_at=at, channel="email", reason="no decision yet",
                                   attempt_no=k + 1, status="pending", created_at=conv.ended_at))
                    break
                s.add(Followup(lead_id=lead.id, due_at=at, channel="email", reason="no decision yet",
                               attempt_no=k + 1, status="sent", sent_at=at, created_at=conv.ended_at))
                s.add(Outbox(lead_id=lead.id, channel="email", to_address=lead.email, subject="Checking in",
                             body="(generated history)", status="simulated", created_at=at))
            fate = rng.random()
            if fate < 0.22:
                lead.status, lead.profile_json = "lost", {"_history": True, "lost_reason": "no response"}
            elif fate < 0.32:
                lead.status, lead.profile_json = "lost", {"_history": True, "lost_reason": "not interested"}
                disp = "not_interested"
            elif fate < 0.36:
                lead.status, lead.opted_out_at = "opted_out", conv.ended_at
            if "discount" in objs and rng.random() < 0.5:
                s.add(Escalation(lead_id=lead.id, conversation_id=conv.id, created_at=conv.ended_at,
                                 reason="discount pushed above limit", status=rng.choice(["open", "resolved"])))
            lead.score = rng.randint(20, 80) if lead.status not in ("lost", "opted_out") else 0
        conv.disposition = conv.outcome = disp
        conv.summary = f"(generated history) {seg} lead, discussed {plan}; outcome {disp}."
        conv.analyzed_at = conv.ended_at
    s.flush()
    return n


def main(history: bool = False) -> None:
    """Drops every table and reseeds. Used by `python seed.py` and the demo reset button."""
    reset_db()
    rng = random.Random(42)
    with session_scope() as s:
        clock.set_offset(s, 0)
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
                summary=summary, disposition=outcome, intent="exploring", sentiment="neutral",
                objections=objections, products_discussed=products, outcome=outcome,
                analyzed_at=started + timedelta(minutes=10),
            ))

        n_chunks = load_kb(s)
        n_hist = add_history(s, random.Random(7)) if history else 0

    extra = f" + {n_hist} generated history leads" if n_hist else ""
    print(f"Seeded {n_products} products, {len(leads)} leads{extra}, {len(PAST)} past conversations, {n_chunks} KB chunks.")


if __name__ == "__main__":
    import sys

    main(history="--history" in sys.argv)
