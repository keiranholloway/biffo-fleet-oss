"""GitHub webhook signature verification (HMAC-SHA256, constant-time compare).

This is the one place in the whole pipeline that decides whether a queued message is
trusted enough to act on -- webhook/forward.py deliberately does not verify it, on
purpose (see webhook/README.md).
"""
from __future__ import annotations

import hashlib
import hmac


def verify(secret: str, body: bytes, signature_header: str | None) -> bool:
    """`signature_header` is GitHub's `X-Hub-Signature-256` value, e.g. "sha256=<hex>".

    Returns False for anything malformed or missing -- never raises, so a caller can
    treat "could not verify" and "verified false" identically: discard, never act.
    """
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=")
    return hmac.compare_digest(expected, provided)
