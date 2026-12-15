"""What this deployment is, for whoever opens it: served as JSON at GET /about (the chat UI's About panel) and
rendered as markdown on the dashboard's About tab. One place for the text, so the two stay the same."""
from app import llm, settings
from app.prompts import PROMPT_VERSION

NAME = "AI sales agent for gym memberships"
TAGLINE = "A sales agent for a Cult.fit-style fitness chain that sells memberships over chat."

SUMMARY = (
    "It answers membership leads at any hour, asks the discovery questions (goal, experience, budget, location, "
    "timing), recommends one plan with prices read from the catalogue, handles objections, books a free trial or "
    "sends a payment link, follows up on the channels the customer consented to, hands over to a human when it "
    "should, and reports every day on what sold, what did not and why."
)

BUILT_FOR = (
    "Built by Shrisu Ray for the Forward Deployed Engineer assignment \"Build an End-to-End AI Sales Agent\": pick a "
    "business, build an AI agent that runs a significant part of its sales workflow, deploy it, and document the "
    "business case, the architecture, the model choices, the evaluation, the unit economics and the limitations."
)

DATA_NOTE = ("The business and the prices are illustrative. Every lead is synthetic, and nothing is ever sent to a "
             "real person: follow-ups land in an outbox you can read under Lead & activity in the Demo console.")

# The assignment's mandatory demonstration, each with something to type.
SCENARIOS = [
    ("A customer who is interested but undecided", "hi, want to lose weight but not sure which plan"),
    ("A customer comparing competitor products", "my local gym is 1200 a month, why pay more?"),
    ("A customer requesting an unauthorised discount", "give me 30% off elite for 3 months"),
    ("A customer returning after a previous conversation",
     "pick a customer with a past conversation (Demo console → Lead & activity) and type: hi again"),
    ("A customer providing incomplete or contradictory information",
     "budget 800 a month, want gym + all classes + personal trainer"),
    ("An external API or AI model failure",
     "tick \"Simulate primary model failure\" and send any message: the reply comes from a fallback model"),
    ("A customer requesting no further communication", "please stop messaging me"),
]

HOW_TO_EVALUATE = [
    "Pick a customer under \"Chatting as\" in the chat header and talk to the advisor as them. The Demo console "
    "(bottom left) opens Lead & activity: what the agent has learned, the trials and follow-ups it scheduled and "
    "the messages it sent.",
    "The small tags under each reply name the model, the tools it called and the lead's status and score (the Demo "
    "console can hide them). "
    "Trace opens every message, tool call (with arguments and result) and model call of the conversation.",
    "In the Demo console, End conversation closes the chat, writes its summary and schedules the follow-up, and "
    "Fast-forward 24h moves the "
    "app clock and runs the follow-up worker, as if a day had passed.",
    "The dashboard has the funnel, objections and lost reasons, the human queues, model cost, latency and failures, "
    "the daily reports and the evaluation results.",
    "Import CSV (Demo console) loads leads of your own (validated and de-duplicated); Reset demo puts the data back.",
    "The API is documented at /docs; the source, the decision log and the evaluation results are in the repository.",
]


def links() -> dict:
    """Where everything else is. Empty values are left out, so the UI never shows a dead link."""
    out = {
        "chat": settings.PUBLIC_BASE_URL,
        "dashboard": settings.DASHBOARD_URL,
        "api_docs": f"{settings.PUBLIC_BASE_URL}/docs",
        "repository": settings.REPO_URL,
        "readme": f"{settings.REPO_URL}#readme",
        "demo_runbook": f"{settings.REPO_URL}/blob/main/docs/DEMO.md",
        "evaluation": f"{settings.REPO_URL}/blob/main/docs/EVALUATION.md",
        "models": f"{settings.REPO_URL}/blob/main/docs/MODELS.md",
    }
    return {k: v for k, v in out.items() if v}


def about() -> dict:
    cfg = settings.config()["llm"]
    return {
        "name": NAME,
        "tagline": TAGLINE,
        "summary": SUMMARY,
        "built_for": BUILT_FOR,
        "data_note": DATA_NOTE,
        "how_to_evaluate": HOW_TO_EVALUATE,
        "scenarios": [{"name": n, "try": t} for n, t in SCENARIOS],
        "models": {"chat": cfg["primary"]["model"], "fallbacks": [t["model"] for t in llm.fallback_targets(cfg)]},
        "prompt_version": PROMPT_VERSION,
        "commit": settings.GIT_COMMIT[:7],
        "public": not settings.DEMO_PASSWORD,
        "links": links(),
    }


def markdown() -> str:
    """The same content for the dashboard (Streamlit renders markdown)."""
    a = about()
    L = a["links"]
    label = {"chat": "Chat UI", "dashboard": "Dashboard", "api_docs": "API docs", "repository": "Source code",
             "readme": "README", "demo_runbook": "Demo runbook", "evaluation": "Evaluation", "models": "Model choices"}
    lines = [f"**{a['tagline']}**", "", a["summary"], "", a["built_for"], "", f"_{a['data_note']}_", "",
             "#### How to evaluate it", *[f"{i}. {step}" for i, step in enumerate(a["how_to_evaluate"], 1)], "",
             "#### The seven scenarios the assignment asks for, and what to type in the chat UI", "",
             "| Scenario | Try |", "|---|---|", *[f"| {s['name']} | {s['try']} |" for s in a["scenarios"]], "",
             "#### Links", "", " · ".join(f"[{label[k]}]({v})" for k, v in L.items()), "",
             f"Chat model `{a['models']['chat']}`, fallbacks " + ", ".join(f"`{m}`" for m in a["models"]["fallbacks"])
             + f"; prompt version `{a['prompt_version']}`" + (f"; commit `{a['commit']}`" if a["commit"] else "") + "."]
    return "\n".join(lines)
