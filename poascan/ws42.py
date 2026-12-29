"""WS42 overload-relief flag (POASCAN_WS42_OVERLOAD_RELIEF).

One env flag gates every WS42 change: the SQLite write-lock relief (nodewarm zero-write, incremental
periodic ATP backfills, a durable change queue, one combined coalesced replay, a diff-based chunked
replay), the cached and streamed heavy analytics, the analytics-only per-client cap and fast 400, and
the pre-slot coalescing of in-flight analytics. Off unless the value is exactly "1": "true", "0", "on",
" 1" and unset all read off. With the flag off every response, header, status code, cache entry, SQL
write path and boot order is byte-identical to origin/main. See PR 436 note for the WS41 split.
"""
import os


def on():
    """True only when POASCAN_WS42_OVERLOAD_RELIEF is exactly "1"."""
    return os.environ.get("POASCAN_WS42_OVERLOAD_RELIEF") == "1"
