"""Check every file, test, function and commit that CLAIMS.md cites.

    python scripts/check_claims.py            # exit 1 if any citation does not resolve

For each table row in CLAIMS.md, every `backticked` item is checked:
- a path (has a / or a file extension) must exist; globs (`gate/*.jsonl`) must match at least one file;
  a path ending in / must be a folder;
- `path::name` must name a test or function defined in that file;
- a `(name)` right after a path must appear in that file;
- a 7 to 40 character hex word must be a commit in this repository's history;
- `.work/...` paths are folders on the harness machine (git-ignored) and are not checked.
It checks that the cited things exist, not that the sentence is true: reading them is still the reviewer's job.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
text = (ROOT / "CLAIMS.md").read_text(encoding="utf-8")
bad = total = 0


def ok_commit(sha: str) -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode == 0


for line in text.splitlines():
    m = re.match(r"\|\s*(G?\d+)\s*\|", line)
    if not m:
        continue
    row, problems, seen = m.group(1), [], 0
    for item, after in re.findall(r"`([^`]+)`(\s*\(`[^`]+`\))?", line):
        item = item.strip()
        func = re.search(r"\(`([^`]+)`\)", after or "")
        if re.fullmatch(r"[0-9a-f]{7,40}", item):
            seen += 1
            if not ok_commit(item):
                problems.append(f"commit {item} not found")
            continue
        path, _, name = item.partition("::")
        if not ("/" in path or re.search(r"\.(py|md|json|jsonl|txt|png|yml|toml)$", path)) or " " in path:
            continue  # a word in code style, not a citation
        seen += 1
        if path.startswith(".work/"):
            continue  # a folder on the harness machine (git-ignored), named for context only
        if any(c in path for c in "*<>"):
            pat = re.sub(r"<[^>]+>", "*", path)
            if not list(ROOT.glob(pat)):
                problems.append(f"no file matches {path}")
            continue
        p = ROOT / path
        if not p.exists():
            problems.append(f"missing {path}")
            continue
        body = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        if name and not re.search(rf"def {re.escape(name)}\b", body):
            problems.append(f"{path} has no def {name}")
        if func and not re.fullmatch(r"[0-9a-f]{7,40}", func.group(1)):
            f = func.group(1).split("(")[0].split(".")[-1].strip()
            if p.is_file() and f not in body:
                problems.append(f"{path} does not mention {f}")
    total += 1
    if problems:
        bad += 1
        print(f"FAIL {row}: " + "; ".join(problems))
    else:
        print(f"ok   {row}: {seen} citations")
print(f"{total - bad} of {total} claim rows resolve")
sys.exit(1 if bad else 0)
