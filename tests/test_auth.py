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
