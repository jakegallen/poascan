"""Minimal stdlib WebSocket hub for /ws.

One pump thread builds a snapshot from the local SQLite archive (never from upstream) every few seconds and
broadcasts it only when it changed, so N clients cost one DB read + N socket writes. Sockets are detached from
the HTTP handler thread after the handshake, so idle clients hold no thread.

Pre-launch abuse hardening (sec-abuse-hardening, flag POASCAN_ABUSE_HARDENING, off by default so every path below is
byte-identical when off): the per-client socket cap is keyed on the /64-collapsed client key so one IPv6 /64 cannot open
PER_IP sockets per address; MAX_CLIENTS sits below Fly's soft_limit so the hub never pushes the machine at its hard_limit;
sends are non-blocking against a per-socket outbound buffer (a slow reader past the cap is dropped, never stalls the feed);
client PINGs are answered at most once every CLIENT_PING_GAP_S and the reply is queued, never sent from the reader thread;
a client that goes idle past IDLE_S (no PONG to the 25 s server PING) is dropped."""
import base64, hashlib, json, logging, os, queue, selectors, struct, threading, time
from . import clientip as CIP

log = logging.getLogger("live")
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_CLIENTS = 2000
MAX_CLIENTS_HARDENED = 600   # sec-abuse-hardening: below Fly's soft_limit (800, fly.toml) so the hub stays clear of hard_limit=1000
PER_IP = 8          # sockets one client (poascan/clientip.py) may hold at once (SC-016); the count lives in memory only
PUMP_EVERY = 3.0
PING_EVERY = 25.0
HANDSHAKE_S = 4           # sec-abuse-hardening: deadline on the upgrade write and first frame (the same 4 s used when off)
IDLE_S = 70              # sec-abuse-hardening: drop a client that has sent nothing (not even a PONG to our 25 s PING) in this long
OUT_MAX = 1 << 20       # sec-abuse-hardening: per-socket outbound buffer cap (1 MiB); a slow reader past it is dropped
CLIENT_PING_GAP_S = 10  # sec-abuse-hardening: answer at most one client PING per this many seconds; the extra are ignored, never a sendall

def frame(payload, opcode=0x1):
    b = payload.encode() if isinstance(payload, str) else payload
    n = len(b)
    if n < 126: hdr = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536: hdr = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else: hdr = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    return hdr + b

class Hub:
    FIRST_WAIT = 60   # s a first reader waits for the one first snapshot build
    def __init__(self, snapshot_fn):
        self.snapshot_fn = snapshot_fn
        self.lock = threading.Lock()
        self.clients = {}            # sock -> bytearray (inbound buffer)
        self.pending = queue.Queue()  # sockets to register with the selector
        self.last_json = None; self.last_frame = None; self.last_at = 0
        self._first = threading.Lock()   # 1.26.330: single first snapshot build
        self._bg = False   # 1.26.275: one background refresh; readers keep last_json until it is replaced
        self.sel = selectors.DefaultSelector()
        self.sent = 0
        self.ip_of = {}; self.per_ip = {}   # sock -> client key, client key -> open sockets
        self.hard = CIP.abuse_hardening_on()   # sec-abuse-hardening: cached once at boot (a secret change restarts the machine)
        self.out = {}            # sock -> bytearray outbound buffer (hardened path only)
        self.last_rx = {}        # sock -> ts of the last frame received (hardened idle sweep)
        self.last_ping_in = {}   # sock -> ts we last answered a client PING (hardened rate limit)
        self._wpipe = None       # (read, write) wakeup pipe so a broadcast wakes the select loop (hardened path only)

    def _max_clients(self):
        return MAX_CLIENTS_HARDENED if self.hard else MAX_CLIENTS

    # ---- snapshot shared with the polling fallback ----
    def snapshot(self, max_age=PUMP_EVERY, wait=None):
        """The last good snapshot. When one exists, a reader returns it at once and one refresh runs in the background.
        The previous JSON stays until that refresh assigns the new one."""
        if self.last_json is None:
            # 1.26.330: one first build; on a cold boot every /ws and /api/summary reader used to build its own
            # 1.26.331: a reader that waited 60 s returns None instead of building its own copy. On 1.26.330 the first
            # build waited on heavy slots for over a minute, then every waiter fell through and built (py-spy: 99 threads).
            if not self._first.acquire(timeout=(self.FIRST_WAIT if wait is None else wait)): return self.last_json
            try:
                if self.last_json is None: self._refresh()
            finally:
                self._first.release()
            return self.last_json
        if time.time() - self.last_at > max_age:
            self._kick()
        return self.last_json

    def _kick(self):
        with self.lock:
            if self._bg: return
            self._bg = True
        def run():
            try: self._refresh()
            finally:
                with self.lock: self._bg = False
        threading.Thread(target=run, daemon=True, name="snap-refresh").start()

    def _refresh(self):
        data = self.snapshot_fn()
        js = json.dumps(dict(data, t="snap"), separators=(",", ":"), default=str)
        from . import keysafe as _KS
        js = _KS.redact(js)   # live pushes carry other people's memos: no key-shaped token goes out
        changed = js != self.last_json
        self.last_json = js; self.last_at = time.time()
        if changed: self.last_frame = frame(js)
        return changed

    # ---- handshake ----
    def accept(self, handler):
        h = handler.headers
        key = h.get("Sec-WebSocket-Key")
        if not key or "websocket" not in (h.get("Upgrade") or "").lower():
            handler.send(426, "upgrade required", "text/plain"); return
        if len(self.clients) >= self._max_clients():
            handler.send(503, "busy", "text/plain"); return
        ip = CIP.proxied(h)   # Fly-Client-IP, or CF-Connecting-IP from a Cloudflare edge; without it (local runs) only MAX_CLIENTS applies
        key_ip = (CIP.limiter_key(ip) if self.hard else ip) if ip else None   # sec-abuse-hardening: the /64 for IPv6 so one /64 cannot hold PER_IP per address
        if key_ip:
            with self.lock: n = self.per_ip.get(key_ip, 0)
            if n >= PER_IP:
                handler.send(429, "too many live connections from one client", "text/plain", {"Retry-After": "30"}); return
        acc = base64.b64encode(hashlib.sha1((key.strip() + GUID).encode()).digest()).decode()
        sock = handler.connection
        try:
            sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
            sock.settimeout(HANDSHAKE_S if self.hard else 4)
            self.snapshot()
            if self.last_frame: sock.sendall(self.last_frame)
        except OSError:
            return
        handler.close_connection = True
        handler.server.detached.add(sock)
        now = time.time()
        with self.lock:
            self.clients[sock] = bytearray()
            if self.hard:
                self.out[sock] = bytearray(); self.last_rx[sock] = now; self.last_ping_in[sock] = 0.0
            if key_ip: self.ip_of[sock] = key_ip; self.per_ip[key_ip] = self.per_ip.get(key_ip, 0) + 1
        if self.hard:
            try: sock.setblocking(False)   # non-blocking from here: the select loop owns every read and write
            except OSError: self.drop(sock); return
        self.pending.put(sock)
        if self.hard: self._wake()

    def drop(self, sock):
        with self.lock:
            if self.clients.pop(sock, None) is None: return
            self.out.pop(sock, None); self.last_rx.pop(sock, None); self.last_ping_in.pop(sock, None)
            ip = self.ip_of.pop(sock, None)
            if ip:
                n = self.per_ip.get(ip, 1) - 1
                if n > 0: self.per_ip[ip] = n
                else: self.per_ip.pop(ip, None)
        try: self.sel.unregister(sock)
        except Exception: pass
        try: sock.close()
        except Exception: pass

    def broadcast(self, data):
        if self.hard: return self._broadcast_buffered(data)
        with self.lock: socks = list(self.clients)
        for s in socks:
            try: s.sendall(data); self.sent += 1
            except OSError: self.drop(s)

    # ---- hardened send path ----
    def _wake(self):
        try:
            if self._wpipe: os.write(self._wpipe[1], b"\x00")
        except OSError: pass

    def _broadcast_buffered(self, data):
        """Append a frame to every client's outbound buffer, drop anyone over the cap, and wake the select loop to flush.
        The pump thread never blocks on a slow reader: it only grows (bounded) buffers the select loop drains."""
        over = []
        with self.lock:
            for s, buf in self.out.items():
                buf += data
                if len(buf) > OUT_MAX: over.append(s)
                else: self.sent += 1
        for s in over: self.drop(s)
        self._wake()

    def _queue(self, s, data):
        over = False
        with self.lock:
            buf = self.out.get(s)
            if buf is None: return
            buf += data
            over = len(buf) > OUT_MAX
        if over: self.drop(s)
        else: self._wake()

    def _flush(self, s):
        try:
            with self.lock:
                buf = self.out.get(s)
                if buf is None: return
                while buf:
                    n = s.send(buf)
                    if n <= 0: break
                    del buf[:n]
        except BlockingIOError: return
        except OSError: self.drop(s)

    def _sweep_idle(self, now):
        stale = []
        with self.lock:
            for s, t in self.last_rx.items():
                if now - t > IDLE_S: stale.append(s)
        for s in stale: self.drop(s)

    # ---- threads ----
    def _pump(self):
        last_ping = time.time()
        while True:
            time.sleep(PUMP_EVERY)
            try:
                if self.clients and self._refresh(): self.broadcast(self.last_frame)
                now = time.time()
                if now - last_ping > PING_EVERY:
                    last_ping = now
                    if self.clients: self.broadcast(frame(b"", 0x9))
                if self.hard: self._sweep_idle(now)
            except Exception as e:
                log.warning("pump: %s", e)

    def _reader(self):
        if self.hard: return self._reader_hardened()
        while True:
            try:
                while True: self.sel.register(self.pending.get_nowait(), selectors.EVENT_READ)
            except queue.Empty: pass
            except Exception: pass
            if not self.sel.get_map():
                time.sleep(0.25); continue
            for k, _ in self.sel.select(timeout=0.5):
                s = k.fileobj
                try: data = s.recv(4096)
                except BlockingIOError: continue
                except OSError: data = b""
                if not data: self.drop(s); continue
                buf = self.clients.get(s)
                if buf is None: continue
                buf += data
                if len(buf) > 65536: self.drop(s); continue
                self._parse(s, buf)

    def _reader_hardened(self):
        rpipe = self._wpipe[0]
        self.sel.register(rpipe, selectors.EVENT_READ, data="wake")
        while True:
            try:
                while True: self.sel.register(self.pending.get_nowait(), selectors.EVENT_READ, data="sock")
            except queue.Empty: pass
            except Exception: pass
            # reconcile write interest: a socket with pending outbound bytes also waits for EVENT_WRITE
            for k in list(self.sel.get_map().values()):
                if k.data != "sock": continue
                s = k.fileobj
                with self.lock: pend = bool(self.out.get(s))
                want = selectors.EVENT_READ | (selectors.EVENT_WRITE if pend else 0)
                if want != k.events:
                    try: self.sel.modify(s, want, data="sock")
                    except Exception: self.drop(s)
            for k, ev in self.sel.select(timeout=0.5):
                if k.data == "wake":
                    try: os.read(rpipe, 65536)
                    except OSError: pass
                    continue
                s = k.fileobj
                if ev & selectors.EVENT_WRITE: self._flush(s)
                if ev & selectors.EVENT_READ: self._on_read(s)

    def _on_read(self, s):
        try: data = s.recv(4096)
        except BlockingIOError: return
        except OSError: data = b""
        if not data: self.drop(s); return
        with self.lock:
            self.last_rx[s] = time.time()
            buf = self.clients.get(s)
        if buf is None: return
        buf += data
        if len(buf) > 65536: self.drop(s); return
        self._parse(s, buf)

    def _parse(self, s, buf):
        while len(buf) >= 2:
            b0, b1 = buf[0], buf[1]; op = b0 & 0x0F; masked = b1 & 0x80; n = b1 & 0x7F; i = 2
            if n == 126:
                if len(buf) < 4: return
                n = struct.unpack("!H", bytes(buf[2:4]))[0]; i = 4
            elif n == 127:
                if len(buf) < 10: return
                n = struct.unpack("!Q", bytes(buf[2:10]))[0]; i = 10
            mk = b""
            if masked:
                if len(buf) < i + 4: return
                mk = bytes(buf[i:i + 4]); i += 4
            if len(buf) < i + n: return
            payload = bytes(buf[i:i + n]); del buf[:i + n]
            if masked: payload = bytes(c ^ mk[j % 4] for j, c in enumerate(payload))
            if op == 0x8: self.drop(s); return
            if op == 0x9:
                if self.hard:
                    now = time.time(); pong = False
                    with self.lock:
                        if now - self.last_ping_in.get(s, 0.0) >= CLIENT_PING_GAP_S:
                            self.last_ping_in[s] = now; pong = True
                    if pong: self._queue(s, frame(payload, 0xA))   # queued for the writer; a flood of PINGs is otherwise ignored
                else:
                    try: s.sendall(frame(payload, 0xA))
                    except OSError: self.drop(s); return
            # text frames from clients are ignored (read-only feed)

    def start(self):
        if self.hard and self._wpipe is None:
            self._wpipe = os.pipe()
            for fd in self._wpipe:
                os.set_blocking(fd, False)
        threading.Thread(target=self._pump, daemon=True, name="ws-pump").start()
        threading.Thread(target=self._reader, daemon=True, name="ws-reader").start()

    def stats(self):
        return dict(clients=len(self.clients), frames_sent=self.sent)
