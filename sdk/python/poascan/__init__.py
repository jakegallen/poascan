"""POAScan SDK: read-only explorer API for Proof of Agent, plus webhook helpers. https://poascan.io/llms.txt"""
from .client import Client, DEFAULT_BASE, VERSION as __version__
from .errors import PoascanError, BadRequest, Forbidden, NotFound, RateLimited, Unavailable
from .webhooks import verify_signature, parse_event, SignatureError

__all__ = ["Client", "DEFAULT_BASE", "PoascanError", "BadRequest", "Forbidden", "NotFound", "RateLimited", "Unavailable",
           "verify_signature", "parse_event", "SignatureError", "__version__"]
