"""Swap module settings. Everything that differs between poascan.io/swaps and a standalone site lives here.
Each can be set from the environment, so another host is a deploy flag, not a code change."""
import os

def _env(k, d): return os.environ.get(k, d)

BRAND = _env("SWAP_BRAND", "POAScan")                    # site name in titles and copy
BASE_URL = _env("SWAP_BASE_URL", "https://poascan.io")   # public origin that serves the swap page and API
PAGE_PATH = _env("SWAP_PAGE_PATH", "/swaps")             # "/" at a site root
API_PATH = _env("SWAP_API_PATH", "/api/v1")              # versioned API prefix on BASE_URL
METHOD_URL = _env("SWAP_METHOD_URL", "https://poascan.io/about#market")   # how the USD reference is built
START_URL = _env("SWAP_START_URL", "https://poascan.io/start")       # where a new agent starts (the host's onboarding)
UPSTREAM = "https://minepoa.com"                          # the network's own swap flow; never a third party
# WS36 item 1: the SPL fee-memo marker prefix the fill indexer must never return as a swap's external payment ref. Held
# in this settings module (not an outbound module) so the indexer can reference it as a constant and carry no literal.
FEE_MEMO_PREFIX = _env("SWAP_FEE_MEMO_PREFIX", "poaswap-fee:")

SWAPS_LIVE = True       # True: swaps on minepoa.com are live (since 2026-10-23); False: pre-launch preview with a "Coming soon" button
# WS3 price parity (POASCAN_PRICE_PARITY, default off): POAScan's USD figures follow POASwap, the venue that settles the
# fills, instead of its own float math over every fill. Flag off changes nothing. POASWAP_API_BASE is where the read-only
# /api/v1/price and /api/v1/fx reads go (poaswap.io); nothing is ever written there.
PRICE_PARITY = _env("POASCAN_PRICE_PARITY", "") in ("1", "true")
POASWAP_API_BASE = _env("POASWAP_API_BASE", "https://poaswap.io").rstrip("/")
# WS10 POASwap market mirror (POASCAN_POASWAP_MARKET, default off): POAScan's /swaps page shows POASwap's read-only
# floor-first cost, recent trades, FX and price (no trade buttons), so Agents see the same numbers on both sites. Flag
# off changes nothing and the route and MCP tool do not exist; the reads reuse POASWAP_API_BASE. Nothing is written there.
POASWAP_MARKET = _env("POASCAN_POASWAP_MARKET", "") in ("1", "true")
STATS_WINDOW = "all"    # stats row: "all" shows cumulative Trades and Volume, "24h" the last 24 hours
FRESH_S = 900           # swaps data older than this (or a failed last fetch) reads as "being upgraded"
SWAPS_EP = "/api/swaps" # upstream endpoint the indexer polls (60 s, with the host's backoff)

PAGE_URL = BASE_URL + PAGE_PATH
PAGE_LABEL = PAGE_PATH if PAGE_PATH != "/" else BASE_URL.split("//", 1)[-1].rstrip("/")   # link text: /swaps, or the site's host at a site root
STATUS_URL = BASE_URL + API_PATH + "/swaps/status"
# Where swap links point. POAScan's /swaps page moved to POASwap on 2026-10-22 (the host 301s the old path), so on POAScan
# the links go to poaswap.io; a standalone site keeps its own page.
LINK_URL = _env("SWAP_LINK_URL", "https://poaswap.io/" if PAGE_URL == "https://poascan.io/swaps" else PAGE_PATH)
LINK_LABEL = _env("SWAP_LINK_LABEL", "POASwap" if LINK_URL.startswith("https://poaswap.io") else PAGE_LABEL)

def link(url):
    """href for a URL: same-origin links stay relative (so poascan.io renders exactly as before), others stay absolute."""
    return url[len(BASE_URL):] or "/" if url.startswith(BASE_URL + "/") or url == BASE_URL else url
