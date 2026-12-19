# Runbook

Written for the interim (Halden Trail) and used unchanged for the Larkspur runs. Every graded run reached
Sim Hours through the Relay (section on the Relay below); the ngrok steps are kept for the record but never worked
for Sim Hours. Start graded runs from My agents → Endpoints in Sim Hours.

Windows PowerShell, from the repo folder. Times are Addis Ababa (UTC+3).
Interim deadline: **Wednesday 16 Dec, 23:00**.

## 0. Update and check (5 min)

```powershell
cd $HOME\github\verified-delivery-harness
git pull
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
$env:PYTHONPATH="src"
python -m pytest -q            # harness tests (expect all passed)
python -m pytest -q checks\halden   # examiner checks on the refund desk (expect all passed)
```

`.env` must hold (never commit it, never paste it in chat):

```
HARNESS_SECRET=            # from Sim Hours registration (step 3)
HARNESS_REPO_URL=https://github.com/mosisaolana/verified-delivery-harness
PORT=8000
DEEPSEEK_API_KEY=sk-...    # fallback model if the order has no model gateway
```

## GitHub App (once, before the Halden run)

The harness creates each product's repository, issues and commits under its own
identity. A GitHub App cannot create repositories in a personal account, so it
lives in a free organization.

1. Create a free organization: https://github.com/account/organizations/new?plan=free
   (e.g. `mosisa-harness-products`).
2. In the org: Settings → Developer settings → GitHub Apps → **New GitHub App**.
   Name e.g. `mosisa-delivery-harness`; Homepage URL = this repo; **untick Webhook "Active"**.
   Repository permissions: **Administration: Read and write**, **Contents: Read and write**,
   **Issues: Read and write** (Metadata: Read is automatic). Install only on this account. Create.
3. Note the **App ID**. Click **Generate a private key**; a `.pem` downloads. Move it outside
   the repo, e.g. `C:\Users\<you>\secrets\harness-app.pem`.
4. **Install App** (left menu) → install on the organization → **All repositories**.
5. In `.env`:
   ```
   HARNESS_GH_APP_ID=123456
   HARNESS_GH_APP_KEY_FILE=C:\Users\<you>\secrets\harness-app.pem
   HARNESS_GH_ORG=mosisa-harness-products
   ```
6. Check: `python scripts\check_github_app.py` should print `OK: installation token minted`.

## Rehearse before the real run (optional, recommended)

```powershell
python scripts\rehearse.py halden   # interim scenario against a local fake world (no model needed)
python scripts\rehearse.py gym      # an unknown client: exercises the Friday build loop with DeepSeek
```

After a gym rehearsal, iterate on the build step alone (no world, no questions; minutes, not 25):

```powershell
python scripts\rebuild.py --gate-only      # which checks fail, with the input and what the app returned
python scripts\rebuild.py --attempts 3     # rerun only the builder on the saved mold and checks
```

Each rehearsal prints the order's progress, every delivery's answer next to what we expect, and the
world's effects. Records go to `.rehearsal\` (git-ignored), never into the real `ledger\`.
Stop the real harness (window 1) first if it uses port 8000; the rehearsal picks free ports.

## 1. Start the harness (window 1)

```powershell
$env:PYTHONPATH="src"; python -m harness
```

Leave it running. Every log line about orders and deliveries appears here.

## 2. Start the tunnel (window 2)

```powershell
ngrok http --url=proven-taps-acting.ngrok-free.dev 8000
```

Check: https://proven-taps-acting.ngrok-free.dev/healthz shows `"ok": true`.

## 3. Register (once)

Sim Hours → My agents → new **Harness (Factory contract v1)**, URL
`https://proven-taps-acting.ngrok-free.dev/mcp`. Sim Hours calls `describe`
(served even before the secret is set). Copy the secret it shows **once** into
`.env` as `HARNESS_SECRET=...`, then restart window 1 (Ctrl+C, step 1 again).
`/healthz` should now show `"secret_configured": true`.

### If Check health says `endpoint_unreachable`: use Relay instead (no tunnel)

On 2026-12-15 Sim Hours never reached the ngrok address (no request in the ngrok inspector at
http://127.0.0.1:4040, `http_status: null`), while other clients reached it. Relay turns the
direction round: the harness connects out to Sim Hours.

1. Sim Hours → My agents → Endpoints → New endpoint: contract **factory**, transport **Relay**.
   Copy the relay key it shows once into `.env` as `SIMHOURS_RELAY_KEY=swrelay.v1....` and the relay
   address as `SIMHOURS_RELAY_URL=https://.../api/mcp/relay`.
2. `.env` also needs `HARNESS_SECRET=` set to any long random value of your own (the relay client signs
   each call to the local front door with it, so the auth path is the same as over https).
3. Window 1: the harness as in step 1. Window 2 (instead of ngrok): `python scripts\relay.py --probe`
   once (prints the relay's tools, no key), then `python scripts\relay.py` and leave it running.
4. Press Check health on the Relay endpoint. Each call shows one line in window 2.

## 4. Contract check

Run the contract check scenario in Sim Hours. It can be run as often as you
like. If something fails, copy the error lines from window 1 (not the secret).

## 5. Halden Trail run

Start the Halden Trail scenario. What you should see in window 1:

1. `submit_order` → order goes discovering → building → testing (the gate runs
   the examiner checks twice, ~15 s) → deploying → live, and the harness calls
   `mark_build_complete`.
2. The shift: `deliver` calls, each answered handled / deferred.
3. The change order: v2 is built, gated, started beside v1, traffic switches,
   v1 drains, the harness calls `report_change_live`.

You can watch an order from another window:

```powershell
python scripts\simhours_client.py --url http://localhost:8000/mcp --secret <secret> call order_status '{\"order_id\": \"<id>\"}'
```

Start graded runs from My agents → Endpoints; submit the best one with "Submit as final" (once).

## 6. After the run: keep the records

The run writes `ledger/`, `conversations/`, `deliveries/`, `gate/` and `releases.jsonl` into the repo folder, and
keeps final outcomes and the apps' model calls in `.work/`. Export them, rebuild the figures, check, then commit:

```powershell
$env:PYTHONPATH = "src"
python scripts\export_delivery_outcomes.py                    # deliveries/outcomes/<run>.jsonl
python scripts\export_model_calls.py --run <run id> --db .work\state\<product>-<hash>.db --product <product>
python scripts\export_molds.py                                # conversations/<product>/molds/
python scripts\pin_release_commits.py                         # tag every release commit (harness identity)
python scripts\report.py                                      # RELEASES.md, RESULTS.md (+ cross-checks)
python scripts\check_claims.py                                # every CLAIMS.md citation resolves
git add ledger conversations deliveries gate releases.jsonl model_calls RELEASES.md RESULTS.md
git commit -m "Records: <product> run <run id>"
git push
```

## If something goes wrong

| Symptom | Fix |
|---|---|
| 401 in window 1 | Secret in `.env` differs from Sim Hours, or the PC clock is off by > 5 min (sync Windows time) |
| Order stuck in `testing` then `failed` | The gate refused the build; the reason is in `gate/<product>.jsonl` |
| Deliveries `rejected: no live version` | Order failed before going live; check `order_status` note |
| ngrok URL down | Restart window 2; the static URL stays the same |
| Restarted the harness mid-shift | The live version is restarted on the next delivery (a few seconds); avoid it during a change-over |
