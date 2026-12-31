"""Swap module: the swap data behind POAScan's JSON routes (the pages moved to POASwap), packaged so it can run under
another host as is.

Layout
  config.py   brand, base URL, SWAPS_LIVE and other switches (env overridable)
  host.py     the only door into the host app: database, cache, upstream fetch, HTML helpers
  store.py    the swaps and swap_events tables and their reads
  indexer.py  scheduler jobs: offer book (60 s), swap tx details, SOL/ETH USD reference (15 min)
  market.py   availability, book, fills, market stats and the one POA/USD price (fills only)
  hoststatus.py  /api/v1/swaps/status, the route POASwap reads before every swap write
  api.py      JSON routes

The host wires it in at three points: db.init -> store.init, indexer JOBS += indexer.JOBS, server -> api.api. The explorer
reads swap data only through the API (poascan/swapclient.py)."""
from .api import api, etag, Busy, MissingOffer, cached_fresh, detail_lastgood_stale, apply_list_overlay, overlay_signature, apply_detail_version, stored_row_detail, project_detail, swaps_nonblocking, r17_fill_fields, CACHE_TTL  # noqa: F401   # WS37 item 2/7: swaps_nonblocking MUST be exported or server.py's hasattr(SW, "swaps_nonblocking") stays False and the non-blocking filled list / quote offer list is never reached (same class of bug as project_rows in PR 427)
from .api import ws41_snapshot, ws41_serve_rows, ws41_build_store_snapshot, ws41_kick_refresh, ws41_warm, ws41_reset  # noqa: F401   # WS41: the server list pregate and boot warm call these; they MUST be exported or the prebuilt full-list snapshot is never built or served
from .api import ws44_stats, ws44_page_offers  # noqa: F401   # WS44: the server diag surfaces ws44_stats; swapclient.offers shares ws44_page_offers (both no-op / zeros when the flag is off)
from .api import ws45_stats, ws45_note_demand, ws45_cache_control_cap  # noqa: F401   # WS45: the server /api/status diag and the slot-exempt /api/v1/swaps/diagnostics route surface ws45_stats; the external list/detail handlers note demand; the serve paths cap Cache-Control to the reservation TTL (all no-op / zeros when the flag is off)
from .api import ws46_stats, ws46_on  # noqa: F401   # WS46 item 7: the server diag surfaces swap_ws46 on /api/v1/swaps/diagnostics ONLY when BOTH WS45 and WS46 are on (ws46_on gates it; ws46_stats is zeros off-flag)
from .api import ws47_on, ws47_versions, ws47_filter  # noqa: F401   # WS47: server.py swap_filter, the quote and the maker-records path reach the durable archive exclusion + ?version semantics through the swap package (never a `..` host import); all no-op / {} off-flag
from .api import ws50_swap_for_txid, ws50_event_for_txid  # noqa: F401   # WS50: the host tx fallback (txlocal.py) reaches the local swap evidence + WS49 credit and the stored swap_events body for one exact tx id through the swap package (never a host import into swap/api.py, and never a direct swap-table read in a host module); None off-flag
from .store import addr_change_ts, project_rows  # noqa: F401   # Round 2 fix 1: the server's serve-time fill projection calls SW.project_detail / SW.project_rows; both MUST be exported or every cached/last-good projection raises AttributeError and silently serves stale
from .api import prepaged_page, prepaged_full, prepaged_next_flip, _version, _PREPAGE  # noqa: F401   # PR item C: the server's _serve_swap_cached pre-pagination (flag + helpers) and item D's response-bytes key both reach these through SW; MUST be exported or SW._PREPAGE / SW.prepaged_* raise AttributeError (same class of bug as project_rows in PR 427)
from .indexer import JOBS, RECOVERY, recovered_body, is_thin_archive, recover_archive_body  # noqa: F401
from .store import init as init_db  # noqa: F401
