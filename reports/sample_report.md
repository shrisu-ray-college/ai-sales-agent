<!-- Sample generated from the seeded demo dataset (seed.py --history) on a local Postgres. The narrative is the
     rule-based template because no model key was available in that environment; scripts/finish.sh regenerates
     this file with the model-written narrative from live data. Every number in either version is computed in code. -->

# Daily sales report

Period: 08 Dec 2026 23:59 IST to 09 Dec 2026 23:59 IST · narrative written by: template

## At a glance (last 24 hours)
| metric | last 24h |
|---|---|
| new leads | 9 |
| conversations | 8 |
| customer messages | 7 |
| trials booked | 1 |
| payment links sent | 3 |
| conversions | 2 |
| revenue inr | ₹6,498 |
| followups sent | 17 |
| sends blocked by opt out | 0 |
| opt outs | 0 |
| escalations | 0 |

## What happened
- 9 new leads, 8 conversations and 7 customer messages in the last 24 hours.
- 1 trial booked, 3 payment links sent, 2 conversions worth ₹6,498.
- 17 follow-ups sent; 0 leads opted out; 0 new escalations.
- All time: 156 leads, 9.0% converted, 16.7% booked a trial.

## Problems
- Most common objection, all time (too few conversations today for a daily pattern): price (25.6% of conversations).
- Top lost reason: no response (20 leads).
- Weakest segment: regular at 4.5% conversion.

## Recommended actions
- Sales team: lead with the per-month cost of 6- and 12-month plans and offer the free trial before any discount talk.
- Marketing: review the pitch and offer for the regular segment.
- Sales team: work through the 6 open escalations first thing tomorrow.

## Funnel (all time)
| stage | leads | pct of leads |
|---|---|---|
| Leads | 156 | 100.0 |
| Engaged | 115 | 73.7 |
| Qualified | 46 | 29.5 |
| Trial booked | 26 | 16.7 |
| Converted (paid) | 14 | 9.0 |

## Conversion by segment
| segment | leads | trials | converted | trial rate pct | conversion pct |
|---|---|---|---|---|---|
| wfh | 28 | 1 | 4 | 3.6 | 14.3 |
| beginner | 61 | 15 | 7 | 24.6 | 11.5 |
| lapsed | 21 | 3 | 1 | 14.3 | 4.8 |
| regular | 44 | 7 | 2 | 15.9 | 4.5 |
| unknown | 2 | 0 | 0 | 0.0 | 0.0 |

## Conversion by source
| source | leads | trials | converted | trial rate pct | conversion pct |
|---|---|---|---|---|---|
| google_ad | 36 | 5 | 4 | 13.9 | 11.1 |
| website_form | 37 | 6 | 4 | 16.2 | 10.8 |
| referral | 23 | 3 | 2 | 13.0 | 8.7 |
| instagram_ad | 38 | 9 | 3 | 23.7 | 7.9 |
| win_back_campaign | 20 | 3 | 1 | 15.0 | 5.0 |
| corporate_tieup | 1 | 0 | 0 | 0.0 | 0.0 |
| csv_import | 1 | 0 | 0 | 0.0 | 0.0 |

## Objections (last 24 hours)
| objection | conversations | pct of conversations |
|---|---|---|
| price | 5 | 62.5 |
| time_availability | 2 | 25.0 |

## Lost reasons (all time)
| reason | leads |
|---|---|
| no response | 20 |
| not interested | 10 |
| opted out | 5 |
| no interest | 1 |

## Product demand (all time)
| plan | conversations | payment links | paid | link to paid pct | revenue inr |
|---|---|---|---|---|---|
| pro | 75 | 14 | 4 | 28.6 | 38996 |
| elite | 60 | 11 | 8 | 72.7 | 94992 |
| pt_addon | 19 | 2 | 0 | 0.0 | 0 |
| home | 13 | 3 | 2 | 66.7 | 3998 |

## Queues
- Follow-ups pending: 22
- Open escalations: 6
  - discount pushed above limit
  - discount pushed above limit (25% on elite 3m)
  - customer upset repeatedly
  - medical topic: knee pain
  - model unavailable after fallback
  - model unavailable after fallback

## Model usage (last 24 hours)
- Calls: 0 · failures: 0 (0.0%) · served by fallback: 0
- Average latency: None ms · p95: None ms
- Cost: $0 · per conversation: $None
