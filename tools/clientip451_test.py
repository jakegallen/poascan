"""1.26.451: without Fly-Client-IP the client key is the socket peer; X-Forwarded-For is believed only a configured number
of trusted proxy hops from the right (POASCAN_TRUSTED_PROXY_HOPS, default 0). The Fly and Cloudflare path is unchanged."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
for k in [k for k in os.environ if k.startswith("POASCAN_") or k == "POA_BASE"]: os.environ.pop(k)
from poascan import clientip as CIP

fails = []
def ok(c, m):
    print(("ok   " if c else "FAIL ") + m)
    if not c: fails.append(m)

PEER = "10.1.2.3"; CF4 = "104.16.0.9"; FLY = "198.51.100.7"
ok(CIP.TRUSTED_PROXY_HOPS == 0, "default: no trusted proxy hops")
ok(CIP.of({"X-Forwarded-For": "203.0.113.9"}, PEER) == PEER, "a client sent X-Forwarded-For is ignored: the socket peer")
ok(CIP.of({"X-Forwarded-For": "203.0.113.9, 192.0.2.4"}, PEER) == PEER, "a longer sent chain is ignored too")
ok(CIP.of({}, PEER) == PEER and CIP.of({}) is None, "no headers: the socket peer (None without one)")
ok(CIP.of({"Fly-Client-IP": FLY, "X-Forwarded-For": "203.0.113.9"}, PEER) == FLY, "Fly-Client-IP wins over X-Forwarded-For and the peer")
ok(CIP.of({"Fly-Client-IP": CF4, "CF-Connecting-IP": "192.0.2.50", "X-Forwarded-For": "203.0.113.9"}, PEER) == "192.0.2.50",
   "Cloudflare edge: CF-Connecting-IP, as before")
ok(CIP.of({"Fly-Client-IP": FLY, "CF-Connecting-IP": "192.0.2.50"}, PEER) == FLY, "direct to Fly: a sent CF-Connecting-IP is ignored")

CIP.TRUSTED_PROXY_HOPS = 1
ok(CIP.of({"X-Forwarded-For": "6.6.6.6, 203.0.113.9"}, PEER) == "203.0.113.9", "one trusted hop: the rightmost entry, not the client chosen left one")
ok(CIP.of({"X-Forwarded-For": "203.0.113.9"}, PEER) == "203.0.113.9", "one trusted hop, one entry")
ok(CIP.of({"X-Forwarded-For": "6.6.6.6, not-an-ip"}, PEER) == PEER, "a bad entry at the trusted position: the socket peer")
ok(CIP.of({}, PEER) == PEER, "one trusted hop, no header: the socket peer")
CIP.TRUSTED_PROXY_HOPS = 2
ok(CIP.of({"X-Forwarded-For": "6.6.6.6, 203.0.113.9, 10.0.0.2"}, PEER) == "203.0.113.9", "two trusted hops: second from the right")
ok(CIP.of({"X-Forwarded-For": "203.0.113.9"}, PEER) == PEER, "chain shorter than the trusted hops: the socket peer")
ok(CIP.of({"X-Forwarded-For": "6.6.6.6, 2001:db8::1, 10.0.0.2"}, PEER) == "2001:db8::1", "IPv6 entries work")
ok(CIP.of({"Fly-Client-IP": FLY, "X-Forwarded-For": "6.6.6.6, 203.0.113.9, 10.0.0.2"}, PEER) == FLY, "Fly-Client-IP still wins with hops set")
CIP.TRUSTED_PROXY_HOPS = 0

for v, want in (("", 0), ("2", 2), ("-3", 0), ("x", 0)):
    os.environ["POASCAN_TRUSTED_PROXY_HOPS"] = v
    ok(CIP._hops() == want, f"POASCAN_TRUSTED_PROXY_HOPS={v!r} reads as {want}")
os.environ.pop("POASCAN_TRUSTED_PROXY_HOPS")

ok(CIP.proxied({"X-Forwarded-For": "203.0.113.9"}) is None, "rate limit key (proxied): still None without Fly-Client-IP")
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "poascan", "server.py"), encoding="utf-8").read()
ok("CIP.of(self.headers, self.client_address[0])" in src, "the server passes the socket peer")

print("all ok" if not fails else f"FAIL: {fails}")
sys.exit(1 if fails else 0)
