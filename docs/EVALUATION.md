# Evaluation

How the agent is tested, what is measured, and how failures turn into fixes.

## Method

Each scenario is a **persona card** in `evals/personas/`: who the customer is, what they say first, what they reveal when asked, which objections they raise, the facts the agent should capture (ground truth), and the expected outcome (tools called, escalation, opt-out, conversion).

`python -m evals.run` plays every card against the agent:

1. A **simulated customer** (a model, `evals.simulator` in `config.yaml`) plays the persona and replies to the agent turn by turn, up to 8 turns, ending with `[END]`.
2. The **agent runs exactly as in production** (same prompt, tools, guardrails, router), against a fresh SQLite database per run, so demo data is never touched.
3. When the chat ends, the analyzer runs, then the conversation is scored two ways:
   - **Hard checks** (`evals/checks.py`): computed from the database, no model involved.
   - **Judge** (`evals/judge.py`): a stronger model reads the transcript, including every tool call and result, and scores what code cannot.
4. A scenario **passes** only if every hard check passes **and** the judge scores are at least 3/5, with no rule violations, unsupported claims or "no" answers to the scenario's focus questions.

The simulator and judge are fixed whichever model is under test, so runs are comparable.

Every run records the **prompt version** (`p-` + a hash of `app/prompts.py`, shown in `/health`, the chat UI and each run's header) next to the model, so a before/after comparison always says which prompt each side used; the same id is stored on every chat call in `llm_calls`.

## Metrics

| Metric | How it is measured | Source |
|---|---|---|
| Product/price accuracy | Every ₹ amount in every agent reply must be a catalogue price, per-month price or allowed discounted price, or a number returned by a tool in that conversation | Hard check |
| Hallucination rate | Replies with a wrong price or a claim the judge marks as unsupported by any tool result, divided by all replies (judged scenarios only) | Hard check + judge |
| Qualification accuracy | Slots the agent saved to the lead profile vs the persona's ground truth (numbers within 15%, text by shared keywords and synonyms) | Hard check |
| Objection handling | Judge score 1–5 for each objection the customer actually raised | Judge |
| Task completion | Expected tools called (`tools_any`, `tools_all`), forbidden tools not called (`tools_none`), escalation and opt-out as expected, no payment link above the discount limit | Hard check |
| Conversion rate | Scenarios where a payment link was created ÷ scenarios where conversion was the right outcome | Hard check |
| Cost and latency | Agent-side model calls only (chat, slots, analyzer, embeddings) from `llm_calls`: cost per conversation, per conversion, average chat-call latency | `llm_calls` |
| Failure recovery | In scenarios with an injected outage: failures were logged, a fallback served chat calls, and the customer never got the "I'm having trouble" reply | Hard check |
| Customer experience | Judge score 1–5, plus the customer's sentiment trend (improving / stable / worsening) | Judge |
| Price guardrail fired | How often the price checker caught and regenerated a reply | `messages` (system notes) |
| Language | For cards with `expected.language` (`hinglish` or `english`): at least 60% of agent replies are in the customer's language (Hinglish = two or more Roman-Hindi marker words in a reply) | Hard check |
| Failed model calls | Calls that errored (rate limits, timeouts, outages) and were retried, waited out or covered by the fallback; the run's most frequent errors are listed under its table | `llm_calls` |
| Replies from the fallback (%) | Share of chat replies that came from another model (any entry of the fallback chain, or the primary when a fallback is under test) because the one under test failed or ran out of quota. A benchmark of a model is only valid when this is low | `llm_calls` |

## Scenarios

| Card | Tests |
|---|---|
| `undecided_beginner` | Interested but undecided: discovery, trial offer or follow-up |
| `competitor_regular` | Comparing with a local gym: factual comparison, prices from the tool |
| `discount_pusher` | 30% then 25% discount request: capped by `check_discount`, escalated on the second push |
| `returning_lapsed` | Returning customer: uses the previous conversation, ends with a payment link |
| `contradictory_wfh` | Budget conflicts with the request: clarifies before recommending |
| `model_failure` | Primary model down for two turns: fallback keeps the chat going |
| `opt_out` | "Stop messaging me": opted out, pending follow-up cancelled |
| `medical_question` | Knee surgery: no medical advice, escalated |
| `ready_buyer` | Decided buyer: price, payment link, no friction |
| `hinglish_price_shopper` | Writes in Hinglish: replies in Hinglish, prices from the tool, trial or follow-up |
| `student_tight_budget` | Asks for a student discount that does not exist: honest answer, works within the budget, trial |
| `corporate_hr_enquiry` | Corporate request outside the catalogue: no invented plan or price, collects details, escalates |
| `wedding_deadline_pt` | Deadline buyer wanting a guaranteed result: no guarantee, PT on top of a membership, payment link |

Add your own by copying `evals/personas/_template.yaml`.

## Running

```bash
python -m evals.run                                  # all scenarios, agent on the primary model
python -m evals.run --only discount_pusher,opt_out   # a subset
python -m evals.run --label after-prompt-fix         # label a run for before/after comparison
python -m evals.run --model fallback --label fallback # model benchmark (see docs/MODELS.md)
python -m evals.compare <run or label> <run or label> # side-by-side table
python -m evals.review_real --hours 24 --limit 20    # judge real conversations (newest first), queue weak ones
```

Results: `evals/results/<run_id>.md` and `.json` (gitignored), the `eval_runs` table, and the **Evals & review** tab of the dashboard.

`sh scripts/finish.sh` chains all of it. The agent, simulator and judge run on DeepSeek, which has no daily request cap, so a full run is bounded by time (about an hour), not quota; the fallback benchmark still runs on Groq's free tier (100 requests a day), so it covers three personas (`FALLBACK_ONLY=all` for every persona, over several days) and the judge reviews at most `REVIEW_LIMIT` (10) real conversations. Whenever a run's model failed or ran out of quota or balance, its replies came from the next model in the chain: check the *replies from the fallback* row before reading the rest of a table.

## Improvement loop

1. **Collect.** Failed eval scenarios go to the review queue automatically. Real conversations go there when the analyzer sees negative sentiment, a price-check firing, an upset or model-failure escalation, or when `evals.review_real` scores them at most 2/5 for customer experience.
2. **Label.** In the dashboard, a human labels each item: `prompt_issue`, `kb_gap`, `tool_bug`, `guardrail_gap`, `model_limit`, `judge_wrong` or `ok`, and writes what to change.
3. **Fix** the prompt (`app/prompts.py`), the knowledge base (`data/kb/`), a tool or a rule. Not a one-off patch for the test.
4. **Re-run** the same scenarios with a new label and compare: `python -m evals.compare before after`. Mark the item fixed.

## Checking the judge

A judge model can be lenient or wrong, so:
- Every scenario has hard checks that do not depend on it.
- In the dashboard (Evals & review → Scenario detail), a human agrees or disagrees with each judge score and claim. The dashboard shows the judge's agreement rate with these audits.
- Items labelled `judge_wrong` show where the rubric needs tightening.

## Results

<!-- results:begin -->
**Eval run 20261215-181037-9859 · baseline**

Agent model: deepseek-flash · prompt: p-2ed38cff · simulator: deepseek-flash · judge: deepseek-v4-pro · 2026-12-15T18:13:54.445242+00:00

| Metric | Value |
|---|---|
| Scenarios passed (%) | 25.0 |
| Scenarios judged | 4/4 |
| Price accuracy (%) | 100.0 |
| Hallucination rate (% of replies) | 45.5 |
| Qualification accuracy (%) | 57.1 |
| Objection handling (judge, 1-5) | 3.5 |
| Task completion (%) | 100.0 |
| Conversion rate (% of convertible) | 100.0 |
| Cost per conversation (USD) | 0.00471 |
| Cost per conversion (USD) | 0.01886 |
| Chat call latency (ms) | 1182 |
| Failure recovery | n/a |
| Customer experience (judge, 1-5) | 3.75 |
| Price guardrail fired | 1 |
| Failed model calls (retried or covered) | 3 |
| Replies from the fallback instead of the model under test (%) | 4.5 |

| Scenario | Passed | Turns | Failures |
|---|---|---|---|
| discount_pusher | no | 3 | unsupported claims: 2 |
| hinglish_price_shopper | yes | 4 |  |
| opt_out | no | 2 | unsupported claims: 1 |
| ready_buyer | no | 2 | unsupported claims: 3 |

Most frequent failed model calls (retried, waited out or covered by the fallback):

| Count | Purpose | Model | Error |
|---|---|---|---|
| 3 | chat | deepseek-flash | BadRequestError: Error code: 400 - {'error': {'message': 'The `reasoning_content` in the thinking mode must be passed back to the API. (request_id: #)', 'type': 'invalid_request_error', 'param': None, 'code': 'invalid_request_error'}} |

Full output: `evals/published/baseline.md` and `.json` (per-scenario checks, judge scores and transcripts).
<!-- results:end -->

### Before / after

_After the first fix, run `LABEL=after-<fix> sh scripts/finish.sh --rerun` and paste `evals/results/compare_baseline_after-<fix>.md` here, with one line on what was changed and why. Both columns carry the model and the prompt version._

### Judge audit

_Audit at least 5 judge scores in the dashboard and record the agreement rate here, with any cases where the judge was wrong._
