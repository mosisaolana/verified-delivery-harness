"""Relay transport: the harness connects OUT to Sim Hours instead of being called on a public URL.

Use it when Sim Hours cannot reach your https address (for example an ngrok tunnel it does not call).
Register a second endpoint in Sim Hours with transport Relay; it shows a relay key (swrelay.v1.<agent>.<token>)
once and the relay MCP address. Put both in .env:

    SIMHOURS_RELAY_URL=https://<sim hours host>/api/mcp/relay
    SIMHOURS_RELAY_KEY=swrelay.v1....            (never commit or paste it)

Then, with the harness running on this machine (python -m harness), run in a second window:

    python scripts/relay.py --probe     # prints the relay's tools and their inputs (no key printed)
    python scripts/relay.py             # the loop: take the next call, run it on the local harness, reply, ack

Each relayed call is passed to the local front door (http://127.0.0.1:$PORT/mcp) exactly as an https call
would arrive, signed locally with HARNESS_SECRET, so describe / submit_order / order_status / deliver go
through the same code, ledger and idempotency as on the https path. Nothing here decides anything.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from harness.auth import sign  # noqa: E402
from harness.server import load_dotenv  # noqa: E402

ID_KEYS = ("delivery_id", "message_id", "item_id", "call_id", "inbox_id", "relay_id", "id")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _pick(tools: dict, *words: str, avoid: tuple[str, ...] = ()) -> str | None:
    for w in words:
        for name in tools:
            if w in name and not any(a in name for a in avoid):
                return name
    return None


def _content(result) -> Any:
    """A tool result as data: structured content if given, else the JSON (or text) of its text parts."""
    sc = getattr(result, "structuredContent", None)
    if sc is not None:
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    texts = [c.text for c in (getattr(result, "content", None) or []) if getattr(c, "type", "") == "text"]
    joined = "\n".join(texts).strip()
    if not joined:
        return None
    try:
        return json.loads(joined)
    except ValueError:
        return joined


def _items(got: Any) -> list[dict]:
    if not got:
        return []
    if isinstance(got, list):
        return [g for g in got if isinstance(g, dict)]
    if isinstance(got, dict):
        for k in ("items", "messages", "calls", "deliveries"):
            if isinstance(got.get(k), list):
                return [g for g in got[k] if isinstance(g, dict)]
        for k in ("item", "message", "call", "delivery"):
            if k in got:
                return [got[k]] if isinstance(got[k], dict) else []
        if got.get("empty") or got.get("none") or got.get("status") in ("empty", "idle", "timeout"):
            return []
        return [got]
    return []


def _item_id(item: dict) -> tuple[str, Any] | tuple[None, None]:
    for k in ID_KEYS:
        if item.get(k) is not None:
            return k, item[k]
    return None, None


def to_jsonrpc(item: dict) -> dict | None:
    """The call inside a relay item, as the JSON-RPC body an https call would have carried."""
    for k in ("request", "body", "jsonrpc_request", "payload", "rpc"):
        v = item.get(k)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                continue
        if isinstance(v, dict) and "method" in v:
            return v
    if "method" in item and "jsonrpc" in item:
        return item
    tool = item.get("tool") or item.get("tool_name") or item.get("name")
    args = item.get("arguments") if item.get("arguments") is not None else item.get("args", item.get("input"))
    if isinstance(tool, str):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}}
    return None


async def run_local(client: httpx.AsyncClient, url: str, secret: str, rpc: dict) -> dict:
    body = json.dumps(rpc).encode()
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    if secret:
        headers["authorization"] = f"Bearer {secret}"
        headers["x-simhours-signature"] = sign(secret, body)
    try:
        r = await client.post(url, content=body, headers=headers)
    except httpx.HTTPError as e:
        return {"jsonrpc": "2.0", "id": rpc.get("id"), "error": {"code": -32603,
                "message": f"the harness at {url} did not answer ({e!r}); is python -m harness running?"}}
    try:
        return r.json()
    except ValueError:
        return {"jsonrpc": "2.0", "id": rpc.get("id"), "error": {"code": -32603,
                                                               "message": f"local HTTP {r.status_code}: {r.text[:300]}"}}


def _tool_result(resp: dict) -> Any:
    """What a tools/call answered, as data (structured content, else the JSON of its text)."""
    res = resp.get("result")
    if not isinstance(res, dict):
        return resp.get("error") and {"error": resp["error"]}
    if res.get("structuredContent") is not None:
        sc = res["structuredContent"]
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    texts = [c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"]
    try:
        return json.loads("\n".join(texts))
    except ValueError:
        return "\n".join(texts)


def reply_args(schema: dict, id_key: str | None, id_val: Any, rpc: dict, resp: dict) -> dict:
    props = (schema or {}).get("properties", {})
    args: dict[str, Any] = {}
    for k in props:
        if k in ID_KEYS and id_val is not None:
            args[k] = id_val
    if id_key and id_key in props:
        args[id_key] = id_val
    if "response" in props:
        args["response"] = resp
    elif "body" in props:
        args["body"] = resp
    elif "jsonrpc_response" in props:
        args["jsonrpc_response"] = resp
    if "result" in props:
        args["result"] = _tool_result(resp) if rpc.get("method") == "tools/call" else resp.get("result")
    if "error" in props and resp.get("error"):
        args["error"] = resp["error"]
    if "ok" in props:
        args["ok"] = "error" not in resp
    if not args or set(args) <= set(ID_KEYS):
        args.setdefault("response", resp)
    return args


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--probe", action="store_true", help="print the relay's tools and exit")
    ap.add_argument("--once", action="store_true", help="handle at most one call, then exit")
    ap.add_argument("--wait", type=int, default=25, help="seconds to wait for a call per poll, if the relay allows")
    a = ap.parse_args()
    load_dotenv()
    url, key = os.environ.get("SIMHOURS_RELAY_URL", ""), os.environ.get("SIMHOURS_RELAY_KEY", "")
    if not url or not key:
        print("Set SIMHOURS_RELAY_URL and SIMHOURS_RELAY_KEY in .env (see the top of this file).")
        return 2
    local = f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/mcp"
    secret = os.environ.get("HARNESS_SECRET", "")

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {key}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = {t.name: t for t in (await s.list_tools()).tools}
            if a.probe:
                print(f"relay server: {init.serverInfo.name} {init.serverInfo.version}")
                if getattr(init, "instructions", None):
                    print("instructions:\n" + init.instructions)
                for t in tools.values():
                    print(f"\n== {t.name}\n{(t.description or '').strip()}\ninput: {json.dumps(t.inputSchema)}")
                return 0
            nxt = _pick(tools, "inbox_next", "next", "poll", "receive", "pull")
            ack = _pick(tools, "inbox_ack", "ack")
            rep = _pick(tools, "reply", "respond", "answer", "result", avoid=("ack",))
            if not nxt or not rep:
                print(f"Could not find the relay's next/reply tools in {sorted(tools)}. "
                      "Run with --probe and send the output (it holds no key).")
                return 3
            log(f"relay connected ({init.serverInfo.name}); tools next={nxt} reply={rep} ack={ack}; "
                f"local front door {local}")
            nprops = (tools[nxt].inputSchema or {}).get("properties", {})
            nargs = {k: a.wait for k in nprops if k in ("wait_s", "wait", "timeout_s", "timeout", "wait_seconds")}
            if "max" in nprops:
                nargs["max"] = 1
            async with httpx.AsyncClient(timeout=180) as http:
                while True:
                    try:
                        got = _content(await s.call_tool(nxt, nargs))
                    except Exception as e:  # noqa: BLE001 - keep the loop alive; the relay redelivers unacked calls
                        log(f"poll failed: {e!r}; retrying in 3 s")
                        await asyncio.sleep(3)
                        continue
                    items = _items(got)
                    if not items:
                        if not any(k in nargs for k in ("wait_s", "wait", "timeout_s", "timeout", "wait_seconds")):
                            await asyncio.sleep(1)
                        continue
                    for item in items:
                        id_key, id_val = _item_id(item)
                        rpc = to_jsonrpc(item)
                        if rpc is None:
                            log(f"!! a relay item I can't read (keys {sorted(item)}); not acked. "
                                "Send this line to Claude.")
                            await asyncio.sleep(5)
                            continue
                        what = rpc.get("params", {}).get("name") or rpc.get("method")
                        t0 = time.time()
                        resp = await run_local(http, local, secret, rpc)
                        args = reply_args(tools[rep].inputSchema, id_key, id_val, rpc, resp)
                        try:
                            rr = _content(await s.call_tool(rep, args))
                        except Exception as e:  # noqa: BLE001
                            log(f"!! reply for {what} {id_val} failed: {e!r}")
                            continue
                        if ack and ack != rep:
                            aprops = (tools[ack].inputSchema or {}).get("properties", {})
                            aargs = {k: id_val for k in aprops if k in ID_KEYS}
                            try:
                                await s.call_tool(ack, aargs)
                            except Exception as e:  # noqa: BLE001
                                log(f"ack for {id_val} failed: {e!r}")
                        status = "error" if "error" in resp or (isinstance(rr, dict) and rr.get("error")) else "ok"
                        log(f"{what} {id_val}: {status} in {time.time() - t0:.1f}s"
                            + (f" (relay said {str(rr)[:200]})" if status != "ok" else ""))
                        if a.once:
                            return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
