# Design

Two pages on how the harness works. What rehearsals and live runs taught us is in [LESSONS.md](LESSONS.md);
what we claim and where it stops holding is in [CLAIMS.md](CLAIMS.md).

## Front door

One MCP server (`src/harness/server.py`, streamable HTTP, stateless, JSON) at `POST /mcp` implements Factory
contract v1: `describe`, `submit_order`, `order_status` and `deliver`. A plain ASGI middleware checks every call
before MCP sees it (`auth.py`): `Authorization: Bearer` plus an HMAC-SHA256 signature of `"<t>.<body>"` within
±300 s, or a Standard Webhooks signature; comparisons are constant-time. Until a secret is set only `describe` is
served, because Sim Hours reads `describe` before it shows the secret. `submit_order` stores the order (the same
`order_id` twice is one order) and answers in milliseconds; the work runs in the background, one build at a time
per product. A repeated webhook id gets its first answer back (`webhook_replies` table).

**Reaching it.** Sim Hours could not reach our ngrok address, so `scripts/relay.py` connects out to the Sim Hours
relay, takes inbox items (calls, health probes, webhooks), runs each on the local front door, signed like any call,
and replies once. It handles up to 8 items at a time, acks an item only after its work is done (a relay that dies
mid-item gets the item back after 30 s) and leaves a webhook that finds no live product un-acked so it comes again.
World webhooks (`approval.decided`, `refund.settled`) enter at `/inbound` and become deliveries with request id
`wh:<webhook id>`, so they get the same exactly-once handling as tickets.

## Discovery and the mold

`discovery.py` reads the world's personas and policy pages, then asks each person their suggested questions, the
questions for their role (operations, finance, support, IT) and one open question; for a known kind of product it
then asks one question per rule area to the likely owner. An answer only counts when it is concrete and new:
time-stamped small talk, "ask me about ..." deflections and repeats move the topic to the next person, the same
question in other words is never asked twice, and the topics a person names in a deflection are asked next. The cap
is 60 questions per order; a re-run of the same order in the same run reuses its recorded answers. Every question
and answer goes to `conversations/<product>/<order>.jsonl` as it happens. The mold (`mold.json` in the product repo)
records each parameter with its source (person, question, quoted words) or `"default": true` with the reason.

## Stages and routing

Each order runs discover → implement → evaluate (gate) → deploy; each stage run is one line in
`ledger/<product>.jsonl` (order, run, stage, harness, model, tokens, cost, time, outcome, commit).

- **A known product (Halden Trail):** implement fills the refund-desk template from the mold, with no model. The
  rules are known and money must be exact to the cent, so code is cheaper and safer than generation.
- **An unknown client (`build_loop.py`):** an analyst role asks follow-ups and writes the mold with a
  facts → decision interface; an examiner role writes checks from the mold alone; a builder role writes `rules.py`,
  `handler.py` and `config.json` inside a fixed frame (`templates/rule_app`: health, deliver, duplicate events,
  locks, retries, closed-schema reading of customer text). After a failed gate the builder gets a bug report (failing
  check names, rule texts, the inputs its code got and what it returned), never the expected values. A check that
  fails twice goes back to the examiner, who keeps, fixes or drops it, or asks the client. If the gate still refuses,
  a safe fallback v1 hands every request to a person, so the shift is served without unsafe money moves.
- **Models:** each role can be routed to its own model (`HARNESS_MODEL_<ROLE>`). The endpoint is the order's
  metered model service when offered, else the sandbox's `SIMHOURS_MODEL_*`, else DeepSeek (`modelcfg.py`). When
  nobody names a model, one the service lists is chosen. Harness calls stop at 80% of `SIMHOURS_BUDGET_USD` to
  leave the rest for the shift. Routing changes go to `routing.jsonl` with reason and measured effect; none have been
  made in a graded run yet.

## Checks and the gate

**Where the checks live.** All checks live in this harness repository, never in a product repository and never in
a builder's prompt; there is no separate checks repository. The Halden suite is hand-written in `checks/halden/`.
For an unknown client the examiner writes the suite at run time into the harness's work folder
(`<workdir>/checks/<product>/`, git-ignored, outside the product repo the builder edits); after a run we copy the
suite the gate last used into `checks/<product>/` (Larkspur: `checks/larkspur-pantry/`, earlier versions as `.bak`).
`gate.py` exports the commit to its own folder and runs the suite in a separate process against it twice, so
money-moving checks run more than once; a version is released only if both runs pass (for generated apps: every
money-rule check passes and at least 90% overall, with the rest recorded as known failures). One exception: if
money checks of at most `HARNESS_MAX_QUARANTINE` (default 2) rules still fail, and not of every money rule, the version
is released with those rules **quarantined**: any decision citing them, or matching a failing check's inputs, is
handed to a person instead of moving money (`quarantine.json`, `templates/rule_app/ctx.py` `quarantine_decide`;
used once, Larkspur run 8's v5, CLAIMS G37). A check that errors counts as a failure, a suite that did not run as a
whole refuses the release, and a missing suite refuses unless `HARNESS_ALLOW_UNGATED=1` (audit of 2026-12-21). Decisions go to
`gate/<product>.jsonl`, rule coverage to `gate/coverage-<product>.jsonl`, and a mutation run that plants single bugs
in `rules.py` records which ones the checks catch (`gate/mutations-<product>.jsonl`). The Halden suite has 29 checks:
the brief's examples, the change-order examples, boundaries (day 30/31/61, exactly $250, caps, incomplete returns,
final-sale defects) and an end-to-end run against a fake world (approvals, duplicate events, 503s, a ticket that
hides instructions). Before a first release, a practice check sends the world's practice tickets through the new
version and holds the release if it cannot read them.

## Deployment and the traffic channel

`deploy.py` runs each version as its own process (`uvicorn app:app` on a free local port) from a `git archive` of
its commit, so a crashing app cannot take the front door down and two versions can run side by side. App state
(pending approvals, processed events, decisions) is one SQLite file per product and run, shared by that run's
versions; a new run never sees an earlier run's decisions. `traffic.py` passes each `deliver` to the live version.
A repeated `request_id` (within a run) returns the stored first answer; a repeat that arrives while the first is
still running waits on the same future, so the app is called once. Every world call that changes something carries
an idempotency key built from the order and line, not the request id, so a ticket re-sent under a new id moves no
money twice. A passing world error answers `deferred` and is retried in the background (5 to 80 s). Each answer
records the version that served it and its time in `deliveries/<run>.jsonl`. A delivery that misses the answer
deadline (25 s, under the relay's ~35 s lease) is answered `deferred` and finished in the background; its final
outcome is kept in the harness database and exported to `deliveries/outcomes/<run>.jsonl`. After a harness restart the live
version is started again from its folder on the next delivery.

## How a change goes live

A change order becomes a new dated period in `policy.json` (tickets opened before it keep the old rules), then a
commit naming its issue and run, then the gate. The new version starts beside the old one and passes a health check.
The live pointer then switches in one assignment. The old version finishes the deliveries it already holds and stops
when its in-flight count reaches zero, and the harness calls `report_change_live`. A test sends 40 deliveries across
a switch and checks every one is handled. In Halden run 2, v2 went live about seven minutes after v1, with no failed
delivery during the switch.

## Product homes

`publish.py`: on our machine the harness acts as its own GitHub App on the organization `mosisa-harness-products`
(repository, issues and pushes by the app's identity, `delivery-harness[bot]`); in the sandbox it pushes to
`SIMHOURS_GIT_REMOTE`. Every release commit is pushed before the release is reported. A new run rebuilds the product
and force-pushes `main`, so each release commit is also tagged `<run id[:8]>-<version>`, which keeps every release
in the remote (added for Final 3, after we found earlier runs' releases had dropped off `main`: CLAIMS G28).

## Records and figures

Each stage run, conversation turn, gate decision, delivery and release is appended to a JSONL file as it happens
(`records.py`). `scripts/report.py` builds RELEASES.md and RESULTS.md from those files only and ends RESULTS.md with
cross-checks: each release has a passing gate line and a deploy line for the same commit in the same run, every
version that served a delivery was released in that run, and every first answer has a final outcome.
