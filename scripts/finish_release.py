"""Finish an order whose version is already LIVE but whose mark_build_complete call to Sim Hours failed.

    python scripts/finish_release.py larkspur-order-1

Larkspur run 2 (2026-12-18): v1 passed the gate and went live, then mark_build_complete failed on Sim Hours
502s. A rerun would rebuild v1 from scratch; this sends only the missing call, with the release the harness
would have sent (live version of this run, its commit, repo, webhook/health endpoints), then marks the order
live. Tokens are never printed. Run it beside the running harness.
"""
import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.server import Settings, load_dotenv  # noqa: E402

load_dotenv()
from harness.orders import app_endpoints  # noqa: E402
from harness.publish import Publisher  # noqa: E402
from harness.records import Records  # noqa: E402
from harness.world import World  # noqa: E402

oid = sys.argv[1]
settings = Settings()
db = sqlite3.connect(str(settings.workdir / "harness.db"), timeout=30)
db.row_factory = sqlite3.Row
o = db.execute("select * from orders where order_id=?", (oid,)).fetchone()
if not o:
    raise SystemExit(f"no order {oid}")
print(f"order {oid}: state {o['state']}, stage {o['stage']}, run {o['run_id']}")
if o["state"] == "live":
    raise SystemExit("already live: nothing to do")
v = db.execute("select * from versions where product_id=? and run_id=? and state='live' order by live_at desc",
               (o["product_id"], o["run_id"])).fetchone()
if not v:
    raise SystemExit("no LIVE version of this run: use scripts/rerun_order.py instead")
world_info = json.loads(o["world_json"] or "{}")
pid, version, commit = o["product_id"], v["version"], v["commit_sha"]
repo_url = Publisher().repo_url(pid)
release = {"product_id": pid, "version": version, "repo_url": repo_url, "commit_sha": commit,
           "notes": f"rule_app; released by scripts/finish_release.py after mark_build_complete failed on Sim Hours "
                    f"errors (run {o['run_id']})", **app_endpoints(world_info)}
sent = {k: val for k, val in release.items()
        if val is not None and not (k == "repo_url" and not str(val).startswith("https://"))}
print(f"sending mark_build_complete: {version} {commit[:10]} webhook={'webhook_url' in sent}")
world = World(world_info["mcp_url"], world_info.get("factory_token", ""))
for attempt in range(6):
    try:
        out = asyncio.run(world.call("mark_build_complete", {"order_id": oid, "release": sent}))
        break
    except BaseException as e:  # noqa: BLE001
        print(f"attempt {attempt + 1} failed: {type(e).__name__}: {str(e)[:200]}")
        if attempt == 5:
            raise SystemExit("Sim Hours still failing: wait a minute and run this again")
        time.sleep(15)
print("world answered:", json.dumps(out, default=str)[:400])
Records(settings.records_dir).release({**release, "run_id": o["run_id"], "order_id": oid, "kind": "new_product"})
db.execute("update orders set state='live', stage='live', note=?, release_json=?, updated_at=? where order_id=?",
           (f"{version} live", json.dumps(release), time.time(), oid))
db.commit()
print(f"order {oid} is live ({version})")
