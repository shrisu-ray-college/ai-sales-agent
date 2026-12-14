# Known limitations

## Scope
- **Channels.** Only web chat is live. WhatsApp and SMS are simulated through the outbox; email goes only to a test inbox. A real channel needs a sender in `app/channels.py` and an inbound webhook.
- **No voice.** Inbound calls are out of scope.
- **Payments are simulated.** The payment link page marks a lead converted; there is no gateway, refund or failed-payment handling.
- **Trials have no attendance.** A booked trial is never marked attended or missed, so follow-ups after a trial don't change based on whether the lead turned up.
- **English and Hinglish only**, and only as far as the model handles it. One Hinglish persona card and a marker-word language check exist; they test that the agent *stays* in Hinglish, not that its Hindi is good.

## Agent
- **Slot extraction is one model call per message.** It can miss or misread facts; the profile is not corrected unless the customer repeats them.
- **Only user and agent text is in the history.** Tool results from earlier turns are not replayed, so the agent must call tools again (prices deliberately so).
- **Phrase rules are lists.** Opt-out, "talk to a human" and medical detection in code use phrase lists in `config.yaml`; unusual wording is left to the model's tool calls.
- **The price check covers rupee amounts, not every fact.** Wrong policies or features are only caught by the judge in evals, not at run time.

## Data and scale
- **Migrations are additive only.** Tables and new columns are created from `app/models.py` at startup; a rename, drop or type change on a live database still needs Alembic (or a reset).
- **CSV import is for small files.** Up to 1,000 rows and 1 MB per upload, validated row by row in one request; duplicates are matched on email or phone only, so the same person with a new email is imported twice.
- **The scheduler runs inside the web process.** With several instances, follow-ups would be sent more than once; at scale this becomes a queue (e.g. a job table with row locks, or a worker service). Free hosting sleeps when idle, so the scheduler stops until the next request.
- **Lead scoring is rule-based.** No conversion history yet to train on.
- **Generated history is not real.** `seed.py --history` exists so the dashboard is not empty; it is flagged and excluded from cost figures.
- **Postgres is tested, but not under load.** The test suite and the full demo flow (seed with history, every endpoint, the dashboard) run on Postgres 16 + pgvector (`TEST_DATABASE_URL`), and `String(n)` values are clipped to column length before writes. What is not tested: many concurrent chats, Neon's cold start under traffic, and the pooled (`-pooler`) endpoint, which is handled by turning off prepared statements but has only been checked for connectivity.

## Evaluation
- **Simulated customers are more cooperative than real ones.** Pass rates are an upper bound.
- **The judge is a model.** It is audited by hand from the dashboard, but a small audit sample.
- **Results depend on model versions** that change upstream.

## Privacy and compliance
- **Consent and opt-out are enforced, but there is no data-retention policy, export or delete-my-data flow** (needed under India's DPDP Act).
- **PII scrubbing covers card, Aadhaar and PAN numbers only.** Names, phones and emails of leads are stored and sent to the model provider.
- **The demo password is a single shared secret**, not user accounts or roles. The `/chat` rate limit (12 per lead, 60 in total per minute) caps the damage of a leaked password but is per process and resets on restart.
