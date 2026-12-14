"""Act like Sim Hours: call the front door with Bearer + HMAC-signed MCP requests.

    python scripts/simhours_client.py --url http://localhost:8000/mcp --secret S describe
    python scripts/simhours_client.py ... call order_status '{"order_id": "o1"}'

Used by the tests and for checking a deployed front door before registering it.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from harness.auth import sign  # noqa: E402


class SimHoursSigner(httpx.Auth):
    requires_request_body = True

    def __init__(self, secret: str):
        self.secret = secret

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self.secret}"
        request.headers["X-SimHours-Signature"] = sign(self.secret, request.content or b"")
        yield request


async def call(url: str, secret: str, tool: str, args: dict | None = None):
    async with streamablehttp_client(url, auth=SimHoursSigner(secret)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(tool, args or {})
    if res.structuredContent:
        return res.structuredContent
    items = [json.loads(c.text) for c in res.content if getattr(c, "type", "") == "text"]
    return items[0] if len(items) == 1 else items


async def list_tools(url: str, secret: str):
    async with streamablehttp_client(url, auth=SimHoursSigner(secret)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return [t.name for t in (await s.list_tools()).tools]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", required=True)
    p.add_argument("--secret", required=True)
    p.add_argument("cmd", choices=["describe", "tools", "call"])
    p.add_argument("tool", nargs="?")
    p.add_argument("args", nargs="?", default="{}")
    a = p.parse_args()
    if a.cmd == "tools":
        print(asyncio.run(list_tools(a.url, a.secret)))
    elif a.cmd == "describe":
        print(json.dumps(asyncio.run(call(a.url, a.secret, "describe")), indent=2))
    else:
        print(json.dumps(asyncio.run(call(a.url, a.secret, a.tool, json.loads(a.args))), indent=2))


if __name__ == "__main__":
    main()
