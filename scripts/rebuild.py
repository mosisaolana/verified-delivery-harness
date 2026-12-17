"""Replay only the build step of an earlier run, without a world and without re-asking anyone.

    python scripts/rebuild.py --gate-only                 # rerun the examiner checks on the product as it is
    python scripts/rebuild.py --attempts 3                # rerun the builder loop on the saved mold and checks
    python scripts/rebuild.py --dispute                   # examiner re-checks the failing checks, then gate again

Defaults point at the last rehearsal (.rehearsal/w, the only product there). It reuses the saved
mold.json, the examiner's checks (<work>/checks/<product>) and the world's tool list, so a builder or
prompt change can be tried in a few minutes. Records go to <work>/../records like the rehearsal's.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.server import load_dotenv  # noqa: E402

logging.disable(logging.INFO)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default=str(ROOT / ".rehearsal" / "w"))
    ap.add_argument("--product")
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--gate-only", action="store_true")
    ap.add_argument("--dispute", action="store_true")
    ap.add_argument("--from", dest="from_ref", help="start from the code of this commit or tag (e.g. refused-v1)")
    a = ap.parse_args()
    load_dotenv()
    import os
    os.environ.update({"HARNESS_GH_APP_ID": "", "SIMHOURS_GIT_REMOTE": ""})  # never publish from a replay

    from harness.build_loop import BuildLoop
    from harness.deploy import Deployer
    from harness.gate import run_gate
    from harness.llm import LLM
    from harness.orders import OrderPipeline, git
    from harness.records import Records
    from harness.store import Store
    from harness.traffic import TrafficChannel

    work = Path(a.work)
    pid = a.product or next(p.name for p in (work / "products").iterdir() if p.is_dir())
    repo, suite = work / "products" / pid, work / "checks" / pid
    if not suite.exists() and (repo / "policy.py").exists():
        suite = "halden"  # refund desk products use the built-in checks/halden suite
    records = Records(work.parent / "records")
    from harness.build_loop import normalize_mold
    mold = normalize_mold(json.loads((repo / "mold.json").read_text()))
    money = [r.get("id") for r in mold.get("rules", []) if isinstance(r, dict) and r.get("money")]

    on_fallback = (repo / "rules.py").read_text() == (ROOT / "templates" / "rule_app_fallback" / "rules.py").read_text()
    if a.from_ref or on_fallback:
        ref = a.from_ref or "refused-v1"  # never replay on top of the safe fallback's code
        for f in ("rules.py", "handler.py", "config.json"):
            git(repo, "checkout", ref, "--", f)
        git(repo, "commit", "-q", "--allow-empty", "-am", f"replay: start from {ref}")
        print(f"Starting from the code of {ref}.")

    from harness.build_loop import CONFTEST, FRAME_DIR
    if isinstance(suite, Path) and suite.exists():  # harness-owned: bring an older run's conftest up to date
        (suite / "conftest.py").write_text(CONFTEST.replace("@FRAME_DIR@", str(FRAME_DIR)), encoding="utf-8")

    if a.gate_only or a.dispute:
        deployer = Deployer(work)
        commit = git(repo, "rev-parse", "HEAD")
        d = deployer.export_commit(repo, commit, pid, f"replay-{int(time.time())}")
        res = run_gate(records, pid, "replay", d, suite, 1, None, money, 0.9)
        if not isinstance(res["runs"], list) or not res["runs"]:
            print(f"{pid}: {res.get('note', 'no checks ran')}")
            return
        r = res["runs"][0]
        print(f"{pid} @ {commit[:8]}: {r['passed']} passed, {r['failed']} failed; release policy: "
              f"{'RELEASE' if res['passed'] else 'REFUSE'} {res.get('policy', '')}")
        for f in r["failures"]:
            name = f.split("::")[-1]
            print(f"\n  FAILED {name}" + ("  (money rule)" if any(name.startswith(f'test_{m}_') for m in money) else ""))
            for c in r.get("calls", {}).get(name, []):
                print(f"    input:    {json.dumps(c['facts'], default=str)[:400]}")
                print(f"    returned: {json.dumps(c['returned'], default=str)[:400]}")
        for line in r.get("assertions", [])[:20]:
            print("  " + line[:200])
        if a.dispute and r["failures"] and not isinstance(suite, str):
            failing = sorted({f.split("::")[-1] for f in r["failures"]})
            print(f"\nExaminer reviewing {len(failing)} failing checks (recomputes each from the mold)...", flush=True)
            loop = BuildLoop(LLM(None), records, work)
            verdicts = await loop.dispute({"pid": pid, "oid": f"replay-{int(time.time())}", "run_id": "replay"},
                                          mold, Path(suite), failing, r.get("assertions", []), [], r.get("calls", {}))
            for v in verdicts:
                print(f"  {v.get('verdict', '?'):5} {v.get('test')}: {str(v.get('reason', ''))[:300]}")
            print("\nNow run --gate-only again to see the result.")
        return

    store = Store(work / "harness.db")
    deployer = Deployer(work)
    pipe = OrderPipeline(store, deployer, TrafficChannel(store, deployer), records, work)
    tools_file = work / "tools" / f"{pid}.json"
    tools = json.loads(tools_file.read_text()) if tools_file.exists() else []
    llm = LLM(None)
    ctx = {"pid": pid, "oid": f"replay-{int(time.time())}", "run_id": "replay"}
    pipe._set = lambda oid, state, stage, note="": print(f"  [{time.strftime('%H:%M:%S')}] {stage}: {note}",
                                                             flush=True)
    print(f"Rebuilding {pid}: {a.attempts} builder attempts at most, model "
          f"{llm.model_for('builder')}. Each attempt prints a line when it starts "
          "and when its checks finish.", flush=True)
    t0 = time.time()
    commit = await pipe._implement_until_green(ctx, BuildLoop(llm, records, work), mold, tools, repo, suite,
                                               "replay", "replay", attempts=a.attempts, repair_first=True,
                                               prefer_repair=True)
    print(f"\nbest commit {commit[:8]} after {time.time() - t0:.0f}s. Now: python scripts/rebuild.py --gate-only")


if __name__ == "__main__":
    asyncio.run(main())
