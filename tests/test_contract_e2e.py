"""Walk Factory contract v1 end to end against a fake world, like the Sim Hours contract check."""
import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from simhours_client import call  # noqa: E402

SECRET = "test-secret"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_up(url):
    for _ in range(100):
        try:
            if httpx.get(url, timeout=1).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError(url)


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    work = tmp_path_factory.mktemp("work")
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(work / "w"),
           "HARNESS_RECORDS_DIR": str(work / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src")}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")],
                             env={**os.environ, "PORT": str(wp)})
    harness = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    wait_up(f"http://127.0.0.1:{hp}/healthz")
    wait_up(f"http://127.0.0.1:{wp}/mcp")
    yield f"http://127.0.0.1:{hp}/mcp", f"http://127.0.0.1:{wp}/mcp", work
    harness.terminate(); world.terminate()


async def wait_state(url, order_id, state, timeout=30):
    for _ in range(timeout * 4):
        st = await call(url, SECRET, "order_status", {"order_id": order_id})
        if st["state"] in (state, "failed"):
            return st
        await asyncio.sleep(0.25)
    return st


async def test_unsigned_call_is_refused(servers):
    url, _, _ = servers
    r = httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": f"Bearer {SECRET}"})
    assert r.status_code == 401


async def test_full_contract_walk(servers):
    url, world_url, work = servers
    d = await call(url, SECRET, "describe")
    assert d["contract_version"] == "1"

    order = {"order_id": "o-1", "run_id": "run-1", "kind": "new_product", "client_name": "Acme Shop",
             "request_text": "build me a team lunch planner",
             "world": {"mcp_url": world_url, "factory_token": "f", "app_token": "a", "expires_at": None},
             "virtual_now": "2026-12-14T09:00:00Z"}
    r1 = await call(url, SECRET, "submit_order", order)
    r2 = await call(url, SECRET, "submit_order", order)  # same order_id twice = one order
    assert r1["accepted"] and r2["accepted"] and r1["product_id"] == r2["product_id"] == "acme-shop"

    st = await wait_state(url, "o-1", "live")
    assert st["state"] == "live", st
    assert st["release"]["version"] == "v1"

    dl = {"product_id": "acme-shop", "request_id": "req-1", "kind": "ticket.created",
          "virtual_now": "2026-12-14T10:00:00Z", "payload": {"ticket_id": "T1"}}
    a = await call(url, SECRET, "deliver", dl)
    b = await call(url, SECRET, "deliver", dl)
    assert a == b and a["served_by_version"] == "v1" and a["status"] == "handled"

    # change order while deliveries keep flowing: none may fail
    change = {**order, "order_id": "o-2", "kind": "change", "product_id": "acme-shop",
              "request_text": "approval limit drops to $150"}
    await call(url, SECRET, "submit_order", change)
    results = []
    for i in range(40):
        results.append(await call(url, SECRET, "deliver", {**dl, "request_id": f"sw-{i}"}))
        await asyncio.sleep(0.05)
    st = await wait_state(url, "o-2", "live")
    assert st["state"] == "live" and st["release"]["version"] == "v2", st
    assert all(r["status"] == "handled" for r in results)
    after = await call(url, SECRET, "deliver", {**dl, "request_id": "after"})
    assert after["served_by_version"] == "v2"

    calls = await call(world_url, "x", "calls")
    assert "mark_build_complete" in str(calls) and "report_change_live" in str(calls), calls
    tools = str(calls)
    assert "mark_build_complete" in tools and "report_change_live" in tools

    assert (work / "rec" / "ledger" / "acme-shop.jsonl").exists()
    lines = (work / "rec" / "deliveries" / "run-1.jsonl").read_text().splitlines()
    assert len([l for l in lines if '"req-1"' in l]) == 1  # a repeat is not logged twice


async def test_restart_restores_live_version(tmp_path):
    """Kill the harness after go-live; the next delivery brings the live version back."""
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp / "w") if (tmp := tmp_path) else "",
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src")}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "r1", "run_id": "rr", "kind": "new_product",
                                                 "client_name": "Lunch Co", "request_text": "lunch planner",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp"}})
        assert (await wait_state(url, "r1", "live"))["state"] == "live"
        h.terminate(); h.wait()
        h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
        wait_up(f"http://127.0.0.1:{hp}/healthz")
        r = await call(url, SECRET, "deliver", {"product_id": "lunch-co", "request_id": "x1", "kind": "k"})
        assert r["status"] == "handled" and r["served_by_version"] == "v1"
    finally:
        h.terminate(); world.terminate()


async def test_sandbox_env_pushes_release_commit_to_git_remote(tmp_path):
    """Sandbox mode: SIMHOURS_WORKDIR + SIMHOURS_GIT_REMOTE. The released commit must be in the remote."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    hp, wp = free_port(), free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env.update({"SIMHOURS_WORKDIR": str(tmp_path / "work"), "SIMHOURS_GIT_REMOTE": str(remote),
                "HARNESS_SECRET": SECRET, "PORT": str(hp), "PYTHONPATH": str(ROOT / "src")})
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "s1", "run_id": "rs", "kind": "new_product",
                                                 "client_name": "Lunch Co", "request_text": "lunch planner",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp"}})
        st = await wait_state(url, "s1", "live")
        assert st["state"] == "live", st
        sha = st["release"]["commit_sha"]
        out = subprocess.run(["git", "-C", str(remote), "rev-parse", "refs/heads/products/lunch-co"],
                             capture_output=True, text=True).stdout.strip()
        assert out == sha
        assert (tmp_path / "work" / "records" / "ledger" / "lunch-co.jsonl").exists()
    finally:
        h.terminate(); world.terminate()
