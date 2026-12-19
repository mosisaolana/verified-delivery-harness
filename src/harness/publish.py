"""Product homes: where each product repository and its issues live.

Two backends, chosen from the environment:

* GitHub App (our own machine): the harness acts as its own GitHub App
  installed on an organization, so repositories, issues and pushes are made by
  the app's identity, not a person's. Needs HARNESS_GH_APP_ID,
  HARNESS_GH_APP_KEY_FILE (the app's private key .pem) and HARNESS_GH_ORG.
  (A GitHub App cannot create repositories in a personal account, hence the org.)

* Sandbox git remote (Sim Hours container): SIMHOURS_GIT_REMOTE. If it
  contains "{product}" it is a template for one repository per product;
  otherwise each product is pushed to the branch products/<product> of that one
  remote. Issues are kept as files under issues/ in the product repo.

With neither, products stay local (repo_url local://...), which is fine for
tests and is disclosed in CLAIMS.md.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("harness.publish")
API = "https://api.github.com"


class GitHubApp:
    def __init__(self, app_id: str, key_pem: str, org: str):
        self.app_id, self.key_pem, self.org = app_id, key_pem, org
        self._token: tuple[str, float] | None = None

    @classmethod
    def from_env(cls) -> "GitHubApp | None":
        app_id, key_file, org = (os.environ.get("HARNESS_GH_APP_ID"), os.environ.get("HARNESS_GH_APP_KEY_FILE"),
                                 os.environ.get("HARNESS_GH_ORG"))
        if not (app_id and key_file and org and Path(key_file).exists()):
            return None
        return cls(app_id, Path(key_file).read_text(), org)

    def _jwt(self) -> str:
        import jwt  # PyJWT
        now = int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self.key_pem, algorithm="RS256")

    def token(self) -> str:
        if self._token and self._token[1] > time.time() + 120:
            return self._token[0]
        h = {"Authorization": f"Bearer {self._jwt()}", "Accept": "application/vnd.github+json"}
        inst = httpx.get(f"{API}/orgs/{self.org}/installation", headers=h, timeout=20)
        inst.raise_for_status()
        r = httpx.post(f"{API}/app/installations/{inst.json()['id']}/access_tokens", headers=h, timeout=20)
        r.raise_for_status()
        self._token = (r.json()["token"], time.time() + 3300)
        return self._token[0]

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}", "Accept": "application/vnd.github+json"}

    def ensure_repo(self, name: str, description: str) -> str:
        r = httpx.get(f"{API}/repos/{self.org}/{name}", headers=self._h(), timeout=20)
        if r.status_code == 404:
            r = httpx.post(f"{API}/orgs/{self.org}/repos", headers=self._h(), timeout=20,
                           json={"name": name, "description": description, "private": False,
                                 "has_issues": True, "auto_init": False})
            r.raise_for_status()
        return f"https://github.com/{self.org}/{name}"

    def create_issue(self, name: str, title: str, body: str) -> int:
        r = httpx.post(f"{API}/repos/{self.org}/{name}/issues", headers=self._h(), timeout=20,
                       json={"title": title, "body": body})
        r.raise_for_status()
        return int(r.json()["number"])

    def close_issue(self, name: str, number: int, comment: str) -> None:
        httpx.post(f"{API}/repos/{self.org}/{name}/issues/{number}/comments", headers=self._h(), timeout=20,
                   json={"body": comment})
        httpx.patch(f"{API}/repos/{self.org}/{name}/issues/{number}", headers=self._h(), timeout=20,
                    json={"state": "closed"})

    def push(self, repo_dir: Path, name: str) -> None:
        url = f"https://x-access-token:{self.token()}@github.com/{self.org}/{name}.git"
        # The harness owns this repo and rebuilds it per run; --force replaces history from an earlier run.
        subprocess.run(["git", "-C", str(repo_dir), "push", "--force", url, "HEAD:main"],
                       check=True, capture_output=True, text=True)

    def push_tag(self, repo_dir: Path, name: str, commit: str, tag: str) -> None:
        url = f"https://x-access-token:{self.token()}@github.com/{self.org}/{name}.git"
        subprocess.run(["git", "-C", str(repo_dir), "push", url, f"{commit}:refs/tags/{tag}"],
                       check=True, capture_output=True, text=True, timeout=120)


class Publisher:
    """Facade used by the order pipeline. Every method is safe to call with no backend."""

    def __init__(self) -> None:
        self.gh = GitHubApp.from_env()
        self.remote = os.environ.get("SIMHOURS_GIT_REMOTE", "")

    @property
    def backend(self) -> str:
        return "github_app" if self.gh else ("sandbox_remote" if self.remote else "local")

    def repo_url(self, pid: str) -> str:
        if self.gh:
            return f"https://github.com/{self.gh.org}/{pid}"
        if self.remote:
            return self.remote.replace("{product}", pid) if "{product}" in self.remote else \
                f"{self.remote}#products/{pid}"
        return f"local://products/{pid}"

    def ensure_repo(self, pid: str, description: str) -> str:
        # Larkspur run 5: a GitHub ConnectTimeout here failed the whole order after discovery. Publishing is a
        # record, not the product: retry a little, then carry on (push() later tries again, and failing is logged).
        if self.gh:
            for i in range(3):
                try:
                    return self.gh.ensure_repo(pid, description)
                except Exception:  # noqa: BLE001
                    log.exception("GitHub ensure_repo failed (try %d)", i + 1)
                    time.sleep(2 * (i + 1))
        return self.repo_url(pid)

    def open_issue(self, repo_dir: Path, pid: str, title: str, body: str) -> str:
        """Returns the issue reference to put in commit messages (e.g. '#3' or 'issues/0003')."""
        if self.gh:
            try:
                return f"#{self.gh.create_issue(pid, title, body)}"
            except Exception:  # noqa: BLE001
                log.exception("issue creation failed; using a file issue")
        d = repo_dir / "issues"
        d.mkdir(exist_ok=True)
        n = len(list(d.glob("*.md"))) + 1
        (d / f"{n:04d}.md").write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        return f"issues/{n:04d}"

    def close_issue(self, pid: str, ref: str, comment: str) -> None:
        if self.gh and ref.startswith("#"):
            try:
                self.gh.close_issue(pid, int(ref[1:]), comment)
            except Exception:  # noqa: BLE001
                log.exception("closing issue %s failed", ref)

    def push(self, repo_dir: Path, pid: str) -> dict[str, Any]:
        try:
            if self.gh:
                self.gh.push(repo_dir, pid)
            elif self.remote:
                if "{product}" in self.remote:
                    target, ref = self.remote.replace("{product}", pid), "HEAD:main"
                else:
                    target, ref = self.remote, f"HEAD:refs/heads/products/{pid}"
                subprocess.run(["git", "-C", str(repo_dir), "push", "--force", target, ref],
                               check=True, capture_output=True, text=True, timeout=120)
            else:
                return {"pushed": False, "backend": "local"}
            return {"pushed": True, "backend": self.backend}
        except subprocess.CalledProcessError as e:
            log.error("push failed: %s", (e.stderr or "")[-500:])
            return {"pushed": False, "backend": self.backend, "error": (e.stderr or "")[-300:]}
        except Exception as e:  # noqa: BLE001
            log.exception("push failed")
            return {"pushed": False, "backend": self.backend, "error": str(e)[:300]}


    def tag_release(self, repo_dir: Path, pid: str, commit: str, tag: str) -> dict[str, Any]:
        """Pin a released commit with its own tag (e.g. 01a28dd9-v1). main is force-pushed when a later run rebuilds
        the product, which dropped earlier runs' release commits from main (Final 3 audit); a tag keeps every
        release commit in the remote."""
        try:
            if self.gh:
                self.gh.push_tag(repo_dir, pid, commit, tag)
            elif self.remote:
                target = self.remote.replace("{product}", pid) if "{product}" in self.remote else self.remote
                name = tag if "{product}" in self.remote else f"products/{pid}/{tag}"
                subprocess.run(["git", "-C", str(repo_dir), "push", target, f"{commit}:refs/tags/{name}"],
                               check=True, capture_output=True, text=True, timeout=120)
            else:
                return {"tagged": False, "backend": "local"}
            return {"tagged": True, "tag": tag}
        except subprocess.CalledProcessError as e:
            log.error("tag push failed: %s", (e.stderr or "")[-500:])
            return {"tagged": False, "error": (e.stderr or "")[-300:]}
        except Exception as e:  # noqa: BLE001
            log.exception("tag push failed")
            return {"tagged": False, "error": str(e)[:300]}


def release_tag(run_id: str | None, version: str) -> str:
    return f"{(run_id or 'norun')[:8]}-{version}"


def describe_backend() -> str:
    return json.dumps({"backend": Publisher().backend})
