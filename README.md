# Verified Delivery Harness (TRP2 Week 2)

A delivery harness that takes a client's order through an MCP front door
(Factory contract v1), builds and releases a product app, and serves the
app's live traffic with exactly-once, versioned, blue-green delivery.

Status: **Phase 1** (front door + traffic channel + blue-green switch, with a
generic placeholder app). The Halden Trail refund app is Phase 2.

## Run it

```powershell
# Windows PowerShell (Python 3.11+)
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
$env:PYTHONPATH = "src"
$env:HARNESS_SECRET = "<registration secret from Sim Hours>"   # leave unset before registering
python -m harness            # serves http://localhost:8000/mcp  (health: /healthz)
```

```bash
# Linux / macOS / Docker
PYTHONPATH=src HARNESS_SECRET=... python -m harness
docker build -t harness . && docker run -p 8000:8000 -e HARNESS_SECRET=... harness
```

Expose it over https (e.g. `ngrok http --url=<your-static-domain> 8000`) and
register `https://<domain>/mcp` in Sim Hours → My agents → Harness.

Check a running front door the way Sim Hours calls it:

```bash
python scripts/simhours_client.py --url http://localhost:8000/mcp --secret $HARNESS_SECRET describe
```

## Tests

`pytest` runs the HMAC/Bearer unit tests and a full Factory contract walk
against a fake world: describe, duplicate submit_order, order_status until
live, duplicate deliver, and a change order with 40 deliveries sent during the
blue-green switch (none may fail, later ones must be served by v2).

## Layout

| Path | What |
|---|---|
| `src/harness/server.py` | MCP front door, the four contract tools, auth middleware |
| `src/harness/auth.py` | Bearer + HMAC-SHA256 signature verification |
| `src/harness/orders.py` | Order pipeline (background), change orders |
| `src/harness/deploy.py` | Runs each version as its own process; drain and stop |
| `src/harness/traffic.py` | deliver → live version, idempotent on request_id |
| `src/harness/records.py` | ledger/, conversations/, deliveries/, releases.jsonl |
| `templates/generic_app` | Phase-1 placeholder product app |

## Credits

Built on the MCP Python SDK (`mcp`), Starlette/FastAPI, uvicorn and httpx.
All code in this repository was written for this project (by Mosisa with
Claude Code); no third-party code is copied in.
