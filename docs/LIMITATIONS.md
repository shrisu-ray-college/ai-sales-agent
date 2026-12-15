# Limitations

What this system does not do, or does only partly, and what it would take to change that. Written to be read before the demo, not after.

## Scope
- **Channels.** Only web chat is live. WhatsApp and SMS are simulated through the outbox; email goes only to a test inbox. A real channel needs a sender in `app/channels.py` and an inbound webhook.
- **No voice.** Inbound calls are out of scope.
- **Payments are simulated.** The payment link page marks a lead converted; there is no gateway, refund or failed-payment handling.
- **Trial attendance is recorded by hand.** A trainer or the dashboard marks a trial attended or missed (chat UI Demo console, dashboard Lead drill-down, or `POST /trials/{id}/outcome`); nothing is wired to a centre's check-in system, so an unmarked trial stays "booked".
- **The business is illustrative.** Plans, prices, policies (pause, transfer, refund) and centres are a plausible Cult.fit-style catalogue written for this project, not the company's real terms. Changing them is a `products.yaml` or `data/kb` edit plus `/admin/reload`.
- **English and Hinglish only**, and only as far as the model handles it. One Hinglish persona card and a marker-word language check exist; they test that the agent *stays* in Hinglish, not that its Hindi is good.

## Agent
- **Slot extraction is one model call per message.** It can miss or misread facts; the profile is not corrected unless the customer repeats them.
- **Only user and agent text is in the history.** Tool results from earlier turns are not replayed, so the agent must call tools again (prices deliberately so).
- **Phrase rules are lists.** Opt-out, "talk to a human" and medical detection in code use phrase lists in `config.yaml`; unusual wording is left to the model's tool calls.
- **The price check covers rupee amounts, not every fact.** Wrong policies or features are only caught by the judge in evals, not at run time.
- **Results are never promised, but tone is not policed.** Nothing in code stops an over-eager reply; that is what the judge's "unsupported claims" score and the review queue are for.

## Data and scale
- **Migrations are additive only.** Tables and new columns are created from `app/models.py` at startup; a rename, drop or type change on a live database still needs Alembic (or a reset).
- **CSV import is for small files.** Up to 1,000 rows and 1 MB per upload, validated row by row in one request; duplicates are matched on email or phone only, so the same person with a new email is imported twice.
- **The scheduler runs inside the web process.** With several instances, follow-ups would be sent more than once; at scale this becomes a queue (a job table with row locks, or a worker service). Free hosting sleeps when idle (Railway's free plan after a few minutes without traffic, Render after 15), so the scheduler stops until the next request (the README's cron ping covers the evaluation window). Railway's free plan also caps each service at 0.5 GB of memory and $5 of usage a month, enough for a demo that sleeps between visits, not for steady traffic.
- **Lead scoring is rule-based.** No conversion history yet to train on.
- **Generated history is not real.** `seed.py --history` exists so the dashboard is not empty; it is flagged and excluded from cost figures.
- **Postgres is tested, but not under load.** The test suite and the full demo flow (seed with history, every endpoint, the dashboard) run on Postgres 16 + pgvector (`TEST_DATABASE_URL`), and `String(n)` values are clipped to column length before writes. Not tested: many concurrent chats, Neon's cold start under traffic, and the pooled (`-pooler`) endpoint beyond connectivity.
- **The rate limit is per process.** 12 messages per lead and 60 in total per minute, forgotten on restart and multiplied by the number of instances.

## Evaluation
- **Simulated customers are more cooperative than real ones.** Pass rates are an upper bound.
- **The judge is a model.** It is audited by hand from the dashboard, but on a small sample.
- **Results depend on model versions** that change upstream; every run records the model and the prompt version so a drift is at least visible. Providers also retire models: the first fallback (Llama 3.3 70B on Groq) was withdrawn for free keys in August 2026, which the first eval run discovered.
- **The primary model is paid, the fallbacks are free tiers.** Chat, the side jobs and the evals run on DeepSeek from a small prepaid balance (about ₹2 per conversation at peak list prices, a dollar or so per full eval run); when it runs out the chat drops to Groq (100 requests a day) and then Gemini 3.5 Flash-Lite (500), whose per-minute and per-day quotas then shape what a day can do (docs/MODELS.md → Rate limits), and the evals' *replies from the fallback* row says when that happened. Embeddings stay on Google's free tier (1,000 requests a day, with a local hashing fallback). The free tiers chose the models for a week before that, and Google's free capacity answered 503 for most of an evening; a paid key on any of the three providers removes the quota problem for that provider. Cost figures use list prices, so for DeepSeek they are what was paid and for the free tiers what the traffic would cost.
- **The unit economics are an estimate until real conversations exist.** `docs/UNIT_ECONOMICS.md` carries a token-based estimate and a measured block; only the measured block uses real `llm_calls` rows.

## Privacy and compliance
- **Consent and opt-out are enforced, but there is no data-retention policy, export or delete-my-data flow** (needed under India's DPDP Act).
- **PII scrubbing covers card, Aadhaar and PAN numbers only.** Names, phones and emails of leads are stored and sent to the model provider.
- **Free-tier prompts may be used by the provider.** Google states that free-tier content is used to improve its products; this project only ever sends synthetic leads and conversations, and a real deployment would use the paid tier (or a provider with a no-training contract) before any customer data is involved.
- **The demo is public and its controls are open.** So that anyone can evaluate it, the deployed demo has no password: every visitor can chat, reset the data, move the clock and toggle the failure injection, and shares the model quotas (the rate limit and the paid last-resort fallback keep it answering). The data is synthetic, so nothing is at risk but the demo state; `DEMO_PASSWORD` locks every page, and it is a single shared secret, not user accounts or roles. A real deployment needs authentication, roles for the admin endpoints and a separate home for the demo controls.
