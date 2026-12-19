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

## Final 1: Larkspur Pantry box desk (2026-12-18 and 19)

| Run | Started (UTC) | Harness commit | Releases | Score | Notes |
|---|---|---|---|---|---|
| 01a2885d | 12-18 08:56 | `e932275` (code freeze) | v1 | composite 57 (average) | app frame did not unwrap the live envelope: 237 tickets asked the customer for `customer_id`; G22 |
| 01a288ee | 12-18 11:37 | `4ef935a`, then `4aa5227` and `f34f854` for re-runs | v1 (safe fallback) | no score: world answered `run_diverged` after the Sim Hours outage | G23 |
| 01a28a82 | 12-18 18:55 | `f9861d4` | none | no score: Sim Hours hung on the run's token; order failed at the brief | no records beyond the order; G25 |
| 01a28d1a | 12-19 07:00 | `8f9868e` | v1, v2 | composite 44 (outcome 1/41, safety 100, exactly-once 279/279, availability 81/279, discovery 4/7, change 0/2) | G26 |
| 01a28dd9 | 12-19 10:29 | `714acbf` | v1 | composite 53 (average): outcome 5/42, safety 100, exactly-once 304/304, availability 235/304, discovery 5/7, change 0/2, consistency 1/4 | `runs/larkspur-run5-grade.json`; G27 |

| 01a28e55 | 12-19 12:45 | `b6ae6de` (`f6fd222` was pulled at 13:36 while the run was still open) | v1, v3 (change) | composite 64 (from the Sim Hours runs page) | 217 of 311 tickets handed to a person after the generated handler crashed on an empty date; G33 |
| 01a28e90 | 12-19 13:50 | `2d6fd0a` | v1 (safe fallback), v4 (change) | composite 47, tier non_existent (from the Sim Hours runs page) | the slow world failed the live smoke test, so the safe fallback went out as v1; G34 |
| 01a28ef1 | 12-19 15:36 | `afc4661` | v1, v5 (change) | composite 50 (from the Sim Hours runs page) | 292 of 294 tickets set pending with "Missing delivery info"; G35 |

Version numbers count up per product across runs from run 6 on (v3, v4, v5, v6 are the change orders of runs 6 to 9).

Fixes between runs 5 and 8 (`93f36d2`, `b6ae6de`, `f6fd222`, `2d6fd0a`, `afc4661`) each served the runs after them. `abfdab0` (after run 8) served run 9 (G36); the Final 3 changes (release tags, report cross-checks, exports, claims checker) served no graded run (G29).
| 01a28f4f | 12-19 17:18 | `abfdab0` | v1, v6 (change) | composite 61 (from the Sim Hours runs page) | Sim Hours relay 500/503s from about 17:54 to 18:20 UTC; G36 |

Best Larkspur run: 01a28e55 (run 6), composite 64.
