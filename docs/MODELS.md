# Model selection

| Job | Choice | Alternatives considered | Why |
|---|---|---|---|
| Conversation + tool calling | GPT-4o-mini | GPT-4o, Claude Sonnet, Llama 3.3 70B | Reliable tool calling and low latency at a fraction of a flagship model's price; a sales chat needs accuracy and tone more than deep reasoning, and prices and rules are enforced by tools anyway. |
| Fallback | Llama 3.3 70B on Groq | Another model from the same provider | A different provider survives a provider-wide outage. Fast. |
| Embeddings | text-embedding-3-small | bge-small (local), Cohere | Cheap and good enough for a knowledge base of a few dozen sections; a local hashing fallback keeps the app working offline. |
| Slots, intent, sentiment, summaries | Same small model with JSON output | Fine-tuned classifier | No labelled data yet; zero-shot is good enough. A classifier is a later cost optimisation. |
| Lead scoring | Transparent rules (0–100) | Logistic regression, XGBoost | No conversion history; rules are explainable. Replace once outcomes accumulate. |
| Eval simulator | GPT-4o-mini | Same as agent | Plays customers; does not need to be strong, must be consistent between runs. |
| Eval judge | GPT-4o | GPT-4o-mini | A judge should be stronger than the model it grades. Audited by hand (see EVALUATION.md). |
| Voice | Not in v1 | Deepgram STT + ElevenLabs TTS | Out of scope for the timeline. |

Model names and prices live in `config.yaml` (`llm`, `evals`, `pricing_per_million`), so switching a model is a config change.

## Benchmark: primary vs fallback

Same personas, same simulator and judge; only the agent's model changes.

```bash
python -m evals.run --label primary
python -m evals.run --model fallback --label fallback
python -m evals.compare primary fallback
```

_Not run yet: needs both API keys. `sh scripts/finish.sh` produces it as `evals/results/compare_baseline_fallback.md`; paste the table here._

What to look for: price accuracy should be 100% for both (the guardrail enforces it), so differences show up in task completion (tool calling), objection handling, customer experience, latency and cost. If the fallback is much worse at tool calling, that argues for a same-quality fallback on a third provider rather than a cheaper one.
