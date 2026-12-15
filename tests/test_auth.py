import time

from harness.auth import sign, verify

S = "reg-secret"
BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}'


def test_valid_call_passes():
    assert verify(S, f"Bearer {S}", sign(S, BODY), BODY).ok


def test_wrong_bearer_fails():
    assert verify(S, "Bearer nope", sign(S, BODY), BODY).reason == "bad bearer token"


def test_tampered_body_fails():
    assert verify(S, f"Bearer {S}", sign(S, BODY), BODY + b" ").reason == "signature mismatch"


def test_stale_timestamp_fails():
    old = int(time.time()) - 1000
    assert verify(S, f"Bearer {S}", sign(S, BODY, t=old), BODY).reason == "stale signature timestamp"


def test_missing_and_malformed_signature():
    assert not verify(S, f"Bearer {S}", None, BODY).ok
    assert verify(S, f"Bearer {S}", "garbage", BODY).reason == "malformed X-SimHours-Signature"


def test_signature_with_other_secret_fails():
    assert not verify(S, f"Bearer {S}", sign("other", BODY), BODY).ok


def test_bootstrap_mode_serves_only_describe():
    from harness.server import _bootstrap_allowed
    assert _bootstrap_allowed(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')
    assert _bootstrap_allowed(b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"describe"}}')
    assert not _bootstrap_allowed(b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"deliver"}}')
    assert not _bootstrap_allowed(b'not json')


def test_safe_extract_without_filter_support(tmp_path, monkeypatch):
    """Python 3.11.0 has no extractall(filter=...); the fallback must still extract safely."""
    import io
    import tarfile

    from harness.deploy import _safe_extract
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"print('hi')\n"
        info = tarfile.TarInfo("app.py"); info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    orig = tarfile.TarFile.extractall

    def old_extractall(self, path=".", members=None, **kw):
        if "filter" in kw:
            raise TypeError("extractall() got an unexpected keyword argument 'filter'")
        return orig(self, path, members)
    monkeypatch.setattr(tarfile.TarFile, "extractall", old_extractall)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tf:
        _safe_extract(tf, tmp_path)
    assert (tmp_path / "app.py").read_text() == "print('hi')\n"

    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w") as tf:
        info = tarfile.TarInfo("../escape.py"); info.size = 0
        tf.addfile(info, io.BytesIO(b""))
    evil.seek(0)
    import pytest
    with tarfile.open(fileobj=evil) as tf, pytest.raises(RuntimeError):
        _safe_extract(tf, tmp_path / "x")


def test_rmtree_force_removes_read_only_git_objects(tmp_path):
    import os
    import stat
    import subprocess

    from harness.fsutil import rmtree_force
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("x")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "m"], check=True)
    for p in (repo / ".git" / "objects").rglob("*"):
        if p.is_file():
            os.chmod(p, stat.S_IREAD)
    rmtree_force(repo)
    assert not repo.exists()


async def test_chat_json_retries_cut_off_output():
    from harness.llm import LLM, Usage
    llm = LLM(None)
    answers = iter(['{"rules": [{"id": "R1", "text": "unterminated', '{"rules": []}'])
    prompts = []

    async def fake_chat(role, system, user, json_mode=False, max_tokens=None):
        prompts.append(user)
        llm.last_finish = "length"
        return next(answers), Usage(model="m", tokens_in=10, tokens_out=5)
    llm.chat = fake_chat
    obj, usage = await llm.chat_json("analyst", "sys", "user")
    assert obj == {"rules": []} and usage.tokens_in == 20
    assert "CUT OFF" in prompts[1]
