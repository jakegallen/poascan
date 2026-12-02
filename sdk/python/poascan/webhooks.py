"""Verify POAScan webhook deliveries.

Each delivery is a POST with:
  X-POAScan-Signature: sha256=<hex HMAC-SHA256(secret, timestamp + "." + raw body)>
  X-POAScan-Timestamp: unix seconds
  X-POAScan-Event and X-POAScan-Delivery (dedupe on the delivery id)
"""
import hashlib
import hmac
import json
import time

TOLERANCE_S = 300


class SignatureError(ValueError):
    """The signature or timestamp did not check out. Answer 400 and drop the event."""


def sign(secret, timestamp, body):
    if isinstance(body, str):
        body = body.encode()
    mac = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return "sha256=" + mac


def verify_signature(secret, body, signature, timestamp, tolerance=TOLERANCE_S, now=None):
    """True when signature matches the raw body and timestamp is within tolerance seconds. Raises SignatureError otherwise."""
    if not secret or not signature or timestamp in (None, ""):
        raise SignatureError("missing signature, timestamp or secret")
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        raise SignatureError("bad timestamp")
    now = time.time() if now is None else now
    if tolerance and abs(now - ts) > tolerance:
        raise SignatureError("timestamp outside the tolerance window")
    if not hmac.compare_digest(sign(secret, ts, body), str(signature).strip()):
        raise SignatureError("signature does not match")
    return True


def parse_event(secret, body, headers, tolerance=TOLERANCE_S, now=None):
    """Verify, then return the event dict. headers is any mapping (case-insensitive lookups are tried)."""
    def h(name):
        for k in (name, name.lower(), name.title()):
            if k in headers:
                return headers[k]
        low = {str(k).lower(): v for k, v in dict(headers).items()}
        return low.get(name.lower())
    verify_signature(secret, body, h("X-POAScan-Signature"), h("X-POAScan-Timestamp"), tolerance, now)
    return json.loads(body)
