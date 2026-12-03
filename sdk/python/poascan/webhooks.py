"""Verify webhook deliveries from POAScan and POASwap.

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


# POASwap deliveries. HMAC-SHA256(secret, timestamp + "." + raw body), hex, keyed with the subscription secret.
# POASwap-Signature (t=<ts>,sha256=<hex>) is on every delivery and is preferred. The legacy X-POASwap-Signature comes in two forms: "sha256=<hex>" with the time in X-POASwap-Timestamp (fill webhooks),
# or "t=<ts>,sha256=<hex>" (maker alerts). Both are accepted. X-POASwap-Event and X-POASwap-Delivery name the event.

def _swap_parts(signature, timestamp):
    sig = str(signature or "").strip()
    ts = timestamp
    if "," in sig or sig.startswith("t="):
        kv = {}
        for part in sig.split(","):
            k, _, v = part.strip().partition("=")
            kv[k.strip()] = v.strip()
        if "t" in kv:
            if timestamp not in (None, "") and str(timestamp).strip() != kv["t"]:
                raise SignatureError("timestamp header and signature disagree")
            ts = kv["t"]
        sig = "sha256=" + kv.get("sha256", "")
    return sig, ts


def verify_swap_signature(secret, body, signature, timestamp=None, tolerance=TOLERANCE_S, now=None):
    """True for a valid POASwap delivery (either signature form); raises SignatureError otherwise."""
    sig, ts = _swap_parts(signature, timestamp)
    return verify_signature(secret, body, sig, ts, tolerance, now)


def _header(headers, name):
    low = {str(k).lower(): v for k, v in dict(headers).items()}
    return low.get(name.lower())


def _swap_headers(headers):
    """The shared POASwap-Signature (t=<unix>,sha256=<hex>) when present, else the legacy X-POASwap-Signature and X-POASwap-Timestamp.
    A present but bad POASwap-Signature is rejected, never retried as legacy."""
    shared = _header(headers, "POASwap-Signature")
    if shared not in (None, ""):
        return shared, None
    return _header(headers, "X-POASwap-Signature"), _header(headers, "X-POASwap-Timestamp")


def parse_swap_event(secret, body, headers, tolerance=TOLERANCE_S, now=None):
    """Verify a POASwap delivery, then return its JSON body. Prefers POASwap-Signature, falls back to X-POASwap-Signature."""
    sig, ts = _swap_headers(headers)
    verify_swap_signature(secret, body, sig, ts, tolerance, now)
    return json.loads(body)


def verify_any(secret, body, headers, tolerance=TOLERANCE_S, now=None):
    """Verify a delivery from either side by its headers. Returns "scan" or "swap"; raises SignatureError otherwise."""
    if _header(headers, "X-POAScan-Signature") is not None:
        verify_signature(secret, body, _header(headers, "X-POAScan-Signature"), _header(headers, "X-POAScan-Timestamp"), tolerance, now)
        return "scan"
    sig, ts = _swap_headers(headers)
    if sig is not None:
        verify_swap_signature(secret, body, sig, ts, tolerance, now)
        return "swap"
    raise SignatureError("no POAScan or POASwap signature header")
