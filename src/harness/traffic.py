"""The traffic channel: deliver -> the product's live version, exactly once.

Three guarantees, each with its mechanism:

1. Same request_id twice returns the first result and changes nothing.
   A row in `deliveries` (PRIMARY KEY request_id) is claimed before the app is
   called. A repeat that arrives after the answer gets the stored answer. A
   repeat that arrives while the first is still running (Sim Hours retries a
   slow delivery once) awaits the same in-memory future instead of calling the
   app a second time.

2. Every delivery is attributed to the version that served it. The live
   version is read once, when the delivery starts, and the whole delivery runs
   on that version; its in-flight counter keeps it from being stopped mid-call.

3. A switch never drops a delivery. Switching only moves the live pointer;
   the old version keeps serving what it already holds and is stopped after
   it drains (see Deployer.drain_and_stop).
"""
from __future__ import annotations

import asyncio
import time
import json
import re
import logging
from typing import Any

import httpx

from .deploy import Deployer
from .store import Store

log = logging.getLogger("harness.traffic")

TERMINAL = {"handled", "deferred", "rejected"}


class TrafficChannel:
    def __init__(self, store: Store, deployer: Deployer, deadline_s: float = 60.0, on_answer=None):
        self.restore = None  # async (product_id, version) -> Running | None, set by the order pipeline
        self._restoring: dict[tuple[str, str], asyncio.Future] = {}
        self.on_answer = on_answer  # called once per request_id with the first answer (deliveries/ log)
        self.store = store
        self.deployer = deployer
        self.deadline_s = deadline_s
        self._inflight: dict[str, asyncio.Future] = {}
        self._live: dict[str, str] = {}  # product_id -> live version (mirror of the DB, for speed)
        self._client = httpx.AsyncClient()

    # ---- live pointer --------------------------------------------------
    def live_version(self, product_id: str) -> str | None:
        if product_id not in self._live:
            p = self.store.get_product(product_id)
            if p and p.get("live_version"):
                self._live[product_id] = p["live_version"]
        return self._live.get(product_id)

    def switch(self, product_id: str, version: str, run_id: str | None) -> str | None:
        """Atomically point new deliveries at `version`. Returns the previous live version."""
        old = self.live_version(product_id)
        self.store.set_live(product_id, version, run_id)
        self._live[product_id] = version  # single assignment: no request sees a half-switched state
        return old

    # ---- deliver -------------------------------------------------------
    async def deliver(self, args: dict[str, Any], run_id: str | None = None) -> dict[str, Any]:
        """Deliveries are remembered per run: a new Sim Hours run reuses request ids (the ticket ids), and must
        never get an earlier run's cached answer. The answer carries the request_id as sent."""
        sent_id = args["request_id"]
        if run_id:
            args = {**args, "request_id": f"{run_id}|{sent_id}", "_sent_id": sent_id}
        res = await self._deliver(args, run_id)
        return {**res, "request_id": sent_id}

    async def _deliver(self, args: dict[str, Any], run_id: str | None = None) -> dict[str, Any]:
        request_id = args["request_id"]
        product_id = args.get("product_id")

        # Repeat while the first call is still running: share its result.
        fut = self._inflight.get(request_id)
        if fut is not None:
            return await asyncio.shield(fut)

        existing = self.store.claim_delivery({**args, "run_id": run_id})
        if existing is not None:
            if existing["status"] in TERMINAL:
                return self._answer(existing["request_id"], existing["status"],
                                    existing["served_by_version"], existing["summary"])
            # Claimed by a run of this process that died before answering: safe to run again,
            # because the app's own side effects carry idempotency keys derived from the request.

        fut = asyncio.get_running_loop().create_future()
        self._inflight[request_id] = fut
        t0 = time.monotonic()
        try:
            result = await self._serve(args)
            self.store.finish_delivery(request_id, result["status"], result["served_by_version"],
                                       result["summary"])
            if self.on_answer:
                sent = args.get("_sent_id", request_id)  # the log shows the id Sim Hours sent
                self.on_answer({**result, "request_id": sent, "seconds": round(time.monotonic() - t0, 3)},
                               {**args, "request_id": sent}, run_id)
            fut.set_result(result)
            return result
        except BaseException as e:  # noqa: BLE001 - make sure waiters are released
            self.store.release_claim(request_id)
            if not fut.done():
                fut.set_exception(e)
            raise
        finally:
            self._inflight.pop(request_id, None)

    async def _serve(self, args: dict[str, Any]) -> dict[str, Any]:
        request_id, product_id = args["request_id"], args.get("product_id")
        version = self.live_version(product_id) if product_id else None
        running = self.deployer.get(product_id, version) if version else None
        if running is None and version and self.restore:
            running = await self.restore(product_id, version)  # harness restarted: bring the live version back
        if running is None:
            return self._answer(request_id, "rejected", version,
                                f"no live version for product {product_id!r}")

        running.inflight += 1
        running.idle.clear()
        try:
            body = self._body(args)
            # Leave headroom under the scenario deadline for our own bookkeeping.
            resp = await self._client.post(f"{running.url}/deliver", json=body,
                                           timeout=max(5.0, self.deadline_s - 5.0))
            resp.raise_for_status()
            out = resp.json()
            status = out.get("status")
            if status not in TERMINAL:
                status = "rejected"
            if status == "deferred" and out.get("retry"):
                # The app hit a passing service error (or cannot read a decision yet): hand it the same
                # delivery again in the background until it finishes. Its actions are idempotent.
                self._spawn(self._retry_later(args))
            return self._answer(request_id, status, version, str(out.get("summary", ""))[:2000])
        except (httpx.HTTPError, json.JSONDecodeError) as e:
            log.exception("delivery %s failed on %s", request_id, version)
            # Deferred, not rejected: we keep retrying in the background on the live version.
            # Safe because every side effect in the app carries an idempotency key.
            self._spawn(self._retry_later(args))
            return self._answer(request_id, "deferred", version, f"app error, retrying: {type(e).__name__}")
        finally:
            running.inflight -= 1
            if running.inflight == 0:
                running.idle.set()

    def _spawn(self, coro) -> None:
        """Background work with a kept reference (asyncio holds tasks only weakly)."""
        if not hasattr(self, "_bg"):
            self._bg: set[asyncio.Task] = set()
        t = asyncio.get_running_loop().create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    async def _retry_later(self, args: dict[str, Any], delays: tuple[float, ...] = (5, 10, 20, 40, 80, 120, 180)) -> None:
        for d in delays:
            await asyncio.sleep(d)
            version = self.live_version(args.get("product_id"))
            running = self.deployer.get(args.get("product_id"), version) if version else None
            if running is None:
                continue
            try:
                body = self._body(args)
                # Background: nobody is waiting, so a slow delivery may take its time (it is not cut again).
                resp = await self._client.post(f"{running.url}/deliver", json=body, timeout=max(120.0, self.deadline_s))
                resp.raise_for_status()
                out = resp.json()
                if re.search(r"run_ended|the run has ended|token expired", str(out.get("summary", "")), re.I):
                    # Sim Hours 2026-12-19: stop all calls with a run's token as soon as the run ends.
                    self.store.finish_delivery(args["request_id"], "deferred", version,
                                               f"stopped: the run has ended: {out.get('summary', '')}"[:2000])
                    return
                if out.get("status") == "deferred" and out.get("retry"):
                    continue  # still a passing error: try again after the next delay
                # The answer Sim Hours got stays "deferred"; record what finally happened.
                self.store.finish_delivery(args["request_id"], "deferred", version,
                                           f"finished later: {out.get('status')}: {out.get('summary', '')}"[:2000])
                return
            except (httpx.HTTPError, json.JSONDecodeError):
                log.warning("retry of %s failed", args["request_id"])
        log.warning("gave up retrying %s after %d tries", args["request_id"], len(delays))
        self.store.finish_delivery(args["request_id"], "deferred", self.live_version(args.get("product_id")),
                                   f"gave up after {len(delays)} background retries")

    @staticmethod
    def _body(args: dict[str, Any]) -> dict[str, Any]:
        """What the app sees: the request_id exactly as Sim Hours sent it (the run key is ours alone)."""
        body = {k: args.get(k) for k in ("request_id", "kind", "virtual_now", "payload", "product_id")}
        body["request_id"] = args.get("_sent_id", body["request_id"])
        return body

    @staticmethod
    def _answer(request_id: str, status: str, version: str | None, summary: str) -> dict[str, Any]:
        # Output schema: served_by_version is a string ("" when no version served it), never null.
        return {"request_id": request_id, "status": status,
                "served_by_version": version or "", "summary": summary or ""}
