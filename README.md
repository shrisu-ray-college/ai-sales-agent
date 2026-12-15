# Sales agent for gym memberships (Cult.fit)

A sales agent that answers membership leads 24×7, qualifies them, recommends a plan with prices from the catalogue, handles objections, books trials or sends payment links, follows up, and reports daily on why people don't buy.

> Business and prices are illustrative; all leads are synthetic and nothing is sent to a real person.

**Live demo:** [sales-agent-api-production-05c78d00.up.railway.app](https://sales-agent-api-production-05c78d00.up.railway.app) (chat UI, API, `/docs`) · **Dashboard:** [sales-agent-dashboard-production-7d2de0fd.up.railway.app](https://sales-agent-dashboard-production-7d2de0fd.up.railway.app) — Railway free plan, password protected (any user name + the demo password; see [Deploy](#deploy)). The services sleep when idle, so the first page can take 20–30 s to wake; `/health` needs no password.

## The problem

A fitness chain buys leads from ads and its website. Most of them ask one question (the price, the nearest centre, which plan) and wait. When nobody answers within minutes, and most leads arrive after work hours, the intent fades and the lead joins a cheaper gym nearby or never starts. The reps who do answer spend their day on the same five discovery questions, follow up when they remember, and at the end of the month nobody can say *why* the leads that did not buy were lost.

## Why AI here

The work is repetitive, text-based and rule-bound, which is where a model with tools is at its best: answer in seconds at any hour, ask the discovery questions, recommend one plan with a price read from the catalogue, handle the usual objections, book the trial or send the payment link, and follow up on schedule. Everything that must be exactly right (prices, discount limits, opt-out, who gets escalated) is enforced in code, not left to the model. The reps keep the conversations that need a person: pushed discounts, medical questions, corporate deals, angry customers. The by-product is the thing the business never had: every lost lead comes with a recorded reason, summarised in a daily report.

## What it does

| Stage | What happens | Where |
|---|---|---|
| Lead arrives | Form/API, or a CSV import (validated, de-duplicated, consent per channel); consent channels recorded | `POST /leads`, `POST /leads/import`, dashboard upload, `seed.py` |
| First chat | Instant reply; discovers goal, experience, budget, location, timeline, preferred time | `app/agent.py`, `app/slots.py` |
| Recommendation | One plan and duration that fits, prices only from the catalogue tool | `app/tools.py` |
| Objections | Price, timing, location, competitor, "tried before", discount, health | `data/kb/objections.md`, `check_discount` |
| Close | Free trial booked or payment link created (paying converts the lead) | `book_trial`, `create_payment_link`, `/pay/{token}` |
| Follow-up | 24 h / 72 h / 7 days on a consented channel, with context; stops on reply, conversion, opt-out | `app/followups.py` |
| Human handoff | Discount pushed past the limit, medical questions, "talk to a human", repeated anger, model outage, cold high-score leads | `escalations` table, dashboard Queues |
| Reporting | Dashboard and a daily report: what happened, problems, recommended actions | `dashboard.py`, `app/report.py` |

### Conversion
- **Primary:** payment link generated and marked paid (simulated).
- **Secondary:** free trial session booked.

## How it stays correct

- **Prices can't be invented.** Prices live only in `data/products.yaml` and reach the model only through `get_pricing`. After every reply, code checks that each ₹ amount came from a tool *in that turn*; otherwise the reply is regenerated once, then replaced by "let me confirm" and escalated. Numbers the customer types don't count as verified.
- **Business rules live in code and config, not the prompt.** Discount limits, opt-out, escalation triggers and follow-up caps are in `config.yaml` and enforced by the tools. Conversion can only happen through a paid payment link.
- **Opt-out is absolute.** A single gate in `app/channels.py` checks every outbound message; opting out cancels everything pending.
- **Outages don't stop sales.** The router retries the primary model, then falls back to a model on a different provider; if both fail the customer gets a holding reply and the lead goes to a human. Every attempt is logged in `llm_calls`.
- **Every reply is explainable.** Messages, tool calls (arguments and results) and model calls are stored per conversation; see the Trace link in the chat UI or the dashboard's lead drill-down.

## Architecture

```mermaid
flowchart LR
    Lead[Lead] --> Chat[Chat UI / API]
    Chat --> Agent[Agent loop<br/>rules · slots · tools · price check]
    Agent --> Router[Router] --> M1[(Gemini 3.5 Flash-Lite)]
    Router -.fallback.-> M2[(GPT-OSS 120B · Groq)]
    Router -.2nd fallback.-> M3[(DeepSeek V4.1 Flash)]
    Agent --> DB[(Postgres + pgvector)]
    Sched[Scheduler] --> FU[Follow-ups] --> Gate[Opt-out gate] --> Out[Outbox / test inbox]
    Sched --> Rep[Daily report]
    DB --> Dash[Dashboard]
```

Full diagrams, the life of a message and the data model: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Models

| Job | Model | Why |
|---|---|---|
| Conversation + tools | Gemini 3.5 Flash-Lite (Google AI Studio) | Reliable tool calling, fast, and the one Gemini model whose free tier (500 requests a day) carries a demo plus an eval run; rules are enforced in code anyway |
| Fallbacks, in order | GPT-OSS 120B on Groq, then DeepSeek V4.1 Flash | Different providers survive an outage or an exhausted quota; Groq is free but 100 requests a day, DeepSeek is paid (prepaid balance) with no daily cap |
| Embeddings | gemini-embedding-001 | Same key as the primary; small knowledge base; local hashing fallback offline |
| Slots, sentiment, summaries | Gemma 4 26B A4B (Gemini API), JSON output | JSON-only calls without tools; its own 14,400-a-day quota keeps the chat model's for replies |
| Lead score | Rules (0–100) | No conversion history yet; explainable |
| Eval simulator / judge | Gemma 4 26B A4B / Gemma 4 31B (thinking on) | Consistent customer and the strongest free model with a usable quota as judge, both different from the agent models |

Every model is on a free tier that needs no payment card, and the free daily quotas (Flash-class Gemini models allow 20 requests a day, Flash-Lite 500, Gemma 4 14,400) decided who does what; prices in `config.yaml` are paid list prices, so the unit economics show the cost at scale. Any OpenAI-compatible provider can be swapped in from `config.yaml`. Alternatives, the December 2026 provider change and the primary-vs-fallback benchmark: [docs/MODELS.md](docs/MODELS.md).

## Evaluation

Simulated customers (13 persona cards covering every demo scenario, one in Hinglish) chat with the real agent. Each chat is scored by hard checks in code (prices, tools, escalation, opt-out, qualification, outage recovery, cost) and by a judge model (objection handling, unsupported claims, customer experience). Failures go to a review queue, are labelled by cause, fixed, and re-run for a before/after comparison.

Results, method and the judge audit: [docs/EVALUATION.md](docs/EVALUATION.md).

## Unit economics

Cost per conversation and per conversion measured from `llm_calls`, compared with a human rep's cost per conversion, with a sensitivity line on conversion rate: [docs/UNIT_ECONOMICS.md](docs/UNIT_ECONOMICS.md) (`python -m app.economics --write`).

## Limitations

[docs/LIMITATIONS.md](docs/LIMITATIONS.md)

## Run it locally

```bash
uv venv .venv && uv pip install -r requirements.txt   # or: python -m venv .venv && pip install -r requirements.txt
cp .env.example .env                                    # add GEMINI_API_KEY (GROQ_API_KEY / DEEPSEEK_API_KEY for the fallbacks)
python seed.py --history                                # schema, products, 30 leads, KB, 14 days of generated history
uvicorn app.main:app --reload                           # chat UI at http://localhost:8000/
streamlit run dashboard.py                              # dashboard at http://localhost:8501/
pytest -q
```

Without API keys everything still runs: the agent answers with its holding reply and escalates, which is the outage path.

With keys, `scripts/finish.sh` runs everything that needs a model in one go (baseline evals, fallback benchmark, comparison, judge review of real chats, unit economics, a daily report) and `scripts/publish_evals.py` folds the results into the docs. The **Evals** GitHub Actions workflow does the same on a runner with the repository's secrets and commits the results back (`gh workflow run evals.yml --ref main -f mode=full`).

The tests use in-memory SQLite. To run the same suite on Postgres (what the deploy uses), point it at a scratch database that has the `vector` extension available:

```bash
TEST_DATABASE_URL=postgresql://sales:sales@localhost:5432/sales_test pytest -q
```

With Docker (Postgres + pgvector, API and dashboard): `docker compose up -d --build`, then http://localhost:8000 and http://localhost:8501. The API seeds an empty database on first start.

## Deploy

Two small web services (API with the chat UI, and the dashboard — one Docker image, `APP_ROLE` picks the process) and a free Neon Postgres. Pick the same region for all three (Singapore): seeding and every chat turn make many small queries, and a cross-region database makes each one slow.

### Railway (free plan, no card) — hands-off

Railway's Free plan ($0, no payment method, $5 of usage a month, services sleep when idle) runs both services from this repository. Everything is done by a GitHub Actions workflow, so nothing is installed locally:

1. Sign in at [railway.com](https://railway.com) with GitHub. Click **New Project → GitHub Repo → Configure GitHub App** and give Railway access to this repository (you can stop there; the workflow creates the project).
2. Create an **account token** at railway.com/account/tokens (workspace: *No workspace*).
3. Add repository secrets (Settings → Secrets and variables → Actions): `RAILWAY_TOKEN`, `NEON_API_KEY` (Neon → Account settings → API keys, personal key), and the model keys `GEMINI_API_KEY` (aistudio.google.com/apikey) and `GROQ_API_KEY` (console.groq.com/keys), both free with no card; `DEEPSEEK_API_KEY` (platform.deepseek.com, prepaid) is optional and only used once Gemini and Groq are both down or out of quota. `DEMO_PASSWORD` is optional: when absent, a random one is generated on the first run and kept on the services (read it under the `api` service → Variables).
4. Run the **Deploy to Railway** workflow (Actions tab, or `gh workflow run deploy-railway.yml --ref main`).

The workflow creates the Neon project in Singapore, seeds it with the demo data, creates the Railway project `sales-agent` with the `api` and `dashboard` services (Dockerfile build, health checks, variables, `*.up.railway.app` domains), waits for the deployments and prints the two URLs in its summary. Re-running it updates the variables and the branch and redeploys; it never reseeds a database that already has leads. The same script runs from a laptop: `python scripts/deploy_railway.py` with the variables listed at the top of the file.

### Render (needs a card on file) — button or hands-off

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/shrisu-ray-college/ai-sales-agent)

Render asks for a payment card before it creates any service, free ones included (a $1 authorisation that is reversed; the free plan stays free). With that in place, the button reads `render.yaml` from the default branch and creates both services; it asks for `DATABASE_URL` (the Neon string from step 1 below), `DEMO_PASSWORD` and the model keys.

**Hands-off alternative:** add `RENDER_API_KEY` (scoped key: Services read & write, environment variables read & write, Deploys run, Workspaces read), `NEON_API_KEY` and the model keys as repository secrets and run the **Deploy** workflow (`gh workflow run deploy.yml`). It creates the Neon project, both Render services with their environment, waits for the first deploy and prints the URLs; `DEMO_PASSWORD` is handled as above. From a laptop: `python scripts/deploy.py`.

### By hand, on Render or any Docker host

**1. Database (Neon).** Sign in at neon.tech → New project → region Singapore. Copy the connection string (`postgresql://...neon.tech/neondb?sslmode=require...`). Either the direct or the pooled (`-pooler`) string works. Nothing else to set up: the API creates the `vector` extension and the tables on first start.

**2. API service.** New → Web Service → this repo → Runtime **Docker**, region Singapore, plan Free, health check path `/health`. Environment:

| Key | Value |
|---|---|
| `APP_ROLE` | `api` |
| `DATABASE_URL` | the Neon connection string |
| `SEED_IF_EMPTY`, `SEED_HISTORY` | `1`, `1` (seed demo data with history on the first start) |
| `DEMO_PASSWORD` | the password for every page |
| `GEMINI_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY` | model keys (primary and the fallback chain in `config.yaml`; a fallback whose key is missing is skipped) |
| `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `TEST_INBOX` | optional, real email to a test inbox only |

Deploy, then open `/health`: it should show 16 products, 150 leads and both keys `true`. The first start takes a minute longer because it seeds and embeds the knowledge base. If a key is wrong the service still starts (the KB is embedded locally and re-embedded on the next `/admin/reload`), and `/health` shows what is missing.

**3. Dashboard service.** Same steps, same `DATABASE_URL` and `DEMO_PASSWORD`, with `APP_ROLE=dashboard`, `SCHEDULER_ENABLED=0`, health check path `/_stcore/health`. The dashboard reads the same database; it does not need the model keys unless you generate reports from it.

On Render you can also use the blueprint: New → Blueprint → this repo (`render.yaml` defines both services; it asks for the secrets). On any other Docker host: build the `Dockerfile`; set `APP_ROLE`, `PORT`, `DATABASE_URL` (Postgres with the `vector` extension available) and the same secrets.

**4. Keep it awake.** Free instances sleep when idle (Railway after a few minutes without traffic, Render after 15), which stops the in-process follow-up worker and the 21:00 report until the next request. A free cron ping fixes that: at [cron-job.org](https://cron-job.org) (or any uptime monitor) add a GET to `https://<api-url>/health` every 10 minutes, and another to `https://<dashboard-url>/_stcore/health`. `/health` needs no password. While awake, the scheduler runs follow-ups every 5 minutes on its own. Turn the pings off after the evaluation: a database that is queried every few minutes never suspends, Neon's free plan meters compute hours, and Railway's $5 of monthly usage goes further when the services sleep.

**5. Check from a phone.** Open the API URL (chat UI) and the dashboard URL, log in with the demo password (any user name), send one message, open the Trace link. Then put both URLs at the top of this README.

## Configuration: where to change things

| What | File |
|---|---|
| Prices, plans, features | `data/products.yaml` → `POST /admin/reload` |
| Discount limits, follow-up timing, escalation rules, models, economics assumptions | `config.yaml` |
| FAQ, objection playbook, competitor notes (no prices) | `data/kb/*.md` → `POST /admin/reload` |
| System prompt | `app/prompts.py` |
| Tools (schemas built from the catalogue; registry `TOOLS`) | `app/tools.py` |
| Agent turn (rules → slots → model + tools → price check) | `app/agent.py` |
| CSV import rules (columns, consent, de-duplication) | `app/importer.py` |
| Model router, retries, fallback, logging | `app/llm.py` |
| Guardrails | `app/guardrails.py` |
| `/chat` rate limits (per lead, total per minute) | `config.yaml` → `rate_limit`; code in `app/ratelimit.py` |
| Prompt version id (shown in `/health`, chat UI, eval runs) | `app/prompts.py` → `PROMPT_VERSION`, derived from the prompt text |
| Analyzer, follow-ups, channels | `app/analyzer.py`, `app/followups.py`, `app/channels.py` |
| Metrics, report, dashboard | `app/metrics.py`, `app/report.py`, `dashboard.py` |
| Eval scenarios, runner, judge | `evals/personas/`, `evals/run.py`, `evals/judge.py` |
| Schema | `app/models.py` |

Recipes for likely live change requests: [docs/DEMO.md](docs/DEMO.md#live-change-requests).

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | Chat UI: pick a lead, chat as the customer, see model/tools/events per reply |
| `POST /chat` `{lead_id, message}` | One customer message in, agent reply out (429 with `Retry-After` above the per-lead / total per-minute limits in `config.yaml`) |
| `POST /chat/{lead_id}/end` | End the open conversation and analyse it (summary, disposition, first follow-up) |
| `GET /leads`, `GET /leads/{id}`, `POST /leads` | Leads with profile and transcripts |
| `POST /leads/import` | Import a CSV (multipart `file` or the CSV as the body); returns imported ids, rejected rows with reasons, duplicates. `GET /leads/import/template` gives the header. Sample: `data/sample_leads.csv` |
| `POST /trials/{id}/outcome` `{status}` | Mark a trial `attended`, `no_show` or `cancelled`; replaces the pending follow-up with one that fits (how did it go / let's rebook) |
| `GET /conversations/{id}/trace` | Every message, tool call and model call for one conversation |
| `GET/POST /pay/{token}` | Simulated payment page; paying marks the lead converted |
| `POST /admin/failure` `{primary_down}` | Simulate a primary model outage |
| `POST /admin/fast-forward` `{hours}` | Move the clock forward and run the follow-up worker |
| `POST /admin/run-followups` | Run the follow-up worker now |
| `POST /admin/report` | Generate the daily report now |
| `GET /reports`, `GET /reports/{id}` | List reports / view one as HTML |
| `GET /outbox` | Every outbound message, including ones the opt-out gate blocked |
| `POST /admin/reset` (`?history=true`) | Drop all data and reseed the demo |
| `POST /admin/reload` | Re-read `config.yaml`, `products.yaml` and the knowledge base |

When `DEMO_PASSWORD` is set, every route except `/health` asks for it (HTTP Basic auth, any user name).

## Follow-ups

1. When a conversation ends (button, 30 minutes idle, or the lead returns after 6 hours) it is analysed: summary, disposition, intent, sentiment, objections, recommended plan, next action. Facts from the database (paid, trial booked, opted out) override the model.
2. If the lead still needs a nudge, attempt 1 is scheduled 24 hours after their last message. Attempt 2 follows 48 hours later, attempt 3 another 96 hours later (24h / 72h / 7 days in total). If attempt 3 goes unanswered for 72 hours the lead is marked lost (no response).
3. Each attempt goes on the lead's preferred channel if they consented to it, else the channel they last used, else any consented channel. The message refers to the last summary, the open objection and the recommended plan, never states a price, and always ends with "Reply STOP".
4. Follow-ups stop when the lead replies, converts, is marked lost, or opts out. Opt-out cancels everything pending, and the send gate in `channels.py` blocks any message to an opted-out lead whatever code path tries to send it.
5. High-score leads (70+) that ignore the first follow-up go to the human queue.
6. A trial marked attended or missed (sidebar, dashboard or API) replaces the pending follow-up: attended → next day, "how did it go, let's pick a plan"; no-show → two hours later, "no problem, let's rebook".

Messages are simulated and shown in the outbox. Set `SMTP_*` and `TEST_INBOX` in `.env` to have email follow-ups actually delivered, only ever to `TEST_INBOX`.

## Docs

| Doc | Contents |
|---|---|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, message flow, follow-up flow, data model, deployment |
| [MODELS.md](docs/MODELS.md) | Model choices and the benchmark |
| [EVALUATION.md](docs/EVALUATION.md) | Eval method, metrics, results, improvement loop, judge audit |
| [UNIT_ECONOMICS.md](docs/UNIT_ECONOMICS.md) | Cost per conversation and conversion vs a human rep |
| [LIMITATIONS.md](docs/LIMITATIONS.md) | Known limitations |
| [DECISIONS.md](docs/DECISIONS.md) | Decision log |
| [DEMO.md](docs/DEMO.md) | 15-minute demo script and live change recipes |
| [reports/sample_report.md](reports/sample_report.md) | A daily report generated from the demo dataset (template narrative; `scripts/finish.sh` regenerates it with the model) |
