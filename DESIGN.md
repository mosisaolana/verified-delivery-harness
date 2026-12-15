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

## What the gym rehearsals taught (2026-12-15)

Real-model rehearsals and replays against a fake client (`scripts/fake_gym_world.py`, Brightwater Gym) went from
a cut-off mold to 61/63, 58/63 and 39/41 (rehearsals), then 14/41 to 41/41 released (replays). Each failure was structural, so each
fix is in the harness, not in one product:

- **Model latency.** DeepSeek V4 has thinking mode on by default; builder attempts took 4–6 minutes each and a
  run about 25. Thinking is now off for every role unless `HARNESS_THINKING_<ROLE>=1`; the builder loop also
  stops at `HARNESS_BUILD_DEADLINE_S` (default 900 s) and keeps its best attempt (ledger stage `implement`,
  outcome `stopped`). `scripts/rebuild.py` replays only the gate (`--gate-only`), only the examiner review
  (`--dispute`) or only the builder (`--attempts N`) on a saved run, and never publishes.
- **One list of required fields (`facts_spec.json`).** 27 checks failed because the builder invented its own
  "required fields" and escalated inputs the examiner meant as complete. The harness now derives one list per
  delivery kind and intent (`build_loop.derive_facts_spec`): a field is required when every complete check
  input of that group carries it and either the mold's `facts_by_kind` declares it or a `*missing*` check
  leaves it out (None counts as missing). The list is found by running the checks once against a stub
  `decide()`, written into the product, and read only through the frame's `frame_facts.missing_required()`.
  The builder may not keep its own list. `tests/test_facts_spec.py` covers it.
- **`decide()` stays pure; the frame owns state.** Approval events failed because the amount was not in the
  event, and duplicate-approval checks called `decide()` twice expecting it to remember. Now the app stores the
  request's facts when it asks for approval (`ctx.save_pending`), gets them back on the approval event
  (`ctx.pending`), and passes `already_processed` as a fact (`ctx.already_processed` / `mark_processed`). The
  frame also drops a re-sent approval event with the same approval id and decision. Every builder attempt
  refreshes the frame files in the product.
- **Disputes recompute, not re-read.** The examiner kept checks that were wrong (a $25 fee for a member of
  14 months under a "first 12 months" rule) and checks no pure function could pass. A dispute now shows the
  examiner the exact input and returned value of each failing check and asks it to recompute the expected
  decision from the mold step by step before it may "keep"; checks that need state between calls or facts the
  app cannot have are "fix". The old file is kept as `test_rules.v<ts>.py.bak`, every verdict is in
  `gate/disputes-<product>.jsonl`, and money upper-bound checks the recomputation supports are never weakened.
- **Safe fallback (no shift without an app).** If the gate refuses a generated v1, the refused build is kept as
  git tag `refused-v1` and a fixed fallback (`templates/rule_app_fallback`, written by hand, not a model) is
  committed on top, smoke-checked and released as v1. It hands each customer request to a person once per
  ticket: through a hand-over tool (escalate / hand over / assign / transfer) if the world has one, else an
  internal note plus a "needs a person" ticket status (the gym world: `helpdesk_note` + `helpdesk_set_status`
  "escalated"), filling only the tools' own argument names; it never calls a money, approval, cancel, freeze or
  reply tool, and does nothing for approval events and scheduled jobs. If the world offers none of these, the
  release notes say "WITHOUT HAND-OVER TOOL", each ticket is answered "rejected: COULD NOT HAND OVER" and the
  rehearsal prints a FAIL line, so it is never silent.
- **When to repair and when to rebuild.** A repair sends whole top-level functions of rules.py (a DEFS block),
  which replace the functions of the same name, so it never fails on text matching. It runs when at most
  max(8, 25%) of the checks fail; a repair that cannot be applied is retried once, a repair that does not raise
  the passing count goes into the next repair's prompt ("did not work, try a different fix"), and only two
  non-improving repairs in a row lead to a full build (after which repairs get another chance on the best attempt).
- **Change orders build on the live code.** The examiner updates the existing checks (tests of untouched rules
  are kept; the old file stays as `test_rules.before-<order>.py.bak`), the current code is judged first, and the
  first attempt is a repair whatever the failure count. If v1 is the safe fallback, the change starts from the
  refused generated code (`refused-v1`) and removes `FALLBACK.md`. The release notes start with "SAFE FALLBACK" and `FALLBACK.md` says why.
  A refused change order still leaves the previous version live. `HARNESS_SAFE_FALLBACK=0` turns it off.
- **Repairs see the change, the config and the missing citation.** config.json is synced from the mold's
  parameters after every build and repair (a change order's new values reach the code even when a repair only
  edits rules.py); the repair prompt lists the changed rules and parameters with `change_effective_from` and the
  config keys; the bug report says that a failing `test_R<id>_...` whose outcome already looks right is missing
  R<id> in "rules". Rules that restate another carry `"refines"` in the mold, and the checks count either id as
  cited (`conftest.py`). The analyst amends an existing rule rather than adding a restating one.
- **The live path is tested too.** A clean gym run passed every check and then rejected all six real tickets
  ("Missing ticket_id or member_id"): the checks call `decide()` with flat facts, while a real delivery carries
  only the ticket id. Every build attempt now runs `handler.py` on deliveries in that minimal shape against a
  shadow world (`harness/handler_smoke.py`: read tools answer from the real world or "not found", every other
  call is recorded, never sent). An exception, or a customer message answered "rejected", fails the attempt; the
  next attempt rewrites handler.py alone (rules.py untouched), and the release gate refuses a version whose live
  path fails (then the safe fallback goes live). Builder rule: fetch what the payload lacks with read tools; a
  ticket or member that cannot be found goes to a person. `tests/test_build_loop.py::test_live_path_smoke_*`.
- **Follow-up questions are not repeated** (same person and mostly the same words, or nearly identical to anyone).
- **Zero, not null.** A money action (`apply_*`) that charges nothing is read by the checks as amount 0.0; the
  builder and examiner are told the same convention.
- **Output conventions.** Every decision cites its deciding rule, also on no-action outcomes, and a money
  action of $0 is returned as the no-money outcome.
- **Release rule:** every check of a money rule passes in both gate runs and at least 90% of all checks pass;
  the rest are released as recorded known failures. One exception, decided after a run that moved the right
  money ($0 fee) but cited R3 without R4: a money check whose only failure is its LAST assertion and that
  assertion is a rule citation (`"R4" in d["rules"]`, found from the failure's line and the test's syntax tree,
  in every gate run) moved the right money and is released as a known `citation_only` failure
  (`gate.py::_citation_only`, `tests/test_gate_policy.py`). A citation assert before an amount assert does not
  qualify, because the amount was never checked.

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

**Swapped date arguments (R5, 2026-12-15).** The gym builder wrote `dates.within_months(request_date, joined, 12)`.
With the dates swapped the helper answered True for every request, so exactly 12 months still charged $25. The
builder then insisted its code was right through three repairs and a full rebuild. `within_months` now raises a
plain "arguments look swapped" error when `at` is before `start`. The failing check then shows the repair the exact
line to fix, and the builder and repair prompts state the order (earlier date first).

## What the live Halden run taught (2026-12-15)

- The brief's tool names and answer shapes were not the live ones. The live world answers `{ok, data, error, grade}`;
  service tools put a second layer inside, `{status, replayed, response, tool}`; orders key their lines by line id;
  tickets nest under `ticket`; persona answers come as `{persona_id, reply}`. Both world clients now peel every layer
  (`harness/world.py: unwrap`, `templates/refund_desk/worldapi.py: _raw`), and `scripts/fake_halden_world.py`
  answers in these shapes so rehearsals test them.
- Read-only inspection scripts paid for themselves: `scripts/world_tools.py` (tools and schemas) and
  `scripts/peek_ticket.py` (a ticket, its order and returns, read exactly as the app reads them).
- Discovery asked 12 generic questions and surfaced 6 of 17 hidden requirements. Each persona answers a question
  with the rule it matches, so discovery now asks each persona's suggested questions plus one question per policy
  area (`discovery.REFUND_DESK_TOPICS`), passing a topic to a second person when the first answer has nothing
  concrete, within the 60-question cap; it also reads every policy page into the conversation record.
- The relay handled one item at a time; it now handles up to 8 at once (`--parallel`), because availability is
  graded per case against a deadline.
- Practice smoke (`orders._practice_smoke`): before `mark_build_complete`, up to four of the world's practice
  tickets (TK-101..) go through the deployed version in its own process and state DB with the factory token, then
  `practice_reset`. If the app cannot read them (service errors, or "send your order number" for every ticket that
  has an order id), the order is HELD and fails before the release: phase 1's clock is frozen until
  `mark_build_complete`, so a fix and `scripts/rerun_order.py` cost no tickets. A re-run reuses the answers already
  recorded for that order, because the world counts 60 questions per order. Result in `gate/<product>.jsonl`.
- A retry tool must not reuse request ids: the harness answers a repeated request_id from its cache, by design.
