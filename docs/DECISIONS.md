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

### D-09: `create_all` instead of migrations for now
Context: the schema is still changing phase to phase.
Decision: `init_db()` creates tables from `app/models.py`; Alembic is added once the schema settles before deploy.
Trade-off: schema changes during development need a reseed (`python seed.py`).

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
