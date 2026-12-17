"""The build loop for an unknown client, with canned model answers (HARNESS_FAKE_LLM):
mold -> holdout checks outside the product repo -> builder -> gate -> deploy -> deliveries; plus mutation run."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from simhours_client import call  # noqa: E402
from test_contract_e2e import free_port, wait_up, wait_state, SECRET  # noqa: E402


async def test_unknown_client_build_loop(tmp_path):
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp_path / "w"),
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "HARNESS_FAKE_LLM": str(ROOT / "tests" / "fake_llm")}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "f1", "run_id": "rf", "kind": "new_product",
                                                 "client_name": "Fee Desk", "request_text": "waive late fees",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp", "factory_token": "f"}})
        st = await wait_state(url, "f1", "live", timeout=120)
        assert st["state"] == "live", st
        repo = tmp_path / "w" / "products" / "fee-desk"
        assert (repo / "rules.py").exists() and (repo / "mold.json").exists()
        assert not list(repo.rglob("test_*.py")), "checks must not be in the product repo"
        assert (tmp_path / "w" / "checks" / "fee-desk" / "test_rules.py").exists()
        r = await call(url, SECRET, "deliver", {"product_id": "fee-desk", "request_id": "d1", "kind": "ticket.created",
                                               "payload": {"ticket_id": "t1", "fee": 20, "account_age_days": 400}})
        assert r["status"] == "handled" and "waive" in r["summary"]
        ledger = [json.loads(l) for l in (tmp_path / "rec" / "ledger" / "fee-desk.jsonl").read_text().splitlines()]
        assert {"analyse", "examine", "implement", "evaluate", "deploy"} <= {e["stage"] for e in ledger}
        for _ in range(60):  # mutation run happens in the background
            mp = tmp_path / "rec" / "gate" / "mutations-fee-desk.jsonl"
            if mp.exists():
                break
            await asyncio.sleep(1)
        m = json.loads(mp.read_text().splitlines()[-1])
        assert m["mutants"] > 0 and m["caught"] >= 1
        # A change order starts from the live code and keeps the checks of untouched rules.
        await call(url, SECRET, "submit_order", {"order_id": "f2", "run_id": "rf", "kind": "change", "product_id": "fee-desk",
                                                 "request_text": "raise nothing", "virtual_now": "2026-12-18T12:00:00Z"})
        st = await wait_state(url, "f2", "live", timeout=120)
        assert st["state"] == "live", st
        suite = tmp_path / "w" / "checks" / "fee-desk"
        assert list(suite.glob("test_rules.before-f2.py.bak"))
        ledger = [json.loads(l) for l in (tmp_path / "rec" / "ledger" / "fee-desk.jsonl").read_text().splitlines()]
        f2 = [e for e in ledger if e["order_id"] == "f2"]
        assert not [e for e in f2 if e["harness"] == "build_loop:builder"], "a passing change must not rebuild"
    finally:
        h.terminate(); world.terminate()


async def test_examiner_dispute_fixes_a_wrong_check(tmp_path):
    """A check that misreads the mold fails twice; the examiner reviews it, fixes it, and the build goes live.
    The builder's code never changes and never sees the check."""
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp_path / "w"),
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "HARNESS_FAKE_LLM": str(ROOT / "tests" / "fake_llm_dispute")}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "d1", "run_id": "rd", "kind": "new_product",
                                                 "client_name": "Fee Desk", "request_text": "waive late fees",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp", "factory_token": "f"}})
        st = await wait_state(url, "d1", "live", timeout=120)
        assert st["state"] == "live", st
        disputes = [json.loads(l) for l in (tmp_path / "rec" / "gate" / "disputes-fee-desk.jsonl").read_text().splitlines()]
        assert disputes[0]["tests_changed"] is True
        assert disputes[0]["verdicts"][0]["verdict"] == "fix"
    finally:
        h.terminate(); world.terminate()


async def test_repair_edits_only_the_failing_rule(tmp_path):
    """Attempt 1 has an off-by-one at the approval limit; attempt 2 is a targeted repair (edit blocks)."""
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp_path / "w"),
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "HARNESS_FAKE_LLM": str(ROOT / "tests" / "fake_llm_repair")}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "f1", "run_id": "rf", "kind": "new_product",
                                                 "client_name": "Fee Desk", "request_text": "waive late fees",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp", "factory_token": "f"}})
        st = await wait_state(url, "f1", "live", timeout=120)
        assert st["state"] == "live", st
        rules = (tmp_path / "w" / "products" / "fee-desk" / "rules.py").read_text()
        assert "amount > config" in rules and "def decide" in rules
        ledger = [json.loads(l) for l in (tmp_path / "rec" / "ledger" / "fee-desk.jsonl").read_text().splitlines()]
        assert any(e["stage"] == "implement" and e["harness"] == "build_loop:repair" and e["outcome"] == "ok" for e in ledger)
    finally:
        h.terminate(); world.terminate()


async def test_refused_build_goes_live_as_safe_fallback(tmp_path):
    """The builder never fixes a money rule: the gate refuses, and v1 goes live as the safe fallback."""
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp_path / "w"),
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "HARNESS_FAKE_LLM": str(ROOT / "tests" / "fake_llm_fallback"), "HARNESS_MIN_PASS_RATE": "0.9"}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "f1", "run_id": "rf", "kind": "new_product",
                                                 "client_name": "Fee Desk", "request_text": "waive late fees",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp", "factory_token": "f"}})
        st = await wait_state(url, "f1", "live", timeout=180)
        assert st["state"] == "live", st
        repo = tmp_path / "w" / "products" / "fee-desk"
        assert (repo / "FALLBACK.md").exists()
        assert "refused-v1" in subprocess.run(["git", "tag"], cwd=repo, capture_output=True, text=True).stdout
        r = await call(url, SECRET, "deliver", {"product_id": "fee-desk", "request_id": "d1", "kind": "ticket.created",
                                               "payload": {"ticket_id": "t1", "fee": 20, "account_age_days": 400}})
        assert r["status"] == "rejected" and "COULD NOT HAND OVER" in r["summary"], r  # fake world: no such tool
        rel = [json.loads(l) for l in (tmp_path / "rec" / "releases.jsonl").read_text().splitlines()]
        assert rel[-1]["notes"].startswith("SAFE FALLBACK")
    finally:
        h.terminate(); world.terminate()


async def test_safe_fallback_hands_over_in_the_gym_world(tmp_path):
    """Same refusal in a world with note and status tools (the gym): the fallback notes the ticket and sets it to
    a needs-a-person status, and calls nothing else."""
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp_path / "w"),
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "HARNESS_FAKE_LLM": str(ROOT / "tests" / "fake_llm_fallback"), "HARNESS_MIN_PASS_RATE": "0.9"}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_gym_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "f1", "run_id": "rf", "kind": "new_product",
                                                 "client_name": "Fee Desk", "request_text": "waive late fees",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp", "factory_token": "f"}})
        st = await wait_state(url, "f1", "live", timeout=180)
        assert st["state"] == "live", st
        repo = tmp_path / "w" / "products" / "fee-desk"
        assert (repo / "FALLBACK.md").exists()
        assert "refused-v1" in subprocess.run(["git", "tag"], cwd=repo, capture_output=True, text=True).stdout
        r = await call(url, SECRET, "deliver", {"product_id": "fee-desk", "request_id": "d1", "kind": "ticket.created",
                                               "payload": {"ticket_id": "G1"}})
        assert r["status"] == "handled" and "helpdesk_note" in r["summary"] and "helpdesk_set_status" in r["summary"], r
        r2 = await call(url, SECRET, "deliver", {"product_id": "fee-desk", "request_id": "d2", "kind": "ticket.created",
                                                "payload": {"ticket_id": "G1"}})
        assert "already handed" in r2["summary"]
        log = (await call(f"http://127.0.0.1:{wp}/mcp", "x", "test_state"))["log"]
        assert [e[0] for e in log] == ["note", "status"] and log[1][2] == "escalated", log
    finally:
        h.terminate(); world.terminate()




def test_fallback_hands_over_with_the_tools_own_argument_names():
    import importlib.util
    d = ROOT / "templates" / "rule_app_fallback"
    sys.path.insert(0, str(d))  # its handler imports the fallback rules
    sp = importlib.util.spec_from_file_location("fallback_handler", d / "handler.py")
    fb = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(fb)
    schemas = {"refund_payment": {}, "escalate_to_staff": {"properties": {"ticket": {}, "reason": {}, "idempotency_key": {}},
                                                           "required": ["ticket", "reason"]}, "send_reply": {}}
    assert fb.handover_plan(schemas) == [("escalate_to_staff", "handover")]
    args = fb._args(schemas["escalate_to_staff"], {"ticket": "t1", "fee": 20}, "why", "k1")
    assert args == {"ticket": "t1", "reason": "why", "idempotency_key": "k1:handover"}
    gym = {n: {} for n in ("helpdesk_get_ticket", "helpdesk_reply", "helpdesk_note", "helpdesk_set_status",
                           "billing_refund", "membership_cancel", "teamchat_request_approval")}
    assert fb.handover_plan(gym) == [("helpdesk_note", "note"), ("helpdesk_set_status", "status")]
    st = {"properties": {"ticket_id": {}, "status": {"enum": ["open", "escalated", "closed"]}}, "required": ["ticket_id", "status"]}
    assert fb._args(st, {"ticket_id": "G1"}, "why", "k", "status")["status"] in ("open", "escalated")
    assert fb.handover_plan({"billing_refund": {}, "helpdesk_reply": {}}) == []
    assert fb._args({"properties": {"member_id": {}}, "required": ["member_id"]}, {"ticket": "t1"}, "why", "k") is None


async def test_live_path_smoke_rebuilds_a_handler_that_rejects_minimal_deliveries(tmp_path):
    """Checks pass, but handler.py rejects a delivery that carries only the ticket id: the harness rewrites
    handler.py alone (rules.py untouched) before release."""
    hp, wp = free_port(), free_port()
    env = {**os.environ, "HARNESS_SECRET": SECRET, "HARNESS_WORKDIR": str(tmp_path / "w"),
           "HARNESS_RECORDS_DIR": str(tmp_path / "rec"), "PORT": str(hp), "PYTHONPATH": str(ROOT / "src"),
           "HARNESS_FAKE_LLM": str(ROOT / "tests" / "fake_llm_handler")}
    world = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_world.py")], env={**os.environ, "PORT": str(wp)})
    h = subprocess.Popen([sys.executable, "-m", "harness"], env=env)
    try:
        wait_up(f"http://127.0.0.1:{hp}/healthz"); wait_up(f"http://127.0.0.1:{wp}/mcp")
        url = f"http://127.0.0.1:{hp}/mcp"
        await call(url, SECRET, "submit_order", {"order_id": "f1", "run_id": "rf", "kind": "new_product",
                                                 "client_name": "Fee Desk", "request_text": "waive late fees",
                                                 "world": {"mcp_url": f"http://127.0.0.1:{wp}/mcp", "factory_token": "f"}})
        st = await wait_state(url, "f1", "live", timeout=120)
        assert st["state"] == "live", st
        repo = tmp_path / "w" / "products" / "fee-desk"
        assert "Missing ticket_id or member_id" not in (repo / "handler.py").read_text()
        assert not (repo / "FALLBACK.md").exists()
        ledger = [json.loads(l) for l in (tmp_path / "rec" / "ledger" / "fee-desk.jsonl").read_text().splitlines()]
        smokes = [e["outcome"] for e in ledger if e["harness"] == "handler-smoke"]
        assert smokes[0] == "fail" and smokes[-1] == "pass", smokes
        r = await call(url, SECRET, "deliver", {"product_id": "fee-desk", "request_id": "d1", "kind": "ticket.created",
                                               "payload": {"ticket_id": "t1"}})
        assert r["status"] == "handled", r
    finally:
        h.terminate(); world.terminate()


def test_mold_parameters_as_list_are_accepted(tmp_path):
    """Gym rehearsal 2026-12-17: the analyst wrote parameters as a list of {name, value}; the builder crashed."""
    from harness.build_loop import normalize_mold, sync_config
    mold = normalize_mold({"parameters": [{"name": "limit", "value": 100, "rule": "R2"}, {"name": "days", "value": 30}],
                           "rules": {"R2": {"text": "approval above limit", "money": True}}})
    assert mold["parameters"]["limit"]["value"] == 100 and mold["rules"][0]["id"] == "R2"
    sync_config(tmp_path, {"parameters": [{"name": "days", "value": 30}]})
    import json
    assert json.loads((tmp_path / "config.json").read_text()) == {"days": 30}


def test_iso_result_works_as_a_date():
    """Gym rehearsal 2026-12-17: the builder used dates.iso(x) as a date (.month, .replace); it crashed."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("fd", Path(__file__).resolve().parents[1] / "templates" / "rule_app" / "frame_dates.py")
    fd = importlib.util.module_from_spec(spec); spec.loader.exec_module(fd)
    s = fd.iso("2025-02-22T10:00:00Z")
    assert s == "2025-02-22" and isinstance(s, str) and s.month == 2 and s.year == 2025
    assert s.replace(month=3, day=1) == "2025-03-01" and s <= fd.iso("2025-03-08")
    assert fd.days_between(s, "2025-03-08") == 14 and json.dumps({"d": s}) == '{"d": "2025-02-22"}'


def test_gate_reports_a_crash_with_its_line(tmp_path):
    """A check that crashes the product's decide() must reach the builder as 'raised ... at rules.py line N'."""
    from harness.build_loop import CONFTEST
    from harness.gate import run_gate
    from harness.records import Records
    prod, checks = tmp_path / "prod", tmp_path / "checks"
    prod.mkdir(); checks.mkdir()
    (prod / "config.json").write_text("{}")
    (prod / "frame_dates.py").write_text((Path(__file__).resolve().parents[1] / "templates" / "rule_app" /
                                          "frame_dates.py").read_text())
    (prod / "rules.py").write_text("def decide(facts, config):\n    return facts['start'].month\n")
    (checks / "conftest.py").write_text(CONFTEST)
    (checks / "test_rules.py").write_text("from conftest import decide, CONFIG\n\n"
                                          "def test_R1_x():\n    assert decide({'start': '2025-01-01'}, CONFIG)['amount'] == 1\n")
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", prod, checks, runs=1)
    calls = res["runs"][0]["calls"]
    assert not res["passed"] and "AttributeError" in json.dumps(calls) and "rules.py line 2" in json.dumps(calls), calls
