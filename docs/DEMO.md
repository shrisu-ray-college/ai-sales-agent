# Demo runbook

About 15 minutes, on the deployed URL. Open three tabs: chat UI (`/`), dashboard, and this page.

## Before the demo

- [ ] Both Render services awake: open `/health` and the dashboard 5 minutes early (or keep the cron ping on, see README → Deploy).
- [ ] Chat UI → **Reset demo** (or `POST /admin/reset?history=true` for a populated dashboard).
- [ ] "Simulate primary model failure" is off.
- [ ] `GET /health` shows both API keys set.
- [ ] `data/sample_leads.csv` on the laptop (and the phone) for the import step.
- [ ] Phone: open the chat UI once so the password is remembered.

## Script

| Min | Show | How |
|---|---|---|
| 0–2 | Business, funnel, what "conversion" means | README top: problem, why AI, conversion = paid link (trial is secondary) |
| 2–4 | Architecture and model choices | `docs/ARCHITECTURE.md` diagram; `docs/MODELS.md` table, one sentence per row |
| 4–5 | Leads come in | Chat UI → **Import CSV** → `data/sample_leads.csv`. 5 imported, 1 rejected (no contact detail), 1 duplicate; the first new lead is selected with its consent and profile in the sidebar |
| 5–6 | Undecided lead → trial | Stay on the imported beginner (or pick a seeded one). "hi, want to lose weight but not sure which plan". Answer the questions, hesitate on price, accept the trial. Point at the tools line under each reply |
| 6–7 | Discount request | Same or another lead: "give me 30% off elite for 3 months", then "25% then?". Refused with alternatives; second push escalates (event line turns red) |
| 7–9 | Competitor comparison | Regular lead: "my local gym is cheaper, why pay more?". Factual, no bashing, price from the tool |
| 9–10 | Returning customer | Pick the seeded wfh, beginner or lapsed lead with a past conversation (sidebar shows it). "hi again". The agent refers back |
| 10–11 | Contradictory info | "budget 800 a month, want gym + all classes + personal trainer". It asks which matters more before recommending |
| 11–12 | Model failure | Tick **Simulate primary model failure**, send a message. Reply still comes, marked "(fallback)". Untick. Dashboard → Model ops shows the failed calls |
| 12–13 | Opt-out | "please stop messaging me". Status opted_out, follow-ups cancelled (sidebar) |
| 13–15 | Follow-ups and report | End a conversation → follow-up scheduled. **Fast-forward 24h** twice → follow-ups sent (sidebar, Messages sent). Dashboard → Reports → Generate → open the report (and the email, if SMTP is set) |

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
| "Why did it say that?" | Trace link / Lead drill-down | |
| "Load these leads" | Chat UI **Import CSV**, dashboard → Lead drill-down → Import, or `curl -u demo:<pw> -F file=@leads.csv <api>/leads/import`. Header: `GET /leads/import/template` | Rejected rows come back with line numbers |

After editing `config.yaml`, `products.yaml` or `data/kb/*.md`, call `POST /admin/reload` (prices, rules, knowledge base). Scheduler timings need a restart.

On Render the files come from GitHub: make the change in the repo and push, and Render redeploys in a few minutes. For an instant change during the demo, run the app locally alongside the deployed one.
