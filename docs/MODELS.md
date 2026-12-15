# Model selection

| Job | Choice | Alternatives considered | Why |
|---|---|---|---|
| Conversation + tool calling | DeepSeek V4.1 Flash (`deepseek-flash`, api.deepseek.com, thinking off) | Gemini 3.5 Flash-Lite (third choice, now the second fallback), Gemini 3.8 Flash (second choice, 20 requests a day free), GPT-4o-mini (first choice), GPT-OSS 120B, Gemma 4 31B, DeepSeek V4 Pro (4× the price), Claude Sonnet | Reliable tool calling and JSON output at low latency; a sales chat needs accuracy and tone more than deep reasoning, and prices and rules are enforced by tools anyway. Paid from a prepaid balance, so no daily request cap stops a demo or an eval run, which every free tier did (see below); $0.30 / $1.20 per 1M tokens at peak list price, half off-peak. Thinking is turned off: faster and cheaper replies, and DeepSeek's thinking mode with tools demands every earlier turn's `reasoning_content` back, which the agent's replayed history does not keep. Checked with `python -m scripts.probe_provider` (plain reply, JSON mode, tool-call round trip) before anything depended on it. |
| First fallback | GPT-OSS 120B on Groq (`openai/gpt-oss-120b`) | GPT-OSS 20B, a Gemini model first | A different provider survives a provider-wide outage, an exhausted quota or an empty balance. Very fast (about 500 tokens/s) and cheap ($0.33 / $0.71). Tool calling and JSON mode work; being a reasoning model it also gets `reasoning_effort: low`. Free tier: 100 requests a day, enough for fallback traffic and a three-persona benchmark, not for a full one. |
| Second fallback | Gemini 3.5 Flash-Lite (`gemini-3.5-flash-lite`, Google AI Studio) | A second Groq model (same provider as the first fallback), OpenAI (needs credits) | The previous primary, on a third provider: free (500 requests a day), reliable tool calling, and the router already handles its thought signatures and 503s. Reached only when DeepSeek and Groq both fail; a fallback whose key is missing is skipped. |
| Embeddings | `gemini-embedding-001`, cut to 1,536 dimensions | text-embedding-3-small, bge-small (local) | DeepSeek has no embeddings. Free tier (1,000 requests a day), same key as the second fallback; a Matryoshka model, so truncating to the existing 1,536-wide column loses little. A local hashing fallback keeps the app working offline. |
| Slot extraction, end-of-chat analysis (intent, sentiment, summary) | DeepSeek V4.1 Flash with JSON output, thinking off (`config.yaml` → `llm.by_purpose`) | Gemma 4 26B A4B (previous choice, free with its own 14,400-a-day quota, no schema enforcement), Gemini 3.5 Flash-Lite, a fine-tuned classifier | JSON-only calls without tools, one per customer message: fast and cheap on the chat model, with no quota to protect any more. `parse_json` still tolerates fences and the code validates every field, so a model whose JSON mode enforces no schema can be put here in one line. No labelled data yet for a classifier. |
| Lead scoring | Transparent rules (0–100) | Logistic regression, XGBoost | No conversion history; rules are explainable. Replace once outcomes accumulate. |
| Eval simulator | DeepSeek V4.1 Flash (`deepseek-flash`, thinking off) | Gemma 4 26B A4B (previous choice), Gemini 3.5 Flash-Lite, same as agent | Plays customers; does not need to be strong, must be consistent between runs and never run out of quota mid-run. The same model as the agent, which is a known weakness (it may play the customer the agent expects); the personas' scripts and ground truth, not the model, define each scenario. |
| Eval judge | DeepSeek V4 Pro (`deepseek-v4-pro`, thinking on, `reasoning_effort: high`) | Gemma 4 31B (previous choice, free, 503s), Gemini 4 Hydrogen (strongest free model, but 20 requests a day), GPT-4o | The strongest model available with no daily cap, and a different model from the agent and the simulator. Same vendor as the agent, which is a known weakness (self-preference); the hard checks do not depend on it and it is audited by hand (see EVALUATION.md). $1.32 / $3.96 per 1M tokens at peak, about 30 calls per run. |
| Voice | Not in v1 | Deepgram STT + ElevenLabs TTS | Out of scope for the timeline. |

Model names, prices and provider endpoints live in `config.yaml` (`llm.providers`, `llm.primary`, `llm.fallbacks` in the order they are tried, `llm.by_purpose`, `pricing_per_million`, `embeddings`, `evals`), so switching a model or a provider is a config change; `python -m app.llm` prints what is configured and which keys are present. Any OpenAI-compatible endpoint works (OpenAI and NVIDIA NIM are pre-declared).

## Why the providers changed in December 2026

The first build used GPT-4o-mini as primary, Llama 3.3 70B on Groq as fallback and GPT-4o as judge. Two things broke on the first full evaluation run (15 Dec 2026):

- The OpenAI account had no credits (`insufficient_quota` on every call) and topping it up needs a payment card, which this project is built without.
- Groq retired `llama-3.3-70b-versatile` for free and developer keys on 16 August 2026 (`model_not_found`); its recommended replacement is `openai/gpt-oss-120b`.

So the choice was re-made under one extra constraint: **every model must be usable without a card**, with a published free tier, and the primary and fallback must still be on different providers. Google AI Studio and Groq meet it; GitHub Models (retired July 2026), Cerebras (card for the trial), Mistral (billing for API keys) and OpenRouter's free models (50 requests a day) do not. The router also learnt to wait out short rate limits (`Retry-After` under 45 s) before switching, because free tiers limit requests per minute, and to switch at once on a daily-quota 429.

The second pick, Gemini 3.8 Flash with Gemini 4 Hydrogen as judge, lasted a day. Google does not publish free-tier numbers; the 429 bodies of the runs that day did: `Generate content requests per day limit exceeded on Free Tier … limit: 20` for both `gemini-3.8-flash` and `gemini-4-hydrogen`. Twenty requests a day is two conversations. The runs' own error summaries (now in every run's table and in the workflow annotations) also showed Groq at `RPD: Limit 100, Used 100` after one three-persona benchmark. The free models with quotas that carry this workload are Gemini 3.5 Flash-Lite (500 a day) and Gemma 4 (free only, 14,400 a day), so the roles were redistributed as in the table above, and Gemma 4 31B is benchmarked as a chat candidate (`CANDIDATE=gemini:gemma-4-31b-it`): if it matches Flash-Lite on tool calling, its quota makes it the better primary for a free deployment.

The third pick, a day later: the free tiers could not carry an evaluation run to the end. Gemini 3.5 Flash-Lite and Gemma 4 answered `503 This model is currently experiencing high demand` for most of an evening, Groq's 100 requests were gone by mid-afternoon, and no baseline could be published. A small prepaid DeepSeek balance was available, so chat, the side jobs and the eval simulator moved to `deepseek-flash` and the judge to `deepseek-v4-pro` (D-38): no daily request cap, tool calling and JSON output verified by `scripts/probe_provider.py` (the **Probe models** workflow runs it with the repository secrets), list prices low enough that a full eval run costs about a dollar. The free tiers became the fallback chain (D-39): Groq first, Gemini 3.5 Flash-Lite second, each on its own provider, each skipped when its key is missing. One thing changed in how the model is called: DeepSeek thinks by default, and in thinking mode with tools it returns 400 unless every earlier turn's `reasoning_content` is replayed, so the chat, the side jobs and the simulator run with `extra_body: {thinking: {type: disabled}}`; the judge, which uses no tools, keeps thinking on.

Two provider behaviours the router had to learn on the same day. Gemini 3+ signs each step's function call through the OpenAI-compatible endpoint (`tool_calls[].extra_content.google.thought_signature`) and answers the next request with `400 Function call is missing a thought_signature` unless the signature comes back verbatim: `ToolCall.extra` carries it, and a tool call made by another model (the fallback answered the previous round) gets Google's documented `skip_thought_signature_validator` dummy. And Google's free capacity answers `503 This model is currently experiencing high demand` for minutes at a time, which the router now waits out (`overload_wait_seconds`, 5 s live, 20 s in evals, up to `rate_limit_max_waits` times) instead of spending the fallback's 100 daily requests on it.

What the providers allow, from their pages in December 2026 (limits are per project and change often; AI Studio, the Groq console and platform.deepseek.com show the live numbers):

| Provider | Models used | Free tier | Enough for |
|---|---|---|---|
| Google AI Studio (Gemini API) | gemini-3.5-flash-lite | 15 requests/min, 500 requests/day, 250K input tokens/min (read from this project's 429 bodies and AI Studio; Google publishes no free-tier table). Prompts may be used to improve Google's products (synthetic data only here) | Second fallback: about 60 conversations a day, or one full eval run (about 200 chat calls) when it is the candidate |
| Google AI Studio (Gemini API) | gemma-4-31b-it, gemma-4-26b-a4b-it | 30 requests/min, 14,400 requests/day each; free only (no paid tier on Google; hosted elsewhere from $0.04–0.39 per 1M tokens) | No longer in a role (they carried the side jobs, simulator and judge until the 503s); still available as candidates, e.g. `CANDIDATE=gemini:gemma-4-31b-it` |
| Google AI Studio (Gemini API) | gemini-3.8-flash, gemini-3.6-flash, gemini-4-hydrogen | 5 requests/min, **20 requests/day** each (measured 15 Dec 2026: `limit: 20` in the 429 body) | Nothing in this project: two conversations, or one scenario and a half |
| Google AI Studio (Gemini API) | gemini-embedding-001 | 100 requests/min, 1,000 requests/day | Indexing the knowledge base and embedding every chat turn |
| Groq | openai/gpt-oss-120b | 10 requests/min, 100 requests/day, 8K tokens/min, 200K tokens/day per model (console.groq.com/docs/rate-limits, 15 Dec 2026) | Fallback traffic (a few calls a day) and a three-persona benchmark; one 13-persona run needs roughly 200 requests and 600K tokens, so a full fallback benchmark needs `FALLBACK_ONLY=all` across several days or a Developer-plan key |
| DeepSeek | deepseek-flash, deepseek-v4-pro | No free tier and no daily quota: billed per token from a prepaid balance (concurrency limit 2,500 / 500); peak prices 01:00–04:00 and 06:00–10:00 UTC on weekdays, half price at all other times | Chat, side jobs, simulator and judge: about ₹2 per conversation at peak prices (`pricing_per_million`), a full eval run about a dollar; the balance, not a quota, is the limit |

Three consequences for the evaluation pipeline. With the agent, simulator and judge on DeepSeek a full run is bounded by time (about an hour), not by a quota; embeddings (Gemini, 1,000 a day) are the only free-tier call in a baseline run. The fallback benchmark runs on Groq's free tier, so it covers three personas by default (`ready_buyer`, `discount_pusher`, `hinglish_price_shopper`: prices, discounts, Hinglish) and the judge reviews at most ten real conversations per run. And since the router moves down the fallback chain when a model fails or a quota or balance is exhausted, every run reports *replies from the fallback instead of the model under test (%)* and *failed model calls*: a benchmark whose replies mostly came from another model is not a benchmark of that model, and the table says so. The Evals workflow writes the most frequent provider errors of each run to its annotations.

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
