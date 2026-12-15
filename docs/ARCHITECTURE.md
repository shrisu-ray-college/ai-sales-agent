# Architecture

One FastAPI app, one Postgres database, one agent loop with tool calling, a background scheduler and a Streamlit dashboard. No agent framework: every step is plain Python that can be read top to bottom.

## Components

```mermaid
flowchart TB
    subgraph Sources[Lead sources]
        Form[Web form / API<br/>POST /leads]
        Seed[CSV import<br/>POST /leads/import · dashboard · seed]
    end

    subgraph API[FastAPI app · app/main.py]
        Chat[POST /chat]
        Agent[Agent turn<br/>app/agent.py]
        Router[Model router<br/>app/llm.py]
        Tools[Tools<br/>app/tools.py]
        Guard[Guardrails<br/>price check · PII scrub · opt-out gate]
        Sched[Scheduler<br/>APScheduler]
        Analyzer[Analyzer<br/>app/analyzer.py]
        Followups[Follow-up worker<br/>app/followups.py]
        Report[Daily report<br/>app/report.py]
        Channels[Channels + outbox<br/>app/channels.py]
    end

    Primary[(Primary model<br/>Gemini 3.5 Flash-Lite)]
    Fallback[(Fallback model<br/>GPT-OSS 120B on Groq)]
    Fallback2[(Second fallback<br/>DeepSeek V4.1 Flash)]
    DB[(Postgres + pgvector<br/>or SQLite locally)]
    Dash[Streamlit dashboard<br/>dashboard.py]
    Inbox[Test inbox<br/>email only]

    Form --> DB
    Seed --> DB
    Chat --> Agent
    Agent --> Guard
    Agent --> Router
    Router --> Primary
    Router -. retry, then .-> Fallback
    Fallback -. then .-> Fallback2
    Agent --> Tools
    Tools --> DB
    Sched --> Followups
    Sched --> Report
    Followups --> Analyzer
    Followups --> Channels
    Channels --> Guard
    Channels --> Inbox
    Report --> Inbox
    Agent --> DB
    Router --> DB
    Dash --> DB
```

| Part | Responsibility | File |
|---|---|---|
| Agent turn | Rules in code, slot extraction, model + tools, price check, scoring | `app/agent.py` |
| Router | Primary model with retries, then the fallback chain (Groq, then DeepSeek), each on another provider; logs every attempt | `app/llm.py` |
| Tools | Catalogue, pricing, knowledge base, discount check, trial, payment link, follow-up, lead status, escalation, opt-out. All business rules are enforced here | `app/tools.py`, `app/leads.py` |
| Guardrails | Price checker, PII scrubbing, phrase rules | `app/guardrails.py` |
| Prompt | Goals, stages, tone; no hard limits rely on it | `app/prompts.py` |
| Knowledge base | FAQs, objection playbook, competitor notes, embedded per section (no prices) | `data/kb/*.md`, `app/kb.py` |
| Analyzer | Summary, disposition, objections, next action when a chat ends; first follow-up | `app/analyzer.py` |
| Follow-up worker | Due follow-ups, stop rules, message writing, lost after no response | `app/followups.py` |
| Channels | Opt-out and consent gate on every send, outbox, test-inbox email | `app/channels.py` |
| Metrics and report | Shared metrics; daily report with checked numbers | `app/metrics.py`, `app/report.py` |
| Dashboard | Funnel, conversion (by segment, source, plan, and per-day trends), objections, queues, model ops (cost and calls per day), lead drill-down with CSV import and trial outcomes, reports, evals and review | `dashboard.py` |
| Evals | Simulated customers, hard checks, judge, compare, review queue | `evals/` |
| Config | Prices (`data/products.yaml`), rules, timing, models, assumptions (`config.yaml`) | |

## One customer message

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as Agent (app/agent.py)
    participant R as Router
    participant T as Tools
    participant D as Database

    C->>A: message
    A->>D: store message (card/Aadhaar/PAN removed)
    A->>A: opt-out / "talk to a human" / medical phrases? → act in code, fixed reply
    A->>R: extract slots, contradictions, sentiment (JSON)
    R-->>A: profile update
    A->>A: angry twice / high budget? → escalate
    loop up to 5 tool rounds
        A->>R: system prompt + profile + past summaries + last 12 messages + tools
        R-->>A: tool calls or a reply
        A->>T: run tool (rules enforced here)
        T->>D: read / write
        T-->>A: result (numbers become "verified" for this turn)
    end
    A->>A: every ₹ amount in the reply verified? else regenerate once, else safe reply + escalate
    A->>D: store reply, update score
    A-->>C: reply
```

If both models fail, the customer gets a polite holding reply and the lead goes to the human queue. Every model attempt, failed or not, is in `llm_calls`, so "why did it say that?" is answered by `GET /conversations/{id}/trace` or the dashboard's lead drill-down.

## After the conversation

```mermaid
flowchart LR
    End[Chat ends<br/>button · 30 min idle · lead returns after 6 h] --> An[Analyzer]
    An -->|summary, disposition,<br/>objections, next action| Conv[(conversations)]
    An -->|needs a nudge| F1[Follow-up 1<br/>+24 h after last message]
    F1 -->|no reply| F2[Follow-up 2<br/>+72 h]
    F2 -->|no reply| F3[Follow-up 3<br/>+7 days]
    F3 -->|no reply 72 h| Lost[Lead lost: no response]
    Reply[Lead replies] -.cancels.-> F1 & F2 & F3
    Stop[Opt-out / converted / not interested] -.cancels.-> F1 & F2 & F3
    F2 -->|score ≥ 70| Esc[Human queue]
```

Every send goes through `channels.send()`, which checks opt-out and consent and writes the outbox, including blocked attempts. Email is delivered only to `TEST_INBOX`; other channels are simulated.

## Data model

| Table | Holds |
|---|---|
| `leads` | Contact, segment, source, status, score, profile slots, consent channels, opt-out time |
| `conversations` | Channel, times, summary, disposition, intent, sentiment, objections, products discussed, next action |
| `messages` | Every customer message, reply, tool call (name, arguments, result) and guardrail note |
| `followups` | Due time, channel, attempt, status, context used |
| `outbox` | Every outbound message and whether it was simulated, delivered or blocked |
| `escalations` | Human handoff queue |
| `trials`, `payments` | Bookings with an outcome (`booked` → `attended` / `no_show` / `cancelled`, recorded by hand) and simulated payment links (paid = converted) |
| `products` | Synced from `products.yaml`, with each row's discount limit |
| `kb_chunks` | Knowledge-base sections and embeddings (pgvector on Postgres) |
| `llm_calls` | Every model call: purpose, model, tokens, latency, cost, success, error |
| `reports` | Daily reports (markdown, HTML, metrics) |
| `eval_runs`, `review_items` | Eval results; review queue for the improvement loop |
| `app_state` | Demo clock offset |

## Deployment

One Docker image runs either the API or the dashboard (`APP_ROLE`), both pointing at the same Postgres with pgvector (Railway's Postgres or Neon's free tier). The services run on Railway's free plan, either created by hand from `railway.json` / `railway.dashboard.json` (README → Deploy) or by `scripts/deploy_railway.py` from the **Deploy to Railway** workflow (`render.yaml` and `scripts/deploy.py` do the same on Render, which needs a card on file); `DATABASE_URL` and the keys are service variables, never in the repo. Each service knows both public URLs (`PUBLIC_BASE_URL` for payment links, `DASHBOARD_URL` for the chat UI's links; Railway's `RAILWAY_PUBLIC_DOMAIN` fills the first in on the api service). The demo is public unless `DEMO_PASSWORD` is set; `GET /about` tells a visitor what the deployment is and how to evaluate it, and the chat UI shows it on the first visit. The database is seeded once (by the deploy workflow, or by the API on first start against an empty database).

Two things are specific to hosted Postgres and are handled in `app/db.py`: connections are pinged before use because Neon suspends an idle database, and every `String(n)` value is clipped to its column length before a flush, because Postgres rejects over-long values that SQLite silently accepts. The whole test suite runs on Postgres with `TEST_DATABASE_URL` (see README).
