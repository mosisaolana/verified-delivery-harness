"""Hand tickets to the live app again after a fix, inside the running harness.

    python scripts/redo_tickets.py            # every ticket the app answered "send your order number"
    python scripts/redo_tickets.py TK-101 ... # only these

Each ticket goes through deliver once more with a new request_id ("redo:<ticket>:<unix time>", so a second redo is not answered from the cache) and the same virtual time
it first arrived at. Tickets that truly lack an order number get the same decision again, and their reply
carries the same idempotency key, so the customer is not asked twice.
"""
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.auth import sign  # noqa: E402
from harness.server import load_dotenv  # noqa: E402

load_dotenv()
import os  # noqa: E402

files = sorted((ROOT / "deliveries").glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
rows = [json.loads(l) for l in files[-1].read_text(encoding="utf-8").splitlines() if l.strip()]
first = {}
for r in rows:
    if r.get("kind") == "ticket.created" and not str(r.get("request_id", "")).startswith("redo:"):
        first.setdefault(r["request_id"], r)
want = sys.argv[1:] or [k for k, r in first.items() if "order number" in str(r.get("summary"))]
print(f"{files[-1].name}: redoing {len(want)} tickets")
secret = os.environ.get("HARNESS_SECRET", "")
for tid in want:
    r = first.get(tid, {})
    args = {"product_id": r.get("product_id", "halden-trail"), "request_id": f"redo:{tid}:{int(time.time())}", "kind": "ticket.created",
            "payload": {"ticket_id": tid}, "virtual_now": r.get("virtual_now")}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "deliver", "arguments": {k: v for k, v in args.items() if v}}}).encode()
    resp = httpx.post(f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/mcp", content=body, timeout=120,
                      trust_env=False,
                      headers={"content-type": "application/json", "accept": "application/json, text/event-stream",
                               "webhook-id": f"redo-{tid}-{int(time.time())}",
                               "authorization": f"Bearer {secret}", "x-simhours-signature": sign(secret, body)})
    try:
        out = resp.json()["result"]["structuredContent"]
        print(f"{tid}: {out.get('status')} - {out.get('summary')}")
    except Exception:  # noqa: BLE001
        print(f"{tid}: HTTP {resp.status_code} {resp.text[:200]}")
