"""The release gate: run the examiner's checks against one exported version.

The checks live in this (harness) repo under checks/<suite>/, never in the
product repo, and the builder never receives them. The gate runs them in a
separate process against the version directory (PRODUCT_DIR) and releases the
version only if every check passes. Money-moving checks run `runs` times
(default 2) so a flaky pass cannot release a version.
Each gate decision is appended to gate/<product>.jsonl.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .records import Records, utc_now

ROOT = Path(__file__).resolve().parents[2]


def run_gate(records: Records, product_id: str, version: str, version_dir: Path, suite: str | Path,
             runs: int = 2, extra_env: dict[str, str] | None = None) -> dict:
    """suite: a name under checks/ in this repo, or a directory (the examiner's holdout for a product)."""
    checks = Path(suite) if isinstance(suite, Path) or "/" in str(suite) or "\\" in str(suite) else ROOT / "checks" / suite
    suite = str(suite)
    if not checks.exists():
        result = {"passed": True, "runs": 0, "note": f"no check suite {suite!r}; released without checks"}
        records._append(f"gate/{product_id}.jsonl", {"ts": utc_now(), "product_id": product_id, "version": version, **result})
        return result
    outs = []
    t0 = time.time()
    for i in range(runs):
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:warnings", "-p", "no:cacheprovider",
                            "--tb=line", "-rf", str(checks)],
                           env={**os.environ, **(extra_env or {}), "PRODUCT_DIR": str(version_dir),
                                "PYTHONPATH": str(ROOT / "src")},
                           cwd=str(ROOT), capture_output=True, text=True, timeout=600)
        tail = (p.stdout or "")[-6000:]
        m_pass = re.search(r"(\d+) passed", tail)
        m_fail = re.search(r"(\d+) failed", tail)
        outs.append({"run": i + 1, "exit": p.returncode, "passed": int(m_pass.group(1)) if m_pass else 0,
                     "failed": int(m_fail.group(1)) if m_fail else 0,
                     "failures": re.findall(r"FAILED (\S+)", tail),
                     # assertion lines (for the examiner's dispute review only; never sent to the builder)
                     "assertions": [l.strip() for l in tail.splitlines() if "AssertionError" in l or " assert " in l][:40]})
    ok = all(o["exit"] == 0 for o in outs)
    result = {"passed": ok, "suite": suite, "runs": outs, "seconds": round(time.time() - t0, 2)}
    records._append(f"gate/{product_id}.jsonl", {"ts": utc_now(), "product_id": product_id, "version": version, **result})
    return result
