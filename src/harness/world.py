"""Client for the Sim Hours world's MCP server (world_brief, world_ask, mark_build_complete, ...).

The harness uses the *factory* token. Product apps get the *app* token and talk
to the live services themselves; the harness never moves money.
"""
from __future__ import annotations

import asyncio
import re
import json
import logging
import os
from typing import Any

import httpx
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


CALL_TIMEOUT_S = float(os.environ.get("HARNESS_WORLD_CALL_TIMEOUT_S", "30"))  # Sim Hours advice: ~30 s


def transient(e: BaseException, depth: int = 0) -> bool:
    """A network failure or a 5xx from the world, anywhere in the exception (groups and causes included)."""
    if depth > 6 or e is None:
        return False
    if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
        return False
    if isinstance(e, (httpx.TransportError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(e, httpx.HTTPStatusError) and e.response is not None and e.response.status_code >= 500:
        return True
    if type(e).__name__ == "McpError" and re.search(r"internal|the call failed|try again|unavailable|timed? ?out",
                                                    str(e), re.I):
        return True  # Larkspur run 5: Sim Hours answered "internal: the call failed; try again" during its outage
    for sub in getattr(e, "exceptions", None) or []:
        if transient(sub, depth + 1):
            return True
    return transient(e.__cause__ or e.__context__, depth + 1) if (e.__cause__ or e.__context__) else False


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
                return {}  # not cached: the next call lists again (a failed list must not disable the aliases)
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
        # Larkspur run 2 (2026-12-18): the order failed twice at the first world call on a Sim Hours ConnectTimeout
        # and a 502 Bad Gateway. Transport errors and 5xx answers are retried with backoff (4 tries, ~14 s).
        delay = 2.0
        for attempt in range(4):
            try:
                # A hung handshake (Larkspur run 3: initialize with the run token hung 30 min) is cut after 90 s
                # and retried on a fresh connection instead of holding the order for the client's 5 min read.
                return await asyncio.wait_for(self._call_once(tool, args), CALL_TIMEOUT_S)
            except BaseException as e:  # noqa: BLE001 - the MCP client raises ExceptionGroups
                if attempt == 3 or not transient(e):
                    raise
                log.warning("world %s failed (%s); retry %d in %.0f s", tool, type(e).__name__, attempt + 1, delay)
                await asyncio.sleep(delay)
                delay *= 2

    async def _call_once(self, tool: str, args: dict[str, Any] | None = None) -> Any:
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
        delay = 2.0
        for attempt in range(4):
            try:
                return await asyncio.wait_for(self._list_tools_once(), CALL_TIMEOUT_S)
            except BaseException as e:  # noqa: BLE001
                if attempt == 3 or not transient(e):
                    raise
                log.warning("world list_tools failed (%s); retry %d in %.0f s", type(e).__name__, attempt + 1, delay)
                await asyncio.sleep(delay)
                delay *= 2
        return []

    async def _list_tools_once(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with streamablehttp_client(self.mcp_url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.list_tools()
        return [{"name": t.name, "description": t.description, "input_schema": t.inputSchema}
                for t in res.tools]
