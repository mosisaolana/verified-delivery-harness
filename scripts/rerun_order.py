"""Re-run an order that FAILED (or was left half-done by a harness restart), inside the running harness, with the same arguments Sim Hours sent.

    python scripts/rerun_order.py halden-order-1

It sends submit_order again to the local front door (signed with HARNESS_SECRET). The harness answers as before
and, because the order is in state failed, starts its work again. Live runs only need this after a harness fix.
"""
import json
import sqlite3
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.auth import sign  # noqa: E402
from harness.server import Settings, load_dotenv  # noqa: E402

load_dotenv()
import os  # noqa: E402

oid = sys.argv[1]
db = sqlite3.connect(str(Settings().workdir / "harness.db"))
db.row_factory = sqlite3.Row
o = db.execute("select * from orders where order_id=?", (oid,)).fetchone()
if not o:
    raise SystemExit(f"no order {oid}")
print(f"order {oid}: state {o['state']}, stage {o['stage']}")
args = {"order_id": oid, "kind": o["kind"], "run_id": o["run_id"], "product_id": o["product_id"],
        "client_name": o["client_name"], "request_text": o["request_text"],
        "world": json.loads(o["world_json"] or "null"), "virtual_now": o["virtual_now"],
        "model_gateway": json.loads(o["gateway_json"]) if o["gateway_json"] else None}
body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "submit_order", "arguments": {k: v for k, v in args.items() if v is not None}}}).encode()
secret = os.environ.get("HARNESS_SECRET", "")
r = httpx.post(f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/mcp", content=body, timeout=30, trust_env=False,
               headers={"content-type": "application/json", "accept": "application/json, text/event-stream",
                        "webhook-id": f"rerun-{oid}-{int(time.time())}",
                        "authorization": f"Bearer {secret}", "x-simhours-signature": sign(secret, body)})
print(r.status_code, r.text[:300])
