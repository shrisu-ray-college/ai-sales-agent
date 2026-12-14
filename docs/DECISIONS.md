# Decision log

One entry per real decision. Context, options, decision, trade-off.

### D-01: Plain SDK tool calling instead of an agent framework
Context: the agent must be explainable and easy to change live within a 5-day build.
Options: LangChain agents, LangGraph, plain SDK calls with tool calling.
Decision: plain SDK.
Trade-off: more boilerplate, but every step is visible and debuggable.

### D-02: Prices via tools, not RAG
Context: a wrong price is the most damaging mistake a sales agent can make.
Options: put prices in KB documents and retrieve them; read them from the DB through a tool.
Decision: prices only from `get_pricing` / `get_product` reading the products table. KB files contain no prices (a test enforces this). A post-generation checker rejects any ₹ amount not returned by a tool in the same turn.
Trade-off: an extra tool call per pricing question.

### D-03: Business rules in config, not prompts
Context: discount limits, opt-out and escalation must hold even if the model ignores instructions.
Decision: rules live in `config.yaml` and are enforced in Python by the tools. The prompt describes them; the code guarantees them.
Trade-off: two places to read (prompt for tone, config for limits).

### D-04: Fallback model on a different provider
Context: a provider outage should not stop the sales channel.
Decision: primary on OpenAI, fallback on Groq (Llama 3.3 70B).
Trade-off: two API keys and slightly different tool-calling behaviour to test.

### D-05: Rule-based lead score before ML
Context: no historical conversion data.
Decision: transparent 0–100 rule score from profile slots and engagement.
Trade-off: less accurate than a trained model; replaced once outcomes accumulate.

### D-06: Web chat and email first; voice and WhatsApp deferred
Context: limited time; channels share one interface.
Decision: web chat plus simulated outbox and email. New channels add a sender with the same interface.

### D-07: LLM-as-judge evals with hard checks alongside
Context: a judge model can be wrong or lenient.
Decision: judge scores for soft qualities; deterministic checks for prices, tool calls and opt-out.

### D-08: Code runs on Postgres and SQLite
Context: Docker is not always available on the dev machine; the deploy uses Postgres + pgvector.
Decision: one SQLAlchemy schema; embeddings use pgvector on Postgres and a JSON column with in-Python cosine search on SQLite.
Trade-off: SQLite search is a linear scan, fine for a KB of tens of chunks.

### D-09: `create_all` instead of migrations
Context: the schema changed every phase; the deployed database is a demo database that can be reset.
Decision: `init_db()` creates missing tables from `app/models.py` at startup; schema changes go with a reset (`python seed.py` or the Reset demo button). Alembic is the first step before any real production data (see LIMITATIONS.md).
Trade-off: a column change on a live database needs a reset.

### D-10: Local hashing embeddings when no API key
Context: the app and tests should run offline.
Decision: if `OPENAI_API_KEY` is empty, a deterministic hashing embedding is used; chunks store which model embedded them so the two are never mixed.
Trade-off: weaker retrieval quality without a key.

### D-11: Escalation does not change the lead's funnel status
Context: the brief lists "escalated" as a status, but overwriting the status loses where the lead was in the funnel.
Decision: escalations live in their own table (the handoff queue); the lead keeps its funnel status.
Trade-off: "escalated leads" is a join, not a status filter.

### D-12: Amounts the customer types are not treated as verified prices
Context: "Elite is ₹999, right?" would otherwise let the model confirm a wrong price.
Decision: only numbers returned by tools in the current turn count as verified. The agent may not echo a customer's amount back with a ₹ sign.
Trade-off: occasional regeneration when the agent repeats a customer's budget.

### D-13: Opt-out and "talk to a human" are detected in code before the model runs
Context: these must work even if the model is down or misreads the message.
Decision: phrase lists in `config.yaml`; a match triggers the action and a fixed reply without a model call. The model can still call `opt_out` / `escalate` for subtler phrasing.
Trade-off: phrase lists need maintenance; rare false positives.

### D-14: A shifted app clock for "fast-forward time"
Context: follow-ups are 1 to 7 days apart; the demo has 15 minutes.
Options: rewrite timestamps in the database; mock time in the worker only; one app-wide clock with an offset.
Decision: every timestamp comes from `clock.now()`, which adds a saved offset. Fast-forward moves the offset and runs the worker.
Trade-off: data created while fast-forwarded carries future timestamps; the demo reset clears them.

### D-15: Real email only to a test inbox
Context: the brief forbids messaging real people, but showing a delivered email is convincing.
Decision: email is delivered only when SMTP is configured, and the recipient is always `TEST_INBOX`, never the lead's address. Every other channel is simulated through the outbox.

### D-16: Database facts override the analyzer
Context: the model can misjudge an outcome ("not interested" when a trial was booked).
Decision: paid, opted out, trial booked and payment link sent are read from the database and set the disposition; the model fills in the soft fields (summary, intent, objections, next action).

### D-17: Follow-up timing counts from the lead's last message
Context: "1st after 24h, 2nd after 72h, 3rd after 7 days".
Decision: attempt N is due delays_hours[N-1] after the lead's last message, so the gaps between attempts are 24h, 48h and 96h. A reply resets the chain.

### D-18: One metrics module for the dashboard and the report
Context: two views of the same numbers drift apart if each runs its own queries.
Decision: `app/metrics.py` returns plain dicts; the dashboard and the report both call it.

### D-19: Funnel stages from evidence, not current status
Context: a lead's status is its *latest* state. A lead that booked a trial and was later marked lost would vanish from the trial stage.
Decision: a stage counts as reached if there is evidence for it (customer messages, payment link, trial, paid payment).
Trade-off: the funnel is not a strict subset chain (a lead can pay without booking a trial).

### D-20: The report's numbers are checked like the agent's prices
Context: a sales manager acts on the report; an invented percentage is worse than none.
Decision: every percentage and ₹ amount in the model's narrative must appear in the computed metrics. One rewrite, then a rule-based narrative. All tables are generated in code.

### D-21: Generated history is flagged and has no model-call rows
Context: an empty dashboard demos badly, but fake cost data would corrupt the unit economics.
Decision: `seed.py --history` creates funnel data only, flagged `_history`, and the dashboard shows the count. `llm_calls` only ever holds real calls.

### D-22: The dashboard reads the database directly
Context: Streamlit could call the API or read the DB.
Decision: direct reads through `app/metrics.py`, no extra API layer. Actions that change shared state in the API process (clock, failure toggle) stay in the chat UI; the dashboard only resolves escalations and generates reports.

### D-23: Evals run the real agent against a fresh database
Context: evals must test what ships, and must not pollute demo data.
Decision: the runner calls the same `agent.handle_message` with the same prompt, tools and guardrails, against a new SQLite database per run. Only results go to the main database.

### D-24: A scenario passes on hard checks AND the judge
Context: a judge alone can be lenient or wrong; hard checks alone miss tone and objection handling.
Decision: prices, tool use, escalation, opt-out and failure recovery are checked in code; the judge covers soft qualities, and both must pass. Humans audit judge scores from the dashboard.

### D-25: Fixed simulator and a stronger judge
Context: comparing models or prompt versions needs everything else held constant.
Decision: the simulated customer (GPT-4o-mini) and judge (GPT-4o) do not change with the model under test. The judge is stronger than the agent model.
Trade-off: the judge is the most expensive call in a run; runs are on demand, not on every commit.

### D-26: One review queue for eval failures and real conversations
Context: the improvement loop needs one place where problems are labelled and tracked to a fix.
Decision: `review_items` holds failed eval cases, weak real conversations (rules in the analyzer, plus `evals.review_real`) and judge audits; the dashboard labels them by cause.

### D-27: A shared demo password on every route
Context: a public URL lets anyone call `/chat` (spending API credits) or `/admin/reset`.
Decision: `DEMO_PASSWORD` turns on HTTP Basic auth for the API (except `/health`) and a password gate on the dashboard.
Trade-off: one shared secret, no roles; enough for a demo, not for production.

### D-28: One image, two roles, one blueprint
Context: the API and dashboard share all code and the database.
Decision: one Docker image; `APP_ROLE` picks uvicorn or Streamlit. `render.yaml` defines both services and Postgres, so a deploy is one blueprint. An empty database is seeded on first start.
Trade-off: free instances sleep, pausing the in-process scheduler (documented, with workarounds).

### D-29: Tool schemas built from the catalogue
Context: "add a new product" is a likely live request; a hard-coded plan list in the tool schemas would need a code change.
Decision: plan ids and durations in the tool schemas and the analyzer come from `products.yaml`; `/admin/reload` re-reads it and re-embeds the knowledge base.

### D-30: Over-long strings are clipped at the session, not rejected
Context: the first run on Postgres showed that `VARCHAR(n)` is enforced there and ignored by SQLite. The model writes free text into some of those columns (trial slot, follow-up subject, tool name), so one verbose reply would turn a chat turn into a 500 only in production.
Options: widen every column to `Text`; validate in every tool; clip generically before a flush.
Decision: a `before_flush` listener in `app/db.py` clips every `String(n)` value to `n`. Human input (`POST /leads`, CSV import) is validated with real errors instead, because silently shortening a customer's name is wrong; clipping is only the safety net for model-written text.
Trade-off: a very long tool argument is stored truncated rather than failing loudly. The trace still shows the full argument in `tool_args`.

### D-31: CSV import is row-by-row with a report, not all-or-nothing
Context: the brief's demo journey starts with "import lead CSV". An operator's file usually has a few bad lines.
Options: reject the whole file on the first bad row; import what is valid and report the rest.
Decision: valid rows are imported; rejected rows (with line number and reason) and duplicates (matched on email or phone, against the database and within the file) come back in the response, so the operator fixes only those lines. Consent is explicit per channel; a consent flag without the matching contact detail is an error, not a guess.
Trade-off: a partially imported file needs the report to be read. Re-uploading the same file is safe because duplicates are skipped.

## D-32 — Prompt version is a hash of the prompt text, not a hand-maintained number

Every chat call and every eval run stores `p-` + the first 8 hex characters of a SHA-1 of the system-prompt template. A manual version string would be forgotten on exactly the small prompt edits that matter most; a hash cannot be. The trade-off is that the id says nothing about *what* changed, so the eval run label (`--label after-price-fix`) and git history carry the meaning. Slot extraction and analyzer calls have their own prompts and are not tagged.

## D-33 — In-memory sliding-window rate limit, not a gateway

`/chat` allows 12 messages per lead and 60 in total per minute (config.yaml → `rate_limit`), tracked in process memory. A public demo URL with a shared password needs a ceiling on model spend, and this one costs no extra service. The limits are per process, so a scaled-out deployment multiplies them, and a restart forgets them; both are acceptable for one Render instance. Redis or the platform's rate limiting is the upgrade path.

## D-34 — Additive column migration at start-up, instead of Alembic

`init_db()` creates missing tables and then adds any column the models have and the database lacks (nullable, no default). That covers the one schema change this project actually makes — a new column — without a migration tool, so a redeploy against the existing Neon database just works. Renames, drops and type changes are out of scope: they need `python seed.py` (reset) or Alembic, which stays on the list of things to add if the schema keeps evolving.

