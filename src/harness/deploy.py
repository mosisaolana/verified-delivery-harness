"""Deployment: run each released version of a product as its own process.

A version is a directory of app code (exported from the product repo at one
commit) started with uvicorn on a free localhost port. The harness never
imports product code into its own process: a crashing or slow app cannot take
the front door down, and two versions can run side by side (blue-green).

Product app interface (every generated app implements it):
    GET  /healthz -> {"ok": true, "version": "..."}
    POST /deliver  {request_id, kind, virtual_now, payload}
                -> {"status": "handled|deferred|rejected", "summary": "..."}

Durable app state (pending approvals, processed events) lives in a per-product
SQLite file outside the version directory, so the new version sees what the
old one started (an approval asked for by v1 can be finished by v2).
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import shutil
import socket
import subprocess
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .fsutil import rmtree_force

log = logging.getLogger("harness.deploy")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _safe_extract(tf: tarfile.TarFile, dest: Path) -> None:
    """Extract only regular files and directories that stay inside dest.

    Python 3.12 (and recent 3.8-3.11 patch releases) have extractall(filter="data");
    older Pythons do not, so the same safety checks are done here by hand.
    """
    root = dest.resolve()
    members = []
    for m in tf.getmembers():
        target = (root / m.name).resolve()
        if root != target and root not in target.parents:
            raise RuntimeError(f"unsafe path in archive: {m.name}")
        if m.isfile() or m.isdir():
            members.append(m)
    try:
        tf.extractall(root, members=members, filter="data")
    except TypeError:  # this Python has no filter= argument
        tf.extractall(root, members=members)


@dataclass
class Running:
    product_id: str
    version: str
    port: int
    proc: subprocess.Popen
    inflight: int = 0
    idle: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Deployer:
    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.running: dict[tuple[str, str], Running] = {}

    def version_dir(self, product_id: str, version: str) -> Path:
        return self.workdir / "deploy" / product_id / version

    def state_db(self, product_id: str, run_id: str | None = None) -> Path:
        """The app's durable state, one per product AND run: a new Sim Hours run reuses ticket and order ids
        (TK-101, HO-101), and must never see the decisions of an earlier run."""
        # A hash of the whole run id: Sim Hours run ids are time-ordered, so a prefix could be shared by two runs.
        name = f"{product_id}-{hashlib.sha1(run_id.encode()).hexdigest()[:12]}" if run_id else product_id
        p = self.workdir / "state" / f"{name}.db"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def export_commit(self, repo_dir: Path, commit: str, product_id: str, version: str) -> Path:
        """Copy the repo's tree at `commit` into the version directory (git archive, no .git)."""
        dest = self.version_dir(product_id, version)
        rmtree_force(dest)
        dest.mkdir(parents=True)
        archive = subprocess.run(["git", "-C", str(repo_dir), "archive", "--format=tar", commit],
                                 check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tf:  # portable (Windows has no tar in PATH sometimes)
            _safe_extract(tf, dest)
        return dest

    async def start(self, product_id: str, version: str, app_dir: Path, env: dict[str, str],
                    timeout_s: float = 30.0, state_db: Path | None = None,
                    run_id: str | None = None) -> Running:
        port = _free_port()
        full_env = {**os.environ, **env,
                    "APP_VERSION": version, "PRODUCT_ID": product_id,
                    "APP_STATE_DB": str(state_db or self.state_db(product_id, run_id)), "PYTHONUNBUFFERED": "1"}
        # The app gets the app token (live services) but never the registration secret.
        full_env.pop("HARNESS_SECRET", None)
        logf = open(self.workdir / "deploy" / product_id / f"{version}.log", "ab")
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port),
             "--log-level", "warning"],
            cwd=str(app_dir), env=full_env, stdout=logf, stderr=subprocess.STDOUT)
        r = Running(product_id, version, port, proc)
        r.idle.set()
        if not await self.wait_healthy(r, timeout_s):
            proc.kill()
            raise RuntimeError(f"{product_id} {version} did not become healthy")
        self.running[(product_id, version)] = r
        log.info("started %s %s on :%s", product_id, version, port)
        return r

    async def wait_healthy(self, r: Running, timeout_s: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout_s
        async with httpx.AsyncClient(timeout=2.0) as c:
            while asyncio.get_running_loop().time() < deadline:
                if r.proc.poll() is not None:
                    return False
                try:
                    resp = await c.get(f"{r.url}/healthz")
                    if resp.status_code == 200 and resp.json().get("version") == r.version:
                        return True
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.3)
        return False

    async def drain_and_stop(self, product_id: str, version: str, grace_s: float = 180.0) -> None:
        """Stop an old version only after every delivery it was serving has finished."""
        r = self.running.get((product_id, version))
        if not r:
            return
        try:
            await asyncio.wait_for(r.idle.wait(), timeout=grace_s)
        except asyncio.TimeoutError:
            log.warning("drain timeout for %s %s", product_id, version)
        r.proc.terminate()
        self.running.pop((product_id, version), None)

    def stop(self, product_id: str, version: str, wait: bool = False) -> None:
        r = self.running.pop((product_id, version), None)
        if r:
            r.proc.terminate()
            if wait:  # until it has exited, so its folder can be replaced
                try:
                    r.proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    r.proc.kill()
                    r.proc.wait(timeout=10)

    def get(self, product_id: str, version: str) -> Running | None:
        return self.running.get((product_id, version))

    def stop_all(self) -> None:
        for r in self.running.values():
            r.proc.terminate()
        self.running.clear()
