"""Pin every release commit in releases.jsonl with a tag in its product repository, so each one stays in the remote.

    python scripts/pin_release_commits.py            # create missing tags, then check every release commit
    python scripts/pin_release_commits.py --check    # only check (no credentials needed for public repos)

Why: publish.py force-pushed each run's rebuilt history to main, so the commits of earlier runs' releases dropped
off main (Final 3 audit, CLAIMS G26). GitHub still holds them by SHA; a tag `<run id[:8]>-<version>` makes them
reachable again. Since this fix the harness tags each release itself (`Publisher.tag_release`).
Uses the harness's own GitHub App identity from .env (HARNESS_GH_APP_ID, HARNESS_GH_APP_KEY_FILE, HARNESS_GH_ORG).
"""
import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from harness.publish import GitHubApp, release_tag  # noqa: E402
from harness.server import load_dotenv  # noqa: E402

import httpx  # noqa: E402

load_dotenv()
ap = argparse.ArgumentParser()
ap.add_argument("--check", action="store_true")
ap.add_argument("--releases", default=str(ROOT / "releases.jsonl"))
a = ap.parse_args()

releases = [json.loads(l) for l in Path(a.releases).read_text(encoding="utf-8").splitlines() if l.strip()]
gh = None if a.check else GitHubApp.from_env()
if not a.check and not gh:
    sys.exit("No GitHub App in .env (HARNESS_GH_APP_ID, HARNESS_GH_APP_KEY_FILE, HARNESS_GH_ORG)")

_clones: dict[str, str] = {}
_tmp = tempfile.TemporaryDirectory()


def contains(owner: str, name: str, sha: str) -> list[str]:
    """Branches and tags of the public remote whose history holds sha (fresh clone, so only what the remote has)."""
    key = f"{owner}/{name}"
    d = str(Path(_tmp.name) / name)
    if key not in _clones:
        subprocess.run(["git", "clone", "-q", "--bare", f"https://github.com/{key}.git", d], check=True, timeout=120)
        _clones[key] = d
    subprocess.run(["git", "-C", d, "fetch", "-q", "--tags", "origin", "+refs/heads/*:refs/heads/*"], timeout=120)
    if subprocess.run(["git", "-C", d, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode:
        return []
    out = subprocess.run(["git", "-C", d, "for-each-ref", "--contains", sha, "--format=%(refname:short)"],
                         capture_output=True, text=True).stdout
    return out.split()


bad = 0
for r in releases:
    url, sha = r.get("repo_url") or "", r["commit_sha"]
    if not url.startswith("https://github.com/"):
        print(f"skip   {r['product_id']} {r['version']} {sha[:8]}: not on GitHub ({url})")
        continue
    owner, name = url.removeprefix("https://github.com/").split("/")[:2]
    tag = release_tag(r.get("run_id"), r["version"])
    if gh:
        resp = httpx.post(f"https://api.github.com/repos/{owner}/{name}/git/refs", headers=gh._h(), timeout=30,
                          json={"ref": f"refs/tags/{tag}", "sha": sha})
        if resp.status_code == 201:
            print(f"tagged {name} {tag} -> {sha[:8]}")
        elif resp.status_code == 422 and "already exists" in resp.text:
            print(f"exists {name} {tag}")
        else:  # fall back to git: fetch the commit by SHA, push it as the tag
            with tempfile.TemporaryDirectory() as d:
                remote = f"https://x-access-token:{gh.token()}@github.com/{owner}/{name}.git"
                subprocess.run(["git", "init", "-q", "--bare", d], check=True)
                subprocess.run(["git", "-C", d, "fetch", "-q", remote, sha], check=True)
                subprocess.run(["git", "-C", d, "push", "-q", remote, f"{sha}:refs/tags/{tag}"], check=True)
            print(f"tagged {name} {tag} -> {sha[:8]} (git)")
    refs = contains(owner, name, sha)
    print(f"{'ok    ' if refs else 'MISSING'} {name} {r['version']} run {str(r.get('run_id'))[:8]} {sha[:8]}: "
          f"{'reachable from ' + ', '.join(refs) if refs else 'on no branch or tag'}")
    bad += not refs
sys.exit(1 if bad else 0)
