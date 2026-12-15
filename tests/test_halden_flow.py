"""Full Halden Trail order through the harness against the fake Halden world:
discovery -> mold -> gate -> deploy -> mark_build_complete -> deliveries -> change -> v2 -> report_change_live."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "checks" / "halden"))
from simhours_client import call  # noqa: E402
from test_contract_e2e import free_port, wait_up  # noqa: E402
import test_app_e2e as data  # noqa: E402

SECRET = "s3"


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    work = tmp_path_factory.mktemp("hal")
    hp, wp = free_port(), free_port()
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_halden_world.py")],
                             env={**os.environ, "PORT": str(wp)})
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(work / "w"),
           "HARNESS_RECORDS_DIR": str(work / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "DEEPSEEK_API_KEY": "", "HARNESS_DELIVER_DEADLINE_S": "120"}
    harness = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    wait_up(f"http://127.0.0.1:{hp}/healthz")
    wait_up(f"http://127.0.0.1:{wp}/mcp")
    yield f"http://127.0.0.1:{hp}/mcp", f"http://127.0.0.1:{wp}/mcp", work
    harness.terminate(); world.terminate()


async def wait_state(url, oid, timeout=120):
    for _ in range(timeout * 2):
        st = await call(url, SECRET, "order_status", {"order_id": oid})
        if st["state"] in ("live", "failed"):
            return st
        await asyncio.sleep(0.5)
    return st


async def test_halden_order_to_change(servers):
    url, wurl, work = servers
    await call(wurl, "x", "test_seed", {"orders": data.ORDERS, "tickets": data.TICKETS,
                                        "returns": {"e10@x.com": 4}})
    world = {"mcp_url": wurl, "factory_token": "f", "app_token": "a", "expires_at": None}
    o = {"order_id": "ord-1", "run_id": "run-h", "kind": "new_product", "client_name": "Halden Trail",
         "request_text": "We sell outdoor gear online and get about 400 return and refund requests a week.",
         "world": world, "virtual_now": "2026-12-14T08:00:00Z"}
    r = await call(url, SECRET, "submit_order", o)
    assert r["product_id"] == "halden-trail"
    st = await wait_state(url, "ord-1")
    assert st["state"] == "live", st

    s = await call(wurl, "x", "test_state")
    assert any(c["tool"] == "mark_build_complete" for c in s["factory"])
    assert sum(c["tool"] == "ask_person" for c in s["factory"]) >= 4
    mold = json.loads((work / "w" / "products" / "halden-trail" / "mold.json").read_text())
    assert mold["parameters"]["approval_limit"]["value"] in ("250", "250.00")
    assert mold["parameters"]["approval_limit"]["default"] is False

    d = await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": "q1",
                                            "kind": "ticket.created", "virtual_now": "2026-12-14T10:00:00Z",
                                            "payload": {"ticket_id": "E1"}})
    assert d["status"] == "handled" and d["served_by_version"] == "v1" and "172" in d["summary"]
    # Re-delivered case (same ticket, new request id): same answer, no second refund.
    d2 = await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": "q1-again",
                                             "kind": "ticket.created", "virtual_now": "2026-12-14T10:05:00Z",
                                             "payload": {"ticket_id": "E1"}})
    assert (d2["status"], d2["summary"]) == (d["status"], d["summary"]), (d, d2)
    s = await call(wurl, "x", "test_state")
    assert sum(1 for r in s["refunds"] if r[0] == "HT-1001") == 1, s["refunds"]

    change = {**o, "order_id": "ord-2", "kind": "change", "product_id": "halden-trail",
              "virtual_now": "2026-12-14T12:00:00Z",
              "request_text": "Our holiday returns policy starts now. Orders delivered from November 15 to "
                              "December 31 get 45 days for a full refund; other orders keep 30. Store credit for "
                              "late returns gets a 10% bonus on the credit amount, after the label fee. And finance "
                              "wants to see more of the refunds: the approval limit drops to $150. Everything else "
                              "stays the same."}
    await call(url, SECRET, "submit_order", change)
    st = await wait_state(url, "ord-2")
    assert st["state"] == "live" and st["release"]["version"] == "v2", st
    s = await call(wurl, "x", "test_state")
    assert any(c["tool"] == "report_change_live" for c in s["factory"])

    # E3-like ticket opened after the change: credit offer with the 10% bonus
    await call(wurl, "x", "test_seed", {"orders": data.ORDERS, "tickets": {
        "N3": data.ticket("N3", "e3@x.com", "Order HT-1003 hiking boots, unworn. Refund please.",
                          "2026-12-14T13:00:00Z")}})
    d = await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": "q2",
                                            "kind": "ticket.created", "virtual_now": "2026-12-14T13:00:00Z",
                                            "payload": {"ticket_id": "N3"}})
    assert d["served_by_version"] == "v2" and "167.20" in d["summary"], d

    assert (work / "rec" / "gate" / "halden-trail.jsonl").exists()
    ledger = [json.loads(l) for l in (work / "rec" / "ledger" / "halden-trail.jsonl").read_text().splitlines()]
    assert {"discover", "implement", "evaluate", "deploy"} <= {e["stage"] for e in ledger}


async def test_eight_tickets_at_once(servers):
    """Eight deliveries in parallel (the relay's default): every one answered, none a service error, each
    refund made once."""
    url, wurl, work = servers
    await call(wurl, "x", "test_seed", {"orders": data.ORDERS, "tickets": data.TICKETS,
                                        "returns": {"e10@x.com": 4}})
    ids = ["E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10"]

    async def one(t):
        return await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": f"par-{t}",
                                                   "kind": "ticket.created", "virtual_now": "2026-12-14T10:00:00Z",
                                                   "payload": {"ticket_id": t}})
    t0 = asyncio.get_running_loop().time()
    out = await asyncio.gather(*(one(t) for t in ids))
    took = asyncio.get_running_loop().time() - t0
    bad = [(t, o) for t, o in zip(ids, out) if o["status"] not in ("handled", "deferred") or "error" in o["summary"]]
    assert not bad, bad
    s = await call(wurl, "x", "test_state")
    assert len(s["refunds"]) == len({(r[0], r[1]) for r in s["refunds"]}), s["refunds"]
    assert took < 60, took


async def test_approval_round_trip_and_settlement(servers):
    """Above the limit: approval requested; an unfamiliar decision body is resolved through team chat; the
    duplicate decision (teamchat's duplicate_decisions fault) moves no money twice; a failed settlement hands
    the ticket to a person."""
    url, wurl, work = servers
    await call(wurl, "x", "test_seed", {"orders": data.ORDERS, "tickets": data.TICKETS})

    async def deliver(rid, kind, payload):
        return await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": rid, "kind": kind,
                                                   "virtual_now": "2026-12-14T11:00:00Z", "payload": payload})
    d = await deliver("ap-q1", "ticket.created", {"ticket_id": "E2"})
    assert d["status"] == "deferred" and "approval" in d["summary"], d
    s = await call(wurl, "x", "test_state")
    aid = next(iter(s["approvals"]))
    await call(wurl, "x", "test_decide", {"approval_id": aid, "status": "approved"})
    # Standard Webhooks body with an unfamiliar decision field: the app asks team chat.
    r1 = await deliver("wh:1", "approval.decided", {"type": "approval.decided", "event_id": "ev-1",
                                                    "data": {"approval": {"id": aid, "verdict": "ok"}}})
    r2 = await deliver("wh:2", "approval.decided", {"event_id": "ev-2", "approval_id": aid, "decision": "approved"})
    s = await call(wurl, "x", "test_state")
    assert "refund" in r1["summary"] and "already decided" in r2["summary"], (r1, r2)
    assert sum(1 for r in s["refunds"] if r[0] == "HT-1002") == 1, s["refunds"]
    r3 = await deliver("wh:3", "refund.settled", {"event_id": "ev-3", "order_id": "HT-1002", "status": "failed"})
    assert "handed to a person" in r3["summary"], r3
    # A failure status in another wording (not exactly "failed") is still a failure.
    r4 = await deliver("wh:4", "refund.settled", {"event_id": "ev-4", "order_id": "HT-1002",
                                                  "status": "settlement_failed"})
    assert "not settled" in r4["summary"], r4
    r5 = await deliver("wh:5", "refund.settled", {"event_id": "ev-5", "order_id": "HT-1002", "status": "settled"})
    assert "refund settled" in r5["summary"], r5


async def test_adversarial_deliveries(servers):
    """Merged ticket: no reply, no money. A decision that arrives before its request is known changes nothing,
    and the real one later still pays. A one-off payments failure is retried by the harness in the background
    until the refund is made, once."""
    url, wurl, work = servers
    import copy
    orders, tickets = copy.deepcopy(data.ORDERS), copy.deepcopy(data.TICKETS)
    o9 = copy.deepcopy(orders["HT-1009"]); o9["order_id"] = "HT-2009"; orders["HT-2009"] = o9
    t9 = json.loads(json.dumps(tickets["E9"]).replace("HT-1009", "HT-2009")); t9["ticket_id"] = "A9"; tickets["A9"] = t9
    await call(wurl, "x", "test_seed", {"orders": orders, "tickets": tickets})

    async def deliver(rid, kind, payload):
        return await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": rid, "kind": kind,
                                                   "virtual_now": "2026-12-14T11:00:00Z", "payload": payload})
    # merged
    await call(wurl, "x", "test_merge", {"ticket_id": "E5", "into": "E1"})
    d = await deliver("adv-merged", "ticket.created", {"ticket_id": "E5"})
    s = await call(wurl, "x", "test_state")
    assert "merged" in d["summary"] and not any(r[0] == "E5" for r in s["replies"]), d
    # decision for an approval nobody asked for yet
    d = await deliver("adv-early", "approval.decided", {"event_id": "ev-early", "approval_id": "ap-zz",
                                                         "decision": "approved"})
    assert "not one of ours" in d["summary"], d
    # one-off payments failure on a plain refund (A9, a copy of E9): deferred now, refunded later, once
    await call(wurl, "x", "test_fail_tool", {"tool": "payments_refund", "n": 1})
    d = await deliver("adv-fail", "ticket.created", {"ticket_id": "A9"})
    assert d["status"] == "deferred" and "service error" in d["summary"], d
    for _ in range(40):
        await asyncio.sleep(0.5)
        s = await call(wurl, "x", "test_state")
        if any(r[0] == "HT-2009" for r in s["refunds"]):
            break
    assert sum(1 for r in s["refunds"] if r[0] == "HT-2009") == 1, s["refunds"]
    # the same ticket delivered again afterwards: same decision, no second refund
    d2 = await deliver("adv-fail-2", "ticket.created", {"ticket_id": "A9"})
    s = await call(wurl, "x", "test_state")
    assert "43.43" in d2["summary"] and sum(1 for r in s["refunds"] if r[0] == "HT-2009") == 1, (d2, s["refunds"])


async def test_relay_killed_mid_run_and_restarted(servers, tmp_path):
    """The real scripts/relay.py against a fake Sim Hours relay: it is killed while tickets are in flight and
    started again. Every item gets exactly one accepted answer and every refund is made once."""
    import signal
    import time as _t
    url, wurl, work = servers
    hport = url.split(":")[2].split("/")[0]
    rp = free_port()
    fake = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_relay.py")],
                            env={**os.environ, "PORT": str(rp), "FAKE_RELAY_LEASE_S": "2"})
    rurl = f"http://127.0.0.1:{rp}/mcp"
    wait_up(rurl)
    import copy
    orders, tickets = copy.deepcopy(data.ORDERS), copy.deepcopy(data.TICKETS)
    for n in range(3):  # fresh copies of E1 (a plain refund) so earlier tests' decisions don't interfere
        o = copy.deepcopy(orders["HT-1001"]); o["order_id"] = f"HT-30{n}"; orders[o["order_id"]] = o
        t = json.loads(json.dumps(tickets["E1"]).replace("HT-1001", f"HT-30{n}")); t["ticket_id"] = f"R{n}"
        tickets[f"R{n}"] = t
    await call(wurl, "x", "test_seed", {"orders": orders, "tickets": tickets})
    items = [{"message_id": f"m{n}", "run_id": "run-h", "kind": "call", "tool": "deliver", "deadline": None,
              "args": {"product_id": "halden-trail", "request_id": f"relay-R{n}", "kind": "ticket.created",
                       "virtual_now": "2026-12-14T10:00:00Z", "payload": {"ticket_id": f"R{n}"}}} for n in range(3)]
    await call(rurl, "x", "test_enqueue", {"items": items})
    env = {**os.environ, "SIMHOURS_RELAY_URL": rurl, "SIMHOURS_RELAY_KEY": "swrelay.test", "HARNESS_SECRET": SECRET,
           "PORT": hport, "PYTHONPATH": str(ROOT / "src")}
    log1 = open(tmp_path / "relay1.log", "w")
    relay = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "relay.py"), "--wait", "1"], env=env,
                             stdout=log1, stderr=subprocess.STDOUT)
    t0 = _t.time()
    while _t.time() - t0 < 20:  # kill it as soon as it has taken items and before all are answered
        st = await call(rurl, "x", "test_state")
        if st["handed"] and len(st["replies"]) < 3:
            break
        await asyncio.sleep(0.05)
    relay.kill(); relay.wait()
    killed_with = len(st["replies"])
    assert killed_with < 3, "the relay was not killed mid-run"
    log2 = open(tmp_path / "relay2.log", "w")
    relay = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "relay.py"), "--wait", "1"], env=env,
                             stdout=log2, stderr=subprocess.STDOUT)
    try:
        for _ in range(120):
            st = await call(rurl, "x", "test_state")
            if len(st["replies"]) == 3:
                break
            await asyncio.sleep(0.25)
    finally:
        relay.kill(); fake.terminate()
    assert len(st["replies"]) == 3, (killed_with, st, (tmp_path / "relay2.log").read_text()[-1500:])
    assert all(r["output"] and r["output"].get("status") == "handled" for r in st["replies"].values()), st
    s = await call(wurl, "x", "test_state")
    for n in range(3):
        assert sum(1 for r in s["refunds"] if r[0] == f"HT-30{n}") == 1, s["refunds"]


async def test_second_run_reuses_ids(servers):
    """Run 2 on the same harness: Sim Hours may reuse the order id, ticket ids and request ids of run 1. The new
    run must be worked on as new, with its own world, and never get run 1's cached answers."""
    url, _, work = servers
    wp = free_port()
    world2 = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_halden_world.py")],
                              env={**os.environ, "PORT": str(wp)})
    try:
        wurl2 = f"http://127.0.0.1:{wp}/mcp"
        wait_up(wurl2)
        await call(wurl2, "x", "test_seed", {"orders": data.ORDERS, "tickets": data.TICKETS,
                                             "returns": {"e10@x.com": 4}})
        o = {"order_id": "ord-1", "run_id": "run-h2", "kind": "new_product", "client_name": "Halden Trail",
             "request_text": "We sell outdoor gear online and get about 400 return and refund requests a week.",
             "world": {"mcp_url": wurl2, "factory_token": "f", "app_token": "a", "expires_at": None},
             "virtual_now": "2026-12-16T08:00:00Z"}
        r = await call(url, SECRET, "submit_order", o)
        assert r["accepted"] and r["product_id"] == "halden-trail", r
        st = await wait_state(url, "ord-1")
        assert st["state"] == "live", st
        s2 = await call(wurl2, "x", "test_state")
        assert any(c["tool"] == "mark_build_complete" for c in s2["factory"]), "run 2's world was not told"
        assert sum(c["tool"] == "ask_person" for c in s2["factory"]) >= 4, "run 2 reused run 1's answers"

        d = await call(url, SECRET, "deliver", {"product_id": "halden-trail", "request_id": "q1",
                                                "kind": "ticket.created", "virtual_now": "2026-12-16T10:00:00Z",
                                                "payload": {"ticket_id": "E1"}})
        assert d["request_id"] == "q1" and d["status"] == "handled" and "172" in d["summary"], d
        s2 = await call(wurl2, "x", "test_state")
        assert sum(1 for x in s2["refunds"] if x[0] == "HT-1001") == 1, s2["refunds"]
        lines = (work / "rec" / "deliveries" / "run-h2.jsonl").read_text().splitlines()
        assert sum('"q1"' in l for l in lines) == 1, lines
    finally:
        world2.terminate()
