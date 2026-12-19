"""Copy the mold of every release into conversations/<product>/molds/<run id[:8]>-<version>.mold.json.

    python scripts/export_molds.py

The mold lives in the product repository (mold.json at the release commit). This copies it next to the discovery
conversation it came from, reading each release commit from its public product repository by SHA.
"""
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
releases = [json.loads(l) for l in (ROOT / "releases.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
with tempfile.TemporaryDirectory() as tmp:
    for r in releases:
        url, sha, pid = r.get("repo_url") or "", r["commit_sha"], r["product_id"]
        if not url.startswith("https://"):
            continue
        d = Path(tmp) / pid
        if not d.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(d)], check=True)
        subprocess.run(["git", "-C", str(d), "fetch", "-q", url + ".git", sha], check=True, timeout=120)
        mold = subprocess.run(["git", "-C", str(d), "show", f"{sha}:mold.json"], capture_output=True, text=True)
        if mold.returncode:
            print(f"no mold.json in {pid} {sha[:8]}")
            continue
        out = ROOT / "conversations" / pid / "molds" / f"{str(r.get('run_id'))[:8]}-{r['version']}.mold.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(mold.stdout, encoding="utf-8")
        print(f"{out.relative_to(ROOT)} <- {pid}@{sha[:8]}")
