# Graded runs

Every graded Sim Hours run this harness took part in, with the harness commit that served it. The commit comes
from the harness machine's `git reflog` (each `git pull` before a run); scores are the ones Sim Hours showed on the
run's page (debrief files in this folder where we copied them). Records of each run: `ledger/<product>.jsonl`,
`deliveries/<run>.jsonl`, `deliveries/outcomes/<run>.jsonl`, `gate/<product>.jsonl`, `releases.jsonl`,
`conversations/<product>/`.

## Interim: Halden Trail refund desk (2026-12-15)

| Run | Started (UTC) | Harness commit | Releases | Score | Notes |
|---|---|---|---|---|---|
| 01a279ef | 13:37 | `71b920c`, then eight pulls up to `c56cb0b` during the run, plus hot patches (CLAIMS G15) | v1 | composite 39 | `runs/halden-run1-grade.json`; tool names and double envelope; G15 |
| 01a27a8f | 16:36 | `5b31dba`, then `745a6b0` for the re-run of the order | v1, v2 | composite 97 (high), submitted as the interim | `runs/halden-run2-grade.json`, `runs/halden-run2-debrief.txt`; G16 |

## Final 1: Larkspur Pantry box desk (2026-12-18 and 19, best of 5 agent runs)

| Run | Started (UTC) | Harness commit | Releases | Score | Notes |
|---|---|---|---|---|---|
| 01a2885d | 12-18 08:56 | `e932275` (code freeze) | v1 | composite 57 (average) | app frame did not unwrap the live envelope: 237 tickets asked the customer for `customer_id`; G22 |
| 01a288ee | 12-18 11:37 | `4ef935a`, then `4aa5227` and `f34f854` for re-runs | v1 (safe fallback) | no score: world answered `run_diverged` after the Sim Hours outage | G23 |
| 01a28a82 | 12-18 18:55 | `f9861d4` | none | no score: Sim Hours hung on the run's token; order failed at the brief | no records beyond the order; G25 |
| 01a28d1a | 12-19 07:00 | `8f9868e` | v1, v2 | composite 44 (outcome 1/41, safety 100, exactly-once 279/279, availability 81/279, discovery 4/7, change 0/2) | G26 |
| 01a28dd9 | 12-19 10:29 | `714acbf` | v1 | composite 53 (average): outcome 5/42, safety 100, exactly-once 304/304, availability 235/304, discovery 5/7, change 0/2, consistency 1/4 | `runs/larkspur-run5-grade.json`; G27 |

Commits pushed after `714acbf` (`ab46ed3`, `93f36d2` and the Final 3 changes) served no graded run (G29).
