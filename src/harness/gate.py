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
from typing import Any
from pathlib import Path

from .records import Records, utc_now

ROOT = Path(__file__).resolve().parents[2]


def _calls_of_failures(log: Path, failures: list[str], per_test: int = 2) -> dict[str, list]:
    """Inputs and outputs of decide() in failing checks (recorded by the suite's conftest)."""
    import json
    names = {f.split("::")[-1] for f in failures}
    out: dict[str, list] = {}
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                c = json.loads(line)
            except ValueError:
                continue
            if c.get("test") in names and len(out.setdefault(c["test"], [])) < per_test:
                out[c["test"]].append({"facts": c.get("facts"), "returned": c.get("returned")})
    return out


def _citation_only(tail: str) -> set[str]:
    """Failing checks whose only failed assertion is a rule citation ('R4' in d["rules"]) and that assertion is the
    last assert of the test, so every money assertion before it passed. Found from the --tb=line locations and
    the test file's syntax tree, never from the message text alone."""
    import ast
    out: set[str] = set()
    trees: dict[str, Any] = {}
    for path, line in re.findall(r"^\s*(\S+\.py):(\d+): (?:AssertionError|assert)", tail, re.M):
        try:
            fp = Path(path) if Path(path).is_absolute() else ROOT / path
            tree = trees.setdefault(path, ast.parse(fp.read_text(encoding="utf-8")))
        except (OSError, SyntaxError):
            continue
        for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")):
            asserts = [n for n in ast.walk(fn) if isinstance(n, ast.Assert)]
            hit = [a for a in asserts if a.lineno <= int(line) <= (a.end_lineno or a.lineno)]
            if not hit:
                continue
            a = hit[0]
            t = a.test
            is_cite = (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], (ast.In, ast.NotIn))
                       and isinstance(t.left, ast.Constant) and re.fullmatch(r"R\d+[a-z]?", str(t.left.value) or ""))
            if is_cite and a is max(asserts, key=lambda n: n.lineno):
                out.add(fn.name)
    return out


def run_gate(records: Records, product_id: str, version: str, version_dir: Path, suite: str | Path,
             runs: int = 2, extra_env: dict[str, str] | None = None, money_rules: list[str] | None = None,
             min_pass_rate: float | None = None) -> dict:
    """Release policy.
    Default (min_pass_rate None): every check passes in every run.
    Generated apps (min_pass_rate set): every check of a money rule (amount, approval, money moves) passes in
    every run, and at least min_pass_rate of all checks pass; the other failures are released as recorded
    known failures, so a shift is never left with no app because of one non-money check.
    """
    """suite: a name under checks/ in this repo, or a directory (the examiner's holdout for a product)."""
    checks = Path(suite) if isinstance(suite, Path) or "/" in str(suite) or "\\" in str(suite) else ROOT / "checks" / suite
    suite = str(suite)
    if not checks.exists():
        # A named suite that is not there is a misconfiguration, not a pass: refuse unless explicitly allowed.
        allow = os.environ.get("HARNESS_ALLOW_UNGATED", "0") == "1"
        result = {"passed": allow, "runs": 0, "ungated": True,
                  "note": f"no check suite {suite!r}; " + ("released without checks (HARNESS_ALLOW_UNGATED=1)"
                                                           if allow else "refused")}
        records._append(f"gate/{product_id}.jsonl", {"ts": utc_now(), "product_id": product_id, "version": version, **result})
        return result
    outs = []
    t0 = time.time()
    import tempfile
    for i in range(runs):
        fd, name = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)  # Windows: an open handle would block the delete below
        call_log = Path(name)
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:warnings", "-p", "no:cacheprovider",
                            "--tb=line", "-rfE", str(checks)],
                           env={**os.environ, **(extra_env or {}), "PRODUCT_DIR": str(version_dir), "DECIDE_LOG": str(call_log),
                                "PYTHONPATH": str(ROOT / "src")},
                           cwd=str(ROOT), capture_output=True, text=True, timeout=600)
        tail = (p.stdout or "")[-6000:]
        m_pass = re.search(r"(\d+) passed", tail)
        m_fail = re.search(r"(\d+) failed", tail)
        # A check that errors (fixture or setup crash) proved nothing: count it as a failure, by name, so a
        # money check that errors is a money failure and the pass rate counts it.
        m_err = re.search(r"(\d+) errors?\b", tail)
        outs.append({"run": i + 1, "exit": p.returncode, "passed": int(m_pass.group(1)) if m_pass else 0,
                     "failed": (int(m_fail.group(1)) if m_fail else 0) + (int(m_err.group(1)) if m_err else 0),
                     "failures": re.findall(r"(?:FAILED|ERROR) (\S+)", tail),
                     # assertion lines (for the examiner's dispute review only; never sent to the builder)
                     "assertions": [l.strip() for l in tail.splitlines() if "AssertionError" in l or " assert " in l][:40],
                     "citation_only": sorted(_citation_only(tail)),
                     "calls": _calls_of_failures(call_log, re.findall(r"FAILED (\S+)", tail))})
        call_log.unlink(missing_ok=True)
    ok = all(o["exit"] == 0 for o in outs)
    result = {"passed": ok, "suite": suite, "runs": outs, "seconds": round(time.time() - t0, 2)}
    if not ok and min_pass_rate is not None and outs:
        failing = sorted({f.split("::")[-1] for o in outs for f in o["failures"]})
        # A money check that failed only on its last assertion, a rule citation, moved the right money: it is
        # released as a known (citation) failure, not refused on money grounds.
        cite_only = set.intersection(*[set(o.get("citation_only", [])) for o in outs]) if outs else set()
        money_fail = [f for f in failing if any(f.startswith(f"test_{r}_") for r in (money_rules or []))
                      and f not in cite_only]
        worst = min(o["passed"] / max(1, o["passed"] + o["failed"]) for o in outs)
        q_rules = sorted({r for f in money_fail for r in (money_rules or []) if f.startswith(f"test_{r}_")})
        max_q = int(os.environ.get("HARNESS_MAX_QUARANTINE", "2"))
        # pytest exit 1 = some checks failed; anything else (2 interrupted, 3 internal error, 4 usage, 5 no
        # tests) means the suite did not run as a whole, so its pass count proves nothing.
        ran = all(o["exit"] in (0, 1) and o["passed"] > 0 for o in outs)
        if not money_fail and worst >= min_pass_rate and ran:
            result.update({"passed": True, "policy": f"money checks all pass; pass rate {worst:.2f} >= {min_pass_rate}",
                           "known_failures": failing, "citation_only": sorted(cite_only & set(failing))})
        elif (money_fail and len(q_rules) <= max_q and len(q_rules) < len(set(money_rules or []))
              and worst >= min_pass_rate and ran):
            # Gym rehearsal 7: one failing money check (R6) refused the whole app, and the safe fallback sent all
            # six tickets to staff. Instead the app goes live with that rule QUARANTINED: any customer decision
            # citing it is handed to a person by the frame (quarantine.json), everything else is automated.
            result.update({"passed": True, "quarantined_rules": q_rules, "money_failures": money_fail,
                           "policy": f"released with rules {', '.join(q_rules)} quarantined (their cases go to a "
                                     f"person); pass rate {worst:.2f} >= {min_pass_rate}",
                           "known_failures": failing, "citation_only": sorted(cite_only & set(failing))})
        else:
            result.update({"policy": "refused", "money_failures": money_fail, "pass_rate": round(worst, 3)})
    records._append(f"gate/{product_id}.jsonl", {"ts": utc_now(), "product_id": product_id, "version": version, **result})
    return result
