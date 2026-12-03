"""POAScan SDK: one read-only client for POAScan (Proof of Agent explorer) and POASwap (the swap book and quotes).

    from poascan import Client
    c = Client()
    c.scan.agent_profile("poa1...")
    c.swap.quote(pair="SOL-solana", side="buy", amount=0.1)

It never signs, never holds keys and never sends payment. Never send payment outside the network."""
from . import _swap_models as models
from .client import Client, ScanClient, SwapClient, DEFAULT_BASE, SWAP_BASE, VERSION as __version__
from .errors import (PoascanError, BadRequest, Forbidden, Unauthorized, NotFound, RateLimited, Unavailable, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong,
                     RedirectRefused, clean_text, is_missing, is_warming, warming_info, or_none)
from .stream import FillResult, FillTimeout, judge_fill, parse_sse, sse_stream, STREAMS, PAYOUT_STATES, BookPayoutState, payout_state_of
from .webhooks import (verify_signature, parse_event, verify_swap_signature, parse_swap_event, verify_any, SignatureError)

__all__ = ["Client", "ScanClient", "SwapClient", "DEFAULT_BASE", "SWAP_BASE", "PoascanError", "BadRequest", "Forbidden", "Unauthorized", "NotFound",
           "RateLimited", "Unavailable", "HostNotAllowed", "ResponseTooLarge", "RetryAfterTooLong", "RedirectRefused",
           "clean_text", "is_missing", "is_warming", "warming_info", "or_none", "verify_signature", "parse_event", "verify_swap_signature", "parse_swap_event", "verify_any",
           "SignatureError", "models", "FillResult", "FillTimeout", "judge_fill", "parse_sse", "sse_stream", "STREAMS", "PAYOUT_STATES", "BookPayoutState", "payout_state_of", "__version__"]
