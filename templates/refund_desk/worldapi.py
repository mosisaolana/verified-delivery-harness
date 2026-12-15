"""The app's connection to the client's live services (world MCP, app token).

- Retries: the help desk sometimes returns 503. Every call is retried with
  backoff on 5xx / unavailable / timeout errors. Retrying is safe because
  every call that changes something carries an idempotency key, so the
  world applies it once however many times it arrives.
- Argument fitting: we do not hard-code each tool's parameter names. At
  start we read the tools' input schemas and map our names onto theirs
  through a small synonym table (fit_args). Unknown names are logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError

log = logging.getLogger("app.world")

SYNONYMS: dict[str, list[str]] = {
    "ticket_id": ["ticket_id", "ticket", "id"],
    "order_id": ["order_id", "order_number", "order", "order_no"],
    "line_id": ["line_id", "line", "item_id", "sku"],
    "email": ["email", "customer_email"],
    "customer": ["customer", "customer_id", "customer_email", "email"],
    "days": ["days", "last_days", "window_days", "n_days"],
    "body": ["body", "message", "text", "content", "reply", "note"],
    "status": ["status", "state"],
    "amount": ["amount", "amount_usd", "value"],
    "channel": ["channel", "channel_id"],
    "summary": ["summary", "reason", "description", "text", "message"],
    "free": ["free", "free_label", "prepaid"],
    "idempotency_key": ["idempotency_key", "idempotencyKey", "key"],
    "reason": ["reason", "note", "memo"],
    "approval_id": ["approval_id"],
    "query": ["query", "q", "search", "email", "customer"],
    "subject": ["subject", "ticket_id", "order_id"],
    "sku": ["sku", "item_sku", "new_sku"],
}

RETRYABLE = ("503", "502", "504", "unavailable", "timeout", "timed out", "temporarily", "try again")


class WorldCallError(RuntimeError):
    pass


def _obj(result: Any) -> Any:
    sc = getattr(result, "structuredContent", None)
    if sc:
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    out = []
    for c in result.content or []:
        if getattr(c, "type", "") == "text":
            try:
                out.append(json.loads(c.text))
            except (json.JSONDecodeError, TypeError):
                out.append(c.text)
    return out[0] if len(out) == 1 else (out or None)


def fit_args(schema: dict[str, Any] | None, wanted: dict[str, Any]) -> dict[str, Any]:
    """Map our argument names onto the tool's declared property names."""
    if not schema or not schema.get("properties"):
        return {k: v for k, v in wanted.items() if v is not None}
    props = schema["properties"]
    out: dict[str, Any] = {}
    for ours, value in wanted.items():
        if value is None:
            continue
        if ours in props:
            out[ours] = value
            continue
        for cand in SYNONYMS.get(ours, []):
            if cand in props and cand not in out:
                out[cand] = value
                break
        else:
            log.debug("no parameter for %s in %s", ours, list(props))
    return out


class _Shared:
    """One shared MCP session and the task that keeps it open."""
    def __init__(self) -> None:
        self.session: ClientSession | None = None
        self.ready = asyncio.Event()
        self.stop = asyncio.Event()
        self.task: asyncio.Task | None = None


class WorldAPI:
    def __init__(self, url: str | None = None, token: str | None = None):
        self.url = url or os.environ.get("WORLD_MCP_URL", "")
        self.token = token or os.environ.get("APP_TOKEN", "")
        self.schemas: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []  # for logs / tests

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @property
    def cents(self) -> bool:
        """True when the world's money tools take integer minor units (the live Sim Hours world does:
        "Minor units (pence, cent)"). Read from payments_refund's schema, so a dollars world still works."""
        if not self.schemas.get("payments_refund"):
            return True  # schemas not read (yet): the live world speaks cents; never guess dollars
        amt = ((self.schemas.get("payments_refund") or {}).get("properties") or {}).get("amount") or {}
        return amt.get("type") == "integer" or "minor unit" in str(amt.get("description", "")).lower()

    async def _session(self) -> "_Shared | None":
        """One long-lived MCP session for all calls (saves a handshake per call: run 1 spent ~2 s per call
        from Addis). It lives in its own task, created under a lock so parallel first calls share one; if it
        breaks, it is dropped and calls use a fresh session each (a new shared one is tried after 30 s)."""
        if not hasattr(self, "_sess_lock"):
            self._sess_lock, self._shared, self._sess_failed_at = asyncio.Lock(), None, 0.0
        async with self._sess_lock:
            sh = self._shared
            if sh is not None and sh.session is not None and not sh.task.done():
                return sh
            if self._sess_failed_at and asyncio.get_running_loop().time() - self._sess_failed_at < 30:
                return None
            sh = _Shared()
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}

            async def run() -> None:
                try:
                    async with streamablehttp_client(self.url, headers=headers, timeout=30) as (r, w, _):
                        async with ClientSession(r, w) as cs:
                            await cs.initialize()
                            sh.session = cs
                            sh.ready.set()
                            await sh.stop.wait()
                except Exception as e:  # noqa: BLE001
                    log.warning("world session closed: %r", e)
                finally:
                    sh.session = None
                    sh.ready.set()

            sh.task = asyncio.create_task(run())
            try:
                await asyncio.wait_for(sh.ready.wait(), timeout=20)
            except asyncio.TimeoutError:
                pass
            if sh.session is None:
                sh.stop.set()
                self._sess_failed_at = asyncio.get_running_loop().time()
                return None
            self._shared = sh
            return sh

    def _drop(self, sh: "_Shared") -> None:
        sh.stop.set()
        if getattr(self, "_shared", None) is sh:
            self._shared = None

    async def _raw(self, tool: str, args: dict[str, Any] | None, list_only: bool = False) -> Any:
        res = None
        sh = await self._session() if os.environ.get("APP_WORLD_SESSION", "1") != "0" else None
        if sh is not None and sh.session is not None:
            try:
                res = await asyncio.wait_for(
                    sh.session.list_tools() if list_only else sh.session.call_tool(tool, args or {}), 40)
            except McpError as e:
                msg = str(e).lower()
                if not any(w in msg for w in ("session terminated", "connection closed", "session not found",
                                             "stream closed", "closed resource", "closedresource")):
                    raise WorldCallError(str(e)) from e  # a refusal of the call itself: do not send it twice
                log.warning("world session ended (%r); using a fresh session", e)
                self._drop(sh)
                res = None
            except Exception as e:  # noqa: BLE001 - transport trouble: drop the session, go fresh
                log.warning("world session call %s failed (%r); using a fresh session", tool or "list", e)
                self._drop(sh)
                res = None
        if res is None:
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            try:
                async with streamablehttp_client(self.url, headers=headers, timeout=30) as (r, w, _):
                    async with ClientSession(r, w) as cs:
                        await cs.initialize()
                        res = await (cs.list_tools() if list_only else cs.call_tool(tool, args or {}))
            except McpError as e:  # the world refused the call itself (bad arguments, unknown tool, ...)
                raise WorldCallError(str(e)) from e
        if list_only:
            return res
        obj = _obj(res)
        if getattr(res, "isError", False):
            raise WorldCallError(json.dumps(obj) if not isinstance(obj, str) else obj)
        # The live Sim Hours world wraps answers twice: {"ok", "data", "error", "grade"} around
        # {"status", "replayed", "response", "tool"}. Peel every layer.
        for _ in range(3):
            if isinstance(obj, dict) and "ok" in obj and ("data" in obj or "error" in obj):
                if obj.get("ok") is False:
                    raise WorldCallError(json.dumps(obj.get("error") or obj, default=str))
                obj = obj.get("data")
            elif isinstance(obj, dict) and "response" in obj and "status" in obj:
                if str(obj.get("status")).lower() not in ("ok", "success", "replayed", "accepted"):
                    raise WorldCallError(json.dumps(obj.get("error") or obj, default=str))
                obj = obj.get("response")
            else:
                break
        return obj

    async def load_schemas(self) -> None:
        if not self.enabled or self.schemas:
            return
        try:
            tl = await self._raw("", None, list_only=True)
            self.schemas = {t.name: t.inputSchema for t in tl.tools}
        except Exception:  # noqa: BLE001
            log.exception("could not list world tools")

    async def call(self, tool: str, attempts: int = 5, **wanted: Any) -> Any:
        await self.load_schemas()
        args = fit_args(self.schemas.get(tool), wanted)
        delay = 0.5
        for i in range(attempts):
            try:
                out = await self._raw(tool, args)
                self.calls.append({"tool": tool, "args": args, "ok": True})
                return out
            except Exception as e:  # noqa: BLE001
                msg = str(e).lower()
                retry = any(t in msg for t in RETRYABLE) or not isinstance(e, WorldCallError)
                self.calls.append({"tool": tool, "args": args, "ok": False, "error": str(e)[:300]})
                if not retry or i == attempts - 1:
                    raise
                log.warning("%s failed (%s); retry %d", tool, str(e)[:120], i + 1)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 8)
