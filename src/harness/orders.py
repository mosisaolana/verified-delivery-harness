"""Order pipeline: submit_order returns at once; this runs in the background.

Phase 1 (contract check) pipeline, per order:

  new_product: discovering (world_brief) -> building (product repo from a
  template, one commit) -> deploying (start version, health check, switch
  live) -> mark_build_complete -> live
  change:      building (next version) -> deploying (start beside the live
  one, health check, switch, drain old) -> report_change_live -> live

Later phases replace the "building" step with discovery -> mold -> the stage
loop (analyse, plan, implement, evaluate) -> examiner gate.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .deploy import Deployer
from .records import Records
from .store import Store
from .traffic import TrafficChannel
from .world import World

log = logging.getLogger("harness.orders")

BOT_NAME = "delivery-harness[bot]"
BOT_EMAIL = "delivery-harness@users.noreply.github.com"


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "product").lower()).strip("-")
    return s[:40] or "product"


def git(repo: Path, *args: str) -> str:
    env_args = ["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}"]
    return subprocess.run(["git", *env_args, "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class OrderPipeline:
    def __init__(self, store: Store, deployer: Deployer, traffic: TrafficChannel, records: Records,
                 workdir: Path, template_dir: Path):
        self.store, self.deployer, self.traffic, self.records = store, deployer, traffic, records
        self.workdir, self.template_dir = workdir, template_dir
        self._tasks: dict[str, asyncio.Task] = {}

    # ---- entry point from submit_order ---------------------------------
    def accept(self, order: dict[str, Any]) -> dict[str, Any]:
        if order["kind"] == "new_product":
            order.setdefault("product_id", None)
            order["product_id"] = order["product_id"] or slug(order.get("client_name") or order["order_id"])
        is_new = self.store.insert_order_if_new(order)
        row = self.store.get_order(order["order_id"])
        if is_new:
            self._tasks[order["order_id"]] = asyncio.get_running_loop().create_task(self._run(order["order_id"]))
            msg = "order accepted; building in the background"
        else:
            msg = "order already received; this is the same order"
        return {"accepted": True, "product_id": row["product_id"], "message": msg}

    def status(self, order_id: str) -> dict[str, Any]:
        row = self.store.get_order(order_id)
        if not row:
            return {"order_id": order_id, "state": "failed", "stage": None, "note": "unknown order_id",
                    "release": None}
        return {"order_id": order_id, "state": row["state"], "stage": row["stage"], "note": row["note"],
                "release": json.loads(row["release_json"]) if row["release_json"] else None}

    # ---- background run ------------------------------------------------
    async def _run(self, order_id: str) -> None:
        o = self.store.get_order(order_id)
        try:
            if o["kind"] == "change":
                await self._change(o)
            else:
                await self._new_product(o)
        except Exception as e:  # noqa: BLE001
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", note=f"{type(e).__name__}: {e}"[:500])

    def _set(self, order_id: str, state: str, stage: str, note: str = "") -> None:
        self.store.update_order(order_id, state=state, stage=stage, note=note)

    async def _new_product(self, o: dict[str, Any]) -> None:
        oid, pid, run_id = o["order_id"], o["product_id"], o["run_id"]
        world_info = json.loads(o["world_json"] or "{}")
        world = World(world_info["mcp_url"], world_info["factory_token"]) if world_info.get("mcp_url") else None

        # discovering
        self._set(oid, "discovering", "brief", "reading the client's brief")
        t0 = time.time()
        brief = await world.call("world_brief") if world else {"request_text": o["request_text"]}
        self.records.conversation(product_id=pid, order_id=oid,
                                  entry={"kind": "brief", "request_text": o["request_text"], "brief": brief})
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="discover", harness="harness",
                           model=None, started=t0, outcome="ok", notes="world_brief read")

        # building
        self._set(oid, "building", "template", "creating product repository")
        t0 = time.time()
        repo = self.workdir / "products" / pid
        commit = self._init_repo(repo, pid, run_id, o)
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="template",
                           model=None, started=t0, outcome="ok", commit=commit,
                           notes="phase-1 generic app from templates/generic_app")

        # deploying
        version = "v1"
        await self._deploy_and_switch(o, pid, version, repo, commit, world_info)

        release = {"product_id": pid, "version": version, "repo_url": self._repo_url(pid),
                   "commit_sha": commit, "notes": "phase-1 generic app"}
        if world:
            await world.call("mark_build_complete", {"order_id": oid, "release": release})
        self.records.release({**release, "run_id": run_id, "order_id": oid})
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    async def _change(self, o: dict[str, Any]) -> None:
        oid, pid, run_id = o["order_id"], o["product_id"], o["run_id"]
        world_info = json.loads(o["world_json"] or "{}")
        world = World(world_info["mcp_url"], world_info["factory_token"]) if world_info.get("mcp_url") else None
        self.records.conversation(product_id=pid, order_id=oid,
                                  entry={"kind": "change_request", "request_text": o["request_text"]})
        self._set(oid, "building", "change", "building the change")
        t0 = time.time()
        repo = self.workdir / "products" / pid
        n = len(self.store.versions(pid)) + 1
        version = f"v{n}"
        (repo / "CHANGES.md").open("a", encoding="utf-8").write(
            f"\n## {version}\n\n{o['request_text']}\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", f"{version}: change order {oid}\n\nRun: {run_id}\nOrder: {oid}")
        commit = git(repo, "rev-parse", "HEAD")
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="template",
                           model=None, started=t0, outcome="ok", commit=commit, notes="phase-1 change stub")

        # live app token comes from the original new_product order if the change has none
        if not world_info.get("app_token"):
            first = self._first_order(pid)
            if first:
                world_info = {**json.loads(first["world_json"] or "{}"), **world_info}
        await self._deploy_and_switch(o, pid, version, repo, commit, world_info)

        release = {"product_id": pid, "version": version, "repo_url": self._repo_url(pid),
                   "commit_sha": commit, "notes": f"change order {oid}"}
        if world:
            await world.call("report_change_live", {"order_id": oid, "version": version, "commit_sha": commit})
        self.records.release({**release, "run_id": run_id, "order_id": oid})
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    def _first_order(self, pid: str) -> dict[str, Any] | None:
        return self.store._one(
            "SELECT * FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC", (pid,))

    async def _deploy_and_switch(self, o: dict[str, Any], pid: str, version: str, repo: Path, commit: str,
                                 world_info: dict[str, Any]) -> None:
        oid, run_id = o["order_id"], o["run_id"]
        self._set(oid, "deploying", "start", f"starting {version} beside the live version")
        t0 = time.time()
        app_dir = self.deployer.export_commit(repo, commit, pid, version)
        self.store.upsert_version(pid, version, commit_sha=commit, state="starting", order_id=oid, run_id=run_id)
        env = {"WORLD_MCP_URL": world_info.get("mcp_url", ""), "APP_TOKEN": world_info.get("app_token", "")}
        running = await self.deployer.start(pid, version, app_dir, env)
        self.store.upsert_version(pid, version, port=running.port, state="healthy")
        old = self.traffic.switch(pid, version, run_id)  # from here new deliveries go to `version`
        self.store.upsert_version(pid, version, state="live", live_at=time.time())
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="deploy", harness="harness",
                           model=None, started=t0, outcome="ok", commit=commit,
                           notes=f"switched live {old} -> {version}")
        if old and old != version:
            self.store.upsert_version(pid, old, state="draining")
            asyncio.get_running_loop().create_task(self._stop_old(pid, old))

    async def _stop_old(self, pid: str, version: str) -> None:
        await self.deployer.drain_and_stop(pid, version)
        self.store.upsert_version(pid, version, state="stopped")

    def _init_repo(self, repo: Path, pid: str, run_id: str | None, o: dict[str, Any]) -> str:
        if repo.exists():
            shutil.rmtree(repo)
        shutil.copytree(self.template_dir, repo)
        (repo / "REQUEST.md").write_text(
            f"# {o.get('client_name') or pid}\n\nOrder {o['order_id']} (run {run_id})\n\n{o['request_text']}\n",
            encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        git(repo, "add", "-A")
        git(repo, "commit", "-m", f"v1: initial build for order {o['order_id']}\n\nRun: {run_id}")
        return git(repo, "rev-parse", "HEAD")

    def _repo_url(self, pid: str) -> str:
        return f"local://products/{pid}"  # replaced by the GitHub repo URL once the GitHub App is set up
