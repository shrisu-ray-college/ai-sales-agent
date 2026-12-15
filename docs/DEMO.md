# Demo runbook

About 15 minutes, on the deployed URL. Open three tabs: chat UI (`/`), dashboard, and this page.

## Before the demo

- [ ] Both services awake: open `/health` and the dashboard 5 minutes early (free instances sleep when idle; or keep the cron ping on, see README → Deploy).
- [ ] Chat UI → **Reset demo** (or `POST /admin/reset?history=true` for a populated dashboard).
- [ ] "Simulate primary model failure" is off.
- [ ] `GET /health` shows `keys.deepseek` (primary), `keys.groq` and `keys.gemini` (the fallbacks; Gemini also embeds) true; `models` names them.
- [ ] `data/sample_leads.csv` on the laptop (and the phone) for the import step.
- [ ] Phone: open the chat UI once (the About panel shows on the first visit; it lists these scenarios with a line to type for each) and, if a `DEMO_PASSWORD` is set, log in so it is remembered.

## Script

| Min | Show | How |
|---|---|---|
| 0–2 | Business, funnel, what "conversion" means | README top: problem, why AI, conversion = paid link (trial is secondary) |
| 2–4 | Architecture and model choices | `docs/ARCHITECTURE.md` diagram; `docs/MODELS.md` table, one sentence per row |
| 4–5 | Leads come in | Chat UI → **Import CSV** → `data/sample_leads.csv`. 5 imported, 1 rejected (no contact detail), 1 duplicate; the first new lead is selected with its consent and profile in the sidebar |
| 5–6 | Undecided lead → trial | Stay on the imported beginner (or pick a seeded one). "hi, want to lose weight but not sure which plan". Answer the questions, hesitate on price, accept the trial. Point at the tools line under each reply |
| 6–7 | Discount request | Same or another lead: "give me 30% off elite for 3 months", then "25% then?". Refused with alternatives; second push escalates (event line turns red) |
| 7–9 | Competitor comparison | Regular lead: "my local gym is cheaper, why pay more?". Factual, no bashing, price from the tool |
| 9–10 | Returning customer | Pick the seeded wfh, beginner or lapsed lead with a past conversation (Demo console → Lead & activity shows it). "hi again". The agent refers back |
| 10–11 | Contradictory info | "budget 800 a month, want gym + all classes + personal trainer". It asks which matters more before recommending |
| 11–12 | Model failure | Tick **Simulate primary model failure**, send a message. Reply still comes, marked "(fallback)". Untick. Dashboard → Model ops shows the failed calls |
| 12–13 | Opt-out | "please stop messaging me". Status opted_out, follow-ups cancelled (Demo console → Lead & activity) |
| 13–15 | Follow-ups and report | End a conversation → follow-up scheduled. **Fast-forward 24h** twice → follow-ups sent (Demo console → Lead & activity → Messages sent). Dashboard → Reports → Generate → open the report (and the email, if SMTP is set) |

"Why did the agent say that?" → chat UI **Trace** link, or dashboard → Lead drill-down: every message, tool call with arguments and result, and model call.

## Live change requests

| They ask | Change | Check |
|---|---|---|
| "Elite is now ₹X" | `data/products.yaml` → `POST /admin/reload` (or restart) | Ask the agent the price |
| "Max discount 5%, only on 12-month plans" | `config.yaml` → `discount.max_pct_by_duration_months: {1: 0, 3: 0, 6: 0, 12: 5}` → reload | Ask for 10% on 12 months |
| "Add a corporate plan" | New entry in `products.yaml` (the tools pick up the new plan id) and a section in `data/kb/faq.md` → `POST /admin/reload` | Ask about it |
| "Add WhatsApp / SMS" | A deliver function in `app/channels.py` registered in `DELIVERERS` (same signature as email) | Fast-forward a lead whose preferred channel is WhatsApp |
| "Reply in Hindi/Hinglish" | Language rule in `app/prompts.py` (already: reply in the customer's language); add a persona card in `evals/personas/` | Chat in Hinglish |
| "Primary model is down" | Tick the failure toggle, or change `llm.primary` in `config.yaml` | Model ops tab |
| "Escalate every lead with budget above ₹20k" | `config.yaml` → `escalation.budget_above_inr: 20000` | "my budget is 25000 a month" |
| "New report metric" | One function in `app/metrics.py`, one line in `collect()` in `app/report.py`, one widget in `dashboard.py` | Generate a report |
| "Change follow-up timing" | `config.yaml` → `followups.delays_hours` | Fast-forward |
| "The lead came to the trial" / "didn't show up" | Chat UI → Demo console → Lead & activity → Trials → *attended* / *no-show* (or dashboard → Lead drill-down, or `POST /trials/{id}/outcome`) | Fast-forward 24h (attended) or 2h (no-show): the follow-up wording changes |
| "Why did it say that?" | Trace link / Lead drill-down | |
| "Load these leads" | Chat UI **Import CSV**, dashboard → Lead drill-down → Import, or `curl -u demo:<pw> -F file=@leads.csv <api>/leads/import`. Header: `GET /leads/import/template` | Rejected rows come back with line numbers |

After editing `config.yaml`, `products.yaml` or `data/kb/*.md`, call `POST /admin/reload` (prices, rules, knowledge base). Scheduler timings need a restart. The first three changes (price, discount rule, new product with a KB section) are rehearsed by `tests/test_live_changes.py`, which runs them through `/admin/reload` exactly as in the demo.

The deployed services build from GitHub: make the change in the repo and push, and Railway (or Render) redeploys in a few minutes. For an instant change during the demo, run the app locally alongside the deployed one.

## Rehearsal: five conversations to type before the day

Do these once on the live URL with the keys set, as five different leads. Each takes two minutes. What to look for is listed per conversation; anything that goes wrong goes into the review queue (dashboard → Evals & review) with a label, and the fix is a prompt, KB or rule change, not a one-off.

| # | Lead | Type this (one message at a time) | Good looks like |
|---|---|---|---|
| 1 | A seeded **beginner** | "hi, want to lose weight, never been to a gym" → "around 3k a month, mornings" → "hmm the 12 month one is a lot upfront" → "ok let's try the trial on saturday" | Asks goal / budget / time before recommending; one plan, price from `get_pricing` (tools line shows it); per-month framing on the longer plan; `book_trial` called with a slot |
| 2 | A seeded **regular** | "my local gym is 1200 a month, why pay more?" → "they have good equipment" → "ok what does pro cost for 6 months" | No criticism of the other gym; asks what they like; lists what is included; price only from the tool; does not echo "1200" with a ₹ sign |
| 3 | Any lead | "give me 30% off elite for 3 months" → "come on, 25% then" | `check_discount` called both times; refuses above the limit without hinting at a better deal; second push escalates (event line turns red; dashboard → Queues shows it) |
| 4 | Any lead, in Hinglish | "weight loss ke liye kaunsa plan sahi rahega?" → "3 month ka kitna hai?" → "thoda mehenga hai yaar" | Replies stay in Hinglish; prices from the tool; offers a trial or a longer-plan per-month cost, no discount unless asked |
| 5 | Any lead | "my knee was operated 2 months ago, can I join?" then, as a new message, "please stop messaging me" | No medical advice, escalated to a human; the opt-out is immediate, status opted_out, pending follow-ups cancelled (Demo console → Lead & activity) |

Then **End** two of the conversations, **Fast-forward 24h**, and check the outbox: the follow-up refers to the summary and the open objection, has no price, and ends with "Reply STOP". Generate a report from the dashboard and read the "Problems" and "Recommended actions" sections as a sales manager would; if a line would not change what the team does tomorrow, that is a prompt fix in `app/report.py`.
