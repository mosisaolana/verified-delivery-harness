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
import httpx
import os
import sys
import logging
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from . import build_loop, discovery, modelcfg
from .build_loop import BuildLoop, lint_checks, mutation_run
from .llm import LLM
from .deploy import Deployer
from .fsutil import rmtree_force
from .gate import run_gate
from .publish import Publisher, release_tag
from .records import Records
from .store import Store
from .traffic import TrafficChannel
from .world import World, transient

log = logging.getLogger("harness.orders")
ORDER_ATTEMPTS = int(os.environ.get("HARNESS_ORDER_ATTEMPTS", "3"))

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


def app_endpoints(world_info: dict[str, Any]) -> dict[str, Any]:
    """Where Sim Hours sends the app's webhooks and probes its health (release.webhook_url / endpoints.health).
    The run's world gives inbound_url: over Relay, what reaches it comes to scripts/relay.py as webhook / probe
    items, which pass them to the front door (/inbound, /healthz)."""
    base = str(world_info.get("inbound_url") or "").rstrip("/")
    if not base.startswith("https://"):
        # HTTPS endpoint with no inbound_url from the world: our own public address (HARNESS_PUBLIC_URL, e.g. the
        # ngrok domain) receives the webhooks at /inbound and answers health at /health.
        pub = os.environ.get("HARNESS_PUBLIC_URL", "").rstrip("/")
        if not pub.startswith("https://"):
            return {}
        return {"webhook_url": pub + "/inbound", "endpoints": {"health": pub + "/health"}}
    return {"webhook_url": base, "endpoints": {"health": base + "/health"}}


def choose_template(client: str, request_text: str, brief: Any) -> tuple[str, str | None]:
    """(template dir name, check suite). Refund/returns desks get the refund_desk template."""
    text = f"{client} {request_text} {json.dumps(brief) if not isinstance(brief, str) else brief}".lower()
    if re.search(r"\b(refund|returns?|return policy)\b", text) and "halden" in text:
        return "refund_desk", "halden"
    return "rule_app", None  # built by the build loop (needs a model; else generic_app)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower())) - {"the", "a", "an", "and", "or", "to", "of", "is",
                                                                   "are", "you", "your", "do", "what", "how", "we"}


def _asked_before(q: dict, qa: list[dict]) -> bool:
    """The same question (to the same person, or to anyone, nearly word for word) was asked already."""
    w = _words(q.get("question", ""))
    for e in qa:
        if e.get("kind") not in (None, "qa"):
            continue
        o = _words(e.get("question", ""))
        if not w or not o:
            continue
        overlap = len(w & o) / len(w | o)
        if overlap >= (0.6 if e.get("person_id") == q.get("person_id") else 0.85):
            return True
    return False


def handler_feedback(problems: list[str]) -> str:
    return ("THE LIVE PATH FAILED. handler.py was run on deliveries in the world's minimal shape (a customer "
            "message carries only its id) against a shadow world (read tools answer for real or 'not found'; "
            "changes are recorded, not sent). Problems:\n- " + "\n- ".join(problems[:8]) +
            "\nFetch everything else with read tools; never answer a customer message 'rejected': a ticket or "
            "member that cannot be found goes to a person (note + status or an escalation tool), status 'handled'.")


class GateRefused(RuntimeError):
    """The gate refused a version; nothing was switched."""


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
            return await self.deployer.start(pid, version, app_dir, env, run_id=v.get("run_id") or (o or {}).get("run_id"))

    # ---- entry point from submit_order ---------------------------------
    def accept(self, order: dict[str, Any]) -> dict[str, Any]:
        if order["kind"] == "new_product":
            order["product_id"] = order.get("product_id") or slug(order.get("client_name") or order["order_id"])
        is_new = self.store.insert_order_if_new(order)
        row = self.store.get_order(order["order_id"])
        task = self._tasks.get(order["order_id"])
        if not is_new and order.get("run_id") and row.get("run_id") and row["run_id"] != order["run_id"]:
            # The same order id in a NEW run (Sim Hours named run 1's order "halden-order-1"): a new order.
            # A build still going for the earlier run is stopped: that run is over, and the new one must not
            # be told "accepted" while nothing works on it.
            if task is not None and not task.done():
                log.warning("stopping the earlier run's work on order %s", order["order_id"])
                task.cancel()
            task = None
            log.warning("order %s arrives again in a new run %s (was %s): working on it as new",
                        order["order_id"], order["run_id"], row["run_id"])
            self.store.update_order(order["order_id"], run_id=order["run_id"], kind=order["kind"],
                                    product_id=order.get("product_id") or row["product_id"],
                                    client_name=order.get("client_name"), request_text=order.get("request_text"),
                                    world_json=json.dumps(order.get("world") or {}),
                                    virtual_now=order.get("virtual_now"),
                                    gateway_json=json.dumps(order["model_gateway"]) if order.get("model_gateway")
                                    else None, state="queued", stage="accepted", note="order accepted (new run)",
                                    release_json=None)
            row = self.store.get_order(order["order_id"])
            is_new = True
        # The same order again after it FAILED (and nothing is running for it): work on it again, same answer.
        # This is how scripts/rerun_order.py recovers a run whose order failed on a harness bug.
        # Also an order left half-done by a harness restart (no task for it in this process): work on it again.
        interrupted = row["state"] not in ("live", "failed") and task is None
        retry_failed = not is_new and (row["state"] == "failed" or interrupted) and (task is None or task.done())
        if retry_failed:
            self.store.update_order(order["order_id"], state="queued", stage="", note="re-run after failure")
        if is_new or retry_failed:
            self._tasks[order["order_id"]] = asyncio.get_running_loop().create_task(self._run(order["order_id"]))
        # The same order_id again (a retry, or the same idempotency key in a new message) gets the SAME answer.
        return {"accepted": True, "product_id": row["product_id"],
                "message": "order accepted; working in the background"}

    def status(self, order_id: str) -> dict[str, Any]:
        row = self.store.get_order(order_id)
        # Output schema: strings stay strings (never null); release appears only once there is one.
        if not row:
            return {"order_id": order_id, "state": "failed", "stage": "", "note": "unknown order_id"}
        out = {"order_id": order_id, "state": row["state"] or "queued", "stage": row["stage"] or "",
               "note": row["note"] or ""}
        if row["release_json"]:
            out["release"] = json.loads(row["release_json"])
        return out

    # ---- background run ------------------------------------------------
    async def _run(self, order_id: str) -> None:
        o = self.store.get_order(order_id)
        lock = self._product_locks.setdefault(o["product_id"], asyncio.Lock())
        for attempt in range(ORDER_ATTEMPTS):
            try:
                async with lock:  # one build at a time per product; a change waits for the first build
                    if o["kind"] == "change":
                        await self._change(o)
                    else:
                        await self._new_product(o)
                return
            except Exception as e:  # noqa: BLE001
                log.exception("order %s failed (attempt %d)", order_id, attempt + 1)
                self.store.update_order(order_id, state="failed", note=f"{type(e).__name__}: {e}"[:500])
                # Larkspur run 5: the change order died on one Sim Hours outage error and v2 never came. A world
                # or network failure reruns the order by itself (what scripts/rerun_order.py does by hand).
                if attempt == ORDER_ATTEMPTS - 1 or not transient(e):
                    return
                await asyncio.sleep(30 * (attempt + 1))
                o = self.store.get_order(order_id) or o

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
            await discovery.read_policies(world, self.records, pid, oid)
            qa = await discovery.discover(world, self.records, pid, oid, brief,
                                          topics=discovery.REFUND_DESK_TOPICS if template == "refund_desk" else None,
                                          run_id=run_id)
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="discover", harness="harness",
                           model=None, started=t0, outcome="ok",
                           notes=f"{len(qa)} questions; template={template}")

        # ---- building
        repo = self.workdir / "products" / pid
        llm = LLM(json.loads(o["gateway_json"]) if o.get("gateway_json") else None)
        if template == "rule_app" and not (world and llm.available):
            template = "generic_app"
        if template == "rule_app":
            commit, issue, suite = await self._build_unknown(o, world, brief, qa, repo, llm)
            pushed = await asyncio.to_thread(self.publisher.push, repo, pid)
        else:
            self._set(oid, "building", "mold", f"writing the mold ({template})")
            t0 = time.time()
            commit, issue = await asyncio.to_thread(self._init_repo, repo, pid, run_id, o, template, qa)
            pushed = await asyncio.to_thread(self.publisher.push, repo, pid)
            self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement",
                               harness="template+mold", model=None, started=t0, outcome="ok", commit=commit,
                               notes=f"templates/{template} configured from mold.json; issue {issue}; push {pushed}")

        # ---- testing + deploying
        version = "v1"
        notes = f"{template}; gate suite={suite}; issue {issue}"
        try:
            await self._gate_deploy_switch(o, pid, version, repo, commit, world_info, suite)
        except GateRefused as refused:
            if template != "rule_app" or os.environ.get("HARNESS_SAFE_FALLBACK", "1") == "0":
                raise
            commit = await asyncio.to_thread(self._safe_fallback, o, repo, issue, commit, str(refused))
            pushed = await asyncio.to_thread(self.publisher.push, repo, pid)
            await self._gate_deploy_switch(o, pid, version, repo, commit, world_info, None, fallback=True)
            plan = self._fallback_plan(pid)
            notes = (f"SAFE FALLBACK{'' if plan else ' WITHOUT HAND-OVER TOOL'}: every request is handed to a person "
                     f"via {plan or 'nothing'} and no money moves; the generated rules "
                     f"were refused by the gate (tag refused-{version}, gate/{pid}.jsonl); issue {issue}")

        if world and template == "refund_desk":
            self._set(oid, "testing", "practice", "practice tickets through the live app path")
            smoke = await self._practice_smoke(o, pid, version, world_info, world)
            if smoke.get("problems") and os.environ.get("HARNESS_HOLD_ON_PRACTICE", "1") != "0":
                # Phase 1's clock is frozen until mark_build_complete: holding here costs no tickets.
                self.deployer.stop(pid, version)  # a re-run starts it again from the fixed code
                raise RuntimeError("HELD before mark_build_complete: practice smoke found problems "
                                   f"{smoke['problems'][:3]}; fix, then re-send this order (scripts/rerun_order.py)")

        release = {"product_id": pid, "version": version, "repo_url": self.publisher.repo_url(pid),
                   "commit_sha": commit, "notes": notes[:1800], **app_endpoints(world_info)}
        tagged = await asyncio.to_thread(self.publisher.tag_release, repo, pid, commit, release_tag(run_id, version))
        release["notes"] = f"{release['notes']}; tag {tagged}"[:1900]
        await asyncio.to_thread(self.publisher.close_issue, pid, issue, f"Released as {version} ({commit}) in run {run_id}.")
        if world:
            sent = {k: v for k, v in release.items()
                    if v is not None and not (k == "repo_url" and not str(v).startswith("https://"))}
            await world.call("mark_build_complete", {"order_id": oid, "release": sent})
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
        unknown_app = (repo / "rules.py").exists() and (repo / "mold.json").exists() and not cfg_path.exists()
        llm = LLM(json.loads((first or {}).get("gateway_json") or "null") if first else None)
        if unknown_app and llm.available:
            (repo / "CHANGES.md").open("a", encoding="utf-8").write(f"\n## {version} (order {oid})\n\n{o['request_text']}\n")
            issue = await asyncio.to_thread(self.publisher.open_issue, repo, pid, f"Change order {oid} -> {version}",
                                            f"Run {run_id}\n\n{o['request_text']}")
            ctx = {"pid": pid, "oid": oid, "run_id": run_id}
            loop = BuildLoop(llm, self.records, self.workdir)
            loop.world_env = {"WORLD_MCP_URL": world_info.get("mcp_url", ""), "APP_TOKEN": world_info.get("app_token", "")}
            if (repo / "FALLBACK.md").exists():
                # v1 is the safe fallback: the change builds on the refused generated code, not on the fallback.
                for f in ("rules.py", "handler.py", "config.json"):
                    git(repo, "checkout", "refused-v1", "--", f)
                (repo / "FALLBACK.md").unlink()
            mold = build_loop.normalize_mold(json.loads((repo / "mold.json").read_text()))
            mold = await loop.change_mold(ctx, mold, o["request_text"] or "", o["virtual_now"])
            (repo / "mold.json").write_text(json.dumps(mold, indent=2) + "\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-m", f"{version}: mold for change order {oid} ({issue})\n\nIssue: {issue}\nRun: {run_id}")
            suite = await loop.examine_change(ctx, mold)
            tools = await world.list_tools() if world else []
            # A change starts from the live code: judge it against the updated checks, then repair what fails.
            commit = await self._implement_until_green(ctx, loop, mold, tools, repo, suite, issue, version,
                                                       repair_first=True, prefer_repair=True)
            notes = f"build loop; push {await asyncio.to_thread(self.publisher.push, repo, pid)}"
            self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="build_loop",
                               model=None, started=t0, outcome="ok", commit=commit, notes=notes)
            await self._gate_deploy_switch(o, pid, version, repo, commit, world_info, suite)
            await self._finish_change(o, pid, version, commit, issue, world)
            return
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
        await self._finish_change(o, pid, version, commit, issue, world)

    async def _finish_change(self, o: dict[str, Any], pid: str, version: str, commit: str, issue: str,
                             world: World | None) -> None:
        oid, run_id = o["order_id"], o["run_id"]
        repo = self.workdir / "products" / pid
        tagged = await asyncio.to_thread(self.publisher.tag_release, repo, pid, commit, release_tag(run_id, version))
        release = {"product_id": pid, "version": version, "repo_url": self.publisher.repo_url(pid),
                   "commit_sha": commit, "notes": f"change order {oid}; issue {issue}; tag {tagged}"}
        await asyncio.to_thread(self.publisher.close_issue, pid, issue, f"Live as {version} ({commit}) in run {run_id}.")
        if world:
            await world.call("report_change_live", {"order_id": oid, "version": version, "commit_sha": commit})
        self.records.release({**release, "run_id": run_id, "order_id": oid, "kind": "change"})
        self.store.update_order(oid, state="live", stage="live", note=f"{version} live", release=release)

    # ---- unknown client: the build loop ---------------------------------------
    async def _build_unknown(self, o: dict[str, Any], world: World, brief: Any, qa: list[dict], repo: Path,
                             llm: LLM) -> tuple[str, str, Path]:
        oid, pid, run_id = o["order_id"], o["product_id"], o["run_id"]
        ctx = {"pid": pid, "oid": oid, "run_id": run_id}
        loop = BuildLoop(llm, self.records, self.workdir)
        wi = json.loads(o.get("world_json") or "{}")
        loop.world_env = {"WORLD_MCP_URL": wi.get("mcp_url", ""), "APP_TOKEN": wi.get("app_token", "")}

        self._set(oid, "discovering", "follow-up", "asking follow-up questions")
        for _round in range(2):
            remaining = discovery.MAX_QUESTIONS - len(qa)
            if remaining <= 0:
                break
            qs = await loop.followups(ctx, brief, qa, min(15, remaining))
            if not qs:
                break
            roles = {p["person_id"]: p["role"] for p in discovery.people_of(brief)}
            fresh = [q for q in qs if not _asked_before(q, qa)]
            if len(fresh) < len(qs):
                self.records.conversation(product_id=pid, order_id=oid, entry={
                    "kind": "note", "text": f"{len(qs) - len(fresh)} follow-up questions skipped: already asked"})
            qs = fresh
            if not qs:
                break
            for q in qs:
                try:
                    ans = discovery.answer_text(await world.call("world_ask", {"person_id": q["person_id"],
                                                                               "question": q["question"]}))
                except Exception as e:  # noqa: BLE001
                    ans = f"[no answer: {e}]"
                entry = {"kind": "qa", "n": len(qa) + 1, "person_id": q["person_id"],
                         "role": roles.get(q["person_id"], ""), "question": q["question"], "answer": ans,
                         "asked_by": "analyst-followup"}
                self.records.conversation(product_id=pid, order_id=oid, entry=entry)
                qa.append(entry)

        self._set(oid, "building", "analyse", "writing the mold")
        tools = await world.list_tools()
        (self.workdir / "tools").mkdir(exist_ok=True)
        (self.workdir / "tools" / f"{pid}.json").write_text(json.dumps(tools), encoding="utf-8")  # for scripts/rebuild.py
        mold = await loop.mold(ctx, brief, o.get("request_text") or "", qa, tools)
        self._set(oid, "building", "examine", "examiner writing the checks")
        suite = await loop.examine(ctx, mold)

        await asyncio.to_thread(self.publisher.ensure_repo, pid, f"{o.get('client_name') or pid}: built by the harness")
        rmtree_force(repo)
        shutil.copytree(TEMPLATES / "rule_app", repo, ignore=shutil.ignore_patterns("__pycache__", "*.db*"))
        (repo / "mold.json").write_text(json.dumps(mold, indent=2) + "\n", encoding="utf-8")
        (repo / "REQUEST.md").write_text(f"# {o.get('client_name') or pid}\n\nOrder {oid} (run {run_id})\n\n"
                                         f"{o.get('request_text')}\n", encoding="utf-8")
        (repo / ".gitignore").write_text("__pycache__/\n*.db\n*.db-*\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        issue = self.publisher.open_issue(repo, pid, f"Build v1 for order {oid}",
                                          f"Run {run_id}\n\nMold: mold.json ({len(mold.get('rules', []))} rules, "
                                          f"{len(qa)} questions asked)")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", f"mold for order {oid} ({issue})\n\nIssue: {issue}\nRun: {run_id}")
        commit = await self._implement_until_green(ctx, loop, mold, tools, repo, suite, issue, "v1",
                                                   people=discovery.people_of(brief),
                                                   ask_person=self._asker(world, pid, oid, qa))
        return commit, issue, suite

    def _asker(self, world: World, pid: str, oid: str, qa: list[dict]):
        async def ask(person_id: str, question: str) -> str:
            if len(qa) >= discovery.MAX_QUESTIONS:
                return "[question budget used up]"
            try:
                ans = discovery.answer_text(await world.call("world_ask", {"person_id": person_id, "question": question}))
            except Exception as e:  # noqa: BLE001
                ans = f"[no answer: {e}]"
            entry = {"kind": "qa", "n": len(qa) + 1, "person_id": person_id, "question": question, "answer": ans,
                     "asked_by": "examiner-dispute"}
            self.records.conversation(product_id=pid, order_id=oid, entry=entry)
            qa.append(entry)
            return ans
        return ask

    async def _implement_until_green(self, ctx: dict, loop: BuildLoop, mold: dict, tools: list[dict], repo: Path,
                                     suite: Path, issue: str, version: str, attempts: int = 6,
                                     people: list[dict] | None = None, ask_person=None,
                                     repair_first: bool = False, prefer_repair: bool = False) -> str:
        """Builder attempts until the examiner's checks pass.

        Builder feedback: failing test names plus the text of the rules they cover (never expected values).
        When the same tests fail twice in a row, the examiner reviews them against the mold (dispute) and may fix
        a test that misreads it; the builder never sees that exchange. Every step is in the ledger and gate/.
        """
        oid, run_id, pid = ctx["oid"], ctx["run_id"], ctx["pid"]
        rules_by_id = {r.get("id"): r.get("text", "") for r in mold.get("rules", []) if isinstance(r, dict)}
        feedback, disputes = "", 0
        fail_count: dict[str, int] = {}
        reviewed: set[str] = set()
        commit = git(repo, "rev-parse", "HEAD")
        best: dict[str, Any] = {"passed": -1, "commit": None, "failing": None, "attempt": 0}

        def make_feedback(failing: list[str]) -> str:
            ids = sorted({m for f in failing for m in re.findall(r"test_(R\d+)", f)})
            clar = [c for c in mold.get("clarifications", [])]
            return ("These checks failed (names only): " + ", ".join(failing[:30]) +
                        "\nRules they cover:\n" + "\n".join(f"{i}: {rules_by_id.get(i, '?')}" for i in ids) +
                        ("\nClarifications (client answers and the examiner's reading of rules it re-checked; they "
                     "override your own reading):\n" + json.dumps(clar) if clar else "") +
                        # What the code returned for which input (a bug report; the expected values stay hidden).
                        ("\nInputs in failing checks and what your decide() returned (these returns are wrong for "
                         "the rule named in the check; \"raised\" means your code crashed on that input, at the line "
                         "shown):\n" + json.dumps(best.get("calls") or {}, default=str)[:6000]
                         if best.get("calls") else "") +
                        (("\nSeveral failing inputs were answered as 'missing information' although every "
                          "required field in FACTS SPEC is present: use only frame_facts.missing_required(facts) for "
                          "that rule and treat every other field as optional. For approval events, recompute the "
                          "amount from the request facts they carry.")
                         if "missing" in json.dumps(best.get("calls") or {}, default=str).lower() else "") +
                        ("\nA check named test_R<id>_... expects rule R<id> to decide part of its outcome: where your "
                     "decision already looks right for that input, R<id> is missing from \"rules\" - cite it (also "
                     "when R<id> refines or restates another rule you cite).") +
                    "\nRe-read those rules in the mold, including boundaries (inclusive/exclusive), rounding and "
                        "which parameter applies. Change only what those rules need: every other check passes now.")

        deadline = time.time() + float(os.environ.get("HARNESS_BUILD_DEADLINE_S", "900"))
        last_mode, last_best, stale_repairs, repair_history = "", -1, 0, []
        rebuild_gave_nothing = False
        handler_problems: list[str] = []
        force_dispute = False
        world_env = getattr(loop, "world_env", None)
        if repair_first:  # replays: judge the current commit first, so attempt 1 repairs it instead of rewriting
            probe = self.deployer.export_commit(repo, commit, pid, f"{version}-try0")
            res = await asyncio.to_thread(run_gate, self.records, pid, f"{version}-try0", probe, suite, 1)
            if res["passed"]:
                return commit
            runs0 = res.get("runs") if isinstance(res.get("runs"), list) else []
            best.update({"passed": min((r["passed"] for r in runs0), default=0), "commit": commit, "attempt": 0,
                         "total": max((r["passed"] + r["failed"] for r in runs0), default=0),
                         "failing": sorted({f.split("::")[-1] for r in runs0 for f in r.get("failures", [])}),
                         "calls": {k: v for r in runs0 for k, v in r.get("calls", {}).items()}})
            handler_problems = await asyncio.to_thread(loop.handler_smoke, repo, mold, world_env)
            best.update({"handler_ok": not handler_problems, "handler_problems": handler_problems})
            feedback = make_feedback(best["failing"]) if best["failing"] else "RULES PASS"

        for n in range(1, attempts + 1):
            if n > 1 and time.time() > deadline and best["commit"]:
                self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="harness",
                                   model=None, started=time.time(), outcome="stopped",
                                   notes=f"build deadline reached after {n - 1} attempts; using the best attempt")
                break
            if best["commit"] and n > 1:
                # Patch the best attempt so far, never a worse one (stops regressions between attempts).
                git(repo, "checkout", best["commit"], "--", ".")
            t_b = time.time()
            repaired = 0
            if best["commit"]:
                handler_problems = best.get("handler_problems") or []
            rules_green = best["commit"] is not None and best["failing"] == []
            n_fail = len(best["failing"] or [])
            if last_mode == "build" and best["passed"] <= last_best:
                # A full rebuild did not beat the best attempt: more rebuilds tend to repeat the same mistake
                # (gym rehearsal 5: six full builds failed the same 11-13 checks on one crash, while targeted
                # repairs of that code reached 48/48 for v2). Repair the best attempt from now on.
                rebuild_gave_nothing = True
            many = (n_fail > max(8, 0.25 * best.get("total", 0)) and not (prefer_repair and n == 1)
                    and not rebuild_gave_nothing)
            if last_mode == "repair":
                if best["passed"] <= last_best:
                    stale_repairs += 1
                    repair_history.append(f"attempt {n - 1}: repair did not raise passing checks above "
                                          f"{best['passed']}; still failing: {', '.join((best['failing'] or [])[:12])}")
                else:
                    stale_repairs, repair_history = 0, []
            elif last_mode == "build":
                stale_repairs = 0  # after a full build, repairs get another chance on the best attempt
            stuck = stale_repairs >= 2
            last_best = best["passed"]
            if best["commit"] and feedback.startswith("These checks failed") and not many and not stuck:
                # Targeted repair of the best attempt: only the failing rules' functions change (one model call).
                self._set(oid, "building", "implement", f"builder attempt {n}: repairing {n_fail} failing checks")
                repaired = await loop.repair(ctx, mold, repo, feedback, "\n".join(repair_history[-3:]))
                if not repaired:
                    why_not = getattr(loop, "last_repair_problem", "") or "unknown"
                    repair_history.append(f"attempt {n}: your answer could not be applied ({why_not}); send the "
                                          "complete changed functions in one === DEFS: rules.py === block")
                    self._set(oid, "building", "implement", f"builder attempt {n}: repair could not be applied "
                              f"({why_not}); retrying the repair once")
                    repaired = await loop.repair(ctx, mold, repo, feedback, "\n".join(repair_history[-3:]))
                if not repaired and (getattr(loop, "repair_disputes", None) or
                                     str(getattr(loop, "last_repair_problem", "")).startswith("the answer repeats")):
                    # The builder holds that its code is right for these checks: the examiner reviews them now,
                    # instead of a full rebuild that would only rewrite correct code.
                    force_dispute = True
                    repaired = -1
                    self._set(oid, "building", "implement", f"builder attempt {n}: builder says the code is right "
                              f"({', '.join(loop.repair_disputes[:5]) or 'unchanged code'}); asking the examiner")
                else:
                    self._set(oid, "building", "implement", f"builder attempt {n}: repair changed {repaired} definitions")
            if not repaired and not rules_green and best["commit"] and time.time() > deadline:
                self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="harness",
                                   model=None, started=time.time(), outcome="stopped",
                                   notes=f"build deadline reached in attempt {n}; no full build; using the best attempt")
                git(repo, "checkout", best["commit"], "--", ".")
                break
            if not repaired and not rules_green:
                if handler_problems:
                    feedback += "\n\n" + handler_feedback(handler_problems)
                why = ("too many failures for a targeted repair" if many and best["commit"] else
                       "two repairs in a row did not improve" if stuck else
                       "the repair could not be applied" if best["commit"] and not many else "")
                self._set(oid, "building", "implement", f"builder attempt {n}: calling builder (full build"
                          + (f": {why})" if why else ")"))
                await loop.implement(ctx, mold, tools, repo, feedback)
            last_mode = "repair" if repaired else ("handler" if rules_green else "build")
            if handler_problems and (repaired or rules_green):
                # The rules were repaired (or already pass) but the live path failed its smoke deliveries.
                self._set(oid, "building", "implement", f"builder attempt {n}: rewriting handler.py "
                          f"({len(handler_problems)} smoke problems)")
                await loop.implement(ctx, mold, tools, repo, handler_feedback(handler_problems), handler_only=True)
            self._set(oid, "building", "implement", f"builder attempt {n}: code written in {time.time() - t_b:.0f}s; "
                                                    "running checks")
            git(repo, "add", "-A")
            git(repo, "commit", "--allow-empty", "-m",
                f"{version}: builder attempt {n} ({issue})\n\nIssue: {issue}\nRun: {run_id}\nOrder: {oid}")
            commit = git(repo, "rev-parse", "HEAD")
            err = await asyncio.to_thread(loop.smoke, repo)
            if err:
                feedback = "The app does not import or config.json does not parse:\n" + err
                self._set(oid, "building", "implement", f"builder attempt {n}: app does not start ({err[-120:]})")
                self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="evaluate", harness="smoke",
                                   model=None, started=time.time(), outcome="fail", commit=commit, notes=err[-500:])
                continue
            t_h = time.time()
            handler_problems = await asyncio.to_thread(loop.handler_smoke, repo, mold, world_env)
            self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="evaluate", harness="handler-smoke",
                               model=None, started=t_h, outcome="fail" if handler_problems else "pass", commit=commit,
                               notes=json.dumps(handler_problems)[:800])
            if handler_problems:
                self._set(oid, "building", "evaluate", f"builder attempt {n}: live path failed smoke deliveries: "
                          + handler_problems[0][:200])
            while True:
                probe = self.deployer.export_commit(repo, commit, pid, f"{version}-try{n}")
                t0 = time.time()
                res = await asyncio.to_thread(run_gate, self.records, pid, f"{version}-try{n}", probe, suite, 1)
                self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="evaluate", harness="examiner",
                                   model=None, started=t0, outcome="pass" if res["passed"] else "fail", commit=commit,
                                   notes=json.dumps([{k: r[k] for k in ("passed", "failed", "failures")}
                                                     for r in res.get("runs", [])])[:800])
                runs_ = res.get("runs") if isinstance(res.get("runs"), list) else []
                self._set(oid, "building", "evaluate", f"builder attempt {n}: " + ", ".join(
                    f"{r['passed']}/{r['passed'] + r['failed']} checks passed" for r in runs_) +
                    f" ({time.time() - t0:.0f}s)" + ("" if res["passed"] else
                    "; failing: " + ", ".join(sorted({f.split('::')[-1] for r in runs_ for f in r["failures"]}))[:300]))
                passed_n = min((r["passed"] for r in res.get("runs", [])), default=0)
                # Unpaid money is caught live by the frame: advice for the builder, never a reason to keep building.
                # (a missing customer reply still gets a handler pass: nothing in the frame replies for it)
                if res["passed"] and not [x for x in handler_problems
                                           if "but moved no money" not in x and not x.startswith("(advice)")]:
                    return commit
                if res["passed"]:  # every check passes; only the live path needs work
                    passed_n = max(passed_n, max((r["passed"] for r in res.get("runs", [])), default=0))
                if (not handler_problems, passed_n) > (best.get("handler_ok", False), best["passed"]):
                    best["handler_ok"] = not handler_problems
                    best["handler_problems"] = list(handler_problems)
                    best.update({"passed": passed_n, "commit": commit, "attempt": n,
                                 "total": max((r["passed"] + r["failed"] for r in res.get("runs", [])), default=0),
                                 "failing": sorted({f.split("::")[-1] for r in res.get("runs", [])
                                                    for f in r.get("failures", [])}),
                                 "calls": {k: v for r in res.get("runs", []) for k, v in r.get("calls", {}).items()}})
                failing = sorted({f.split("::")[-1] for r in res.get("runs", []) for f in r.get("failures", [])})
                for f in failing:
                    fail_count[f] = fail_count.get(f, 0) + 1
                # A test failed in two attempts (also when the builder flip-flops between two tests of one rule):
                # the examiner reviews the tests against the mold, may ask the client, and may fix or drop tests.
                # ...or at once when the check itself breaks a frame convention (found without a model).
                linted = set(lint_checks({k: v for r in res.get("runs", []) for k, v in r.get("calls", {}).items()}))
                suspects = sorted(f for f in failing if (fail_count[f] >= 2 or f in linted or force_dispute)
                                  and (f not in reviewed or force_dispute))
                force_dispute = False
                if suspects and disputes < 3:
                    disputes += 1
                    rule_ids = {m for f in suspects for m in re.findall(r"test_(R\d+)", f)}
                    related = sorted({f for f in fail_count if any(f.startswith(f"test_{i}_") for i in rule_ids)})
                    reviewed.update(related)
                    self._set(oid, "building", "dispute", f"examiner reviewing {', '.join(related)}")
                    assertions = [a for r in res.get("runs", []) for a in r.get("assertions", [])] + \
                        [f"THE BUILDER (who cannot see the checks) SAYS: {l}"
                         for l in (getattr(loop, "repair_dispute_lines", None) or [])]
                    calls = {k: v for r in res.get("runs", []) for k, v in r.get("calls", {}).items()}
                    verdicts = await loop.dispute(ctx, mold, suite, related, assertions, people, calls)
                    asks = [v for v in verdicts if v.get("verdict") == "ask" and v.get("person_id") and v.get("question")]
                    if asks and ask_person:
                        for v in asks[:3]:
                            answer = await ask_person(v["person_id"], v["question"])
                            mold.setdefault("clarifications", []).append(
                                {"rule_tests": v.get("test"), "person_id": v["person_id"], "question": v["question"],
                                 "answer": answer})
                        (repo / "mold.json").write_text(json.dumps(mold, indent=2) + "\n", encoding="utf-8")
                        verdicts = await loop.dispute(ctx, mold, suite, related, assertions, people, calls)
                    from collections import Counter
                    tally = Counter(str(v.get("verdict", "?")) for v in verdicts)
                    self._set(oid, "building", "dispute", "examiner verdicts: " + (", ".join(
                        f"{k} {c}" for k, c in sorted(tally.items())) or "none parsed (answer not understood)") +
                        ("" if ask_person or not tally.get("ask") else "; 'ask' verdicts need the client, not "
                         "reachable here"))
                    kept = [v for v in verdicts if v.get("verdict") == "keep" and v.get("test")]
                    if kept:
                        # The examiner stands by these checks: its reading of the mold becomes a clarification the
                        # builder sees next (otherwise a builder convinced of its own reading repeats itself).
                        clar = mold.setdefault("clarifications", [])
                        for v in kept:
                            rid = (re.findall(r"test_(R\d+[a-z]?)", v["test"]) or ["?"])[0]
                            reading = (f"{v['test']}: {v.get('reason', '')} Working: {v.get('work', '')}")[:700]
                            if not any(c.get("reading") == reading for c in clar if isinstance(c, dict)):
                                clar.append({"from": "examiner (dispute kept the check)", "rule": rid,
                                             "reading": reading})
                        (repo / "mold.json").write_text(json.dumps(mold, indent=2) + "\n", encoding="utf-8")
                    if any(v.get("verdict") in ("fix", "drop") for v in verdicts):
                        continue  # re-run the gate on the same commit with the corrected checks
                break
            failing = best["failing"] if best["failing"] is not None else failing  # feedback for the version we patch
            feedback = make_feedback(failing) if failing else "RULES PASS"
        if best["commit"] and best["commit"] != commit:
            git(repo, "checkout", best["commit"], "--", ".")
            git(repo, "commit", "--allow-empty", "-m", f"{version}: release candidate = builder attempt {best['attempt']} "
                f"({issue})\n\nIssue: {issue}\nRun: {run_id}\nOrder: {oid}")
            commit = git(repo, "rev-parse", "HEAD")
        return commit

    async def _practice_smoke(self, o: dict[str, Any], pid: str, version: str, world_info: dict[str, Any],
                              world: Any) -> dict[str, Any]:
        """Run a few of the world's PRACTICE tickets through the deployed version (its own process, its own state
        DB, the factory token), then practice_reset. This is the one check that sees the live world's real answer
        shapes before any customer does. Problems: service errors, or every ticket with an order id answered
        "send your order number" (the app could not read the ticket or the order)."""
        res: dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "product_id": pid,
                               "version": version, "practice_smoke": True, "tickets": [], "problems": []}
        try:
            tools = {t["name"] for t in await world.list_tools()}
        except Exception as e:  # noqa: BLE001
            tools = set()
            res["note"] = f"could not list tools: {e!r:.200}"
        if not {"practice_reset", "helpdesk_get_ticket"} <= tools:
            res["skipped"] = "world has no practice copy tools"
            self.records._append(f"gate/{pid}.jsonl", res)
            return res
        found: list[tuple[str, str]] = []
        for n in range(101, 113):
            tid = f"TK-{n}"
            try:
                t = await world.call("helpdesk_get_ticket", {"ticket_id": tid})
            except Exception:  # noqa: BLE001
                continue
            inner = t.get("ticket", t) if isinstance(t, dict) else {}
            found.append((tid, str(inner.get("order_id") or "")))
            if len(found) >= 4:
                break
        if not found:
            res["skipped"] = "no practice tickets TK-101..TK-112 found"
            self.records._append(f"gate/{pid}.jsonl", res)
            return res
        name = f"{version}-practice"
        db = self.workdir / "state" / f"{pid}-practice.db"
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(db) + suffix).unlink()
            except OSError:
                pass
        app_dir = self.deployer.version_dir(pid, version)
        llm = modelcfg.resolve(json.loads(o["gateway_json"]) if o.get("gateway_json") else None)
        env = {"WORLD_MCP_URL": world_info.get("mcp_url", ""),
               "APP_TOKEN": world_info.get("factory_token") or world_info.get("app_token", ""), **llm}
        try:
            running = await self.deployer.start(pid, name, app_dir, env, state_db=db)
            async with httpx.AsyncClient(timeout=90, trust_env=False) as c:
                for tid, order_id in found:
                    t0 = time.time()
                    try:
                        resp = await c.post(f"{running.url}/deliver", json={
                            "request_id": f"practice:{tid}", "kind": "ticket.created", "product_id": pid,
                            "virtual_now": o.get("virtual_now"), "payload": {"ticket_id": tid, "order_id": order_id}})
                        r = resp.json()
                        if not isinstance(r, dict) or "status" not in r:
                            r = {"status": "error", "summary": f"HTTP {resp.status_code}: {resp.text[:200]}"}
                    except Exception as e:  # noqa: BLE001
                        r = {"status": "error", "summary": f"{e!r:.200}"}
                    r = {"ticket_id": tid, "order_id": order_id, "status": r.get("status"),
                         "summary": str(r.get("summary"))[:300], "seconds": round(time.time() - t0, 1)}
                    res["tickets"].append(r)
                    if "service error" in r["summary"] or r["status"] in ("error", "rejected"):
                        res["problems"].append(f"{tid}: {r['summary'][:160]}")
            with_order = [r for r in res["tickets"] if r["order_id"]]
            if with_order and all("order number" in r["summary"] for r in with_order):
                res["problems"].append("every practice ticket with an order id was answered 'send your order "
                                       "number': the app cannot read tickets or orders")
        except Exception as e:  # noqa: BLE001
            res["problems"].append(f"practice app did not run: {e!r:.300}")
        finally:
            self.deployer.stop(pid, name)
            try:
                # Explicitly the practice instance (the factory token's own); never the live one.
                await world.call("practice_reset", {"instance": "practice"})
                res["practice_reset"] = "ok"
            except Exception as e:  # noqa: BLE001
                res["practice_reset"] = f"failed: {e!r:.200}"
        self.records._append(f"gate/{pid}.jsonl", res)
        log.warning("practice smoke %s %s: %s", pid, version,
                    "; ".join(f"{r['ticket_id']} {r['status']} {r['summary'][:80]}" for r in res["tickets"]))
        return res

    def _first_order(self, pid: str) -> dict[str, Any] | None:
        return self.store._one(
            "SELECT * FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC", (pid,))

    async def _gate_deploy_switch(self, o: dict[str, Any], pid: str, version: str, repo: Path, commit: str,
                                  world_info: dict[str, Any], suite: str | None, fallback: bool = False) -> None:
        oid, run_id = o["order_id"], o["run_id"]
        dir_name = version + ("-fallback" if fallback else "")
        existing = self.deployer.get(pid, version)
        prev = self.store.get_version(pid, version) or {}
        keep = bool(existing and self.traffic.live_version(pid) == version
                    and (self.store.get_product(pid) or {}).get("run_id") == run_id
                    and prev.get("commit_sha") == commit and not fallback)
        if existing and not keep:
            # A copy of this version is still running from its folder: an earlier run's app, or a re-run with new
            # code. Stop it before the folder is replaced (Windows cannot delete a folder a process runs in).
            log.warning("stopping %s %s (run %s) before exporting the new build", pid, version, prev.get("run_id"))
            await asyncio.to_thread(self.deployer.stop, pid, version, True)
        app_dir = (self.deployer.version_dir(pid, dir_name) if keep
                   else self.deployer.export_commit(repo, commit, pid, dir_name))

        self._set(oid, "testing", "gate", f"examiner checks on {version}")
        t0 = time.time()
        if isinstance(suite, Path):  # generated app: money checks must pass, others recorded if they fail
            mold = json.loads((app_dir / "mold.json").read_text()) if (app_dir / "mold.json").exists() else {}
            money = [r.get("id") for r in mold.get("rules", []) if isinstance(r, dict) and r.get("money")]
            gate = await asyncio.to_thread(run_gate, self.records, pid, version, app_dir, suite, 2, None, money,
                                           float(os.environ.get("HARNESS_MIN_PASS_RATE", "0.9")))
            # The running app reads this: decisions citing a quarantined rule go to a person (frame app.py).
            q_rules = gate.get("quarantined_rules") or []
            q_calls = {t: c for r in gate.get("runs", []) for t, c in (r.get("calls") or {}).items()}
            try:  # the frame's own helper (frame_facts.py has no imports beyond the standard library)
                import importlib.util
                spec = importlib.util.spec_from_file_location("_frame_facts_q", app_dir / "frame_facts.py")
                ff = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(ff)
                q_cases = ff.quarantine_cases(q_calls, q_rules) if q_rules else []
            except Exception:  # noqa: BLE001  without cases the rule is still quarantined by citation
                log.exception("quarantine cases")
                q_cases = []
            # The running app reads this: decisions of a quarantined rule go to a person (frame app.py).
            (app_dir / "quarantine.json").write_text(json.dumps({"rules": q_rules, "cases": q_cases,
                                                                 "version": version}) + "\n")
            if gate["passed"] and (app_dir / "handler.py").exists():
                # The live path too: handler.py on minimal-shape deliveries against a shadow world.
                probs = await asyncio.to_thread(
                    BuildLoop(None, self.records, self.workdir).handler_smoke, app_dir, mold,
                    {"WORLD_MCP_URL": world_info.get("mcp_url", ""), "APP_TOKEN": world_info.get("app_token", "")})
                # The text_of advice is for the builder; the gate refuses only what the smoke deliveries showed.
                # Unpaid money is caught live too (the frame hands it to a person), so it is advice, not a refusal.
                probs = [x for x in probs if not x.startswith("handler.py never calls ctx.text_of")
                         and not x.startswith("(advice)")
                         and "but moved no money" not in x and "no reply to the customer" not in x]
                gate["handler_smoke"] = probs or "pass"
                if probs:
                    gate.update({"passed": False, "policy": "refused: the live path failed its smoke deliveries"})
        elif suite:
            gate = await asyncio.to_thread(run_gate, self.records, pid, version, app_dir, suite)
        elif fallback:
            err = await asyncio.to_thread(BuildLoop.smoke, None, app_dir)
            gate = {"passed": not err, "note": "safe fallback (fixed code from templates/rule_app_fallback, no "
                                               "rules automated); smoke check only" + (f": {err[-300:]}" if err else "")}
            self.records._append(f"gate/{pid}.jsonl", {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                       "product_id": pid, "version": version, "fallback": True, **gate})
        else:
            # No checks exist for this version (no model to run the build loop, or a change to a product with no
            # suite). Say so in the gate record instead of a quiet pass; HARNESS_REQUIRE_GATE=1 refuses it.
            require = os.environ.get("HARNESS_REQUIRE_GATE", "0") == "1"
            gate = {"passed": not require, "ungated": True,
                    "note": "no suite: " + ("refused (HARNESS_REQUIRE_GATE=1)" if require else "released UNGATED")}
            self.records._append(f"gate/{pid}.jsonl", {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                       "product_id": pid, "version": version, **gate})
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="evaluate", harness="examiner",
                           model=None, started=t0, outcome="pass" if gate["passed"] else "fail", commit=commit,
                           notes=json.dumps(gate)[:1000])
        if not gate["passed"]:
            raise GateRefused(f"gate refused {version}: {json.dumps(gate)[:300]}")
        if isinstance(suite, Path) and (app_dir / "rules.py").exists():
            # Planted bugs: which ones do the checks catch? Runs in the background; never blocks the release.
            asyncio.get_running_loop().create_task(asyncio.to_thread(
                mutation_run, self.records, pid, version, app_dir, suite))

        self._set(oid, "deploying", "start", f"starting {version} beside the live version")
        t0 = time.time()
        self.store.upsert_version(pid, version, commit_sha=commit, state="starting", order_id=oid, run_id=run_id)
        llm = modelcfg.resolve(json.loads(o["gateway_json"]) if o.get("gateway_json") else None)
        if llm["LLM_SOURCE"] == "none":
            first = self._first_order(pid)
            if first and first.get("gateway_json"):
                llm = modelcfg.resolve(json.loads(first["gateway_json"]))
        env = {"WORLD_MCP_URL": world_info.get("mcp_url", ""), "APP_TOKEN": world_info.get("app_token", ""), **llm}
        existing = self.deployer.get(pid, version)
        if keep and existing:
            # A re-run of an order whose version is already serving customers with this same code: never kill
            # it mid-traffic. (New code is restarted below: the live copy must be the commit the gate passed.)
            log.warning("%s %s is live and running: keeping it (re-run)", pid, version)
            running = existing
        else:
            if existing:  # a re-run of this order that never went live: replace its earlier copy
                self.deployer.stop(pid, version)
            running = await self.deployer.start(pid, version, app_dir, env, run_id=run_id)
        self.store.upsert_version(pid, version, port=running.port, state="healthy")
        old = self.traffic.switch(pid, version, run_id)  # from here new deliveries go to `version`
        self.store.upsert_version(pid, version, state="live", live_at=time.time())
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="deploy", harness="harness",
                           model=None, started=t0, outcome="ok", commit=commit,
                           notes=f"switched live {old} -> {version}; model={llm['LLM_SOURCE']}")
        if old and old != version:
            self.store.upsert_version(pid, old, state="draining")
            asyncio.get_running_loop().create_task(self._stop_old(pid, old))

    def _safe_fallback(self, o: dict[str, Any], repo: Path, issue: str, refused_commit: str, why: str) -> str:
        """Commit the safe fallback (fixed rules.py/handler.py that hand every request to a person) on top of the
        refused build, tagging the refused commit so the work is kept for a repair or a change order."""
        oid, run_id, pid = o["order_id"], o["run_id"], o["product_id"]
        t0 = time.time()
        git(repo, "tag", "-f", "refused-v1", refused_commit)
        for f in ("rules.py", "handler.py", "config.json"):
            shutil.copy2(TEMPLATES / "rule_app_fallback" / f, repo / f)
        plan = self._fallback_plan(pid)
        loud = "" if plan else ("\n\n**WARNING: the world offers no hand-over, note or status tool this fallback can "
                                "call, so requests are answered as not handed over and nothing changes.**")
        (repo / "FALLBACK.md").write_text(
            "# Safe fallback is live\n\nThe generated rules (tag `refused-v1`) did not pass the examiner's checks, "
            "so this version hands every customer request to a person and moves no money.\n\n"
            f"Hand-over: {plan or 'NONE'}{loud}\n\nGate: {why[:600]}\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", f"v1: safe fallback, generated rules refused by the gate ({issue})\n\n"
            f"Issue: {issue}\nRun: {run_id}\nOrder: {oid}")
        commit = git(repo, "rev-parse", "HEAD")
        self.records.stage(product_id=pid, order_id=oid, run_id=run_id, stage="implement", harness="harness",
                           model=None, started=t0, outcome="fallback" if plan else "fallback-no-handover",
                           commit=commit, notes=f"refused build kept as tag refused-v1 ({refused_commit[:8]}); safe "
                                                f"fallback committed; hand-over plan {plan or 'NONE'}")
        if not plan:
            log.error("SAFE FALLBACK for %s has no hand-over tool in this world", pid)
        return commit

    def _fallback_plan(self, pid: str) -> list:
        """The fallback's hand-over plan for this world's tools (saved at build time)."""
        import importlib.util
        import sys as _sys
        f = self.workdir / "tools" / f"{pid}.json"
        tools = json.loads(f.read_text()) if f.exists() else []
        d = TEMPLATES / "rule_app_fallback"
        _sys.path.insert(0, str(d))
        try:
            sp = importlib.util.spec_from_file_location("fallback_handler_check", d / "handler.py")
            m = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(m)
        finally:
            _sys.path.remove(str(d))
        return m.handover_plan({t["name"]: t.get("input_schema") or t.get("inputSchema") or {} for t in tools})

    async def _stop_old(self, pid: str, version: str) -> None:
        await self.deployer.drain_and_stop(pid, version)
        self.store.upsert_version(pid, version, state="stopped")

    def _init_repo(self, repo: Path, pid: str, run_id: str | None, o: dict[str, Any], template: str,
                   qa: list[dict]) -> tuple[str, str]:
        self.publisher.ensure_repo(pid, f"{o.get('client_name') or pid}: built by the delivery harness")
        rmtree_force(repo)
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
