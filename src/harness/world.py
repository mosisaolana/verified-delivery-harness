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


def unwrap(obj: Any) -> Any:
    """The live Sim Hours world wraps answers twice: {"ok", "data", "error", "grade"} around
    {"status", "replayed", "response", "tool"}. Peel every layer; raise on a failed one."""
    for _ in range(3):
        if isinstance(obj, dict) and "ok" in obj and ("data" in obj or "error" in obj):
            if obj.get("ok") is False:
                raise WorldError(json.dumps(obj.get("error") or obj, default=str)[:500])
            obj = obj.get("data")
        elif isinstance(obj, dict) and "response" in obj and "status" in obj:
            if str(obj.get("status")).lower() not in ("ok", "success", "replayed", "accepted"):
                raise WorldError(json.dumps(obj.get("error") or obj, default=str)[:500])
            obj = obj.get("response")
        else:
            break
    return obj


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


# The brief names the factory tools world_brief / world_ask; the live Sim Hours world (2026-12-15) serves
# them as view / ask_person(persona_id). Calls are translated when the world lacks the brief's name.
ALIASES = {"world_brief": "view", "world_ask": "ask_person"}


class World:
    def __init__(self, mcp_url: str, token: str):
        self.mcp_url = mcp_url
        self.token = token
        self.schemas: dict[str, dict[str, Any]] | None = None

    async def _schemas(self) -> dict[str, dict[str, Any]]:
        if self.schemas is None:
            try:
                self.schemas = {t["name"]: t["input_schema"] or {} for t in await self.list_tools()}
            except Exception:  # noqa: BLE001 - a world that cannot list tools still gets direct calls
                log.exception("could not list world tools")
                self.schemas = {}
        return self.schemas

    async def schema(self, tool: str) -> dict[str, Any]:
        return (await self._schemas()).get(tool) or {}

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        schemas = await self._schemas()
        if schemas and tool not in schemas and ALIASES.get(tool) in schemas:
            new = ALIASES[tool]
            args = dict(args or {})
            if new == "ask_person" and "person_id" in args:
                args["persona_id"] = args.pop("person_id")
            log.info("world has no %s; calling %s", tool, new)
            tool = new
        return await self._call(tool, args)

    async def _call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with streamablehttp_client(self.mcp_url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, args or {})
        obj = _result_to_obj(result)
        if getattr(result, "isError", False):
            raise WorldError(f"{tool}: {obj}")
        try:
            return unwrap(obj)
        except WorldError as e:
            raise WorldError(f"{tool}: {e}") from None

    async def list_tools(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with streamablehttp_client(self.mcp_url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.list_tools()
        return [{"name": t.name, "description": t.description, "input_schema": t.inputSchema}
                for t in res.tools]
