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
from .plan import (SwapStage, OfferState, SWAP_STAGES, OFFER_STATES, POA_UNIT, OFFER_TTL, poa, stage_of, quote_result, new_idempotency_key, is_idempotency_key,
                   MemoryKeyStore, FileKeyStore, IdempotencyKeys, is_unknown_write_outcome, maker_offer_plan, quote_to_take, preflight, watch_ask, wait_for_offer)
from .webhooks import (verify_signature, parse_event, verify_swap_signature, parse_swap_event, verify_any, SignatureError)

__all__ = ["Client", "ScanClient", "SwapClient", "DEFAULT_BASE", "SWAP_BASE", "PoascanError", "BadRequest", "Forbidden", "Unauthorized", "NotFound",
           "RateLimited", "Unavailable", "HostNotAllowed", "ResponseTooLarge", "RetryAfterTooLong", "RedirectRefused",
           "clean_text", "is_missing", "is_warming", "warming_info", "or_none", "verify_signature", "parse_event", "verify_swap_signature", "parse_swap_event", "verify_any",
           "SignatureError", "models", "FillResult", "FillTimeout", "judge_fill", "parse_sse", "sse_stream", "STREAMS", "PAYOUT_STATES", "BookPayoutState", "payout_state_of", "SwapStage", "OfferState", "SWAP_STAGES", "OFFER_STATES", "POA_UNIT", "OFFER_TTL", "poa", "stage_of", "quote_result",
           "new_idempotency_key", "is_idempotency_key", "MemoryKeyStore", "FileKeyStore", "IdempotencyKeys", "is_unknown_write_outcome", "maker_offer_plan",
           "quote_to_take", "preflight", "watch_ask", "wait_for_offer", "__version__"]
