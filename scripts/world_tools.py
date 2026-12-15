"""Print the tools the Sim Hours world offers this run (names, descriptions, inputs). Tokens are never printed.

    python scripts/world_tools.py              # the newest order's world, factory token
    python scripts/world_tools.py --app        # the same world with the app token
"""
import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.server import Settings, load_dotenv  # noqa: E402
from harness.world import World  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", action="store_true")
    ap.add_argument("--order", default=None)
    ap.add_argument("--call", nargs="*", default=None,
                    help="read-only tools to call and print, e.g. --call view policy_list")
    a = ap.parse_args()
    load_dotenv()
    db = sqlite3.connect(str(Settings().workdir / "harness.db"))
    q = "select order_id, world_json from orders " + ("where order_id=?" if a.order else
                                                     "where world_json like '%mcp_url%' order by rowid desc limit 1")
    oid, wj = db.execute(q, (a.order,) if a.order else ()).fetchone()
    w = json.loads(wj)
    print(f"order {oid}; world keys {sorted(w)}; mcp_url {w.get('mcp_url')}; inbound_url "
          f"{'set' if w.get('inbound_url') else 'none'}")
    world = World(w["mcp_url"], w.get("app_token" if a.app else "factory_token", ""))
    if a.call is not None:
        for name in a.call or ["view", "policy_list"]:
            try:
                out = await world.call(name, {})
            except Exception as e:  # noqa: BLE001
                out = f"ERROR {e!r}"
            print(f"\n== {name} ->\n{json.dumps(out, indent=1, default=str)}")
        return
    for t in await world.list_tools():
        print(f"\n== {t['name']}\n{(t['description'] or '').strip()}\ninput: {json.dumps(t['input_schema'])}")


asyncio.run(main())
