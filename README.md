# Sales Agent for Cult.fit memberships

A sales agent that answers membership leads 24×7, qualifies them, recommends a plan with prices from the catalogue, handles objections, books trials or sends payment links, follows up, and reports daily on why people don't buy.

> Business and prices are illustrative; all leads are synthetic.

## Why AI here

High-intent fitness leads lose motivation quickly when questions about pricing, centers, or class formats go unanswered after hours. An AI sales agent responds 24×7 to qualify goals, recommend the right membership tier, and resolve price or schedule objections before intent fades. Automating routine discovery, trial bookings, and follow-ups—while logging daily drop-off reasons—frees human reps to focus on complex closures and retention.

## Conversion

- **Primary:** payment link generated and marked paid (simulated).
- **Secondary:** free trial session booked.

## Setup

### Quick local run (SQLite, no Docker)

```bash
uv venv .venv && uv pip install -r requirements.txt   # or: python -m venv .venv && pip install -r requirements.txt
cp .env.example .env                                    # add API keys
python seed.py                                          # schema + products + 30 leads + KB
uvicorn app.main:app --reload                           # chat UI at http://localhost:8000/
pytest -q
```

### Postgres + pgvector (Docker)

```bash
cp .env.example .env
docker compose up -d --build
docker compose exec app python seed.py
```

## Where things live

| What | File |
|---|---|
| Prices, plans, features | `data/products.yaml` (then `POST /admin/reload`) |
| Discount limits, follow-up timing, escalation rules, models | `config.yaml` |
| FAQ, objection playbook, competitor notes | `data/kb/*.md` (re-embed with `python seed.py`) |
| Schema | `app/models.py` |
| Agent turn (rules → slots → model + tools → price check) | `app/agent.py` |
| Tools and where they are registered | `app/tools.py` (`TOOL_SPECS`, `TOOLS`) |
| System prompt | `app/prompts.py` |
| Model router, retries, fallback, `llm_calls` logging | `app/llm.py` |
| Price checker, PII scrub | `app/guardrails.py` |
| Lead score | `app/scoring.py` |
| Decisions | `docs/DECISIONS.md` |

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | Chat UI: pick a lead, chat as the customer, see model/tools/events per reply |
| `POST /chat` `{lead_id, message}` | One customer message in, agent reply out |
| `POST /chat/{lead_id}/end` | End the open conversation |
| `GET /leads`, `GET /leads/{id}`, `POST /leads` | Leads with profile and transcripts |
| `GET /conversations/{id}/trace` | Every message, tool call and model call for one conversation |
| `GET/POST /pay/{token}` | Simulated payment page; paying marks the lead converted |
| `POST /admin/failure` `{primary_down}` | Simulate a primary model outage |
| `POST /admin/reload` | Re-read `config.yaml` and `products.yaml` |
