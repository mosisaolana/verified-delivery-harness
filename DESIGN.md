# Design

Status markers: **[built]** works and is tested; **[Friday]** planned for the Friday scenario.

## Front door [built]

One MCP server (`src/harness/server.py`, streamable HTTP, stateless, JSON responses) at
`POST /mcp`, implementing Factory contract v1: `describe`, `submit_order`, `order_status`,
`deliver`. A pure ASGI middleware reads the raw body and verifies `Authorization: Bearer`
and `X-SimHours-Signature` (HMAC-SHA256 of `"<t>.<body>"`, ±300 s) with constant-time
comparisons before MCP sees the call (`auth.py`). Before a registration secret is set,
only `initialize`, `tools/list` and `describe` are served, because Sim Hours checks
`describe` before it reveals the secret. `submit_order` stores the order (same `order_id`
twice is one order, enforced by the primary key) and returns in milliseconds; the work runs
as a background task, one build at a time per product.

## Discovery and the mold [built; model follow-ups tested only with canned answers]

`discovery.py` reads `world_brief`, then asks each person questions chosen by their role
(head of operations, finance, support, IT) plus one open question to everyone ("what would
we get wrong if we did not ask?"). Every question and answer is appended to
`conversations/<product>/<order>.jsonl` as it happens. The mold (`mold.json` in the product
repo) records each parameter with its source (person, question number, quoted words) or
`"default": true` with the reason, plus the design decisions and their reasons.

## Stages and routing

Each order runs: discover → implement → evaluate (gate) → deploy, and each stage run is
one line in `ledger/<product>.jsonl` (product, order, run, stage, harness, model, tokens,
cost, time, outcome, commit). For Halden Trail, *implement* configures the refund-desk
template from the mold (no model: the rules are known and amounts must be exact).

For an unknown client (`build_loop.py`): *analyse* (analyst role) asks up to two rounds of
follow-up questions and writes the mold, including the `facts → decision` interface;
*examine* (examiner role) writes pytest checks for `rules.decide()` from the mold alone;
*implement* (builder role) writes `rules.py`, `handler.py` and `config.json` inside a fixed
frame (`templates/rule_app`: health, deliver, duplicate events, locks, retries, closed-schema
reading of customer text). `decide()` branches on the delivery kind first. After a failed gate
the builder gets a bug report, not the answer key: failing check names, the rule texts they cover,
any client clarifications, and for each failing check the input its `decide()` received and what it
returned (recorded by the suite's wrapper), never the expected value. Each attempt patches the best
attempt so far, so a worse attempt cannot replace a better one. A check that fails in two attempts
goes back to the examiner, who keeps, fixes or drops it or asks the client (`gate/disputes-*.jsonl`).
Release policy for generated apps: every check of a money rule passes in both gate runs and at least
90% of all checks pass; remaining failures are released as recorded known failures. Each role can be routed to its own model (`HARNESS_MODEL_<ROLE>`); routing changes
go to `routing.jsonl` with reason and measured effect.

## Checks and the gate [built]

The examiner's checks live in this repo under `checks/<suite>/`, never in a product repo.
`gate.py` exports the commit to its own directory and runs the suite in a separate process
against it, twice (so money-moving checks run more than once); a version is released only
if every run passes. Each decision is appended to `gate/<product>.jsonl`. The Halden suite
covers E1–E10, the change-order examples, boundaries (day 30/31/61, exactly $250, R6, R7,
final-sale defects) and an end-to-end run of the app against a fake world (approvals,
duplicate events, 503s, a ticket that hides instructions). For unknown clients the checks
are written by the examiner role into `<workdir>/checks/<product>/`, a directory the
builder's prompt never includes and the product repo never contains; rule coverage is
recorded in `gate/coverage-<product>.jsonl`. After release, a mutation run plants single
bugs in `rules.py` (flipped comparisons, bumped constants) and records which the checks
catch in `gate/mutations-<product>.jsonl`.

## Deployment and the traffic channel [built]

`deploy.py` runs each version as its own process (`uvicorn app:app` on a free localhost
port) from a `git archive` of its commit, so a crash in one app cannot take the front
door down and two versions can run side by side. Durable app state (pending approvals,
processed events, decisions) is in one SQLite file per product shared by all versions.
`traffic.py` passes `deliver` to the live version. A repeated `request_id` returns the
stored first answer; a repeat that arrives while the first is still running waits for the
same in-memory future, so the app is called once. Each answer records the version that
served it in `deliveries/<run>.jsonl`. If the harness restarts, the live version is
started again on the next delivery.

## How a change goes live [built]

A change order becomes a new dated period in `policy.json` (tickets opened before it keep
the old rules), a commit naming its issue and run, a gate run, then: start the new version
beside the old one → health check → switch the live pointer (one assignment) → the old
version keeps serving the deliveries it already holds and is stopped once its in-flight
count is zero → `report_change_live`. No delivery is dropped: the test sends 40 deliveries
across a switch and checks every one is handled.

## Inside the refund desk (the app)

Rules R1–R12 are plain code (`policy.py`, Decimal money, half-up cents). A model is used
only to label the ticket (which item, what the customer wants, condition, injury or legal
words) through a closed JSON schema with the ticket text delimited as data; safety words
are also matched by keywords and either source can raise a handover. Every call that
changes the world carries an idempotency key built from the order and line, never from the
request id, so a ticket re-sent under a new id cannot move money twice. Service calls are
retried with backoff on 5xx. The model endpoint is the order's gateway if given, else the
sandbox's `SIMHOURS_MODEL_*`, else DeepSeek; without any, keyword reading is used.

## Product homes

`publish.py`: on our machine the harness acts as its own GitHub App installed on an
organization (repos, issues, pushes by the app's identity); in the sandbox it pushes to
`SIMHOURS_GIT_REMOTE`. Every release commit is pushed before the release is reported.
