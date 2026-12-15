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

