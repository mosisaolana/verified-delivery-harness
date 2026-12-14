"""Client for the Sim Hours world's MCP server (world_brief, world_ask, mark_build_complete, ...).

The harness uses the *factory* token. Product apps get the *app* token and talk
to the live services themselves; the harness never moves money.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

log = logging.getLogger("harness.world")


class WorldError(RuntimeError):
    pass


def _result_to_obj(result: Any) -> Any:
    if getattr(result, "structuredContent", None):
        sc = result.structuredContent
        # FastMCP-style servers wrap non-object results as {"result": ...}
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    texts = [c.text for c in (result.content or []) if getattr(c, "type", "") == "text"]
    parsed = []
    for t in texts:
        try:
            parsed.append(json.loads(t))
        except (json.JSONDecodeError, TypeError):
            parsed.append(t)
    if not parsed:
        return None
    return parsed[0] if len(parsed) == 1 else parsed


class World:
    def __init__(self, mcp_url: str, token: str):
        self.mcp_url = mcp_url
        self.token = token

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with streamablehttp_client(self.mcp_url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, args or {})
        obj = _result_to_obj(result)
        if getattr(result, "isError", False):
            raise WorldError(f"{tool}: {obj}")
        return obj

    async def list_tools(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with streamablehttp_client(self.mcp_url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.list_tools()
        return [{"name": t.name, "description": t.description, "input_schema": t.inputSchema}
                for t in res.tools]
