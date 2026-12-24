"""Standard Webhooks signature check for the HTTPS transport."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from collections.abc import Mapping

MAX_AGE_S = 300


def sign(secret: str, message_id: str, timestamp: str, body: bytes) -> str:
    raw = secret.removeprefix("whsec_")
    key = base64.b64decode(raw + "=" * (-len(raw) % 4))
    digest = hmac.new(key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def verify(secret: str, headers: Mapping[str, str], body: bytes) -> str | None:
    """Return the webhook-id if the request really came from Sim Hours just now, otherwise None."""
    message_id, timestamp = headers.get("webhook-id", ""), headers.get("webhook-timestamp", "")
    try:
        fresh = abs(time.time() - int(timestamp)) <= MAX_AGE_S
        expected = sign(secret, message_id, timestamp, body)
    except (ValueError, binascii.Error):
        return None
    given = headers.get("webhook-signature", "").split()
    ok = any(hmac.compare_digest(s.encode(), expected.encode()) for s in given)
    return message_id if message_id and fresh and ok else None
