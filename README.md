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
                                                        # add --history for 14 days of generated funnel data
uvicorn app.main:app --reload                           # chat UI at http://localhost:8000/
streamlit run dashboard.py                              # dashboard at http://localhost:8501/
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
| Post-conversation analysis | `app/analyzer.py` |
| Follow-up timing, stop rules, message writing | `app/followups.py` (timing numbers in `config.yaml` → `followups`) |
| Outbound channels, opt-out gate, outbox | `app/channels.py` |
| Demo clock (fast-forward) | `app/clock.py` |
| Metrics (one place, used by dashboard and report) | `app/metrics.py` |
| Daily report | `app/report.py` (schedule hour in `config.yaml` → `reports`) |
| Dashboard | `dashboard.py` |
| Eval scenarios (persona cards) | `evals/personas/*.yaml` |
| Eval runner, checks, judge | `evals/run.py`, `evals/checks.py`, `evals/judge.py` |
| Decisions | `docs/DECISIONS.md` |

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | Chat UI: pick a lead, chat as the customer, see model/tools/events per reply |
| `POST /chat` `{lead_id, message}` | One customer message in, agent reply out |
| `POST /chat/{lead_id}/end` | End the open conversation and analyse it (summary, disposition, first follow-up) |
| `GET /leads`, `GET /leads/{id}`, `POST /leads` | Leads with profile and transcripts |
| `GET /conversations/{id}/trace` | Every message, tool call and model call for one conversation |
| `GET/POST /pay/{token}` | Simulated payment page; paying marks the lead converted |
| `POST /admin/failure` `{primary_down}` | Simulate a primary model outage |
| `POST /admin/fast-forward` `{hours}` | Move the clock forward and run the follow-up worker |
| `POST /admin/run-followups` | Run the follow-up worker now |
| `POST /admin/report` | Generate the daily report now |
| `GET /reports`, `GET /reports/{id}` | List reports / view one as HTML |
| `GET /outbox` | Every outbound message, including ones the opt-out gate blocked |
| `POST /admin/reset` | Drop all data and reseed the demo |
| `POST /admin/reload` | Re-read `config.yaml` and `products.yaml` |

## Follow-ups

1. When a conversation ends (button, 30 minutes idle, or the lead returns after 6 hours) it is analysed: summary, disposition, intent, sentiment, objections, recommended plan, next action. Facts from the database (paid, trial booked, opted out) override the model.
2. If the lead still needs a nudge, attempt 1 is scheduled 24 hours after their last message. Attempt 2 follows 48 hours later, attempt 3 another 96 hours later (24h / 72h / 7 days in total). If attempt 3 goes unanswered for 72 hours the lead is marked lost (no response).
3. Each attempt goes on the lead's preferred channel if they consented to it, else the channel they last used, else any consented channel. The message refers to the last summary, the open objection and the recommended plan, never states a price, and always ends with "Reply STOP".
4. Follow-ups stop when the lead replies, converts, is marked lost, or opts out. Opt-out cancels everything pending, and the send gate in `channels.py` blocks any message to an opted-out lead whatever code path tries to send it.
5. High-score leads (70+) that ignore the first follow-up go to the human queue.

Messages are simulated and shown in the outbox. Set `SMTP_*` and `TEST_INBOX` in `.env` to have email follow-ups actually delivered, only ever to `TEST_INBOX`.

## Dashboard and daily report

`streamlit run dashboard.py` opens the dashboard with these tabs:
- **Overview:** headline figures, the funnel and the last 24 hours.
- **Conversion:** by segment, source and product, plus revenue by plan.
- **Objections & losses:** objections, lost reasons and conversation outcomes.
- **Queues:** the human handoff queue (assign or resolve) and the follow-up queue.
- **Model ops:** calls, failure rate, fallback use, latency and cost by purpose and model.
- **Lead drill-down:** profile, transcripts with tool calls, model calls, follow-ups and messages sent.
- **Reports:** generate a report now or read past ones.

The daily report runs at 21:00 IST (and on the dashboard button or `POST /admin/report`):
1. Metrics for the last 24 hours and all time are computed in SQL (`app/metrics.py`).
2. The model writes *What happened / Problems / Recommended actions* from those metrics and summaries of conversations that did not convert.
3. Every percentage and ₹ amount in that text must appear in the metrics; otherwise it is rewritten once, then replaced by a rule-based narrative.
4. The report is saved to `reports/`, stored in the `reports` table, and emailed to `TEST_INBOX` if SMTP is set.

Funnel stages count the furthest stage a lead *reached* (from messages, payment links, trials and payments), so a lead who booked a trial and later went cold still counts at the trial stage.

`python seed.py --history` adds 120 leads of generated history so the dashboard has something to show before real traffic. Those leads are flagged and the dashboard says how many there are; no model calls are generated, so cost and latency figures stay measured.

## Evaluation

`python -m evals.run` plays simulated customers (persona cards in `evals/personas/`) against the real agent, then scores each chat:
- **Hard checks:** prices, tools called, escalation, opt-out, qualification and failure recovery.
- **A stronger judge model:** objection handling, unsupported claims and customer experience.

Failed scenarios and weak real conversations land in the dashboard's review queue for labelling, and `python -m evals.compare` shows before/after. Details: [docs/EVALUATION.md](docs/EVALUATION.md). Model choices and the primary-vs-fallback benchmark: [docs/MODELS.md](docs/MODELS.md).
