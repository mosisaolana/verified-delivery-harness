"""The front door: an MCP server implementing Factory contract v1.

Transport: MCP streamable HTTP at POST /mcp, stateless, JSON responses.
Every request passes through `SimHoursAuth` (Bearer + HMAC) before MCP sees it.

Tools: describe, submit_order, order_status, deliver.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
import asyncio

from .auth import verify_any
from .deploy import Deployer
from .orders import OrderPipeline
from .records import Records
from .store import Store
from .traffic import TrafficChannel

log = logging.getLogger("harness")

ROOT = Path(__file__).resolve().parents[2]


class Settings:
    def __init__(self) -> None:
        self.secret = (os.environ.get("HARNESS_SECRET") or os.environ.get("SIMHOURS_REGISTRATION_SECRET")
                       or os.environ.get("SIMHOURS_SECRET") or "")
        self.workdir = Path(os.environ.get("SIMHOURS_WORKDIR") or os.environ.get("HARNESS_WORKDIR")
                            or ROOT / ".work").resolve()
        default_records = Path(os.environ["SIMHOURS_WORKDIR"]) / "records" if os.environ.get("SIMHOURS_WORKDIR") else ROOT
        self.records_dir = Path(os.environ.get("HARNESS_RECORDS_DIR") or default_records).resolve()
        self.repo_url = os.environ.get("HARNESS_REPO_URL", "")
        self.name = os.environ.get("HARNESS_NAME", "verified-delivery-harness")
        # Larkspur run 4: the relay's message lease is ~35 s; answers after it were refused ("expired") and lost.
        # A delivery not finished in ~20 s is answered "deferred" and finished in the background.
        self.deadline_s = float(os.environ.get("HARNESS_DELIVER_DEADLINE_S", "25"))
        self.template_dir = ROOT / "templates" / "generic_app"


# Tools a call may use before the registration secret is configured. Sim Hours checks
# that describe answers at registration time, before it shows us the secret.
BOOTSTRAP_METHODS = {"initialize", "notifications/initialized", "tools/list", "ping"}
BOOTSTRAP_TOOLS = {"describe"}


def _bootstrap_allowed(body: bytes) -> bool:
    try:
        msg = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return False
    msgs = msg if isinstance(msg, list) else [msg]
    for m in msgs:
        method = m.get("method") if isinstance(m, dict) else None
        if method in BOOTSTRAP_METHODS:
            continue
        if method == "tools/call" and (m.get("params") or {}).get("name") in BOOTSTRAP_TOOLS:
            continue
        return False
    return True


class SimHoursAuth:
    """Pure ASGI middleware: read the raw body, verify headers, then replay the body downstream."""

    def __init__(self, app, settings: Settings, store: Store | None = None):
        self.app, self.settings, self.store = app, settings, store
        self._inflight: dict[str, asyncio.Lock] = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] in ("/healthz", "/", "/health") or scope.get("method") == "GET" and \
                scope["path"].rstrip("/").endswith("/health"):
            return await _health(send, self.settings)

        chunks, more = [], True
        while more:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        body = b"".join(chunks)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}

        webhook_path = not scope["path"].rstrip("/").endswith("/mcp")
        run_of_secret = None
        if self.settings.secret:
            v = verify_any(self.settings.secret, headers, body)
            if not v.ok and webhook_path and self.store is not None and headers.get("webhook-signature"):
                # HTTPS endpoint: Sim Hours posts a run's webhooks straight to release.webhook_url, signed with
                # that run's webhook secret (Standard Webhooks), not the endpoint secret.
                for rid, sec in self.store.run_secrets():
                    if verify_any(sec, {k: h for k, h in headers.items() if k != "authorization"}, body).ok:
                        v, run_of_secret = verify_any(sec, {k: h for k, h in headers.items()
                                                            if k != "authorization"}, body), rid
                        break
            if not v.ok:
                log.warning("rejected call: %s", v.reason)
                return await _json(send, 401, {"error": "unauthorized", "reason": v.reason})
        elif not _bootstrap_allowed(body):
            return await _json(send, 401, {"error": "unauthorized",
                                           "reason": "HARNESS_SECRET not set; only describe is served"})

        if webhook_path:
            return await self._inbound(body, send, headers, run_of_secret)

        tool = _retry_safe_tool(body)
        wid = headers.get("webhook-id")
        if wid and tool and self.store is not None:
            return await self._once(wid, tool, body, scope, receive, send)
        return await self._pass(body, scope, receive, send)

    async def _inbound(self, body: bytes, send, headers: dict | None = None, run_of_secret: str | None = None):
        """A world webhook for a run's app (approval.decided, refund.settled, ...). Over Relay it arrives as an
        inbox item of kind webhook; scripts/relay.py posts {run_id, type, webhook_id, body} here (signed like
        any call). It is passed to the product's live version as a delivery, so the app's own idempotency
        (event ids) and the traffic channel's (request id = wh:<webhook_id>) both apply."""
        try:
            msg = json.loads(body or b"{}")
        except ValueError:
            return await _json(send, 400, {"error": "bad json"})
        if isinstance(msg, dict) and "body" not in msg and headers is not None:
            # A webhook straight from Sim Hours (HTTPS endpoint): {type, data | fields...} with Standard Webhooks
            # headers. Give it the relay's shape {run_id, type, webhook_id, body}.
            msg = {"run_id": msg.get("run_id") or run_of_secret, "type": msg.get("type") or headers.get("webhook-type"),
                   "webhook_id": headers.get("webhook-id") or msg.get("id") or msg.get("webhook_id"),
                   "body": msg.get("data") if isinstance(msg.get("data"), dict) else msg}
        traffic = self.state["traffic"] if hasattr(self, "state") else None
        store = self.store
        if isinstance(msg, dict) and not msg.get("run_id") and store is not None:
            # Signed with the endpoint secret and no run named: the newest run we hold an order for.
            newest = store._one("SELECT run_id FROM orders WHERE run_id IS NOT NULL ORDER BY created_at DESC")
            msg["run_id"] = newest["run_id"] if newest else None
        prod = store.product_for_run(str(msg.get("run_id") or "")) if store else None
        live_run = (store.get_product(prod["product_id"]) or {}).get("run_id") if prod else None
        if prod and traffic is not None and (not traffic.live_version(prod["product_id"])
                                             or live_run != str(msg.get("run_id") or "")):
            # Nothing live yet for THIS run (the live version may still be an earlier run's, with its own
            # world and state): same as no product, ask to be sent again.
            prod = None
        if not prod or traffic is None:
            log.warning("webhook %s for run %s: no product yet", msg.get("type"), msg.get("run_id"))
            return await _json(send, 503, {"status": "ignored", "summary": "no product for this run yet"})
        raw = msg.get("body")
        if isinstance(raw, (str, bytes)):
            try:
                raw = json.loads(raw)
            except ValueError:
                pass
        payload = raw if isinstance(raw, dict) else {"value": raw}
        if isinstance(payload.get("data"), dict) and ("type" in payload or "timestamp" in payload):
            # Larkspur run 5: webhook bodies come as {type, timestamp, data: {refund_id, ...}}; apps read the fields
            # at the top ("Missing refund_id"). Lift data's fields up, keeping the envelope beside them.
            payload = {**payload, **{k: v for k, v in payload["data"].items() if k not in payload}}
        payload = {**payload, "event_id": payload.get("event_id") or msg.get("webhook_id")}
        args = {"product_id": prod["product_id"], "request_id": f"wh:{msg.get('webhook_id')}",
                "kind": str(msg.get("type") or "webhook"), "virtual_now": payload.get("virtual_now"),
                "payload": payload}
        res = await traffic.deliver(args, run_id=msg.get("run_id"))
        return await _json(send, 200, res)

    async def _once(self, wid: str, tool: str, body: bytes, scope, receive, send):
        """A retry of deliver / submit_order re-sends the same webhook-id with a new timestamp and signature.
        Act once: the first answer is stored and returned again (with the retry's JSON-RPC id)."""
        lock = self._inflight.setdefault(wid, asyncio.Lock())
        async with lock:  # a retry that arrives while the first call still runs waits for its answer
            prev = self.store.webhook_reply(wid)
            if prev:
                log.info("webhook-id %s repeated (%s): returning the first answer", wid, tool)
                return await _json(send, 200, _with_id(json.loads(prev["body"]), body))
            status, headers_out, chunks = 0, [], []

            async def capture(msg):
                nonlocal status, headers_out
                if msg["type"] == "http.response.start":
                    status, headers_out = msg["status"], msg.get("headers", [])
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            await self._pass(body, scope, receive, capture)
            data = b"".join(chunks)
            if status == 200:
                try:
                    answer = json.loads(data)
                    if isinstance(answer, dict) and "result" in answer:
                        self.store.save_webhook_reply(wid, tool, json.dumps(answer))
                except ValueError:
                    pass
            await send({"type": "http.response.start", "status": status or 500, "headers": headers_out})
            await send({"type": "http.response.body", "body": data})
        self._inflight.pop(wid, None)

    async def _pass(self, body: bytes, scope, receive, send):
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return await self.app(scope, replay, send)


RETRY_SAFE_TOOLS = {"deliver", "submit_order"}


def _retry_safe_tool(body: bytes) -> str | None:
    """The tool name when this body is one tools/call of deliver or submit_order."""
    try:
        msg = json.loads(body or b"{}")
    except ValueError:
        return None
    if isinstance(msg, dict) and msg.get("method") == "tools/call":
        name = (msg.get("params") or {}).get("name")
        return name if name in RETRY_SAFE_TOOLS else None
    return None


def _with_id(answer: dict, body: bytes) -> dict:
    try:
        rid = json.loads(body).get("id")
    except (ValueError, AttributeError):
        return answer
    return {**answer, "id": rid}


async def _json(send, status: int, obj: dict[str, Any]) -> None:
    data = json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})


async def _health(send, settings: Settings) -> None:
    await _json(send, 200, {"ok": True, "name": settings.name, "version": __version__,
                            "secret_configured": bool(settings.secret)})


def build_app(settings: Settings | None = None):
    settings = settings or Settings()
    settings.workdir.mkdir(parents=True, exist_ok=True)
    store = Store(settings.workdir / "harness.db")
    deployer = Deployer(settings.workdir)
    records = Records(settings.records_dir)
    traffic = TrafficChannel(
        store, deployer, deadline_s=settings.deadline_s,
        on_answer=lambda res, args, run_id: records.delivery(run_id=run_id, entry={
            **res, "product_id": args.get("product_id"), "kind": args.get("kind"),
            "virtual_now": args.get("virtual_now")}))
    pipeline = OrderPipeline(store, deployer, traffic, records, settings.workdir, settings.template_dir)

    mcp = FastMCP(
        settings.name,
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        # Host-header checks would refuse calls arriving through a tunnel; HMAC already authenticates.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(description="Factory contract v1: who this harness is and what it can route to.")
    def describe() -> dict[str, Any]:
        return {
            "contract_version": "1",
            "name": settings.name,
            "version": __version__,
            "repo_url": settings.repo_url,
            "harnesses": ["template"],
            "models": [],
        }

    @mcp.tool(description="Factory contract v1: accept a new_product or change order; work continues in the background.")
    async def submit_order(order_id: str, kind: str, run_id: str | None = None, product_id: str | None = None,
                           client_name: str | None = None, request_text: str | None = None,
                           world: dict[str, Any] | None = None, virtual_now: str | None = None,
                           model_gateway: dict[str, Any] | None = None) -> dict[str, Any]:
        order = {"order_id": order_id, "run_id": run_id, "kind": kind, "product_id": product_id,
                 "client_name": client_name, "request_text": request_text, "world": world,
                 "virtual_now": virtual_now, "model_gateway": model_gateway}
        return pipeline.accept(order)

    @mcp.tool(description="Factory contract v1: state of an order.")
    def order_status(order_id: str) -> dict[str, Any]:
        return pipeline.status(order_id)

    @mcp.tool(description="Factory contract v1: pass one live request or event to the product's live version.")
    async def deliver(product_id: str, request_id: str, kind: str, virtual_now: str | None = None,
                      payload: dict[str, Any] | list | str | None = None) -> dict[str, Any]:
        args = {"product_id": product_id, "request_id": request_id, "kind": kind,
                "virtual_now": virtual_now, "payload": payload}
        prod = store.get_product(product_id)
        run_id = prod["run_id"] if prod else None
        return await traffic.deliver(args, run_id=run_id)

    import atexit
    atexit.register(deployer.stop_all)  # Ctrl+C: stop the product apps too (they are separate processes)
    app = SimHoursAuth(mcp.streamable_http_app(), settings, store)
    app.state = {"store": store, "deployer": deployer, "traffic": traffic, "pipeline": pipeline}
    return app


def load_dotenv(path: Path = ROOT / ".env") -> dict[str, str]:
    """Read KEY=VALUE lines from .env (git-ignored) into the environment.

    Tolerates a Notepad BOM, CRLF, quotes and `export`. When a key appears twice, the LAST non-empty value wins
    (as in python-dotenv) and a warning names the key, so the harness and scripts/relay.py always agree.
    A variable already in the environment wins over the file, even when it is set to empty: rehearsals blank
    HARNESS_GH_* that way so they never publish to GitHub."""
    found: dict[str, str] = {}
    if not path.exists():
        return found
    seen: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip().removeprefix("export ").strip()
        v = v.strip().strip('"').strip("'").strip()
        seen[k] = seen.get(k, 0) + 1
        if v:
            found[k] = v
    for k, n in seen.items():
        if n > 1:
            print(f"warning: {k} appears {n} times in {path}; using the last value. Delete the others.",
                  file=sys.stderr, flush=True)
    for k, v in found.items():
        if k not in os.environ:
            os.environ[k] = v
    return found


def main() -> None:
    import uvicorn

    load_dotenv()
    import hashlib
    sec = os.environ.get("HARNESS_SECRET", "")
    print("HARNESS_SECRET " + (f"fingerprint {hashlib.sha256(sec.encode()).hexdigest()[:8]}" if sec else
                               "NOT SET: only describe is served"), flush=True)

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(build_app(), host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
