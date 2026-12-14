"""Front-door authentication: Bearer secret + HMAC-SHA256 request signature.

Sim Hours sends every call with two headers:

    Authorization: Bearer <registration secret>
    X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">

The HMAC is keyed with the same secret (RFC 2104). The Bearer proves the
caller knows the secret; the signature proves this exact body was produced by
that caller, and the timestamp lets us refuse stale (replayed) calls.

This module is pure functions so it can be unit-tested without a server.
"""
from __future__ import annotations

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
