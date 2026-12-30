"""sec-abuse-hardening: the /ws hub (poascan/live.py). Flag on: the per-client socket cap is keyed on the /64-collapsed
client key, MAX_CLIENTS sits below Fly's soft_limit, broadcast buffers (never sendall from the pump) and drops a client past
the outbound cap, a client PING is answered at most once per CLIENT_PING_GAP_S with a queued PONG (never a reader sendall),
and an idle client is swept. Flag off: the classic blocking path, unchanged. Fake sockets, no real server."""
import os, sys, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")] + ["POA_BASE"]: os.environ.pop(k, None)
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import live as L

class FakeSock:
    _fd = 100
    def __init__(self):
        FakeSock._fd += 1; self._f = FakeSock._fd
        self.sendall_log = []; self.sent_log = []; self.closed = False; self.block = True; self.timeout = None
    def fileno(self): return self._f
    def sendall(self, b): self.sendall_log.append(bytes(b))
    def send(self, b): self.sent_log.append(bytes(b)); return len(b)
    def setblocking(self, b): self.block = b
    def settimeout(self, t): self.timeout = t
    def close(self): self.closed = True
    def recv(self, n): return b""

class FakeServer:
    def __init__(self): self.detached = set()

class FakeHandler:
    def __init__(self, headers, server):
        self.headers = headers; self.server = server; self.connection = FakeSock(); self.close_connection = False; self.codes = []
    def send(self, code, *a, **k): self.codes.append(code)

def accept(hub, ip):
    h = {"Sec-WebSocket-Key": "abcdefabcdefabcd", "Upgrade": "websocket", "Fly-Client-IP": ip}
    hd = FakeHandler(h, hub.srv); hub.accept(hd); return hd

def new_hub():
    hub = L.Hub(lambda: {"height": 1}); hub.srv = FakeServer(); return hub

def client_frame(op, payload):
    mk = b"\x01\x02\x03\x04"; mp = bytes(c ^ mk[i % 4] for i, c in enumerate(payload))
    return bytes([0x80 | op, 0x80 | len(payload)]) + mk + mp

# ---------------- flag ON ----------------
os.environ["POASCAN_ABUSE_HARDENING"] = "on"
hub = new_hub()
check("fix1: hardened MAX_CLIENTS is below Fly's soft_limit (800)", L.MAX_CLIENTS_HARDENED < 800 and hub._max_clients() == L.MAX_CLIENTS_HARDENED)
res = [accept(hub, "2001:db8:1:2::%x" % i).codes for i in range(1, 10)]   # nine addresses, all in one /64
accepted = sum(1 for c in res if c == [])
check("fix1: one /64 may hold only PER_IP sockets (keyed on the /64-collapsed key)", accepted == L.PER_IP and res[-1] == [429])

# broadcast buffers instead of sending from the pump thread
hubb = new_hub(); hd = accept(hubb, "203.0.113.5"); sock = hd.connection; before = len(sock.sendall_log)
hubb.broadcast(b"hello")
check("fix2: broadcast buffers the frame (no sendall from the pump)", bytes(hubb.out[sock]) == b"hello" and len(sock.sendall_log) == before)

# a client past the outbound cap is dropped
hubc = new_hub(); hd = accept(hubc, "203.0.113.6"); sock = hd.connection
old = L.OUT_MAX; L.OUT_MAX = 8
try: hubc.broadcast(b"x" * 64)
finally: L.OUT_MAX = old
check("fix2: a client whose outbound buffer exceeds the cap is dropped", sock not in hubc.clients and sock.closed)

# client PING: answered once per gap with a QUEUED pong, never a reader sendall; extra pings ignored
hubp = new_hub(); hd = accept(hubp, "203.0.113.7"); sock = hd.connection; sendall_before = len(sock.sendall_log)
hubp._parse(sock, bytearray(client_frame(0x9, b"pp")))
check("fix2: the first client PING queues a PONG (never a reader sendall)",
      bytes(hubp.out[sock]) == L.frame(b"pp", 0xA) and len(sock.sendall_log) == sendall_before)
queued = len(hubp.out[sock])
hubp._parse(sock, bytearray(client_frame(0x9, b"pp")))
check("fix2: a second PING within CLIENT_PING_GAP_S is ignored (rate-limited)", len(hubp.out[sock]) == queued)

# idle sweep
hubi = new_hub(); hd = accept(hubi, "203.0.113.8"); sock = hd.connection
hubi.last_rx[sock] = time.time() - (L.IDLE_S + 5)
hubi._sweep_idle(time.time())
check("fix1: an idle client past IDLE_S is swept", sock not in hubi.clients and sock.closed)

# ---------------- flag OFF (byte-identical classic path) ----------------
os.environ.pop("POASCAN_ABUSE_HARDENING", None)
hoff = new_hub()
check("flag off: MAX_CLIENTS is the original 2000", hoff._max_clients() == L.MAX_CLIENTS == 2000)
res2 = [accept(hoff, "2001:db8:1:2::%x" % i).codes for i in range(1, 10)]   # same nine addresses in one /64
check("flag off: distinct addresses in a /64 each get their own cap (the gap the flag closes)", all(c == [] for c in res2))
hd = accept(hoff, "203.0.113.20"); sock = hd.connection; before = len(sock.sendall_log)
hoff.broadcast(b"z")
check("flag off: broadcast calls sendall directly (blocking path)", sock.sendall_log[-1] == b"z" and len(sock.sendall_log) == before + 1)
check("flag off: no outbound-buffer bookkeeping is created", sock not in hoff.out and sock not in hoff.last_rx)

print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
