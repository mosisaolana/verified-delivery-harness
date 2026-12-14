"""Order pipeline: submit_order returns at once; this runs in the background.

new_product:
  discovering  world_brief, then world_ask per person (discovery.py) -> conversations/
  building     choose a template, write the mold and its config into a new
               product repo, commit (names the issue and run)        -> ledger/
  testing      the gate runs the examiner's checks (checks/<suite>) against
               the exported commit, twice                             -> gate/
  deploying    start the version, health check, switch live           -> ledger/
  live         mark_build_complete with the release record            -> releases.jsonl

change:
  building     parse the change into a new dated policy period, commit
  testing      gate
  deploying    start beside the live version, health check, switch, drain old
  live         report_change_live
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

from . import discovery, modelcfg
from .deploy import Deployer
from .gate import run_gate
from .publish import Publisher
from .records import Records
from .store import Store
from .traffic import TrafficChannel
from .world import World

log = logging.getLogger("harness.orders")

BOT_NAME = "delivery-harness[bot]"
BOT_EMAIL = "delivery-harness@users.noreply.github.com"
ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "templates"


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "product").lower()).strip("-")
    return s[:40] or "product"


def git(repo: Path, *args: str) -> str:
    env_args = ["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}"]
    return subprocess.run(["git", *env_args, "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def choose_template(client: str, request_text: str, brief: Any) -> tuple[str, str | None]:
    """(template dir name, check suite). Refund/returns desks get the refund_desk template."""
    text = f"{client} {request_text} {json.dumps(brief) if not isinstance(brief, str) else brief}".lower()
    if re.search(r"\b(refund|returns?|return policy)\b", text):
        return "refund_desk", "halden"
    return "generic_app", None


class OrderPipeline:
    def __init__(self, store: Store, deployer: Deployer, traffic: TrafficChannel, records: Records,
                 workdir: Path, template_dir: Path | None = None):
        self.store, self.deployer, self.traffic, self.records = store, deployer, traffic, records
        self.workdir = workdir
        self._tasks: dict[str, asyncio.Task] = {}
        self._product_locks: dict[str, asyncio.Lock] = {}
        self._restore_lock = asyncio.Lock()
        self.publisher = Publisher()
        traffic.restore = self.restore

    async def restore(self, pid: str, version: str):
        """Restart a live version after a harness restart, from its exported directory and its order's env."""
        async with self._restore_lock:
            running = self.deployer.get(pid, version)
            if running:
                return running
            v = self.store.get_version(pid, version)
            app_dir = self.deployer.version_dir(pid, version)
            if not v or not app_dir.exists():
                return None
            o = self.store.get_order(v["order_id"]) if v.get("order_id") else None
            first = self._first_order(pid)
            world_info = {**json.loads((first or {}).get("world_json") or "{}"),
                          **{k: x for k, x in json.loads((o or {}).get("world_json") or "{}").items() if x}}
            gw = (o or {}).get("gateway_json") or (first or {}).get("gateway_json")
            llm = modelcfg.resolve(json.loads(gw) if gw else None)
            env = {"WORLD_MCP_URL": world_info.get("mcp_url", ""), "APP_TOKEN": world_info.get("app_token", ""), **llm}
            log.warning("restoring %s %s after restart", pid, version)
            return await self.deployer.start(pid, version, app_dir, env)

    # ---- entry point from submit_order ---------------------------------
    def accept(self, order: dict[str, Any]) -> dict[str, Any]:
        if order["kind"] == "new_product":
            order["product_id"] = order.get("product_id") or slug(order.get("client_name") or order["order_id"])
        is_new = self.store.insert_order_if_new(order)
        row = self.store.get_order(order["order_id"])
        if is_new:
            self._tasks[order["order_id"]] = asyncio.get_running_loop().create_task(self._run(order["order_id"]))
            msg = "order accepted; working in the background"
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
        lock = self._product_locks.setdefault(o["product_id"], asyncio.Lock())
        try:
            async with lock:  # one build at a time per product; a change waits for the first build
                if o["kind"] == "change":
                    await self._change(o)
                else:
                    await self._new_product(o)
        except Exception as e:  # noqa: BLE001
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", note=f"{type(e).__name__}: {e}"[:500])

    def _set(self, order_id: str, state: str, stage: str, note: str = "") -> None:
        self.store.update_order(order_id, state=state, stage=stage, note=note)

    def _world(self, world_info: dict) -> World | None:
        return World(world_info["mcp_url"], world_info.get("factory_token", "")) if world_info.get("mcp_url") else None

    async def _new_product(self, o: dict[str, Any]) -> None:
        oid, pid, run_id = o["order_id"], o["product_id"], o["run_id"]
        world_info = json.loads(o["world_json"] or "{}")
        world = self._world(world_info)

        # ---- discovering
        self._set(oid, "discovering", "brief", "reading the client's brief")
        t0 = time.time()
        brief = await world.call("world_brief") if world else {"request_text": o["request_text"]}
        self.records.conversation(product_id=pid, order_id=oid, entry={
            "kind": "brief", "client_name": o["client_name"], "request_text": o["request_text"], "brief": brief})
        template, suite = choose_template(o["client_name"] or "", o["request_text"] or "", brief)
        qa: list[dict] = []
        if world:
            self._set(oid, "discovering", "questions", "asking the client's people")
            qa = await discovery.discover(world, self.records, pid, oid, brief)
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="discover", harness="harness",
                           model=None, started=t0, outcome="ok",
                           notes=f"{len(qa)} questions; template={template}")

        # ---- building
        self._set(oid, "building", "mold", f"writing the mold ({template})")
        t0 = time.time()
        repo = self.workdir / "products" / pid
        commit, issue = await asyncio.to_thread(self._init_repo, repo, pid, run_id, o, template, qa)
        pushed = await asyncio.to_thread(self.publisher.push, repo, pid)
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="template+mold",
                           model=None, started=t0, outcome="ok", commit=commit,
                           notes=f"templates/{template} configured from mold.json; issue {issue}; push {pushed}")

        # ---- testing + deploying
        version = "v1"
        await self._gate_deploy_switch(o, pid, version, repo, commit, world_info, suite)

        release = {"product_id": pid, "version": version, "repo_url": self.publisher.repo_url(pid),
                   "commit_sha": commit, "notes": f"{template}; gate suite={suite}; issue {issue}"}
        await asyncio.to_thread(self.publisher.close_issue, pid, issue, f"Released as {version} ({commit}) in run {run_id}.")
        if world:
            await world.call("mark_build_complete", {"order_id": oid, "release": release})
        self.records.release({**release, "run_id": run_id, "order_id": oid, "kind": "new_product"})
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    async def _change(self, o: dict[str, Any]) -> None:
        oid, pid, run_id = o["order_id"], o["product_id"], o["run_id"]
        world_info = json.loads(o["world_json"] or "{}")
        first = self._first_order(pid)
        base_world = json.loads(first["world_json"] or "{}") if first else {}
        world_info = {**base_world, **{k: v for k, v in world_info.items() if v}}
        world = self._world(world_info)
        self.records.conversation(product_id=pid, order_id=oid,
                                  entry={"kind": "change_request", "request_text": o["request_text"],
                                         "virtual_now": o["virtual_now"]})
        self._set(oid, "building", "change", "building the change")
        t0 = time.time()
        repo = self.workdir / "products" / pid
        n = len(self.store.versions(pid)) + 1
        version = f"v{n}"
        suite = None
        cfg_path = repo / "policy.json"
        notes = "change recorded"
        if cfg_path.exists():
            suite = "halden"
            period, unparsed = discovery.parse_refund_change(o["request_text"] or "", o["virtual_now"],
                                                             f"change-{oid}")
            cfg = json.loads(cfg_path.read_text())
            cfg.setdefault("periods", []).append(period)
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
            mold_path = repo / "mold.json"
            mold = json.loads(mold_path.read_text())
            mold.setdefault("changes", []).append({"order_id": oid, "request": o["request_text"],
                                                   "period": period, "unparsed": unparsed})
            mold_path.write_text(json.dumps(mold, indent=2) + "\n")
            notes = f"new period {period}; unparsed: {unparsed}"
        (repo / "CHANGES.md").open("a", encoding="utf-8").write(f"\n## {version} (order {oid})\n\n{o['request_text']}\n")
        issue = await asyncio.to_thread(self.publisher.open_issue, repo, pid, f"Change order {oid} -> {version}",
                                        f"Run {run_id}\n\n{o['request_text']}")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", f"{version}: change order {oid} ({issue})\n\nIssue: {issue}\nRun: {run_id}\nOrder: {oid}")
        commit = git(repo, "rev-parse", "HEAD")
        notes += f"; push {await asyncio.to_thread(self.publisher.push, repo, pid)}"
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="mold-change",
                           model=None, started=t0, outcome="ok", commit=commit, notes=notes[:1000])

        await self._gate_deploy_switch(o, pid, version, repo, commit, world_info, suite)

        release = {"product_id": pid, "version": version, "repo_url": self.publisher.repo_url(pid),
                   "commit_sha": commit, "notes": f"change order {oid}; issue {issue}"}
        await asyncio.to_thread(self.publisher.close_issue, pid, issue, f"Live as {version} ({commit}) in run {run_id}.")
        if world:
            await world.call("report_change_live", {"order_id": oid, "version": version, "commit_sha": commit})
        self.records.release({**release, "run_id": run_id, "order_id": oid, "kind": "change"})
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    def _first_order(self, pid: str) -> dict[str, Any] | None:
        return self.store._one(
            "SELECT * FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC", (pid,))

    async def _gate_deploy_switch(self, o: dict[str, Any], pid: str, version: str, repo: Path, commit: str,
                                  world_info: dict[str, Any], suite: str | None) -> None:
        oid, run_id = o["order_id"], o["run_id"]
        app_dir = self.deployer.export_commit(repo, commit, pid, version)

        self._set(oid, "testing", "gate", f"examiner checks on {version}")
        t0 = time.time()
        gate = await asyncio.to_thread(run_gate, self.records, pid, version, app_dir, suite) if suite else \
            {"passed": True, "note": "no suite"}
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="evaluate", harness="examiner",
                           model=None, started=t0, outcome="pass" if gate["passed"] else "fail", commit=commit,
                           notes=json.dumps(gate)[:1000])
        if not gate["passed"]:
            raise RuntimeError(f"gate refused {version}: {json.dumps(gate)[:300]}")

        self._set(oid, "deploying", "start", f"starting {version} beside the live version")
        t0 = time.time()
        self.store.upsert_version(pid, version, commit_sha=commit, state="starting", order_id=oid, run_id=run_id)
        llm = modelcfg.resolve(json.loads(o["gateway_json"]) if o.get("gateway_json") else None)
        if llm["LLM_SOURCE"] == "none":
            first = self._first_order(pid)
            if first and first.get("gateway_json"):
                llm = modelcfg.resolve(json.loads(first["gateway_json"]))
        env = {"WORLD_MCP_URL": world_info.get("mcp_url", ""), "APP_TOKEN": world_info.get("app_token", ""), **llm}
        running = await self.deployer.start(pid, version, app_dir, env)
        self.store.upsert_version(pid, version, port=running.port, state="healthy")
        old = self.traffic.switch(pid, version, run_id)  # from here new deliveries go to `version`
        self.store.upsert_version(pid, version, state="live", live_at=time.time())
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="deploy", harness="harness",
                           model=None, started=t0, outcome="ok", commit=commit,
                           notes=f"switched live {old} -> {version}; model={llm['LLM_SOURCE']}")
        if old and old != version:
            self.store.upsert_version(pid, old, state="draining")
            asyncio.get_running_loop().create_task(self._stop_old(pid, old))

    async def _stop_old(self, pid: str, version: str) -> None:
        await self.deployer.drain_and_stop(pid, version)
        self.store.upsert_version(pid, version, state="stopped")

    def _init_repo(self, repo: Path, pid: str, run_id: str | None, o: dict[str, Any], template: str,
                   qa: list[dict]) -> tuple[str, str]:
        self.publisher.ensure_repo(pid, f"{o.get('client_name') or pid}: built by the delivery harness")
        if repo.exists():
            shutil.rmtree(repo)
        shutil.copytree(TEMPLATES / template, repo, ignore=shutil.ignore_patterns("__pycache__", "*.db*"))
        (repo / "REQUEST.md").write_text(
            f"# {o.get('client_name') or pid}\n\nOrder {o['order_id']} (run {run_id})\n\n{o['request_text']}\n",
            encoding="utf-8")
        if (repo / "policy.json").exists():
            base = json.loads((repo / "policy.json").read_text())
            mold = discovery.refund_desk_mold(o.get("client_name") or pid, o.get("request_text") or "", qa, base)
            (repo / "mold.json").write_text(json.dumps(mold, indent=2) + "\n")
            (repo / "policy.json").write_text(json.dumps(discovery.config_from_mold(mold, base), indent=2) + "\n")
        else:
            (repo / "mold.json").write_text(json.dumps({"product": template, "request": o.get("request_text"),
                                                        "questions": len(qa)}, indent=2) + "\n")
        (repo / ".gitignore").write_text("__pycache__/\n*.db\n*.db-*\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        issue = self.publisher.open_issue(repo, pid, f"Build v1 for order {o['order_id']}",
                                          f"Run {run_id}\n\nRequest:\n\n{o.get('request_text')}\n\n"
                                          f"Mold: mold.json ({len(qa)} questions asked)")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", f"v1: initial build for order {o['order_id']} ({issue})\n\nIssue: {issue}\nRun: {run_id}")
        return git(repo, "rev-parse", "HEAD"), issue
