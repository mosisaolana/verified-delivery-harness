"""Read live tickets (and their orders) the way the Halden app does, and print what comes back.
Read-only: only helpdesk_get_ticket and payments_get_order are called. Tokens are never printed.

    python scripts/peek_ticket.py TK-101 TK-102
"""
import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "templates" / "refund_desk"))
from harness.server import Settings, load_dotenv  # noqa: E402
from worldapi import WorldAPI  # noqa: E402


def redact(x) -> str:
    return re.sub(r"swanrun\.[A-Za-z0-9._\-]+", "[token]", json.dumps(x, indent=1, default=str))


async def main() -> None:
    load_dotenv()
    db = sqlite3.connect(str(Settings().workdir / "harness.db"))
    oid, wj = db.execute("select order_id, world_json from orders where world_json like '%mcp_url%' "
                         "and kind='new_product' order by rowid desc limit 1").fetchone()
    w = json.loads(wj)
    print(f"order {oid}; app token {'set' if w.get('app_token') else 'MISSING'}")
    api = WorldAPI(w["mcp_url"], w.get("app_token", ""))
    # First exactly as the app does it: schemas, argument fitting, retries.
    import logging
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for tid in (sys.argv[1:] or ["TK-101"])[:1]:
        try:
            got = await api.call("helpdesk_get_ticket", ticket_id=tid)
            print(f"app-style call OK, type {type(got).__name__}, keys {list(got)[:10] if isinstance(got, dict) else '-'}")
        except Exception as e:  # noqa: BLE001
            print(f"app-style call FAILED: {type(e).__name__}: {redact(str(e))[:600]}")
        for c in api.calls:
            print("  call:", redact({k: v for k, v in c.items()})[:600])
        print(f"schemas loaded: {len(api.schemas)}; helpdesk_get_ticket schema: "
              f"{json.dumps(api.schemas.get('helpdesk_get_ticket'))[:300]}")
    for tid in sys.argv[1:] or ["TK-101"]:
        for tool, args in (("helpdesk_get_ticket", {"ticket_id": tid}),):
            try:
                out = await api._raw(tool, args)
            except Exception as e:  # noqa: BLE001
                out = f"ERROR {type(e).__name__}: {e}"
            print(f"\n== {tool} {tid} ->\n{redact(out)}")
            order_id = out.get("order_id") if isinstance(out, dict) else None
            if isinstance(out, dict) and isinstance(out.get("ticket"), dict):
                order_id = out["ticket"].get("order_id")
            if order_id:
                try:
                    o = await api._raw("payments_get_order", {"order_id": order_id})
                except Exception as e:  # noqa: BLE001
                    o = f"ERROR {type(e).__name__}: {e}"
                print(f"\n== payments_get_order {order_id} ->\n{redact(o)}")
            cust = (out.get("ticket") or {}).get("customer") if isinstance(out, dict) else None
            if cust:
                try:
                    c = await api._raw("helpdesk_customer_returns", {"customer": cust, "days": 90})
                except Exception as e:  # noqa: BLE001
                    c = f"ERROR {type(e).__name__}: {e}"
                print(f"\n== helpdesk_customer_returns {cust} ->\n{redact(c)}")


asyncio.run(main())
