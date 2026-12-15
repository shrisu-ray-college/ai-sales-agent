# Eval run 20261215-181037-9859 · baseline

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
