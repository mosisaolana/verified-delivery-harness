"""A local stand-in for the Sim Hours relay (swan-relay), for crash/restart tests of scripts/relay.py.

Behaviour as the relay documents it (scripts/relay.py header): endpoint_inbox_next hands out the oldest item that
is neither acked nor leased; an item handed out and not acked is handed out again after LEASE_S (30 s live, short
here); an acked item is not handed out again; endpoint_reply keeps the FIRST answer per message_id and says
"duplicate" after that. test_* tools enqueue items and read what happened.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

LEASE_S = float(os.environ.get("FAKE_RELAY_LEASE_S", "2"))
mcp = FastMCP("swan-relay-fake", stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
Q: list[dict[str, Any]] = []
S: dict[str, Any] = {"leased": {}, "acked": set(), "replies": {}, "handed": [], "dup_replies": 0}


def _next() -> dict | None:
    now = time.time()
    for it in Q:
        mid = it["message_id"]
        if mid in S["acked"] or mid in S["replies"]:
            continue
        if S["leased"].get(mid, 0) > now:
            continue
        S["leased"][mid] = now + LEASE_S
        S["handed"].append(mid)
        return it
    return None


@mcp.tool()
async def endpoint_inbox_next(wait_s: float = 0) -> dict:
    end = time.time() + min(float(wait_s or 0), 25)
    while True:
        it = _next()
        if it or time.time() >= end:
            return {"item": it}
        await asyncio.sleep(0.1)


@mcp.tool()
def endpoint_inbox_ack(message_id: str) -> dict:
    S["acked"].add(message_id)
    return {"status": "acked"}


@mcp.tool()
def endpoint_reply(message_id: str, output: dict | None = None, error: dict | None = None) -> dict:
    if message_id in S["replies"]:
        S["dup_replies"] += 1
        return {"status": "duplicate"}
    S["replies"][message_id] = {"output": output, "error": error}
    return {"status": "accepted"}


@mcp.tool()
def test_enqueue(items: list[dict]) -> dict:
    Q.extend(items)
    return {"ok": True}


@mcp.tool()
def test_state() -> dict:
    return {"handed": S["handed"], "acked": sorted(S["acked"]), "replies": S["replies"],
            "dup_replies": S["dup_replies"]}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8300")), log_level="warning")
