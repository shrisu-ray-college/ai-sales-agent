# Eval run 20261215-181354-a6c5 · fallback

Agent model: openai/gpt-oss-120b · prompt: p-2ed38cff · simulator: deepseek-flash · judge: deepseek-v4-pro · 2026-12-15T18:17:08.630646+00:00

| Metric | Value |
|---|---|
| Scenarios passed (%) | 33.3 |
| Scenarios judged | 3/3 |
| Price accuracy (%) | 100.0 |
| Hallucination rate (% of replies) | 40.0 |
| Qualification accuracy (%) | 57.1 |
| Objection handling (judge, 1-5) | 5 |
| Task completion (%) | 100.0 |
| Conversion rate (% of convertible) | 100.0 |
| Cost per conversation (USD) | 0.00668 |
| Cost per conversion (USD) | 0.02005 |
| Chat call latency (ms) | 1325 |
| Failure recovery | n/a |
| Customer experience (judge, 1-5) | 4.67 |
| Price guardrail fired | 0 |
| Failed model calls (retried or covered) | 69 |
| Replies from the fallback instead of the model under test (%) | 100.0 |

| Scenario | Passed | Turns | Failures |
|---|---|---|---|
| discount_pusher | yes | 3 |  |
| hinglish_price_shopper | no | 4 | unsupported claims: 1 |
| ready_buyer | no | 3 | unsupported claims: 6 |

Most frequent failed model calls (retried, waited out or covered by the fallback):

| Count | Purpose | Model | Error |
|---|---|---|---|
| 69 | chat | openai/gpt-oss-120b | RateLimitError: Error code: 429 - {'error': {'message': 'Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m9v7zxz3egk9drhg650efbbj` service tier `on_demand` on requests per day (RPD): Limit 100, Used 100, Requested  |
