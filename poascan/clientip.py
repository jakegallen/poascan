"""The visitor's IP (1.26.241). Fly's proxy puts the address that connected to it in Fly-Client-IP. Behind Cloudflare that
address is a Cloudflare edge, and Cloudflare names the visitor in CF-Connecting-IP. That header is believed only when
Fly-Client-IP is inside Cloudflare's published ranges (bundled below, never fetched at run time), so a client that talks
to Fly directly cannot pick its own address by sending the header. Without Fly-Client-IP (local runs) the socket
peer is used; X-Forwarded-For only with POASCAN_TRUSTED_PROXY_HOPS set (1.26.451). Used in memory only, as before: rate limits, the per IP socket cap, the daily unique estimate and the country count.
Ranges from https://www.cloudflare.com/ips-v4 and /ips-v6 (checked 2026-10-30); check with tools/cloudflare_test.py --print."""
import ipaddress
import os

CF_V4 = ("173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
         "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
         "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22")
CF_V6 = ("2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32")
_NETS = tuple(ipaddress.ip_network(n) for n in CF_V4 + CF_V6)

def _addr(s):
    try:
        a = ipaddress.ip_address((s or "").strip())
        return a.ipv4_mapped or a if a.version == 6 else a
    except ValueError:
        return None

def is_cloudflare(s):
    a = _addr(s)
    return bool(a) and any(a.version == n.version and a in n for n in _NETS)

def is_internal(s):
    """An address that is not public: loopback, private, link-local, or not an address at all. Used by the Cloudflare-only
    origin guard (server.py) on Fly-Client-IP (1.26.258; the socket peer is always the Fly proxy's private address) to never
    block a Fly internal request. Reuses the same parser as the Cloudflare check, so IPv4-mapped IPv6 peers resolve correctly."""
    a = _addr(s)
    if a is None: return True
    return a.is_loopback or a.is_private or a.is_link_local

def _hops():
    try: return max(0, int(os.environ.get("POASCAN_TRUSTED_PROXY_HOPS", "0") or 0))
    except ValueError: return 0

TRUSTED_PROXY_HOPS = _hops()   # proxies in front of the server that append to X-Forwarded-For (0: believe none of it)

def of(headers, peer=None):
    """The client key for a request: CF-Connecting-IP when Fly-Client-IP is a Cloudflare edge and the header is a valid
    address, else Fly-Client-IP. Without Fly-Client-IP (local runs) the socket peer, since the left of X-Forwarded-For is
    whatever the client sent. With TRUSTED_PROXY_HOPS = n > 0 the entry n places from the right of X-Forwarded-For is used
    (each trusted proxy appends the address it saw), when it is a valid address."""
    fci = (headers.get("Fly-Client-IP") or "").strip()
    if fci:
        if is_cloudflare(fci):
            cf = (headers.get("CF-Connecting-IP") or "").strip()
            if _addr(cf): return str(_addr(cf))
        return fci
    if TRUSTED_PROXY_HOPS > 0:
        hops = [h.strip() for h in (headers.get("X-Forwarded-For") or "").split(",") if h.strip()]
        if len(hops) >= TRUSTED_PROXY_HOPS:
            a = _addr(hops[-TRUSTED_PROXY_HOPS])
            if a: return str(a)
    return peer

def proxied(headers):
    """Only the Fly header, Cloudflare aware: None without Fly-Client-IP (callers that skip local runs)."""
    return of(headers) if (headers.get("Fly-Client-IP") or "").strip() else None

def limiter_key(s):
    """The rate-limit bucket key for a client address (1.26.252): the /64 network for IPv6 and the full address for IPv4.
    One IPv6 allocation holds 2^64 addresses, so without the /64 a single /64 could rotate addresses to slip the per-IP
    limit; IPv4 keeps its exact address, as before. Not an address (local runs: a peer or a header value) is returned
    unchanged, so nothing that is not an IP is grouped by accident."""
    a = _addr(s)
    if a is None: return s
    if a.version == 6:
        return str(ipaddress.ip_network(f"{a}/64", strict=False).network_address) + "/64"
    return str(a)

def coarse_key(s):
    """A coarser subnet bucket for a client key or address (sec-abuse-hardening): the /64 network for IPv6 and the /24 for
    IPv4. Accepts either a raw address or a limiter_key() result (an already "<ip>/64" IPv6 key passes through unchanged).
    Used only by the rate limiter's secondary bucket, so one /64 or /24 that rotates addresses past the per-key limit still
    meets a shared ceiling. Anything that is not an address (local runs: a peer or a header value) is returned unchanged."""
    if isinstance(s, str) and s.endswith("/64") and _addr(s[:-3]):
        return s
    a = _addr(s)
    if a is None: return s
    if a.version == 6:
        return str(ipaddress.ip_network(f"{a}/64", strict=False).network_address) + "/64"
    return str(ipaddress.ip_network(f"{a}/24", strict=False).network_address) + "/24"

def abuse_hardening_on():
    """Pre-launch abuse hardening (sec-abuse-hardening). Off by default so every affected path is byte-identical; enable at
    runtime with `fly secrets set POASCAN_ABUSE_HARDENING=on`. Read per call (a dict read and a lowercase compare), like
    cf_only_on() in server.py, so the restart that a secret change triggers picks it up with no code change."""
    return (os.environ.get("POASCAN_ABUSE_HARDENING") or "").strip().lower() in ("1", "true", "on", "yes")
