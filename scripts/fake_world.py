"""A tiny stand-in for a Sim Hours world (only for local tests): records what the harness calls."""
from __future__ import annotations

import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

CALLS: list[dict[str, Any]] = []
mcp = FastMCP("fake-world", stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


@mcp.tool()
def world_brief() -> dict:
    CALLS.append({"tool": "world_brief"})
    return {"request_text": "test request", "people": [{"person_id": "rosa", "role": "head of ops"}]}


@mcp.tool()
def world_clock() -> dict:
    return {"virtual_now": "2026-12-14T09:00:00Z", "phase": "build"}


@mcp.tool()
def mark_build_complete(order_id: str, release: dict) -> dict:
    CALLS.append({"tool": "mark_build_complete", "order_id": order_id, "release": release})
    return {"ok": True}


@mcp.tool()
def report_change_live(order_id: str, version: str, commit_sha: str) -> dict:
    CALLS.append({"tool": "report_change_live", "order_id": order_id, "version": version})
    return {"ok": True}


@mcp.tool()
def calls() -> list:
    return CALLS


app = mcp.streamable_http_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8100")))
