"""Relay transport: the harness connects OUT to Sim Hours instead of being called on a public URL.

Register an endpoint in Sim Hours with transport Relay; it shows a relay key (swrelay.v1.<agent>.<token>) once.
Put these in .env (one per line, nothing else on the line):

    SIMHOURS_RELAY_URL=https://simhours.10academy.org/api/mcp/relay
    SIMHOURS_RELAY_KEY=swrelay.v1....            (never commit or paste it)

Then, with the harness running on this machine (python -m harness), run in a second window:

    python scripts/relay.py --probe     # prints the relay's tools and their inputs (no key printed)
    python scripts/relay.py             # the loop

The relay's protocol (swan-relay 0.47, read with --probe on 2026-12-15):
  endpoint_inbox_next {wait_s<=25} -> item or null:
      {message_id, run_id, kind: call|webhook|probe|health, tool + args (call, health),
       type + webhook_id + body (webhook), request (probe), deadline}
  endpoint_inbox_ack {message_id}        -> not handed out again before its deadline (else again after 30 s)
  endpoint_reply {message_id, output: {..}} or {message_id, error: {code, message}}; the first answer wins.
  The same message_id may come again: answer it once.

Each call / health item is passed to the local front door (http://127.0.0.1:$PORT/mcp) exactly as an https call
would arrive, signed locally with HARNESS_SECRET and carrying `webhook-id: <message_id>`, so describe /
submit_order / order_status / deliver go through the same code, ledger and idempotency (a repeated message_id
gets the first answer). Nothing here decides anything.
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
from harness.server import load_dotenv  # noqa: E402  (the same .env reading as the harness)

DEFAULT_RELAY_URL = "https://simhours.10academy.org/api/mcp/relay"
NOT_READY_TRIES = 20  # a webhook that finds no live product is left un-acked this many times (~30 s each)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def relay_settings() -> tuple[str, str]:
    env_file = ROOT / ".env"
    load_dotenv(env_file)
    url = os.environ.get("SIMHOURS_RELAY_URL", "").strip() or DEFAULT_RELAY_URL
    key = os.environ.get("SIMHOURS_RELAY_KEY", "").strip()
    if not url.startswith(("https://", "http://")) or " " in url or '"' in url:
        raise SystemExit(f"SIMHOURS_RELAY_URL in {env_file} is not a URL: {url[:80]!r}\n"
                         f"Make that line exactly: SIMHOURS_RELAY_URL={DEFAULT_RELAY_URL}")
    if not key.startswith("swrelay."):
        raise SystemExit(f"SIMHOURS_RELAY_KEY in {env_file} is missing or does not start with 'swrelay.' "
                         "(paste the relay key Sim Hours showed at registration; never share it)")
    secret = os.environ.get("HARNESS_SECRET", "")
    if not secret:
        raise SystemExit(f"HARNESS_SECRET is empty in {env_file}: set it (any long value) and restart the harness too")
    import hashlib
    print(f"relay URL: {url}   key: swrelay.…{key[-4:]}   (.env: {env_file})\n"
          f"HARNESS_SECRET fingerprint {hashlib.sha256(secret.encode()).hexdigest()[:8]} "
          "(the harness window prints the same at start; they must match)", flush=True)
    return url, key


def _content(result) -> Any:
    """A relay tool result as data: structured content if given, else the JSON (or text) of its text parts."""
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


def _item(got: Any) -> dict | None:
    if isinstance(got, dict) and "item" in got:
        got = got["item"]
    return got if isinstance(got, dict) and got.get("message_id") else None


async def post_local(http: httpx.AsyncClient, url: str, secret: str, body: bytes, wid: str | None) -> httpx.Response:
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    if wid:
        headers["webhook-id"] = wid  # the front door answers a repeated id with its first answer
    if secret:
        headers["authorization"] = f"Bearer {secret}"
        headers["x-simhours-signature"] = sign(secret, body)
    return await http.post(url, content=body, headers=headers)


def tool_output(resp: dict) -> tuple[dict | None, dict | None]:
    """(output, error) for endpoint_reply from the front door's JSON-RPC answer to a tools/call."""
    if "error" in resp:
        e = resp["error"] or {}
        return None, {"code": "tool_error", "message": str(e.get("message", e) if isinstance(e, dict) else e)[:500]}
    res = resp.get("result") or {}
    if res.get("isError"):
        texts = " ".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")
        return None, {"code": "tool_error", "message": texts[:500] or "tool failed"}
    out = res.get("structuredContent")
    if out is None:
        texts = "\n".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")
        try:
            out = json.loads(texts)
        except ValueError:
            out = {"text": texts}
    if isinstance(out, dict) and set(out) == {"result"} and isinstance(out["result"], dict):
        out = out["result"]
    return (out if isinstance(out, dict) else {"result": out}), None


def call_args(item: dict) -> dict:
    """The tool's arguments from an inbox item: `args` (as the relay documents), else `arguments`/`input`;
    a JSON string is decoded; a wrapper like {"arguments": {...}} is unwrapped."""
    for k in ("args", "arguments", "input", "params"):
        v = item.get(k)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                continue
        if isinstance(v, dict):
            if set(v) <= {"name", "arguments"} and isinstance(v.get("arguments"), dict):
                v = v["arguments"]
            return v
    return {}


async def handle(item: dict, http: httpx.AsyncClient, local: str, secret: str) -> tuple[dict | None, dict | None]:
    kind, mid = item.get("kind"), item["message_id"]
    if kind in ("call", "health"):
        tool = item.get("tool") or "describe"
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool, "arguments": call_args(item)}}
        try:
            r = await post_local(http, local, secret, json.dumps(rpc).encode(), mid)
            resp = r.json()
        except (httpx.HTTPError, ValueError) as e:
            return None, {"code": "harness_unreachable",
                          "message": f"local front door {local} did not answer: {e!r}"[:500]}
        return tool_output(resp)
    if kind == "probe":
        req = item.get("request") or {}
        method = str(req.get("method") or "POST").upper()
        path = str(req.get("path") or "/mcp")
        body = req.get("body")
        raw = body.encode() if isinstance(body, str) else json.dumps(body if body is not None else {}).encode()
        base = local.rsplit("/mcp", 1)[0]
        if "://" in path:
            path = "/" + path.split("://", 1)[1].split("/", 1)[-1]
        if path.rstrip("/").endswith(("health", "healthz")):
            method, path = "GET", "/healthz"
        try:
            if method == "POST" and path.rstrip("/").endswith("/mcp"):
                r = await post_local(http, base + "/mcp", secret, raw, None)
            else:
                r = await http.request(method, base + (path if path.startswith("/") else "/" + path))
        except httpx.HTTPError as e:
            return None, {"code": "harness_unreachable", "message": repr(e)[:500]}
        try:
            rbody: Any = r.json()
        except ValueError:
            rbody = r.text
        return {"status": r.status_code, "body": rbody}, None
    if kind == "webhook":
        rec = ROOT / ".work" / "relay_webhooks.jsonl"
        rec.parent.mkdir(parents=True, exist_ok=True)
        msg = {"run_id": item.get("run_id"), "type": item.get("type"), "webhook_id": item.get("webhook_id") or mid,
               "body": item.get("body")}
        with rec.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "message_id": mid, **msg}, default=str) + "\n")
        base = local.rsplit("/mcp", 1)[0]
        try:  # the front door passes it to the product's live version (approval.decided etc.)
            r = await post_local(http, base + "/inbound", secret, json.dumps(msg, default=str).encode(), None)
            log(f"   webhook {msg['type']} -> app: {r.status_code} {r.text[:200]}")
            if r.status_code in (502, 503, 504):  # the harness has nothing live for this run yet: ask again
                return None, {"code": "not_ready", "message": f"harness answered {r.status_code}: {r.text[:200]}"}
            if r.status_code >= 300:  # a lasting fault (bad secret, bad body): report it, do not loop
                return None, {"code": "harness_error", "message": f"harness answered {r.status_code}: {r.text[:200]}"}
        except httpx.HTTPError as e:
            return None, {"code": "harness_unreachable", "message": repr(e)[:500]}
        return {}, None
    return None, {"code": "unknown_kind", "message": f"kind {kind!r} is not handled by this harness"}


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--probe", action="store_true", help="print the relay's tools and exit")
    ap.add_argument("--once", action="store_true", help="handle at most one item, then exit")
    ap.add_argument("--wait", type=float, default=20, help="long-poll seconds (at most 25)")
    ap.add_argument("--parallel", type=int, default=8, help="items handled at the same time")
    a = ap.parse_args()
    loop = asyncio.get_running_loop()

    def quiet(lp, ctx):  # Windows logs WinError 10054 when the relay server closes a socket: harmless
        if isinstance(ctx.get("exception"), ConnectionResetError):
            return
        lp.default_exception_handler(ctx)
    loop.set_exception_handler(quiet)
    url, key = relay_settings()
    local = f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/mcp"
    secret = os.environ.get("HARNESS_SECRET", "")

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    seen: dict[str, tuple[dict | None, dict | None]] = {}  # message_id -> the answer we sent (answer once)
    not_ready: dict[str, int] = {}  # webhook message_id -> times it found no live product yet
    while True:  # reconnect if the relay connection drops
        try:
            async with streamablehttp_client(url, headers={"Authorization": f"Bearer {key}"}) as (r, w, _):
                async with ClientSession(r, w) as s:
                    init = await s.initialize()
                    if a.probe:
                        print(f"relay server: {init.serverInfo.name} {init.serverInfo.version}")
                        if getattr(init, "instructions", None):
                            print("instructions:\n" + init.instructions)
                        for t in (await s.list_tools()).tools:
                            print(f"\n== {t.name}\n{(t.description or '').strip()}\ninput: {json.dumps(t.inputSchema)}")
                        return 0
                    log(f"relay connected ({init.serverInfo.name} {init.serverInfo.version}); "
                        f"local front door {local}; waiting for Sim Hours")
                    async with httpx.AsyncClient(timeout=180, trust_env=False) as http:
                        # Items are handled concurrently: one slow ticket must not hold up the next ones
                        # (Sim Hours grades "answered in time"). The inbox poll keeps running meanwhile.
                        slots = asyncio.Semaphore(a.parallel)
                        tasks: set[asyncio.Task] = set()

                        inflight: set[str] = set()

                        async def work(item: dict) -> None:
                            mid, kind = item["message_id"], item.get("kind")
                            if mid in inflight:  # handed out again while the first copy still runs
                                return
                            inflight.add(mid)
                            try:
                                await _work(item, mid, kind)
                            finally:
                                inflight.discard(mid)

                        async def _work(item: dict, mid: str, kind: str | None) -> None:
                            what = item.get("tool") or item.get("type") or kind
                            async with slots:
                                if mid in seen:
                                    log(f"{kind} {what} {mid}: repeated; answering with the first answer")
                                    output, error = seen[mid]
                                else:
                                    t0 = time.time()
                                    output, error = await handle(item, http, local, secret)
                                    if not (error and error.get("code") in ("not_ready", "harness_unreachable")):
                                        seen[mid] = (output, error)  # a not-ready answer must be asked again
                                    log(f"{kind} {what} {mid}: {'error ' + error['code'] if error else 'ok'} "
                                        f"in {time.time() - t0:.1f}s")
                                    if error:  # names only, never values: enough to see a shape mismatch
                                        log(f"   item keys {sorted(item)}; arg keys {sorted(call_args(item))}; "
                                            f"args type {type(item.get('args')).__name__}; "
                                            f"message: {error.get('message', '')[:300]}")
                            # Ack once the work is done: if this relay dies mid-item, Sim Hours hands the item
                            # out again after 30 s and the harness answers it (idempotently) after a restart.
                            # A not-ready item is NOT acked: the relay docs say an acked item is not handed out
                            # again, and this one must come back once the product is live.
                            # Only webhooks wait this way (a call or probe gets its error back at once, so Sim
                            # Hours sees why), and only for about 10 minutes (20 leases), never without end.
                            if kind == "webhook" and error and error.get("code") in ("not_ready",
                                                                                     "harness_unreachable"):
                                not_ready[mid] = not_ready.get(mid, 0) + 1
                                if not_ready[mid] <= NOT_READY_TRIES:
                                    log(f"   {mid}: not ready ({not_ready[mid]}); leaving it un-acked so it comes again")
                                    return
                                log(f"   {mid}: still not ready after {NOT_READY_TRIES} tries; answering the error")
                            try:
                                await s.call_tool("endpoint_inbox_ack", {"message_id": mid})
                            except Exception as e:  # noqa: BLE001 - the reply below still goes out
                                log(f"ack {mid} failed: {e!r:.200}")
                            args = {"message_id": mid, **({"error": error} if error else {"output": output})}
                            try:
                                rr = _content(await s.call_tool("endpoint_reply", args))
                            except Exception as e:  # noqa: BLE001
                                log(f"   reply {mid} failed: {e!r:.200}")
                                return
                            status = rr.get("status") if isinstance(rr, dict) else rr
                            if status not in ("accepted", "duplicate"):
                                log(f"   reply {mid}: relay said {str(rr)[:200]}")

                        while True:
                            item = _item(_content(await s.call_tool("endpoint_inbox_next",
                                                                    {"wait_s": min(a.wait, 25)})))
                            if item is None:
                                continue
                            t = asyncio.create_task(work(item))
                            tasks.add(t)
                            t.add_done_callback(tasks.discard)
                            if a.once:
                                await t
                                return 0
        except KeyboardInterrupt:
            raise
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 - keep serving: log, wait, reconnect
            if a.probe:
                raise
            log(f"relay connection lost ({e!r:.200}); reconnecting in 3 s")
            await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
