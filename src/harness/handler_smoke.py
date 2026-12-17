"""Run a product's handler.py on sample deliveries against a SHADOW world, in the product directory.

    python -m harness.handler_smoke <samples.json>      (cwd = the exported product; prints one JSON line each)

The shadow world passes READ tools (get / read / list / search / lookup / find / fetch ...) to the real world when
WORLD_MCP_URL is set, and records every other tool call without sending it, so nothing changes in the world.
If the world is not reachable, reads answer {"error": "not found"}. The checks the harness applies to the output:
no exception, and a customer message is never answered "rejected" (an unknown ticket or member goes to a person).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import traceback

READ = re.compile(r"^(get|read|list|search|lookup|find|fetch|query|describe|view|show)(_|$)|"
                  r"_(get|read|list|search|lookup|find|fetch|query|describe|view|show)(_|$)", re.I)


async def main(samples_path: str) -> None:
    sys.path.insert(0, os.getcwd())
    from ctx import Ctx  # noqa: E402  (the product's frame)
    from state import State
    from worldapi import WorldAPI
    try:
        import rules
        from ctx import track_decisions
        track_decisions(rules)  # before handler imports decide: the smoke sees what was decided
    except ImportError:
        pass
    import handler

    class Shadow(WorldAPI):
        def __init__(self):
            super().__init__()
            self.writes: list[dict] = []
            self.reads: list[dict] = []

        async def call(self, tool, attempts=2, **wanted):
            if READ.search(tool):
                if not self.enabled:
                    self.reads.append({"tool": tool, "args": wanted, "result": "not found (no world)"})
                    return {"error": "not found"}
                try:
                    out = await WorldAPI.call(self, tool, attempts=attempts, **wanted)
                except Exception as e:  # noqa: BLE001  a sample id the world does not know
                    out = {"error": str(e)[:200]}
                self.reads.append({"tool": tool, "args": wanted})
                return out
            self.writes.append({"tool": tool, "args": {k: v for k, v in wanted.items()}})
            return {"ok": True, "shadow": True, "id": f"shadow-{len(self.writes)}"}

    samples = json.loads(open(samples_path, encoding="utf-8").read())
    cfg = json.loads(open("config.json", encoding="utf-8").read())
    for s in samples:
        db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db.close()
        world = Shadow()
        ctx = Ctx(world, State(db.name, "smoke"), cfg, s.get("virtual_now") or "2026-12-18T09:00:00Z", "smoke-1")
        ctx.kind = s["kind"]
        out = {"kind": s["kind"], "payload": s["payload"]}
        try:
            res = await asyncio.wait_for(handler.handle(s["kind"], s["payload"], ctx), timeout=90)
            out.update({"status": res.get("status"), "summary": str(res.get("summary", ""))[:300]})
        except Exception as e:  # noqa: BLE001
            out.update({"status": "error", "error": f"{type(e).__name__}: {e}"[:300],
                        "trace": traceback.format_exc()[-800:]})
        out.update({"writes": [w["tool"] for w in world.writes], "reads": [r["tool"] for r in world.reads]})
        unpaid = ctx.unpaid() if hasattr(ctx, "unpaid") and out.get("status") not in ("error", "deferred") \
            and not str(s["kind"]).startswith("schedule") else None  # same kinds as the live check (app.py)
        if unpaid:
            out["unpaid"] = {k: unpaid.get(k) for k in ("action", "amount", "rules")}
        print(json.dumps(out, default=str), flush=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
