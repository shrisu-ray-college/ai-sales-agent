# Known limitations

## Scope
- **Channels.** Only web chat is live. WhatsApp and SMS are simulated through the outbox; email goes only to a test inbox. A real channel needs a sender in `app/channels.py` and an inbound webhook.
- **No voice.** Inbound calls are out of scope.
- **Payments are simulated.** The payment link page marks a lead converted; there is no gateway, refund or failed-payment handling.
- **Trials have no attendance.** A booked trial is never marked attended or missed, so follow-ups after a trial don't change based on whether the lead turned up.
- **English and Hinglish only**, and only as far as the model handles it; there is no language eval set.

## Agent
- **Slot extraction is one model call per message.** It can miss or misread facts; the profile is not corrected unless the customer repeats them.
- **Only user and agent text is in the history.** Tool results from earlier turns are not replayed, so the agent must call tools again (prices deliberately so).
- **Phrase rules are lists.** Opt-out, "talk to a human" and medical detection in code use phrase lists in `config.yaml`; unusual wording is left to the model's tool calls.
- **The price check covers rupee amounts, not every fact.** Wrong policies or features are only caught by the judge in evals, not at run time.

## Data and scale
- **No migrations.** Tables are created from `app/models.py` at startup. A schema change on a live database needs Alembic (or a reset).
- **The scheduler runs inside the web process.** With several instances, follow-ups would be sent more than once; at scale this becomes a queue (e.g. a job table with row locks, or a worker service). Free hosting sleeps when idle, so the scheduler stops until the next request.
- **Lead scoring is rule-based.** No conversion history yet to train on.
- **Generated history is not real.** `seed.py --history` exists so the dashboard is not empty; it is flagged and excluded from cost figures.
- **Only checked on SQLite locally.** The Postgres path (pgvector search, psycopg) is compiled and checked but has only run for real on the deployed database.

## Evaluation
- **Simulated customers are more cooperative than real ones.** Pass rates are an upper bound.
- **The judge is a model.** It is audited by hand from the dashboard, but a small audit sample.
- **Results depend on model versions** that change upstream.

## Privacy and compliance
- **Consent and opt-out are enforced, but there is no data-retention policy, export or delete-my-data flow** (needed under India's DPDP Act).
- **PII scrubbing covers card, Aadhaar and PAN numbers only.** Names, phones and emails of leads are stored and sent to the model provider.
- **The demo password is a single shared secret**, not user accounts or roles.
