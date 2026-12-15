# Model selection

| Job | Choice | Alternatives considered | Why |
|---|---|---|---|
| Conversation + tool calling | Gemini 3.8 Flash (`gemini-3.8-flash`, Google AI Studio) | GPT-4o-mini (first choice, see below), GPT-OSS 120B, Gemini 3.5 Flash-Lite, Claude Sonnet | Reliable tool calling and JSON output at Flash latency; a sales chat needs accuracy and tone more than deep reasoning, and prices and rules are enforced by tools anyway. Has a free tier with no card, which is what this project runs on; the paid list price ($0.75 / $3.75 per 1M tokens in Dec 2026) is used for the unit economics. `reasoning_effort: low` keeps replies fast. |
| Fallback | GPT-OSS 120B on Groq (`openai/gpt-oss-120b`) | Another Gemini model, GPT-OSS 20B | A different provider survives a provider-wide outage or an exhausted quota. Very fast (about 500 tokens/s) and cheap ($0.33 / $0.71). Tool calling and JSON mode work; being a reasoning model it also gets `reasoning_effort: low`. |
| Embeddings | `gemini-embedding-001`, cut to 1,536 dimensions | text-embedding-3-small, bge-small (local) | Free tier, same key as the primary; a Matryoshka model, so truncating to the existing 1,536-wide column loses little. A local hashing fallback keeps the app working offline. |
| Slot extraction, end-of-chat analysis (intent, sentiment, summary) | Gemini 3.5 Flash-Lite with JSON output (`config.yaml` → `llm.by_purpose`) | The primary model (first build), a fine-tuned classifier | JSON-only calls without tools: the lite model is as good at them, cheaper ($0.30 / $2.50) and faster, and it has its own daily free-tier quota, so slot extraction after every customer message no longer costs the chat model a request. No labelled data yet for a classifier; zero-shot is good enough and a classifier is a later cost optimisation. Falls back like chat. |
| Lead scoring | Transparent rules (0–100) | Logistic regression, XGBoost | No conversion history; rules are explainable. Replace once outcomes accumulate. |
| Eval simulator | Gemini 3.5 Flash-Lite | Same as agent | Plays customers; does not need to be strong, must be consistent between runs, and is the cheapest free model. Its own quota, so a long run does not eat the agent's. |
| Eval judge | Gemini 4 Hydrogen | GPT-4o, GPT-OSS 120B | The strongest model available on a free tier, and a different model from both agent candidates. Same vendor as the primary, which is a known weakness (self-preference); the hard checks do not depend on it and it is audited by hand (see EVALUATION.md). |
| Voice | Not in v1 | Deepgram STT + ElevenLabs TTS | Out of scope for the timeline. |

Model names, prices and provider endpoints live in `config.yaml` (`llm.providers`, `llm.primary`, `llm.fallback`, `llm.by_purpose`, `pricing_per_million`, `embeddings`, `evals`), so switching a model or a provider is a config change; `python -m app.llm` prints what is configured and which keys are present. Any OpenAI-compatible endpoint works (OpenAI and NVIDIA NIM are pre-declared).

## Why the providers changed in December 2026

The first build used GPT-4o-mini as primary, Llama 3.3 70B on Groq as fallback and GPT-4o as judge. Two things broke on the first full evaluation run (15 Dec 2026, `evals/published/` keeps nothing from it because no scenario was judged):

- The OpenAI account had no credits (`insufficient_quota` on every call) and topping it up needs a payment card, which this project is built without.
- Groq retired `llama-3.3-70b-versatile` for free and developer keys on 16 August 2026 (`model_not_found`); its recommended replacement is `openai/gpt-oss-120b`.

So the choice was re-made under one extra constraint: **every model must be usable without a card**, with a published free tier, and the primary and fallback must still be on different providers. Google AI Studio and Groq meet it; GitHub Models (retired July 2026), Cerebras (card for the trial), Mistral (billing for API keys) and OpenRouter's free models (50 requests a day) do not. The router also learnt to wait out short rate limits (`Retry-After` under 45 s) before switching, because free tiers limit requests per minute, and to switch at once on a daily-quota 429.

What the free tiers allow, from the providers' pages in December 2026 (limits are per project and change often; AI Studio and the Groq console show the live numbers):

| Provider | Models used | Free tier | Enough for |
|---|---|---|---|
| Google AI Studio | gemini-3.8-flash, gemini-3.5-flash-lite, gemini-4-hydrogen, gemini-embedding-001 | Free of charge per model, per-model requests-per-day quotas shown only in AI Studio; prompts may be used to improve Google's products (synthetic data only here) | The demo, the daily jobs and a full eval run spread over the three models |
| Groq | openai/gpt-oss-120b | 10 requests/min, 100 requests/day, 8K tokens/min, 200K tokens/day per model (console.groq.com/docs/rate-limits, 15 Dec 2026) | Fallback traffic (a few calls a day) and a three-persona benchmark; one 13-persona run needs roughly 200 requests and 600K tokens, so a full fallback benchmark needs `FALLBACK_ONLY=all` across several days or a Developer-plan key |

Two consequences for the evaluation pipeline. The fallback benchmark runs three personas by default (`ready_buyer`, `discount_pusher`, `hinglish_price_shopper`: prices, discounts, Hinglish) and the judge reviews at most ten real conversations per run, so one run fits a day's quotas. And since the router moves to the other model when a quota is exhausted, every run reports *replies from the fallback instead of the model under test (%)* and *failed model calls*: a benchmark whose replies mostly came from the other model is not a benchmark of that model, and the table says so. The Evals workflow writes the most frequent provider errors of each run to its annotations.

## Benchmark: primary vs fallback

Same simulator and judge; only the agent's model changes. The baseline runs every persona; the fallback benchmark runs three (above) unless `FALLBACK_ONLY=all` is set, so compare the per-scenario rows, not only the totals.

```bash
python -m evals.run --label baseline
python -m evals.run --model fallback --label fallback
python -m evals.compare baseline fallback
python -m evals.run --model gemini:gemini-3.5-flash-lite --label candidate   # any third model
```

_Not run yet with the current providers. `sh scripts/finish.sh` (or the **Evals** GitHub Actions workflow) produces `evals/results/compare_baseline_fallback.md` and `scripts/publish_evals.py` places the table here._

What to look for: price accuracy should be 100% for both (the guardrail enforces it), so differences show up in task completion (tool calling), objection handling, customer experience, latency and cost. If the fallback is much worse at tool calling, that argues for a same-quality fallback on a third provider rather than a cheaper one. Cost columns use the paid list prices from `config.yaml`, so they compare what the two would cost at scale even though the runs themselves were free.
