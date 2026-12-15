# Model selection

| Job | Choice | Alternatives considered | Why |
|---|---|---|---|
| Conversation + tool calling | Gemini 3.5 Flash-Lite (`gemini-3.5-flash-lite`, Google AI Studio) | Gemini 3.8 Flash (second choice, 20 requests a day free, see below), GPT-4o-mini (first choice), GPT-OSS 120B, Gemma 4 31B (candidate, see Benchmark), Claude Sonnet | Reliable tool calling and JSON output at low latency; a sales chat needs accuracy and tone more than deep reasoning, and prices and rules are enforced by tools anyway. The only Gemini model whose free tier carries a day of demo traffic and an eval run (500 requests a day; the Flash and Pro-class models allow 20). Paid list price $0.30 / $2.50 per 1M tokens is used for the unit economics. `reasoning_effort: low` keeps replies fast. |
| Fallback | GPT-OSS 120B on Groq (`openai/gpt-oss-120b`) | Another Gemini model, GPT-OSS 20B | A different provider survives a provider-wide outage or an exhausted quota. Very fast (about 500 tokens/s) and cheap ($0.33 / $0.71). Tool calling and JSON mode work; being a reasoning model it also gets `reasoning_effort: low`. Free tier: 100 requests a day, enough for fallback traffic, not for a full benchmark. |
| Embeddings | `gemini-embedding-001`, cut to 1,536 dimensions | text-embedding-3-small, bge-small (local) | Free tier (1,000 requests a day), same key as the primary; a Matryoshka model, so truncating to the existing 1,536-wide column loses little. A local hashing fallback keeps the app working offline. |
| Slot extraction, end-of-chat analysis (intent, sentiment, summary) | Gemma 4 26B A4B (`gemma-4-26b-a4b-it`, Gemini API) with JSON output (`config.yaml` → `llm.by_purpose`) | The primary model (first build), Gemini 3.5 Flash-Lite, a fine-tuned classifier | JSON-only calls without tools, one per customer message: a mid-size open model is good enough, and it has its own quota (14,400 requests a day), so the chat model's 500 go to replies. Gemma's JSON mode does not enforce a schema, so `parse_json` tolerates fences and the code validates every field. No labelled data yet for a classifier. Falls back like chat. |
| Lead scoring | Transparent rules (0–100) | Logistic regression, XGBoost | No conversion history; rules are explainable. Replace once outcomes accumulate. |
| Eval simulator | Gemma 4 26B A4B (`gemma-4-26b-a4b-it`) | Gemini 3.5 Flash-Lite (shares the agent's quota), same as agent | Plays customers; does not need to be strong, must be consistent between runs and not be the agent's model. 14,400 requests a day, so a long run never eats the agent's quota. |
| Eval judge | Gemma 4 31B (`gemma-4-31b-it`, thinking on via `reasoning_effort: high`) | Gemini 4 Hydrogen (strongest free model, but 20 requests a day: a full run needs about 30 judge calls), GPT-4o, GPT-OSS 120B | The strongest free model with a usable daily quota, and a different model from both agent models. Same vendor as the primary, which is a known weakness (self-preference), and when Gemma 4 31B is itself the candidate under test the judge shares its family; the hard checks do not depend on it and it is audited by hand (see EVALUATION.md). |
| Voice | Not in v1 | Deepgram STT + ElevenLabs TTS | Out of scope for the timeline. |

Model names, prices and provider endpoints live in `config.yaml` (`llm.providers`, `llm.primary`, `llm.fallback`, `llm.by_purpose`, `pricing_per_million`, `embeddings`, `evals`), so switching a model or a provider is a config change; `python -m app.llm` prints what is configured and which keys are present. Any OpenAI-compatible endpoint works (OpenAI and NVIDIA NIM are pre-declared).

## Why the providers changed in December 2026

The first build used GPT-4o-mini as primary, Llama 3.3 70B on Groq as fallback and GPT-4o as judge. Two things broke on the first full evaluation run (15 Dec 2026):

- The OpenAI account had no credits (`insufficient_quota` on every call) and topping it up needs a payment card, which this project is built without.
- Groq retired `llama-3.3-70b-versatile` for free and developer keys on 16 August 2026 (`model_not_found`); its recommended replacement is `openai/gpt-oss-120b`.

So the choice was re-made under one extra constraint: **every model must be usable without a card**, with a published free tier, and the primary and fallback must still be on different providers. Google AI Studio and Groq meet it; GitHub Models (retired July 2026), Cerebras (card for the trial), Mistral (billing for API keys) and OpenRouter's free models (50 requests a day) do not. The router also learnt to wait out short rate limits (`Retry-After` under 45 s) before switching, because free tiers limit requests per minute, and to switch at once on a daily-quota 429.

The second pick, Gemini 3.8 Flash with Gemini 4 Hydrogen as judge, lasted a day. Google does not publish free-tier numbers; the 429 bodies of the runs that day did: `Generate content requests per day limit exceeded on Free Tier … limit: 20` for both `gemini-3.8-flash` and `gemini-4-hydrogen`. Twenty requests a day is two conversations. The runs' own error summaries (now in every run's table and in the workflow annotations) also showed Groq at `RPD: Limit 100, Used 100` after one three-persona benchmark. The free models with quotas that carry this workload are Gemini 3.5 Flash-Lite (500 a day) and Gemma 4 (free only, 14,400 a day), so the roles were redistributed as in the table above, and Gemma 4 31B is benchmarked as a chat candidate (`CANDIDATE=gemini:gemma-4-31b-it`): if it matches Flash-Lite on tool calling, its quota makes it the better primary for a free deployment.

Two provider behaviours the router had to learn on the same day. Gemini 3+ signs each step's function call through the OpenAI-compatible endpoint (`tool_calls[].extra_content.google.thought_signature`) and answers the next request with `400 Function call is missing a thought_signature` unless the signature comes back verbatim: `ToolCall.extra` carries it, and a tool call made by another model (the fallback answered the previous round) gets Google's documented `skip_thought_signature_validator` dummy. And Google's free capacity answers `503 This model is currently experiencing high demand` for minutes at a time, which the router now waits out (`overload_wait_seconds`, 5 s live, 20 s in evals, up to `rate_limit_max_waits` times) instead of spending the fallback's 100 daily requests on it.

What the free tiers allow, from the providers' pages in December 2026 (limits are per project and change often; AI Studio and the Groq console show the live numbers):

| Provider | Models used | Free tier | Enough for |
|---|---|---|---|
| Google AI Studio (Gemini API) | gemini-3.5-flash-lite | 15 requests/min, 500 requests/day, 250K input tokens/min (read from this project's 429 bodies and AI Studio; Google publishes no free-tier table). Prompts may be used to improve Google's products (synthetic data only here) | Chat: about 60 conversations a day, or one full eval run (about 200 chat calls) plus a few conversations |
| Google AI Studio (Gemini API) | gemma-4-31b-it, gemma-4-26b-a4b-it | 30 requests/min, 14,400 requests/day each; free only (no paid tier on Google; hosted elsewhere from $0.04–0.39 per 1M tokens) | Slot extraction and analysis for every chat, the eval simulator and judge, and a full-suite candidate run, all on the same day |
| Google AI Studio (Gemini API) | gemini-3.8-flash, gemini-3.6-flash, gemini-4-hydrogen | 5 requests/min, **20 requests/day** each (measured 15 Dec 2026: `limit: 20` in the 429 body) | Nothing in this project: two conversations, or one scenario and a half |
| Google AI Studio (Gemini API) | gemini-embedding-001 | 100 requests/min, 1,000 requests/day | Indexing the knowledge base and embedding every chat turn |
| Groq | openai/gpt-oss-120b | 10 requests/min, 100 requests/day, 8K tokens/min, 200K tokens/day per model (console.groq.com/docs/rate-limits, 15 Dec 2026) | Fallback traffic (a few calls a day) and a three-persona benchmark; one 13-persona run needs roughly 200 requests and 600K tokens, so a full fallback benchmark needs `FALLBACK_ONLY=all` across several days or a Developer-plan key |

Three consequences for the evaluation pipeline. Side jobs, simulator and judge are on models other than the chat model, so a run's budget is set by the chat model alone. The fallback benchmark runs three personas by default (`ready_buyer`, `discount_pusher`, `hinglish_price_shopper`: prices, discounts, Hinglish) and the judge reviews at most ten real conversations per run, so one run fits a day's quotas. And since the router moves to the other model when a quota is exhausted, every run reports *replies from the fallback instead of the model under test (%)* and *failed model calls*: a benchmark whose replies mostly came from the other model is not a benchmark of that model, and the table says so. The Evals workflow writes the most frequent provider errors of each run to its annotations.

## Benchmark: primary vs fallback

Same simulator and judge; only the agent's model changes. The baseline runs every persona; the fallback benchmark runs three (above) unless `FALLBACK_ONLY=all` is set, so compare the per-scenario rows, not only the totals.

```bash
python -m evals.run --label baseline
python -m evals.run --model fallback --label fallback
python -m evals.compare baseline fallback
python -m evals.run --model gemini:gemini-3.5-flash-lite --label candidate   # any third model
```

<!-- results:begin -->
Measured by `sh scripts/finish.sh`: `evals.run` once per model, then `evals.compare baseline fallback`. Same personas, simulator and judge; only the agent's model changes.

| Metric | baseline (deepseek-flash, prompt p-2ed38cff) | fallback (openai/gpt-oss-120b, prompt p-2ed38cff) | Change |
|---|---|---|---|
| Scenarios passed (%) | 25.0 | 33.3 | +8.3 |
| Scenarios judged | 4/4 | 3/3 |  |
| Price accuracy (%) | 100.0 | 100.0 | +0 |
| Hallucination rate (% of replies) | 45.5 | 40.0 | -5.5 |
| Qualification accuracy (%) | 57.1 | 57.1 | +0 |
| Objection handling (judge, 1-5) | 3.5 | 5 | +1.5 |
| Task completion (%) | 100.0 | 100.0 | +0 |
| Conversion rate (% of convertible) | 100.0 | 100.0 | +0 |
| Cost per conversation (USD) | 0.00471 | 0.00668 | +0.00197 |
| Cost per conversion (USD) | 0.01886 | 0.02005 | +0.00119 |
| Chat call latency (ms) | 1182 | 1325 | +143 |
| Failure recovery | n/a | n/a |  |
| Customer experience (judge, 1-5) | 3.75 | 4.67 | +0.92 |
| Price guardrail fired | 1 | 0 | -1 |
| Failed model calls (retried or covered) | 3 | 69 | +66 |
| Replies from the fallback instead of the model under test (%) | 4.5 | 100.0 | +95.5 |

| Scenario | baseline | fallback |
|---|---|---|
| discount_pusher | fail | pass |
| hinglish_price_shopper | pass | fail |
| opt_out | fail | – |
| ready_buyer | fail | fail |
<!-- results:end -->

What to look for: price accuracy should be 100% for both (the guardrail enforces it), so differences show up in task completion (tool calling), objection handling, customer experience, latency and cost. If the fallback is much worse at tool calling, that argues for a same-quality fallback on a third provider rather than a cheaper one. Cost columns use the paid list prices from `config.yaml`, so they compare what the two would cost at scale even though the runs themselves were free.
