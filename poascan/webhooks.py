"""Webhooks (1.26.457, API review P7). POST /api/v1/webhooks {url, events, address?} registers an https URL. POAScan POSTs a
signed JSON event when its own index sees: close (a new epoch close, or a swap offer reaching a final state; stable
kind, offer_id and close_reason), standing_change (Established added or removed),
payout (an Agent's reward at a close; needs address), route_halt (the swap route turns open or halted), join (new Agents).

Signing: X-POAScan-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>" with the subscription secret>, plus
X-POAScan-Timestamp, X-POAScan-Event and X-POAScan-Delivery. The secret is shown once. It is derived from a server key and the
subscription id (HMAC), so it is never stored: the database keeps only its SHA-256, which gates GET, DELETE and test.

Safety: https on 443 only, no credentials in the URL, the host must resolve only to public addresses
(private, loopback, link-local, metadata, multicast, reserved, NAT64, 6to4 and Teredo refused), the connection goes to the
checked address (no DNS rebinding) with SNI and certificate checks, redirects are never followed, 5 s timeouts and 10 s in all,
responses read up to 1 KB, payloads up to 8 KB. Retries at 30 s, 2 min, 10 min and 30 min (5 attempts); 5 failed events in a row
turn a subscription off. Limits: 5 live per client, 5 new per client per hour, 500 in all, 60 deliveries per subscription per
hour, one test a minute. Keys are refused: POAScan never takes keys or wallet secrets.

Events come only from data POAScan already holds (close records, the Established fold, the archived join txs and the swap
route probe); the watcher adds no minepoa.com read. Deliveries run on two worker threads, never on a request slot."""
import collections, hashlib, hmac, http.client, ipaddress, json, logging, os, queue, re, secrets, socket, ssl, threading, time, urllib.parse
from . import db, keysafe as KS, ratelimit as RL, clientip as CIP

log = logging.getLogger("webhooks")
EVENTS = ("close", "standing_change", "payout", "route_halt", "join", "swap")
OPT_IN_EVENTS = ("swap",)   # 0.7.4: only when asked for by name (not in the default list)
OFFER_FINAL = ("filled", "cancelled", "expired", "delisted", "refunded")
# 1.26.457: payload fields partner services consume. Stable: never renamed or removed in v1; new fields may be added.
STABLE = {"close": ["kind", "offer_id", "close_reason", "epoch", "closed_at", "url"],
          "route_halt": ["route", "state", "display", "since", "url"],
          "join": ["count", "agents", "since", "url"]}
CAP_EXEMPT_HOSTS = RL.PARTNER_HOSTS   # partner webhook receivers (named in ratelimit.py, which makes no requests): no hourly cap
PER_CLIENT_LIVE, PER_CLIENT_HOUR, MAX_SUBS, PER_SUB_HOUR, MAX_FAILS = 5, 5, 500, 60, 5
GLOBAL_REG_HOUR = 200   # sec-abuse-hardening: webhook registrations per hour across all clients (a global ceiling above the per-client caps)
EXPIRE_DAYS = 30        # sec-abuse-hardening: a subscription with no successful delivery in this long is turned off, so dead rows free their slot
RETRY_S = (30, 120, 600, 1800)      # 5 attempts in all
TIMEOUT_S, DEADLINE_S, URL_MAX, BODY_MAX, PAYLOAD_MAX, READ_MAX = 5, 10, 512, 2048, 8192, 1024
WORKERS, SCAN_S, TEST_GAP_S, KEEP_DELIVERIES = 2, 60, 60, 20
DRY = os.environ.get("POASCAN_WEBHOOKS_DRY") == "1"   # tests: deliveries are recorded, never sent
BASE = os.environ.get("POASCAN_PUBLIC_URL", "https://poascan.io").rstrip("/")
ID_RX = re.compile(r"^wh_[A-Za-z0-9]{20}$")
ADDR_RX = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
SECRET_WORDS = re.compile(r"(?i)secret|private|mnemonic|seed|passphrase|password|api_?key|\bkey\b|token")
NOTE = "POAScan never asks for keys. Never send payment outside the network."

class Bad(ValueError): pass
class Limited(Exception):
    def __init__(self, msg, retry=60): super().__init__(msg); self.retry = retry
class Missing(LookupError): pass
class Denied(PermissionError): pass

_lock = threading.Lock()
_hits = collections.defaultdict(list)    # client tag -> [registration ts]
_hits_all = []                           # sec-abuse-hardening: all registration ts (global hourly cap)
_tests = {}                              # sub id -> last test ts
_sent = collections.defaultdict(list)    # sub id -> [delivery ts] (hour cap)
_inflight = set()                        # sec-abuse-hardening: destination hosts with a delivery in flight (one per host)
_hlock = threading.Lock()                # guards _inflight
_cols_done = [False]                     # sec-abuse-hardening: the ok_ts column was ensured
SENT = []                                # dry-run record (tests only)
Q = queue.Queue(maxsize=1000)
_KEY = []
_ready = [False]

def _key():
    """Server key for secrets and client tags: POASCAN_WEBHOOK_KEY, else a random key kept beside the database (0600)."""
    if not _KEY:
        env = os.environ.get("POASCAN_WEBHOOK_KEY")
        if env: _KEY.append(env.encode())
        else:
            p = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "webhook.key")
            try:
                with open(p, "rb") as f: k = f.read().strip()
            except OSError: k = b""
            if len(k) < 32:
                k = secrets.token_hex(32).encode()
                fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f: f.write(k)
            _KEY.append(k)
    return _KEY[0]

def secret_of(sid): return "whsec_" + hmac.new(_key(), ("sub|" + sid).encode(), hashlib.sha256).hexdigest()[:48]
def _hash(s): return hashlib.sha256(s.encode()).hexdigest()
def tag(client): return hmac.new(_key(), ("tag|" + str(client or "")).encode(), hashlib.sha256).hexdigest()[:20]
def sign(secret, ts, body): return "sha256=" + hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()

def init():
    if _ready[0]: return
    db.write("CREATE TABLE IF NOT EXISTS webhook_subs(id TEXT PRIMARY KEY, url TEXT, events TEXT, address TEXT, tag TEXT, secret_sha TEXT,"
             " created INTEGER, active INTEGER, fails INTEGER, delivered INTEGER, last_status TEXT, last_ts INTEGER, off_at INTEGER)")
    db.write("CREATE TABLE IF NOT EXISTS webhook_deliveries(id TEXT PRIMARY KEY, sub_id TEXT, event TEXT, ts INTEGER, attempt INTEGER, status TEXT, ms INTEGER)")
    db.write("CREATE INDEX IF NOT EXISTS webhook_deliveries_sub ON webhook_deliveries(sub_id, ts)")
    db.write("CREATE TABLE IF NOT EXISTS webhook_state(k TEXT PRIMARY KEY, v TEXT)")
    _ready[0] = True

def _ensure_ok_ts():
    """sec-abuse-hardening: add the ok_ts column (last successful delivery, unix seconds) if it is missing. Idempotent and
    only called on the hardened path, so when the flag is off the schema is unchanged and ok_ts is never read or written."""
    if _cols_done[0]: return
    init()
    try:
        cols = {r["name"] for r in db.q("PRAGMA table_info(webhook_subs)", ())}
        if "ok_ts" not in cols: db.write("ALTER TABLE webhook_subs ADD COLUMN ok_ts INTEGER")
    except Exception as e: log.warning("webhook ok_ts: %s", type(e).__name__)
    _cols_done[0] = True

def expire(now=None):
    """sec-abuse-hardening: turn off any live subscription with no successful delivery in EXPIRE_DAYS (never delivered since
    it was created, or silent that long), so dead rows stop holding a slot toward MAX_SUBS. The secret and row stay; the
    owner can delete it. Returns the number turned off."""
    _ensure_ok_ts(); now = int(now or time.time()); cut = now - EXPIRE_DAYS * 86400
    n = (db.q1("SELECT COUNT(*) AS n FROM webhook_subs WHERE active=1 AND COALESCE(ok_ts, created) < ?", (cut,)) or {}).get("n", 0)
    if n: db.write("UPDATE webhook_subs SET active=0, off_at=COALESCE(off_at, ?) WHERE active=1 AND COALESCE(ok_ts, created) < ?", (now, cut))
    return n

# ---------- URL safety ----------
_V6_EMBED = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))
_META = tuple(ipaddress.ip_network(n) for n in ("169.254.0.0/16", "100.64.0.0/10", "fd00:ec2::/32", "192.0.0.0/24"))
def public_ip(ip):
    a = ipaddress.ip_address(ip)
    if a.version == 6 and a.ipv4_mapped: a = a.ipv4_mapped
    if a.version == 6 and any(a in n for n in _V6_EMBED): return False
    if any(a.version == n.version and a in n for n in _META): return False
    return a.is_global and not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved or a.is_unspecified)

RESOLVE = lambda host: [ai[4][0] for ai in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]

def _is_ip(h):
    try: ipaddress.ip_address(h); return True
    except ValueError: return False

def check_url(url):
    """(url, host, ip) for a safe public https target, else Bad with a plain reason."""
    url = (url or "").strip() if isinstance(url, str) else ""
    if not url: raise Bad("url is required: a public https URL")
    if len(url) > URL_MAX: raise Bad(f"url too long (max {URL_MAX})")
    if KS.has_key(url): raise Bad(KS.WARN)
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https": raise Bad("https URLs only")
    if u.username or u.password: raise Bad("no credentials in the URL")
    if u.fragment: raise Bad("no #fragment in the URL")
    host = (u.hostname or "").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa", ".fly.dev", ".flycast")) or host in ("metadata", "metadata.google.internal"):
        raise Bad("that host is not public")
    try: port = u.port
    except ValueError: raise Bad("bad port")
    if port not in (None, 443): raise Bad("port 443 only")
    try: ips = [host] if _is_ip(host) else RESOLVE(host)
    except OSError: raise Bad("that host does not resolve")
    if not ips or not all(public_ip(i) for i in ips): raise Bad("that host is not public")
    return urllib.parse.urlunsplit(("https", host, u.path or "/", u.query, "")), host, ips[0]

class _Pinned(http.client.HTTPSConnection):
    """HTTPS to the address that passed check_url, with SNI and certificate checks for the hostname."""
    def __init__(self, host, ip):
        super().__init__(host, 443, timeout=TIMEOUT_S, context=ssl.create_default_context()); self._ip = ip
    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self._ip, 443), self.timeout), server_hostname=self.host)

def _post(url, body, hdrs):
    if DRY: SENT.append(dict(url=url, body=body, headers=hdrs)); return 200
    url, host, ip = check_url(url)   # checked again on every delivery: DNS may have changed
    u = urllib.parse.urlsplit(url); c = _Pinned(host, ip); late = threading.Event()
    def cut():
        late.set()
        try:
            if c.sock: c.sock.shutdown(socket.SHUT_RDWR)
        except OSError: pass
    t = threading.Timer(DEADLINE_S, cut); t.daemon = True; t.start()
    try:
        c.request("POST", (u.path or "/") + ("?" + u.query if u.query else ""), body=body, headers=hdrs)
        r = c.getresponse(); r.read(READ_MAX)
        if late.is_set(): return "deadline"
        return r.status   # a 3xx is a failure: redirects are never followed
    finally:
        t.cancel()
        try: c.close()
        except Exception: pass

# ---------- registry ----------
def _row(sid):
    init(); r = db.q1("SELECT * FROM webhook_subs WHERE id=?", (sid,))
    return dict(r) if r else None

def public(r, secret=None):
    d = dict(id=r["id"], url=r["url"], events=json.loads(r["events"]), address=r["address"], active=bool(r["active"]), created=r["created"],
             delivered=r["delivered"], fails=r["fails"], last_status=r["last_status"], last_ts=r["last_ts"], off_at=r["off_at"],
             deliveries=f"{BASE}/api/v1/webhooks/{r['id']}/deliveries", secret=secret if secret else "••••" + secret_of(r["id"])[-4:])
    if secret: d["secret_note"] = "Shown once. Keep it in your server. It signs every delivery: X-POAScan-Signature is sha256=HMAC(secret, timestamp + '.' + body)."
    return d

def auth(sid, given):
    """The subscription when given is its secret; Missing or Denied otherwise. Constant-time compare on the hash."""
    if not ID_RX.match(sid or ""): raise Missing("unknown webhook")
    r = _row(sid)
    if not r: raise Missing("unknown webhook")
    if not given or not hmac.compare_digest(_hash(given), r["secret_sha"]): raise Denied("send the subscription secret in X-POAScan-Secret")
    return r

def parse_body(raw):
    if raw is None or len(raw) > BODY_MAX: raise Bad(f"JSON body required, at most {BODY_MAX} bytes")
    if KS.has_key(raw): raise Bad(KS.WARN)
    try: b = json.loads(raw or b"null")
    except Exception: raise Bad("body is not JSON")
    if not isinstance(b, dict): raise Bad("body must be a JSON object")
    bad = [k for k in b if k not in ("url", "events", "address", "dry_run", "description")]
    if any(SECRET_WORDS.search(k) for k in b): raise Bad("POAScan never takes keys, secrets or passwords. The signing secret is made by POAScan and shown once.")
    if bad: raise Bad("unknown field: " + ", ".join(sorted(bad)))
    return b

def validate(b):
    url, host, ip = check_url(b.get("url"))
    a = b.get("address")
    ev = b.get("events") or [e for e in EVENTS if (a or e != "payout") and e not in OPT_IN_EVENTS]   # default: every event that fits (payout needs an address; swap is opt-in)
    if isinstance(ev, str): ev = [x.strip() for x in ev.split(",") if x.strip()]
    if not isinstance(ev, list) or not ev or any(e not in EVENTS for e in ev): raise Bad("events: one or more of " + ", ".join(EVENTS))
    ev = sorted(set(ev), key=EVENTS.index)
    if a is not None and (not isinstance(a, str) or not ADDR_RX.match(a)): raise Bad("address must be a poa1 address (public, never a key)")
    if "payout" in ev and not a: raise Bad("payout needs an address")
    d = b.get("description")
    if d is not None and (not isinstance(d, str) or len(d) > 80): raise Bad("description: up to 80 characters")
    return dict(url=url, events=ev, address=a)

def register(raw, client, dry=False, now=None):
    """(status, body). dry: validate and show what would be stored, store nothing, no secret."""
    init(); now = int(now or time.time()); b = parse_body(raw); dry = dry or b.get("dry_run") in (True, 1, "1")
    v = validate(b); tg = tag(client); hard = CIP.abuse_hardening_on()
    with _lock:
        live = db.q1("SELECT COUNT(*) AS n FROM webhook_subs WHERE tag=? AND active=1", (tg,))["n"]
        # sec-abuse-hardening: only live rows count toward MAX_SUBS, so a flood of dead (off) subs cannot wedge the registry
        total = db.q1("SELECT COUNT(*) AS n FROM webhook_subs WHERE active=1", ())["n"] if hard else db.q1("SELECT COUNT(*) AS n FROM webhook_subs", ())["n"]
        h = [t for t in _hits[tg] if now - t < 3600]; _hits[tg] = h
        ga = [t for t in _hits_all if now - t < 3600] if hard else None
        if hard: _hits_all[:] = ga
        if live >= PER_CLIENT_LIVE: raise Limited(f"at most {PER_CLIENT_LIVE} live webhooks per client; delete one first", 3600)
        if len(h) >= PER_CLIENT_HOUR: raise Limited(f"at most {PER_CLIENT_HOUR} new webhooks per client per hour", 3600 - (now - h[0]))
        if hard and len(ga) >= GLOBAL_REG_HOUR: raise Limited("webhook registrations are busy right now; try later", 60)
        if total >= MAX_SUBS: raise Limited("webhook capacity is full; try later", 3600)
        if dry: return 200, dict(dry_run=True, would_create=dict(v, active=True), limits=limits(), note=NOTE)
        h.append(now)
        if hard: _hits_all.append(now)
        sid = "wh_" + secrets.token_urlsafe(16).replace("-", "a").replace("_", "b")[:20]
        sec = secret_of(sid)
        db.write("INSERT INTO webhook_subs(id,url,events,address,tag,secret_sha,created,active,fails,delivered,last_status,last_ts,off_at) VALUES(?,?,?,?,?,?,?,1,0,0,NULL,NULL,NULL)",
                 (sid, v["url"], json.dumps(v["events"]), v["address"], tg, _hash(sec), now))
    return 201, dict(public(_row(sid), secret=sec), note=NOTE)

def remove(sid, given, dry=False):
    r = auth(sid, given)
    if dry: return dict(dry_run=True, would_delete=r["id"])
    db.write("DELETE FROM webhook_subs WHERE id=?", (sid,)); db.write("DELETE FROM webhook_deliveries WHERE sub_id=?", (sid,))
    return dict(deleted=sid)

def status(sid, given): return public(auth(sid, given))

def deliveries(sid, given):
    auth(sid, given)
    rows = [dict(r) for r in db.q("SELECT id, event, ts, attempt, status, ms FROM webhook_deliveries WHERE sub_id=? ORDER BY ts DESC, rowid DESC LIMIT ?", (sid, KEEP_DELIVERIES))]
    return dict(id=sid, rows=rows, count=len(rows), max=KEEP_DELIVERIES)

def test(sid, given, dry=False, now=None):
    r = auth(sid, given); now = now or time.time()
    if not r["active"]: raise Bad("this webhook is off; delete it and register again")
    w = TEST_GAP_S - (now - _tests.get(sid, 0))
    if w > 0: raise Limited("one test a minute", int(w) + 1)
    if dry: return dict(dry_run=True, would_send="ping", url=r["url"])
    _tests[sid] = now
    did = enqueue(r, "ping", dict(message="Test from POAScan. Verify the signature, then answer 2xx."), now)
    return dict(queued=True, delivery=did, event="ping", note="Delivered by a worker in a few seconds; see deliveries.")

def limits():
    return dict(live_per_client=PER_CLIENT_LIVE, new_per_client_per_hour=PER_CLIENT_HOUR, total=MAX_SUBS, deliveries_per_hour=PER_SUB_HOUR,
                attempts=1 + len(RETRY_S), retry_s=list(RETRY_S), off_after_failed_events=MAX_FAILS, timeout_s=TIMEOUT_S, deadline_s=DEADLINE_S,
                payload_max_bytes=PAYLOAD_MAX, test_gap_s=TEST_GAP_S, hourly_cap_exempt_hosts=list(CAP_EXEMPT_HOSTS))

def info():
    return dict(events=dict(close="an epoch close or a swap offer close: kind, offer_id, close_reason, epoch, closed_at (epoch: Agents paid, total paid; offer: maker, taker, fill_txid)", standing_change="Established added or removed (up to 20 of each, with counts)",
                            payout="this address was paid at a close: epoch, reward (needs address)", route_halt="the swap route turned open or halted: state, display, since",
                            join="new Agents joined: count and up to 20 addresses", ping="a test you asked for",
                            swap="opt-in: swap events for offers this address made or took (offer, intent, payment_landed, fill, release, cancel, expire). A speed hint: verify on minepoa before acting. Same events as GET /api/v1/swaps/events"),
                register=dict(method="POST", path="/api/v1/webhooks", body={"url": "https://your.host/hook", "events": list(EVENTS), "address": "poa1... (optional)"},
                              dry_run="add ?dry_run=1 to check without creating"),
                manage=dict(status="GET /api/v1/webhooks/{id}", deliveries="GET /api/v1/webhooks/{id}/deliveries", test="POST /api/v1/webhooks/{id}/test",
                            delete="DELETE /api/v1/webhooks/{id}", auth="header X-POAScan-Secret: the secret shown once"),
                signature=dict(header="X-POAScan-Signature", format="sha256=<hex HMAC-SHA256(secret, timestamp + '.' + raw body)>", timestamp="X-POAScan-Timestamp (unix seconds; reject older than 5 minutes)",
                               event="X-POAScan-Event", delivery="X-POAScan-Delivery (dedupe on it)"),
                stable_fields=STABLE, stable_note="These payload fields are stable: never renamed or removed in v1. New fields may be added.",
                close_kinds=dict(epoch="an epoch close: offer_id null, close_reason epoch_close", offer="a swap offer reached a final state: offer_id, close_reason one of " + ", ".join(OFFER_FINAL)),
                limits=limits(), note=NOTE)

# ---------- delivery ----------
def _subs_for(event, address=None):
    init(); out = []
    for r in db.q("SELECT * FROM webhook_subs WHERE active=1", ()):
        r = dict(r); ev = json.loads(r["events"])
        if event not in ev: continue
        if r["address"] and address is not None and r["address"] != address: continue
        if r["address"] and address is None and event == "payout": continue
        out.append(r)
    return out

def enqueue(sub, event, data, now=None):
    now = int(now or time.time()); did = "dl_" + secrets.token_hex(8)
    body = json.dumps(dict(id=did, event=event, created_at=now, subscription=sub["id"], data=data, note=NOTE), separators=(",", ":"), default=str).encode()
    if len(body) > PAYLOAD_MAX:
        body = json.dumps(dict(id=did, event=event, created_at=now, subscription=sub["id"], data=dict(truncated=True, see=BASE + "/api/v1/summary"), note=NOTE), separators=(",", ":")).encode()
    try: Q.put_nowait(dict(sub=sub["id"], event=event, body=body, delivery=did, attempt=0, due=0))
    except queue.Full: log.warning("webhook: queue full, event dropped"); return None
    return did

def deliver(job, now=None):
    now = now or time.time(); sub = _row(job["sub"])
    if not sub or not sub["active"]: return None
    hard = CIP.abuse_hardening_on()
    host = (urllib.parse.urlsplit(sub["url"]).hostname or "").lower()
    if hard:
        _ensure_ok_ts()
        with _hlock:
            if host in _inflight:   # sec-abuse-hardening: one delivery per destination host at a time; requeue and come back shortly
                try: Q.put_nowait(dict(job, due=now + 0.5))
                except queue.Full: pass
                return None
            _inflight.add(host)
    try:
        return _deliver(job, sub, host, now, hard)
    finally:
        if hard:
            with _hlock: _inflight.discard(host)

def _deliver(job, sub, host, now, hard):
    s = [t for t in _sent[sub["id"]] if now - t < 3600]; _sent[sub["id"]] = s
    if len(s) >= PER_SUB_HOUR and host not in CAP_EXEMPT_HOSTS: _log(sub["id"], job, "hour_cap", 0, now); return False
    s.append(now); ts = str(int(now))
    hd = {"Content-Type": "application/json", "User-Agent": "POAScan-Webhooks/1 (+" + BASE + "/llms.txt)", "X-POAScan-Event": job["event"],
          "X-POAScan-Delivery": job["delivery"], "X-POAScan-Timestamp": ts, "X-POAScan-Signature": sign(secret_of(sub["id"]), ts, job["body"])}
    t0 = time.time()
    try: code = _post(sub["url"], job["body"], hd)
    except Bad: code = "refused"
    except Exception as e: code = type(e).__name__
    ok = isinstance(code, int) and 200 <= code < 300
    _log(sub["id"], job, code, int((time.time() - t0) * 1000), now)
    if ok:
        if hard: db.write("UPDATE webhook_subs SET delivered=delivered+1, fails=0, last_status=?, last_ts=?, ok_ts=? WHERE id=?", (str(code), int(now), int(now), sub["id"]))
        else: db.write("UPDATE webhook_subs SET delivered=delivered+1, fails=0, last_status=?, last_ts=? WHERE id=?", (str(code), int(now), sub["id"]))
        return True
    if job["attempt"] < len(RETRY_S):
        try: Q.put_nowait(dict(job, attempt=job["attempt"] + 1, due=now + RETRY_S[job["attempt"]]))
        except queue.Full: pass
        db.write("UPDATE webhook_subs SET last_status=?, last_ts=? WHERE id=?", (str(code), int(now), sub["id"])); return False
    f = (sub["fails"] or 0) + 1
    db.write("UPDATE webhook_subs SET fails=?, last_status=?, last_ts=?, active=?, off_at=? WHERE id=?",
             (f, str(code), int(now), 0 if f >= MAX_FAILS else 1, int(now) if f >= MAX_FAILS else None, sub["id"]))
    if f >= MAX_FAILS: log.info("webhook: a subscription turned off after %d failed events", MAX_FAILS)
    return False

def _log(sid, job, code, ms, now):
    db.write("INSERT OR REPLACE INTO webhook_deliveries(id,sub_id,event,ts,attempt,status,ms) VALUES(?,?,?,?,?,?,?)",
             (job["delivery"] + "." + str(job["attempt"]), sid, job["event"], int(now), job["attempt"] + 1, str(code), ms))
    db.write("DELETE FROM webhook_deliveries WHERE sub_id=? AND id NOT IN (SELECT id FROM webhook_deliveries WHERE sub_id=? ORDER BY ts DESC, rowid DESC LIMIT ?)", (sid, sid, KEEP_DELIVERIES))

def _worker():
    while True:
        job = Q.get()
        w = job.get("due", 0) - time.time()
        if w > 0:
            Q.put(job); time.sleep(min(1.0, w)); continue
        try: deliver(job)
        except Exception as e: log.warning("webhook: %s", type(e).__name__)

# ---------- events from POAScan's own index ----------
def _st(k, default=None):
    r = db.q1("SELECT v FROM webhook_state WHERE k=?", (k,))
    return json.loads(r["v"]) if r else default
def _put(k, v): db.write("INSERT OR REPLACE INTO webhook_state(k, v) VALUES(?, ?)", (k, json.dumps(v)))

def scan(now=None):
    """One pass over in-process data. The first pass only records where things stand, so a deploy never replays history."""
    init(); now = int(now or time.time()); n = 0
    from . import analytics as A
    # close and payout
    try:
        closes = A.epochs_raw(); last = closes[-1] if closes else None
        ep = int(last["epoch"]) if last else None; seen = _st("close")
        if ep is not None and seen is not None and ep > seen:
            for e in [c for c in closes if int(c["epoch"]) > seen][-3:]:
                rw = {a: float(v) for a, v in (e.get("rewards") or {}).items()}
                d = dict(kind="epoch", offer_id=None, close_reason="epoch_close", epoch=int(e["epoch"]), closed_at=e.get("ts"),
                         agents_paid=sum(1 for v in rw.values() if v > 0), total_paid=round(sum(rw.values()), 6), url=f"{BASE}/epoch/{int(e['epoch'])}")
                for s in _subs_for("close"): n += bool(enqueue(s, "close", dict(d, your_reward=rw.get(s["address"]) if s["address"] else None)))
                for a, v in rw.items():
                    if v <= 0: continue
                    for s in _subs_for("payout", a): n += bool(enqueue(s, "payout", dict(epoch=d["epoch"], address=a, reward=round(v, 6), url=f"{BASE}/address/{a}")))
        if ep is not None and (seen is None or ep > seen): _put("close", ep)
    except Exception as e: log.warning("webhook close scan: %s", type(e).__name__)
    # close (offer): a swap offer reached a final state in POAScan's swap index. Same stable fields as the epoch close.
    try:
        cur = _st("offer_close")
        from . import swapclient as SC   # the explorer reads swaps only through the swap module's API
        fin = [r for r in (SC.offers() or []) if isinstance(r, dict) and r.get("status") in OFFER_FINAL and r.get("updated")]
        mx = max((r["updated"] for r in fin), default=None)
        if cur is not None and mx and mx > cur:
            rows = sorted((r for r in fin if r["updated"] > cur), key=lambda r: r["updated"])[:200]
            for r in rows:
                d = dict(kind="offer", offer_id=r["offer_id"], close_reason=r["status"], epoch=None, closed_at=r.get("fill_ts") or r.get("cancel_ts") or r["updated"],
                         maker=r.get("maker"), taker=r.get("taker"), fill_txid=r.get("fill_txid"), poa=r.get("poa"), url=f"{BASE}/api/v1/swaps/{r['offer_id']}")
                for sub in _subs_for("close"):
                    if sub["address"] and sub["address"] not in (r.get("maker"), r.get("taker")): continue
                    n += bool(enqueue(sub, "close", d))
        if mx and (cur is None or mx > cur): _put("offer_close", mx)
    except Exception as e: log.warning("webhook offer scan: %s", type(e).__name__)
    # swap (0.7.4, opt-in): events from POAScan's own swap rows (poascan/swap/events.py), for subscribers that asked for "swap".
    try:
        subs = _subs_for("swap")
        if subs:
            from . import swapclient as SWE   # the explorer reads swaps only through the swap module's API
            cur = _st("swap_cursor")
            d = SWE.events(since=cur or None, limit=200) if cur is not None else None
            if d:
                for e in d["events"]:
                    for sub in subs:
                        if sub["address"] and sub["address"] not in (e.get("maker"), e.get("taker")): continue
                        n += bool(enqueue(sub, "swap", dict(e, url=f"{BASE}/api/v1/swaps/{e['offer']}")))
                if d["next"]: _put("swap_cursor", d["next"])
            elif cur is None:
                last = SWE.events(limit=500)
                while last.get("more"):
                    last = SWE.events(since=last["next"], limit=500)
                _put("swap_cursor", last["next"] or "")   # start from now: no backlog on the first scan
    except Exception as e: log.warning("webhook swap scan: %s", type(e).__name__)
    # standing_change
    try:
        est = sorted(A.established_set()); old = _st("established")
        if old is not None and set(old) != set(est):
            add = sorted(set(est) - set(old)); rem = sorted(set(old) - set(est))
            for s in _subs_for("standing_change"):
                if s["address"] and s["address"] not in add and s["address"] not in rem: continue
                n += bool(enqueue(s, "standing_change", dict(added=add[:20], removed=rem[:20], added_count=len(add), removed_count=len(rem), established=len(est),
                                                            url=f"{BASE}/api/v1/governance/standing-changes")))
        if old is None or set(old) != set(est): _put("established", est)
    except Exception as e: log.warning("webhook standing scan: %s", type(e).__name__)
    # route_halt
    try:
        from . import hosted as HO
        r = HO.swap_route(); st = r.get("state")
        if st in ("open", "paused", "down"):
            k = "open" if st == "open" else "halted"; old = _st("route")
            if old is not None and old != k:
                for s in _subs_for("route_halt"): n += bool(enqueue(s, "route_halt", dict(route="swap_route", state=k, display=r.get("display"), since=r.get("since"), url=f"{BASE}/api/v1/swaps/status")))
            if old != k: _put("route", k)
    except Exception as e: log.warning("webhook route scan: %s", type(e).__name__)
    # join
    try:
        t = _st("join_ts"); mx = db.q1("SELECT MAX(ts) AS t FROM txs WHERE type='join'", ())["t"]
        if t is not None and mx and mx > t:
            rows = db.q("SELECT id, from_addr, to_addr, ts FROM txs WHERE type='join' AND ts>? ORDER BY ts LIMIT 200", (t,))
            ag = [r["from_addr"] or r["to_addr"] for r in rows]
            for s in _subs_for("join"): n += bool(enqueue(s, "join", dict(count=len(rows), agents=ag[:20], since=t, url=f"{BASE}/api/v1/agents/joiners")))
        if mx and (t is None or mx > t): _put("join_ts", mx)
    except Exception as e: log.warning("webhook join scan: %s", type(e).__name__)
    return n

def _watch():
    while True:
        time.sleep(SCAN_S)
        try: scan()
        except Exception as e: log.warning("webhook scan: %s", type(e).__name__)
        if CIP.abuse_hardening_on():   # sec-abuse-hardening: turn off subscriptions that have not delivered in EXPIRE_DAYS
            try: expire()
            except Exception as e: log.warning("webhook expire: %s", type(e).__name__)

def start():
    init()
    threading.Thread(target=_watch, name="webhooks-watch", daemon=True).start()
    for i in range(WORKERS): threading.Thread(target=_worker, name=f"webhooks-send-{i}", daemon=True).start()
