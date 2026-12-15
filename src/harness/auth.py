"""Front-door authentication: Bearer secret + HMAC-SHA256 request signature.

Sim Hours sends every call with two headers:

    Authorization: Bearer <registration secret>
    X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">

The HMAC is keyed with the same secret (RFC 2104). The Bearer proves the
caller knows the secret; the signature proves this exact body was produced by
that caller, and the timestamp lets us refuse stale (replayed) calls.

Sim Hours' endpoint registration also describes the secret as a Standard Webhooks signing secret, and
its retries carry a `webhook-id`. So a call signed the Standard Webhooks way is accepted too:

    webhook-id: <message id>   webhook-timestamp: <unix seconds>
    webhook-signature: v1,<base64 HMAC-SHA256 of "<id>.<timestamp>.<raw body>">  (space-separated list)

keyed with the secret's bytes (base64 after a `whsec_` prefix, else the raw text). A repeated webhook-id
with a new timestamp is a retry, never a replay to refuse: the server answers it with the first result.

This module is pure functions so it can be unit-tested without a server.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass

DEFAULT_TOLERANCE_S = 300  # how old (or how far in the future) t may be


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""


def sign(secret: str, body: bytes, t: int | None = None) -> str:
    """Build an X-SimHours-Signature header value (used by tests and the local fake client)."""
    t = int(time.time()) if t is None else t
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def _parse_signature(header: str) -> tuple[int, list[str]] | None:
    t: int | None = None
    sigs: list[str] = []
    for part in header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            try:
                t = int(v)
            except ValueError:
                return None
        elif k == "v1" and v:
            sigs.append(v.lower())  # allow several v1 values (secret rotation)
    if t is None or not sigs:
        return None
    return t, sigs


def verify(
    secret: str,
    authorization: str | None,
    signature: str | None,
    body: bytes,
    now: float | None = None,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
) -> Verdict:
    """Check both headers. Every comparison is constant-time."""
    if not authorization or not authorization.startswith("Bearer "):
        return Verdict(False, "missing bearer token")
    token = authorization[len("Bearer "):].strip()
    if not hmac.compare_digest(token.encode(), secret.encode()):
        return Verdict(False, "bad bearer token")

    if not signature:
        return Verdict(False, "missing X-SimHours-Signature")
    parsed = _parse_signature(signature)
    if parsed is None:
        return Verdict(False, "malformed X-SimHours-Signature")
    t, sigs = parsed
    now = time.time() if now is None else now
    if abs(now - t) > tolerance_s:
        return Verdict(False, "stale signature timestamp")

    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        return Verdict(False, "signature mismatch")
    return Verdict(True)


def _secret_keys(secret: str) -> list[bytes]:
    """The key bytes a Standard Webhooks secret may mean: whsec_<base64> decoded, else the text itself."""
    keys = []
    body = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        keys.append(base64.b64decode(body, validate=True))
    except (ValueError, base64.binascii.Error):
        pass
    keys.append(secret.encode())
    if body != secret:
        keys.append(body.encode())
    return [k for i, k in enumerate(keys) if k and k not in keys[:i]]


def sign_standard(secret: str, msg_id: str, body: bytes, t: int | None = None) -> dict[str, str]:
    """Standard Webhooks headers for a body (used by tests and the relay client)."""
    t = int(time.time()) if t is None else t
    key = _secret_keys(secret)[0]
    mac = base64.b64encode(hmac.new(key, f"{msg_id}.{t}.".encode() + body, hashlib.sha256).digest()).decode()
    return {"webhook-id": msg_id, "webhook-timestamp": str(t), "webhook-signature": f"v1,{mac}"}


def verify_standard(secret: str, msg_id: str | None, timestamp: str | None, signature: str | None, body: bytes,
                    now: float | None = None, tolerance_s: int = DEFAULT_TOLERANCE_S) -> Verdict:
    if not (msg_id and timestamp and signature):
        return Verdict(False, "missing webhook-id/webhook-timestamp/webhook-signature")
    try:
        t = int(timestamp)
    except ValueError:
        return Verdict(False, "malformed webhook-timestamp")
    now = time.time() if now is None else now
    if abs(now - t) > tolerance_s:
        return Verdict(False, "stale webhook-timestamp")
    given = [p.split(",", 1)[1] for p in signature.split() if p.startswith("v1,")]
    if not given:
        return Verdict(False, "malformed webhook-signature")
    for key in _secret_keys(secret):
        expected = base64.b64encode(hmac.new(key, f"{msg_id}.{t}.".encode() + body, hashlib.sha256).digest()).decode()
        if any(hmac.compare_digest(expected, g) for g in given):
            return Verdict(True)
    return Verdict(False, "webhook signature mismatch")


def verify_any(secret: str, headers: dict[str, str], body: bytes, now: float | None = None) -> Verdict:
    """Accept either scheme. Standard Webhooks headers win when present; a Bearer, if sent, must match too."""
    if headers.get("webhook-signature"):
        auth = headers.get("authorization")
        if auth and auth.startswith("Bearer ") and \
                not hmac.compare_digest(auth[len("Bearer "):].strip().encode(), secret.encode()):
            return Verdict(False, "bad bearer token")
        return verify_standard(secret, headers.get("webhook-id"), headers.get("webhook-timestamp"),
                               headers.get("webhook-signature"), body, now=now)
    return verify(secret, headers.get("authorization"), headers.get("x-simhours-signature"), body, now=now)
