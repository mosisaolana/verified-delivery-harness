"""Every release commit stays in the product remote, even after a later run force-pushes main (Final 3 audit)."""
import subprocess
from pathlib import Path

from harness.publish import Publisher, release_tag


def git(d: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()


def new_repo(d: Path, text: str) -> str:
    d.mkdir()
    git(d, "init", "-q")
    git(d, "config", "user.email", "t@example.com")
    git(d, "config", "user.name", "t")
    (d / "f.txt").write_text(text)
    git(d, "add", "-A")
    git(d, "commit", "-qm", text)
    return git(d, "rev-parse", "HEAD")


def test_release_tag_survives_force_pushed_main(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    monkeypatch.delenv("HARNESS_GH_APP_ID", raising=False)
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(remote))
    pub = Publisher()
    assert pub.backend == "sandbox_remote"

    first = new_repo(tmp_path / "run1", "run 1")
    assert pub.push(tmp_path / "run1", "shop")["pushed"]
    assert pub.tag_release(tmp_path / "run1", "shop", first, release_tag("01a2885d-aaaa", "v1"))["tagged"]

    second = new_repo(tmp_path / "run2", "run 2")  # a later run rebuilds the product: unrelated history
    assert pub.push(tmp_path / "run2", "shop")["pushed"]
    assert pub.tag_release(tmp_path / "run2", "shop", second, release_tag("01a28dd9-bbbb", "v1"))["tagged"]

    assert git(remote, "rev-parse", "refs/heads/products/shop") == second
    assert git(remote, "rev-parse", "refs/tags/products/shop/01a2885d-v1") == first
    assert git(remote, "rev-parse", "refs/tags/products/shop/01a28dd9-v1") == second
