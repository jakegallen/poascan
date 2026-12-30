"""Clean shed (POASCAN_SHED_503, default off), both flag states.

The CONNECTION-LEVEL drop in server.py Server.process_request closes the socket with NO HTTP response when the total-thread
pool (GD.conns) is full, a slot cannot be had within CONN_WAIT, and the request is not a /healthz reserve (clients see a
bare reset). With the flag on that same refusal first writes a real HTTP/1.0 503 with Retry-After before closing, so clients
and the Cloudflare edge back off cleanly. Flag off: the silent close, byte-identical to main (zero HTTP bytes on the wire).
/healthz keeps its health_conns / loopback reserve in both modes (it is never dropped, so never gets a 503).

This is distinct from the EXISTING heavy-slot 503 (served through the handler, covered by healthslot_test); that path is
untouched. This test only covers the connection-level drop, where no handler runs.

Hermetic, no network: a FakeServer subclass (no socket bind) drives the real Server.process_request against fake GD
semaphores and a fake socket that records bytes. super().process_request (the thread spawn) is patched to a recorder so the
proceed path is observed without starting a handler thread.

Run: python3 tools/shed503_test.py
"""
import os, socketserver, sys, tempfile, threading

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
# env must be set before guard/server import
tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "sh.db")
os.environ["POASCAN_INDEXER"] = "0"
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ.pop("POASCAN_SHED_503", None)   # import with the flag UNSET: the default must be off

from poascan import guard as GD
import poascan.server as S

fails = []
def ok(c, m): print(("ok   " if c else "FAIL ") + m); c or fails.append(m)

class FakeSock:
    """Stand-in for the accepted socket: records writes, never touches the network."""
    def __init__(self): self.buf = b""; self.closed = False; self.timeout = "unset"; self.raise_on_send = False
    def settimeout(self, t): self.timeout = t
    def sendall(self, b):
        if self.raise_on_send: raise BrokenPipeError("broken pipe")
        self.buf += b

class Sem:
    """BoundedSemaphore stand-in with a fixed acquire result (ignores the timeout, so no real waiting)."""
    def __init__(self, result): self.result = result; self.calls = 0
    def acquire(self, timeout=None): self.calls += 1; return self.result
    def release(self): pass

class FakeServer(S.Server):
    def __init__(self):   # skip the real socket bind
        self.detached = set(); self._conn_slot = {}; self._conn_lock = threading.Lock()
        self.closed = []
    def shutdown_request(self, request):   # the drop-path close, recorded (no real socket)
        self.closed.append(request); request.closed = True

# Patch super().process_request (ThreadingMixIn, the thread spawn) to a recorder: the proceed path is observed without
# starting a handler thread or touching the fake socket. Restored at the end.
PROCEEDED = []
_orig_pr = socketserver.ThreadingMixIn.process_request
socketserver.ThreadingMixIn.process_request = lambda self, request, client_address: PROCEEDED.append(client_address)

# Save the live guard semaphores; swap in fakes per scenario; restore at the end.
_g = (GD.conns, GD.health_conns, GD.loopback_health)

def run(flag, conns, health, loop, client):
    S._SHED_503 = flag
    GD.conns, GD.health_conns, GD.loopback_health = Sem(conns), Sem(health), Sem(loop)
    PROCEEDED.clear()
    srv = FakeServer(); sock = FakeSock()
    srv.process_request(sock, client)
    return srv, sock

NONLOOP = ("203.0.113.7", 54321)
LOOP = ("127.0.0.1", 40000)

try:
    # ---------------- 1. default off at import ----------------
    ok(S._SHED_503 is False, "flag unset at import -> _SHED_503 is off")

    # ---------------- 2. pool full, flag off: the current silent close, zero HTTP bytes ----------------
    srv, sock = run(False, conns=False, health=False, loop=False, client=NONLOOP)
    ok(sock.buf == b"", "off: NO http bytes written (byte-identical silent close)")
    ok(sock.closed is True and srv.closed == [sock], "off: the socket was still closed")
    ok(PROCEEDED == [], "off: the handler never ran (connection-level drop)")

    # ---------------- 3. pool full, flag on: a well-formed 503 with Retry-After, then close ----------------
    srv, sock = run(True, conns=False, health=False, loop=False, client=NONLOOP)
    txt = sock.buf.decode("latin-1")
    ok(txt.startswith("HTTP/1.0 503 Service Unavailable\r\n"), "on: a 503 status line is written")
    ok("\r\nRetry-After: 1\r\n" in txt, "on: Retry-After: 1 header present")
    ok("\r\nConnection: close\r\n" in txt, "on: Connection: close header present")
    ok("\r\nCache-Control: no-store\r\n" in txt, "on: Cache-Control: no-store header present")
    head, _, body = txt.partition("\r\n\r\n")
    ok(body == '{"error":"server busy, retry shortly","code":"busy"}', "on: the busy body is sent")
    ok(("Content-Length: %d\r\n" % len(body)) in head + "\r\n", "on: Content-Length matches the body")
    ok(sock.timeout == 2, "on: a short send timeout guards against a slow reader")
    ok(sock.closed is True, "on: the socket is closed after the 503")
    ok(PROCEEDED == [], "on: the handler still never ran (shed is connection-level)")

    # ---------------- 4. robust: a broken pipe on the write still closes cleanly ----------------
    S._SHED_503 = True
    GD.conns, GD.health_conns, GD.loopback_health = Sem(False), Sem(False), Sem(False)
    srv = FakeServer(); sock = FakeSock(); sock.raise_on_send = True
    srv.process_request(sock, NONLOOP)
    ok(sock.buf == b"", "on + broken pipe: no bytes made it out")
    ok(sock.closed is True and srv.closed == [sock], "on + broken pipe: the socket is still closed (no raised exception)")

    # ---------------- 5. health_conns reserve bypasses the drop in BOTH modes (never a 503) ----------------
    for flag in (False, True):
        srv, sock = run(flag, conns=False, health=True, loop=False, client=NONLOOP)
        ok(PROCEEDED == [NONLOOP], "health reserve (flag=%s): request proceeds to the handler, not dropped" % flag)
        ok(sock.buf == b"" and sock.closed is False and srv.closed == [], "health reserve (flag=%s): no 503, no drop-close" % flag)
        ok(id(sock) in srv._conn_slot and srv._conn_slot[id(sock)][0] == "health", "health reserve (flag=%s): a health conn slot is recorded" % flag)

    # ---------------- 6. loopback reserve bypasses the drop in BOTH modes (never a 503) ----------------
    for flag in (False, True):
        srv, sock = run(flag, conns=False, health=False, loop=True, client=LOOP)
        ok(PROCEEDED == [LOOP], "loopback reserve (flag=%s): request proceeds, not dropped" % flag)
        ok(sock.buf == b"" and sock.closed is False, "loopback reserve (flag=%s): no 503, no drop-close" % flag)
        ok(id(sock) in srv._conn_slot and srv._conn_slot[id(sock)][0] == "loopback", "loopback reserve (flag=%s): a loopback conn slot is recorded" % flag)

    # ---------------- 7. a free conns slot proceeds normally (no shed, both modes) ----------------
    for flag in (False, True):
        srv, sock = run(flag, conns=True, health=False, loop=False, client=NONLOOP)
        ok(PROCEEDED == [NONLOOP] and sock.buf == b"" and sock.closed is False, "free slot (flag=%s): served normally, no 503" % flag)
        ok(id(sock) in srv._conn_slot and srv._conn_slot[id(sock)][0] == "conns", "free slot (flag=%s): a conns slot is recorded" % flag)
finally:
    GD.conns, GD.health_conns, GD.loopback_health = _g
    socketserver.ThreadingMixIn.process_request = _orig_pr

print(("\nFAILED: " + "; ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
