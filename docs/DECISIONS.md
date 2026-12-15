# Decision log

One entry per decision that shaped the system: the situation, the options I had, what I chose, and what it costs. Entries are in the order the decisions were made; later entries sometimes revise earlier ones and say so.

### D-01: Plain SDK tool calling, no agent framework
Situation: the agent has to be explainable turn by turn and changeable live, in a five-day build.
Options: LangChain agents, LangGraph, or the model provider's SDK with tool calling and my own loop.
Decision: the plain SDK. The loop in `app/agent.py` is about a hundred lines and every step (rule check, slot extraction, model call, tool call, price check) is visible in the trace.
Cost: more boilerplate than a framework, and a second provider needs its own adapter.

### D-02: Prices come from tools, never from documents or the prompt
Situation: a wrong price is the most expensive mistake a sales agent can make, and retrieval cannot guarantee the right chunk.
Options: put prices in knowledge-base documents; put them in the prompt; read them from the products table through a tool.
Decision: `get_pricing` and `get_product` are the only sources. Knowledge-base files contain no prices (a test enforces this). After every reply, code checks that each ₹ amount came from a tool in that turn; if not, the reply is regenerated once, then replaced by a holding line and escalated.
Cost: one extra tool call per pricing question, and the occasional regenerated reply.

### D-03: Business rules live in config and code, not in the prompt
Situation: discount limits, opt-out and escalation must hold even when the model ignores instructions.
Decision: rules are in `config.yaml` and enforced by the tools in Python. The prompt describes them for tone; the code guarantees them. A payment link above the allowed discount is impossible, not merely discouraged.
Cost: two places to read when changing a rule (prompt for wording, config for the limit).

### D-04: The fallback model is on a different provider
Situation: a provider outage should not take the sales channel down with it.
Decision: primary on one provider, fallback on another (since D-35: Gemini 3.8 Flash on Google AI Studio, GPT-OSS 120B on Groq; before: GPT-4o-mini and Llama 3.3 70B). The router retries the primary, waits out a short rate limit, then switches; every attempt is logged.
Cost: two API keys, and tool-calling behaviour that differs slightly between the two, which the eval benchmark measures.

### D-05: Rule-based lead score first, ML later
Situation: there is no conversion history to train on.
Decision: a transparent 0–100 score from profile slots and engagement, in `app/scoring.py`.
Cost: less accurate than a trained model; replaced once real outcomes accumulate.

### D-06: Web chat and email first; WhatsApp, SMS and voice deferred
Situation: limited time; every channel shares the same message and consent logic.
Decision: web chat is live, email goes to a test inbox, WhatsApp and SMS are simulated through the outbox. A new channel is one sender function with the same signature.
Cost: the demo cannot show a real WhatsApp message.

### D-07: Evals combine a judge model with hard checks
Situation: a judge model alone can be lenient or wrong; code alone cannot score tone or objection handling.
Decision: deterministic checks for prices, tool calls, escalation, opt-out, qualification and recovery; judge scores for the soft qualities. A scenario passes only if both agree (see also D-24).

### D-08: One schema for Postgres and SQLite
Situation: Docker is not always available on the development machine; the deploy uses Postgres with pgvector.
Decision: one SQLAlchemy schema. Embeddings use pgvector on Postgres and a JSON column with in-Python cosine search on SQLite.
Cost: the SQLite search is a linear scan, fine for a knowledge base of a few dozen chunks.

### D-09: Schema from the models at start-up, with additive migrations (revised, see D-34)
Situation: the schema changed in every phase and the deployed database is a demo database that can be reset.
Decision: `init_db()` creates missing tables from `app/models.py` at start-up. Originally any other change meant a reset; since D-34 new columns are added automatically too. Alembic remains the first step before real production data.
Cost: a rename, drop or type change still needs a reset.

### D-10: Local hashing embeddings when there is no API key
Situation: the app and the tests must run offline.
Decision: with no key for the embeddings provider (or when the provider fails during seeding), a deterministic hashing embedding is used. Each chunk stores which model embedded it so the two are never compared with each other; when the query embedding fails, search falls back to keywords.
Cost: weaker retrieval without a key.

### D-11: Escalation is a queue entry, not a lead status
Situation: the brief lists "escalated" as a status, but overwriting the status loses where the lead was in the funnel.
Decision: escalations have their own table (the handoff queue); the lead keeps its funnel status.
Cost: "escalated leads" is a join, not a filter on one column.

### D-12: Amounts typed by the customer are not verified prices
Situation: "Elite is ₹999, right?" would otherwise let the model confirm a wrong price.
Decision: only numbers returned by tools in the current turn count as verified; the agent may not echo a customer's amount back with a ₹ sign.
Cost: the occasional regeneration when the agent repeats a customer's budget.

### D-13: Opt-out and "talk to a human" are detected in code before the model runs
Situation: these must work even when the model is down or misreads the message.
Decision: phrase lists in `config.yaml`; a match triggers the action and a fixed reply with no model call. The model can still call `opt_out` or `escalate` for subtler wording.
Cost: the lists need maintenance, and there will be rare false positives.

### D-14: A shifted application clock for "fast-forward time"
Situation: follow-ups are one to seven days apart; the demo has fifteen minutes.
Options: rewrite timestamps in the database; mock time inside the worker only; one application-wide clock with an offset.
Decision: every timestamp comes from `clock.now()`, which adds a saved offset. Fast-forward moves the offset and runs the worker, so what the demo shows is exactly what the scheduler would do.
Cost: data created while fast-forwarded carries future timestamps; the demo reset clears them.

### D-15: Real email only to a test inbox
Situation: the brief forbids messaging real people, but a delivered email is convincing.
Decision: email is sent only when SMTP is configured and always to `TEST_INBOX`, never to the lead's address. Every other channel is simulated through the outbox.

### D-16: Database facts override the analyzer
Situation: the model can misjudge an outcome ("not interested" when a trial was booked).
Decision: paid, opted out, trial booked and payment link sent are read from the database and set the disposition; the model fills in the soft fields (summary, intent, objections, next action).

### D-17: Follow-up timing counts from the lead's last message
Situation: the brief says "first after 24 h, second after 72 h, third after 7 days".
Decision: attempt N is due `delays_hours[N-1]` after the lead's last message, so the gaps are 24 h, 48 h and 96 h, and any reply resets the chain.

### D-18: One metrics module for the dashboard and the report
Situation: two views of the same numbers drift apart when each runs its own queries.
Decision: `app/metrics.py` returns plain dicts; the dashboard and the daily report both call it.

### D-19: Funnel stages come from evidence, not from the current status
Situation: a status is the lead's latest state; a lead that booked a trial and was later marked lost would vanish from the trial stage.
Decision: a stage counts as reached if there is evidence for it (customer messages, payment link, trial, paid payment).
Cost: the funnel is not a strict subset chain; a lead can pay without having booked a trial.

### D-20: The report's numbers are checked like the agent's prices
Situation: a sales manager acts on the report; an invented percentage is worse than none.
Decision: every percentage and ₹ amount in the model's narrative must appear in the computed metrics. One rewrite is allowed, then a rule-based narrative takes over. All tables are generated in code.

### D-21: Generated history is flagged and has no model-call rows
Situation: an empty dashboard demos badly, but fake cost data would corrupt the unit economics.
Decision: `seed.py --history` creates funnel data only, flagged `_history`, and the dashboard shows the count. `llm_calls` only ever holds real calls.

### D-22: The dashboard reads the database directly
Situation: Streamlit could call the API or read the database.
Decision: direct reads through `app/metrics.py`, no extra API layer. Actions that change state inside the API process (clock, failure toggle) stay in the chat UI; the dashboard resolves escalations, imports leads and generates reports.

### D-23: Evals run the real agent against a fresh database
Situation: evals must test what ships and must not pollute demo data.
Decision: the runner calls the same `agent.handle_message` with the same prompt, tools and guardrails, against a new SQLite database per run. Only the results go to the main database.

### D-24: A scenario passes on hard checks AND the judge
Situation: see D-07.
Decision: prices, tool use, escalation, opt-out, qualification, language and failure recovery are checked in code; the judge covers objection handling, unsupported claims and customer experience; both must pass. Humans audit judge scores from the dashboard.

### D-25: Fixed simulator and a stronger judge
Situation: comparing models or prompt versions needs everything else held constant.
Decision: the simulated customer (Gemini 3.5 Flash-Lite) and the judge (Gemini 4 Hydrogen) do not change with the model under test, and the judge is stronger than, and different from, either agent candidate.
Cost: the judge is the most expensive call in a run, so runs are on demand rather than on every commit.

### D-26: One review queue for eval failures and real conversations
Situation: the improvement loop needs one place where problems are labelled and followed to a fix.
Decision: `review_items` holds failed eval cases, weak real conversations (rules in the analyzer plus `evals.review_real`) and judge audits; the dashboard labels them by cause.

### D-27: A shared demo password on every route
Situation: a public URL lets anyone call `/chat` (spending model credits) or `/admin/reset`.
Decision: `DEMO_PASSWORD` turns on HTTP Basic auth for the API (except `/health`) and a password gate on the dashboard. D-33 adds a rate limit behind it.
Cost: one shared secret and no roles; enough for a demo, not for production.

### D-28: One image, two roles, one blueprint, external database
Situation: the API and dashboard share all code and one database; free hosting is enough for the demo.
Decision: one Docker image; `APP_ROLE` picks uvicorn or Streamlit. The host is whichever free Docker platform the account can use without a payment card: Railway's free plan today (`scripts/deploy_railway.py`), Render via `render.yaml` / `scripts/deploy.py` when a card is on file. The database is a free Neon Postgres in the same region, entered as `DATABASE_URL`. An empty database is seeded once, by the deploy workflow or by the API on first start.
Cost: free instances sleep, which pauses the in-process scheduler; a free cron ping keeps them awake during the evaluation window (README → Deploy).

### D-29: Tool schemas are built from the catalogue
Situation: "add a new product" is a likely live request; a hard-coded plan list in the tool schemas would need a code change.
Decision: plan ids and durations in the tool schemas and the analyzer come from `products.yaml`; `/admin/reload` re-reads it and re-embeds the knowledge base.

### D-30: Over-long strings are clipped at the session, not rejected
Situation: the first run on Postgres showed that `VARCHAR(n)` is enforced there and ignored by SQLite. The model writes free text into some of those columns (trial slot, follow-up subject, tool name), so one verbose reply would turn a chat turn into a 500 only in production.
Options: widen every column to `Text`; validate in every tool; clip generically before a flush.
Decision: a `before_flush` listener in `app/db.py` clips every `String(n)` value to `n`. Human input (`POST /leads`, CSV import) is validated with real errors instead, because silently shortening a customer's name is wrong; clipping is only the safety net for model-written text.
Cost: a very long tool argument is stored truncated rather than failing loudly; the trace still shows the full argument.

### D-31: CSV import is row by row with a report, not all or nothing
Situation: the brief's demo journey starts with "import lead CSV", and an operator's file usually has a few bad lines.
Options: reject the whole file on the first bad row; import what is valid and report the rest.
Decision: valid rows are imported; rejected rows (with line number and reason) and duplicates (matched on email or phone, against the database and within the file) come back in the response, so the operator fixes only those lines. Consent is explicit per channel, and a consent flag without the matching contact detail is an error, not a guess.
Cost: a partially imported file needs its report read. Re-uploading the same file is safe because duplicates are skipped.

### D-32: The prompt version is a hash of the prompt text, not a hand-maintained number
Situation: a before/after eval comparison is meaningless unless each side records which prompt it ran.
Decision: every chat call and every eval run stores `p-` plus the first eight hex characters of a SHA-1 of the system-prompt template. A manual version string would be forgotten on exactly the small edits that matter most; a hash cannot be.
Cost: the id says nothing about *what* changed, so the run label (`--label after-price-fix`) and git history carry the meaning. Slot extraction and analyzer prompts are not tagged.

### D-33: An in-memory sliding-window rate limit, not a gateway
Situation: a public demo URL with a shared password needs a ceiling on model spend.
Decision: `/chat` allows 12 messages per lead and 60 in total per minute (`config.yaml` → `rate_limit`), tracked in process memory, answered with 429 and `Retry-After`. No extra service.
Cost: the limits are per process, so a scaled-out deployment multiplies them, and a restart forgets them; both are fine for one instance of the API. Redis or the platform's rate limiting is the upgrade path.

### D-34: Additive column migration at start-up instead of Alembic
Situation: adding `prompt_version` broke an already-seeded Postgres database, which is exactly what a redeploy against Neon would do.
Decision: after `create_all`, `init_db()` adds any column the models have and the database lacks (nullable, no default). That covers the one schema change this project actually makes, a new column, without a migration tool.
Cost: renames, drops and type changes are out of scope; they need `python seed.py` (reset) or Alembic.

### D-35: Every model on a no-card free tier, providers declared in config
Situation: the first full eval run (15 Dec 2026) failed on both providers at once: the OpenAI account had no credits (and a top-up needs a card this project does not have), and Groq had retired `llama-3.3-70b-versatile` for free keys in August.
Decision: the router takes any OpenAI-compatible endpoint from `config.yaml` → `llm.providers` (base URL + key variable). Primary moves to Gemini 3.8 Flash (Google AI Studio), fallback to GPT-OSS 120B on Groq, embeddings to `gemini-embedding-001`, simulator and judge to Gemini 3.5 Flash-Lite and Gemini 4 Hydrogen; all have free tiers with no payment method and the two agent models stay on different providers. A 429 with a short `Retry-After` is waited out before the fallback is used; a daily-quota 429 switches at once. Prices in config stay the paid list prices.
Cost: free tiers are rate-limited, so a full eval run is slow and the fallback benchmark may need `--quick`; the judge shares a vendor with the primary (self-preference risk, mitigated by the hard checks and the human audit); free-tier prompts may be used by Google to improve its products, acceptable only because every lead here is synthetic.

### D-36: Structured side jobs on the lite model, one eval run per day's quota
Situation: the second and third eval runs of 15 Dec 2026 produced nothing. Every customer message costs two calls on the chat model (the reply and the slot extraction), the judge was reviewing all 54 seeded conversations on top of the scenarios, and the fallback benchmark alone needs about 200 requests and 600K tokens while Groq's free tier allows 100 requests and 200K tokens a day. Both providers answered 429 for the rest of the day, the router moved the remaining calls to the other, equally exhausted, provider, and the publish step's refusal was hidden behind `tee`.
Decision: `config.yaml` → `llm.by_purpose` sends slot extraction and the end-of-chat analysis to Gemini 3.5 Flash-Lite (JSON-only calls, no tools; cheaper, faster, its own quota), halving the chat model's requests per conversation. `scripts/finish.sh` runs the fallback benchmark on three personas (`FALLBACK_ONLY=all` for every one) and the judge on at most ten real conversations. Every run reports failed calls and the share of replies that came from the fallback, lists its most frequent provider errors, and on GitHub Actions writes them to the annotations; the workflow fails when nothing could be published and keeps the raw results as an artifact.
Cost: the fallback benchmark is a three-persona sample unless run over several days; a run that follows another on the same day may still land on the fallback, which the table now says instead of hiding.

### D-37: Models chosen by their free daily quota, read from the 429 bodies
Situation: Google publishes no free-tier limits; the first runs on Gemini 3.8 Flash and Gemini 4 Hydrogen returned `Generate content requests per day limit exceeded on Free Tier … limit: 20` for both, i.e. two conversations a day. Flash-Lite allows 500 a day and Gemma 4 (free only on the Gemini API, with function calling, system instructions and JSON output) 14,400.
Decision: chat on `gemini-3.5-flash-lite`; slot extraction and analysis on `gemma-4-26b-a4b-it`; eval simulator `gemma-4-26b-a4b-it`, eval judge `gemma-4-31b-it` with thinking on; fallback stays `openai/gpt-oss-120b` on Groq (different provider). `parse_json` tolerates fenced or prefixed JSON because Gemma's JSON mode enforces no schema. Gemma 4 31B is also benchmarked as a chat candidate (`CANDIDATE=gemini:gemma-4-31b-it`), since its quota would suit a free deployment better if its tool calling holds up; `evals.run --model provider:model[:effort]` lets a candidate set its own reasoning effort (Gemma takes none).
Cost: a lighter chat model than the one a paying deployment would run (`config.yaml` → `llm.primary` is the one-line change back); the judge shares a vendor with the primary and a family with one candidate, so the hard checks and the human audit carry those comparisons; Gemma 4 has no paid tier on Google, so its at-scale price in `pricing_per_million` is a hosted-elsewhere price.

### D-38: Chat, side jobs and the eval simulator and judge on DeepSeek, the free tiers as fallback
Situation: the evaluation runs of 15 Dec 2026 kept failing on the free tiers (503 overloads on Gemini and Gemma, Groq's 100 requests a day used up), so no baseline could be published and the live chat depended on the same overloaded models. A prepaid DeepSeek balance was available.
Decision: `config.yaml` makes `deepseek-flash` the primary, the slot and analysis model and the eval simulator, and `deepseek-v4-pro` the eval judge (the names its model list returns; the older `deepseek-chat` and `deepseek-reasoner` still answered but are aliases); the fallback stays on Groq, a different provider. DeepSeek has no embeddings, so those stay on Gemini (or the offline fallback). `scripts/probe_provider.py`, run by the Probe models workflow with the repository secrets, checked every configured model (all passed, JSON mode three times each) for a plain reply, JSON mode and a tool-call round trip before a run depends on it. The prices in `pricing_per_million` are placeholders and must be read from DeepSeek's price list before the unit economics are quoted.
Cost: a paid dependency (a small, prepaid balance; the chat stops when it runs out, which the fallback then covers); prompts leave for a third provider, acceptable only because every lead here is synthetic; the judge and the agent now share a vendor, so the hard checks and the human audit carry the independence.

### D-39: An ordered fallback chain, with Gemini 3.5 Flash-Lite as the second fallback; thinking off for chat
Situation: with DeepSeek as the primary (D-38) the only fallback was Groq's 100 requests a day, and the previous primary, Gemini 3.5 Flash-Lite (free, 500 requests a day, a third provider), had nowhere to go. DeepSeek also thinks by default (effort high), and its thinking mode with tools returns 400 unless every earlier turn's `reasoning_content` is replayed, which the agent's history (text only, from the database) cannot do; the probe's single round trip did not hit this, a real conversation would.
Decision: `llm.fallback` became `llm.fallbacks`, an ordered chain tried after the primary's retries: Groq `openai/gpt-oss-120b`, then Gemini `gemini-3.5-flash-lite`. The router skips a fallback whose key is missing; `/health` lists the chain; the evals route a candidate to the primary and then the rest of the chain, and `failure_recovery` accepts any model other than the one under test. Chat, the JSON side jobs and the eval simulator run on `deepseek-flash` with `extra_body: {thinking: {type: disabled}}` (fast, cheaper, no replay requirement); the judge keeps thinking on (`deepseek-v4-pro`, effort high; no tools, so nothing to replay). `pricing_per_million` carries DeepSeek's listed peak prices ($0.30 / $1.20 Flash, $1.32 / $3.96 Pro per 1M tokens, 15 Dec 2026; off-peak is half) in place of the placeholders.
Cost: three providers to hold keys for; a conversation that lands on Gemini is free but quota-bound; without thinking the chat model reasons less about an awkward turn, which the tools and guardrails cover and the evals measure; the fallback benchmark still measures the first fallback.

### D-40: A public demo with an About panel, deployable from the Railway dashboard
Situation: the deliverable is a live application that evaluators open on their own; the first deployment was behind a generated password that had to be handed over, the payment links it produced pointed at `localhost` (nothing set `PUBLIC_BASE_URL` on Railway), and a visitor landing on the chat UI had no way to know what it was or what to try. The deployment also depended on the GitHub Actions workflow and a Neon account.
Decision: no password by default (`DEMO_PASSWORD` still locks every page); the API's public URL comes from Railway's own `RAILWAY_PUBLIC_DOMAIN` when nothing is set, and the deploy script sets both URLs on both services; `GET /about` (open, like `/health`) describes the deployment, the seven mandatory scenarios with a line to type for each, and the links, and the chat UI shows it as a panel on the first visit, the dashboard as a tab, the README as a section with the deliverables map. `railway.json` and `railway.dashboard.json` carry the build and health-check settings, so the project also deploys from the Railway dashboard with Railway's Postgres (its image includes pgvector) in five steps.
Cost: the demo controls (reset, clock, failure injection) are open to every visitor and the free quotas are shared; synthetic data makes that acceptable for an evaluation, not for a product (LIMITATIONS.md). Two config files instead of one because Streamlit and FastAPI answer different health-check paths.

