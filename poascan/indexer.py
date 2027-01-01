"""Polite poller for public minepoa.com endpoints. Read-only GETs only; never uses keys."""
import collections, hashlib, json, os, random, re, shutil, tempfile, threading, time, urllib.request, urllib.error, glob, logging, zlib
from . import db, strain as _ST, segments as _SG, fastindex as _FX, nodewarm as _NW, upstream as _UP, dormant as _DM
from . import ws42 as _WS42

BASE = os.environ.get("POA_BASE", "https://minepoa.com")
UA = "POAScan-indexer/1.0 (+https://poascan.io; read-only)"
log = logging.getLogger("indexer")

def _env_num(name, default, lo=None, hi=None, cast=float):
    """Numeric env knob with a clamp; a bad value falls back to the default."""
    try: v = cast(os.environ.get(name, "") or default)
    except ValueError: v = cast(default)
    if lo is not None: v = max(lo, v)
    if hi is not None: v = min(hi, v)
    return v
_ei = lambda n, d, lo=None, hi=None: _env_num(n, d, lo, hi, int)

# ---- polling cadence (env-tunable; floors keep a bad value from hammering minepoa.com) ----
# Healthy cadence, and the slower one used while upstream is degraded: any 429, 5xx or timeout (or 3 401s in a row on one) on the shared feed
# endpoints in the last DEGRADED_FOR_S seconds. Back to healthy once that window passes clean.
LIVE_S = _ei("POASCAN_LIVE_S", 60, 30)                         # /api/explorer/txs, healthy
LIVE_DEGRADED_S = _ei("POASCAN_LIVE_DEGRADED_S", 120, 30)      # /api/explorer/txs, degraded (never faster than 30 s)
STATUS_S = _ei("POASCAN_STATUS_S", 60, 60)                     # /api/status, one shared read for every feature
STATUS_DEGRADED_S = _ei("POASCAN_STATUS_DEGRADED_S", 120, 60)
NETWORKS_S = _ei("POASCAN_NETWORKS_S", 120, 60)                # /api/networks (height, checkpoint)
TXLIST_S = _ei("POASCAN_TXLIST_S", 60, 60)                   # the tx list: /api/explorer/txs, /api/txs while it fails (60 s since 1.26.149, was 120)
TXLIST_IDLE_S = _ei("POASCAN_TXLIST_IDLE_S", 300, 120)        # /api/txs while a read brought no new rows (304 or same ids); back to TXLIST_S on new rows
INVALID_REFRESH_S = _ei("POASCAN_INVALID_REFRESH_S", 1800, 600)  # 1.26.107: one conditional /api/txs read this often while the explorer path is healthy, to refresh refused txs
SWAPS_S = _ei("POASCAN_SWAPS_S", 60, 30, 120)                  # /api/swaps (swap mirrors read our cached copy, never minepoa.com)
FORUM_S = _ei("POASCAN_FORUM_S", 3600, 900)                    # communities plus one posts list per community
META_S = _ei("POASCAN_META_S", 300, 120)                       # anchors, notices, ballots
DEGRADED_FOR_S = _ei("POASCAN_DEGRADED_FOR_S", 900, 60)
LIVE_LIMIT = _ei("POASCAN_LIVE_LIMIT", 200, 20, 500)           # rows per /api/explorer/txs page
LIVE_MAX_PAGES = _ei("POASCAN_LIVE_MAX_PAGES", 3, 1, 10)       # gap fill after a pause: older pages until a seen txid
BACKOFF_BASE_S = _ei("POASCAN_BACKOFF_BASE_S", 30, 5)          # first retry delay; doubles per failure
BACKOFF_MAX_S = _ei("POASCAN_BACKOFF_MAX_S", 900, 60)
RETRY_AFTER_MAX_S = 6 * 3600                                   # a Retry-After beyond this is treated as this
FEED_EPS = ("/api/explorer/txs", "/api/status", "/api/networks", "/api/swaps")
# Hard allowlist: the indexer can only ever call these read-only paths.
ALLOWED = re.compile(r"^/(chain/[a-z0-9][a-z0-9\-]{0,63}/api/tx/[0-9a-f]{64}|api/(status|networks|txs|explorer/txs|explorer/grading|explorer/tx/[0-9a-f]{64}|tx/[0-9a-f]{64}|explorer/address/poa1[1-9A-HJ-NP-Za-km-z]+|assignments/poa1[1-9A-HJ-NP-Za-km-z]+|"
                     r"epochs(?:/[0-9]+)?|agents|anchors|params|release|notices|ballots|chains|links|swap-v2-intents/[0-9a-f]{64}|swaps|swaps/[0-9a-f]{64}|swaps/maker/poa1[1-9A-HJ-NP-Za-km-z]+|account/poa1[1-9A-HJ-NP-Za-km-z]+|join-pow|network-facts|established/poa1[1-9A-HJ-NP-Za-km-z]+|established|close-report|settled|expiry-schedule)|lableak/api/(communities|posts|posts/\d+))(\?[\w=&.\-]*)?$")

class Busy(Exception):
    def __init__(self, msg, retry=None):
        super().__init__(msg); self.retry = retry
class Missing(Busy):
    """The node does not know this id (HTTP 404, or a detail answer without an id). Never an endpoint failure."""
class Limited(Busy):
    """An on-demand read was refused by the upstream budget (per client or global); retry is in seconds."""
class Shed(Busy):
    """health-fix 1026: minepoa shed one single-id read with a 503 and a Retry-After (its edge answers an id it does not
    hold with "origin busy", and the chain tx path answers "global capacity guard" when its cross-IP ceiling is full).
    Not an endpoint failure: the id is negative cached for at least the Retry-After; SHED_RUN sheds in a row with no
    good read in between do count as a failure (minepoa really busy)."""
class Notice(Busy):
    """minepoa answered with a notice in place of data (strain.py). Nothing from it is stored; callers keep their last real copy."""
class Retired(Busy):
    """minepoa answered 200 with a retirement marker ({"retired": true}, strain.py): the endpoint is gone for good, not a
    failure and not a stand-in. The caller shows a Retired state (never Down), stops counting it as degraded and backs off
    hard. A later valid read (a replacement) clears it."""
NOTICE_RETRY_S = _ei("POASCAN_NOTICE_RETRY_S", 300, 60)   # back-off floor after a notice response (polite to a strained endpoint)

NOT_MODIFIED = object()            # fetch(..., cond=True) result when the node answered 304 to our If-None-Match
MAX_BODY = 96 * 1024 * 1024        # decoded size cap (the close list, read as it arrives, has its own: EPOCHS_MAX_BODY)
_etags = {}                        # path -> ETag of the last 200, in memory only (a restart sends one plain GET)
_lastmod = {}                      # path -> Last-Modified of the last 200 (sent as If-Modified-Since), in memory only
_valid_host = {}                   # path -> the host those two validators came from: never sent to the other host (1.26.459)

def _decode(raw, enc):
    """gzip bodies are inflated with a size cap; anything other than gzip or identity is refused."""
    enc = (enc or "").strip().lower()
    if enc in ("", "identity"): return raw
    if enc != "gzip": raise Busy("unexpected content-encoding " + enc[:20])
    d = zlib.decompressobj(16 + zlib.MAX_WBITS); out = d.decompress(raw, MAX_BODY)
    if d.unconsumed_tail: raise Busy("response too large")
    return out

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None   # surface the 3xx as an HTTPError
_NOREDIR = urllib.request.build_opener(_NoRedirect)
MISSING_CODES = (404, 301, 302, 303, 307, 308)   # minepoa answers an unknown tx id with a 307 to its HTML app

GATE_WIRE_BYTES = 48_000   # 1.26.184: measured wire cost of a gated read (TLS, headers, body bytes already in flight when we close)

_WHOLE = object()
STREAM_CHUNK = 256 * 1024
EPOCHS_MAX_BODY = 512 * 1024 * 1024   # 1.26.229: the close list read as it arrives is never held whole, so MAX_BODY (96 MB) no
                                      # longer bounds memory for it; 63 MB on Oct 29 and ~6 MB more a close would hit 96 MB near E26
def _read_closes(r, enc, sink=None):
    """/api/epochs read as it arrives (1.26.229): inflate, decode and parse one close at a time, sharing unchanged pending
    rows (analytics._Sharer), so the 18 MB gzip body, its 63 MB inflated bytes and their 63 MB text are never all held at
    once. Returns (records, wire bytes, inflated bytes), or (_WHOLE, wire, inflated) when the body is not a UTF-8 JSON
    array (an error object, a notice, a load page): fetch then treats it exactly as before."""
    import codecs
    from . import analytics as _A
    enc = (enc or "").strip().lower()
    if enc not in ("", "identity", "gzip"): raise Busy("unexpected content-encoding " + enc[:20])
    z = zlib.decompressobj(16 + zlib.MAX_WBITS) if enc == "gzip" else None
    wires, raws, nwire, nraw = [], [], 0, 0
    def more():
        nonlocal nwire, nraw
        while True:
            w = r.read(STREAM_CHUNK)
            if not w:
                b = z.flush() if z else b""
                if b: nraw += len(b)
                return b, True
            nwire += len(w); wires.append(w) if mode[0] == "head" else None
            b = z.decompress(w, EPOCHS_MAX_BODY + 1 - nraw) if z else w
            if z and z.unconsumed_tail: raise Busy("response too large")
            nraw += len(b)
            if nraw > EPOCHS_MAX_BODY: raise Busy("response too large")
            if b: return b, False
    mode = ["head"]; head = b""; eof = False
    while len(head) < 4 and not eof:
        b, eof = more(); head += b
    if not head.startswith(b"[") or b"\x00" in head[:4]:   # not a plain UTF-8 array: read the rest and go the old way
        rest = []
        while not eof:
            b, eof = more(); rest.append(b)
        wire = b"".join(wires); return _WHOLE, wire, _decode(wire, enc) if z else wire
    mode[0] = "body"; wires.clear()
    ud = codecs.getincrementaldecoder("utf-8")("surrogatepass"); buf = ud.decode(head); pos = 1
    dec = json.JSONDecoder(); ws = _A._ws.match; sh = _A._Sharer(); out = [] if sink is None else None; sample = []; need = 0; state = "first"
    while True:
        while True:   # consume what the buffer holds
            pos = ws(buf, pos).end()
            if pos >= len(buf): break
            ch = buf[pos]
            if state in ("first", "elem") and not (state == "first" and ch == "]"):
                if len(buf) - pos < need and not eof: break
                try: v, end = dec.raw_decode(buf, pos)
                except json.JSONDecodeError:
                    if eof: raise
                    need = 2 * (len(buf) - pos) + STREAM_CHUNK; break
                if not eof and ws(buf, end).end() >= len(buf): need = 0; break   # its end must be followed by a visible , or ]
                v = sh.add(v)
                if sink is None: out.append(v)
                else:
                    if not sample and isinstance(v, dict) and "epoch" in v: sample.append({"epoch": v.get("epoch")})   # strain check only; the record itself is not kept
                    sink(v)
                pos = end; need = 0; state = "sep"
            elif ch == "," and state == "sep": pos += 1; state = "elem"
            elif ch == "]" and state in ("sep", "first"):
                pos = ws(buf, pos + 1).end()
                while pos >= len(buf) and not eof:
                    b, eof = more(); buf = buf[pos:] + ud.decode(b, final=eof); pos = 0; pos = ws(buf, 0).end()
                if pos < len(buf): raise json.JSONDecodeError("Extra data", buf, pos)
                return (out if sink is None else sample), nwire, nraw
            else: raise json.JSONDecodeError("Expecting ',' delimiter" if state == "sep" else "Expecting value", buf, pos)
        if eof: raise json.JSONDecodeError("Expecting value", buf, pos)
        b, eof = more(); buf = buf[pos:] + ud.decode(b, final=eof); pos = 0

def _parse(path, raw):
    """json.loads, except the close record list (1.26.227: ~63 MB of JSON, growing ~6 MB a close), which is parsed one
    close at a time with unchanged pending rows shared (analytics.parse_closes): same values, about a third of the memory."""
    if path != "/api/epochs": return json.loads(raw)
    from . import analytics as _A
    return _A.parse_closes(raw.decode(json.detect_encoding(raw), "surrogatepass"))

def _net_busy(msg, retry=None):
    """A Busy that is a failover case (1.26.459): timeout, network error, 5xx or 503 warming. A 429, a halt notice, a shed or a
    404 are answers from the host and never one."""
    b = Busy(msg, retry); b.net = True; return b

def fetch(path, timeout=60, endpoint=None, cond=False, soft=False, gate=None, epoch_sink=None, expect_sha256=None):
    """One minepoa read (1.26.459: failover). The same request goes to minepoa.com; when that fails as a timeout, network
    error, 5xx or 503 warming it is retried once on minepoa.org if that host names the same chain (upstream.py). Single-id
    reads (soft) and the close list never get a second host. Everything else is _fetch_one."""
    base = BASE
    if _DM.dormant_on():   # WS5: a dead endpoint is read once per probe window; every other caller takes its fallback now, no thread held
        ep = endpoint or path.split("?")[0]
        row = db.q1("SELECT last_ok, last_err, fails FROM fetch_log WHERE endpoint=?", (ep,))
        if row and _DM.is_dormant(row["fails"], row["last_ok"], time.time()):
            last_try = max((row["last_ok"] or 0), (row["last_err"] or 0))
            if not _DM.probe_due(last_try, time.time(), jitter=_dormant_jitter(ep)):
                raise Busy("dormant")
    def do(b):
        c = cond and _valid_host.get(path, b) == b   # a validator learned on one host is never sent to the other
        return _fetch_one(path, timeout, endpoint, c, soft, gate, epoch_sink, expect_sha256, b, base)
    return _UP.call(base, path, do, lambda e: bool(getattr(e, "net", False)), key=endpoint or path.split("?")[0], retry=not soft)

def _dormant_jitter(ep):
    """A small per-endpoint jitter (0 to 300 s) so separate dead endpoints do not line up on the same probe tick."""
    return sum(ep.encode()) % 300

def _fetch_one(path, timeout, endpoint, cond, soft, gate, epoch_sink, expect_sha256, base, primary):
    """GET base+path, return parsed JSON. Records health in fetch_log. Raises on failure.
    Always asks for gzip (SC-009). cond=True sends If-None-Match with the ETag of the last 200 for this exact path and
    returns NOT_MODIFIED on a 304, so the caller keeps what it stored. soft=True (single-id detail reads): redirects are
    not followed, and a 404 or a redirect (minepoa's answer for an unknown id) raises Missing without counting as an
    endpoint failure. gate (1.26.184): called with the response headers before the body is read; when it returns a truthy
    value the body is not read, the connection is closed, GATE_WIRE_BYTES is counted and NOT_MODIFIED is returned (used
    where the origin sends no ETag but says how old its copy is)."""
    if not ALLOWED.match(path):
        raise ValueError("path not allowlisted")
    from . import keysafe as _KS   # POAScan holds no PoA key and never sends one
    if _KS.has_key(path) or _KS.has_cred_param(path.partition("?")[2]):
        raise ValueError("refused: credential-shaped value in an outbound path")
    ep = endpoint or path.split("?")[0]
    hold = _hold[0] - time.time()
    if hold > 0: deny(ep, "pause_429"); raise Limited("minepoa.com asked us to wait (429)", int(hold) + 1)
    hd = {"User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "gzip"}
    if cond and _etags.get(path): hd["If-None-Match"] = _etags[path]
    if cond and _lastmod.get(path): hd["If-Modified-Since"] = _lastmod[path]
    req = urllib.request.Request(base + path, headers=hd)
    now = int(time.time()); t0 = time.time()
    try:
        with (_NOREDIR.open(req, timeout=timeout) if soft or base != primary else urllib.request.urlopen(req, timeout=timeout)) as r:
            if gate is not None and gate(r.headers):
                count_bytes(ep, GATE_WIRE_BYTES); _probe(ep, True, t0, "304"); count(ep, 304)
                _side_write("INSERT INTO fetch_log(endpoint,last_ok,fails,next_at,err) VALUES(?,?,0,0,NULL) "
                         "ON CONFLICT(endpoint) DO UPDATE SET last_ok=excluded.last_ok, fails=0, next_at=0, run401=0", (ep, now))
                _NW.clear(path)
                return NOT_MODIFIED   # leaving the with block closes the connection before the body is read
            et = r.headers.get("ETag"); lm = r.headers.get("Last-Modified")
            streamed = _read_closes(r, r.headers.get("Content-Encoding"), epoch_sink) if path == "/api/epochs" else None
            if streamed is None: wire = r.read(); raw = _decode(wire, r.headers.get("Content-Encoding"))
            elif streamed[0] is _WHOLE: wire, raw = streamed[1], streamed[2]
        if streamed is not None and streamed[0] is not _WHOLE:
            data, nwire, nraw = streamed; count_bytes(ep, nwire)
        else:
            count_bytes(ep, len(wire))
            if raw[:1] not in (b"{", b"["):
                _probe(ep, True, t0, "200"); count(ep, 200)
                raise Busy("non-JSON response (load page?)")
            if expect_sha256:
                import hashlib as _hl
                got = _hl.sha256(raw).hexdigest()
                if got != str(expect_sha256).lower():
                    _probe(ep, False, t0, "sha"); count(ep, "sha")
                    raise Busy("close body sha256 mismatch for %s" % path)
            data = _parse(path, raw); nraw = len(raw); raw = wire = None
        _UP.verify(base, primary, path, data)   # an answer from the alternate must name the stored chain, else it is refused before anything is recorded
        hit = _ST.detect(path, data, r.headers)   # strain notice guard: a stand-in is never stored, cached or shown as data
        if hit and hit.get("kind") == "retired":   # the endpoint answered that it is retired: not a failure, not a stand-in
            _probe(ep, True, t0, "retired"); count(ep, 200); _ST.clear(path)
            raise Retired("endpoint retired: " + ";".join(hit["signals"])[:120])
        if hit:
            _ST.record(path, hit, retry=NOTICE_RETRY_S); _probe(ep, False, t0, "notice"); count(ep, "notice")
            raise Notice("upstream notice instead of data: " + ";".join(hit["signals"])[:120], NOTICE_RETRY_S)
        _probe(ep, True, t0, "200"); count(ep, 200); _ST.clear(path); _NW.clear(path); _sheds.pop(ep, None)
        if cond:
            if et: _etags[path] = et
            else: _etags.pop(path, None)
            if lm: _lastmod[path] = lm
            else: _lastmod.pop(path, None)
            _valid_host[path] = base
        _side_write("INSERT INTO fetch_log(endpoint,last_ok,fails,next_at,bytes,err) VALUES(?,?,0,0,?,NULL) "
                 "ON CONFLICT(endpoint) DO UPDATE SET last_ok=excluded.last_ok, fails=0, next_at=0, bytes=excluded.bytes, run401=0",
                 (ep, now, nraw))
        return data
    except urllib.error.HTTPError as e:
        count(ep, e.code)
        if e.code == 304 and cond:
            _probe(ep, True, t0, "304")
            _side_write("INSERT INTO fetch_log(endpoint,last_ok,fails,next_at,err) VALUES(?,?,0,0,NULL) "
                     "ON CONFLICT(endpoint) DO UPDATE SET last_ok=excluded.last_ok, fails=0, next_at=0, run401=0", (ep, now))
            _NW.clear(path)
            return NOT_MODIFIED
        retry = retry_after(e.headers.get("Retry-After"))
        body = None
        try:
            body = json.loads(_decode(e.read() or b"{}", e.headers.get("Content-Encoding")) or b"{}")
            retry = max(retry or 0, float(body.get("retry_after_seconds") or 0)) or None
        except Exception:
            pass
        halt = False
        try:
            if isinstance(body, dict):
                hit = _ST.detect(path, body, e.headers)
                halt = _ST.is_halt(hit)
                if halt: retry = max(retry or 0, NOTICE_RETRY_S)   # 1.26.89: a halted lookup backs off at least the notice floor
                if _ST.strong(hit): _ST.record(path, hit, retry=retry)   # an error that names a notice: show its text; the read already failed
        except Exception:
            pass
        if soft and e.code in MISSING_CODES:
            _probe(ep, True, t0, str(e.code)); raise Missing("not found")
        msg = re.sub(r"\s*[\u2013\u2014]\s*", ", ", str((body or {}).get("error") or ""))[:120] if isinstance(body, dict) else ""   # no dashes in our copy
        if soft and e.code == 503 and not halt and retry and SHED_RX.search(msg):
            _probe(ep, False, t0, "503 shed")
            run = _shed_note(ep, path, msg, retry)
            if run < SHED_RUN: raise Shed("HTTP 503 shed: " + msg, retry)
        warm = _NW.parse(body if isinstance(body, dict) else {}, e.headers) if e.code == 503 and not halt else None
        if warm:
            _NW.record(path, warm, now, retry)
            _probe(ep, False, t0, "503 warming")
            _fail(ep, "HTTP 503 warming", retry)
            raise _net_busy("HTTP 503", retry)
        _probe(ep, False, t0, str(e.code))
        if e.code == 429: _hold[0] = max(_hold[0], time.time() + min(RETRY_AFTER_MAX_S, retry or BACKOFF_BASE_S))
        _fail(ep, f"HTTP {e.code}" + (" halted" if halt else ""), retry)
        if halt: raise Notice(f"HTTP {e.code} endpoint halted", retry)
        if e.code >= 500 and not (soft and e.code == 503 and retry and SHED_RX.search(msg)): raise _net_busy(f"HTTP {e.code}", retry)
        raise Busy(f"HTTP {e.code}", retry)
    except Busy as e:
        _fail(ep, str(e), e.retry); raise
    except Exception as e:
        count(ep, "err"); _probe(ep, False, t0, type(e).__name__); _fail(ep, type(e).__name__ + ": " + str(e)[:120], None)
        raise _net_busy(str(e))

def _side_write(sql, args=(), many=False):
    """Visitor request threads never wait on the SQLite write lock for telemetry or cache fills."""
    if getattr(CLIENT, "ip", None):
        try: db.try_write(sql, args, many)
        except Exception: pass
        return
    db.write(sql, args, many)

def _probe(ep, ok, t0, code):
    try: db.try_write("INSERT INTO probes VALUES(?,?,?,?,?)", (int(time.time()), uptime_name(ep), 1 if ok else 0, int((time.time() - t0) * 1000), code))
    except Exception: pass

# Status probes: only the two public pages, every 10 min, first 1 KB. The JSON endpoints we already
# poll (status, swaps, communities) count toward uptime from those regular fetches instead.
PROBES = ["/", "/go.md"]
DERIVED = ("/api/status", "/api/swaps", "/lableak/api/communities")
def uptime_name(ep): return "probe " + ep if ep in DERIVED else ep
def job_probe():
    if _hold[0] > time.time():
        for path in PROBES: deny(path + " (probe)", "pause_429")
        return
    for path in PROBES:
        t0 = time.time()
        try:
            req = urllib.request.Request(BASE + path, headers={"User-Agent": UA, "Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read(1024); _probe("probe " + path, 200 <= r.status < 400, t0, str(r.status)); count(path + " (probe)", r.status)
        except urllib.error.HTTPError as e:
            _probe("probe " + path, False, t0, str(e.code)); count(path + " (probe)", e.code)
            if e.code == 429:   # 1.26.334: a 429 on a probe sets the same host-wide hold as fetch() and stops this run
                _hold[0] = max(_hold[0], time.time() + min(RETRY_AFTER_MAX_S, retry_after(e.headers.get("Retry-After") if e.headers else None) or BACKOFF_BASE_S))
                break
        except Exception as e: _probe("probe " + path, False, t0, type(e).__name__); count(path + " (probe)", "err")
        time.sleep(0.5)
    db.write("DELETE FROM probes WHERE ts < ?", (int(time.time()) - 14 * 86400,))
    rollup_uptime()

def rollup_uptime(now=None):
    """Fold the last two UTC days of probe and fetch outcomes into one small row per day and endpoint; keep a year."""
    now = int(now or time.time()); d0 = (now // 86400 - 1) * 86400
    db.write("""INSERT OR REPLACE INTO uptime_daily(day, endpoint, n, ok, ms)
      SELECT (ts/86400)*86400, CASE WHEN endpoint IN (?,?,?) THEN 'probe ' || endpoint ELSE endpoint END, COUNT(*), SUM(ok), CAST(AVG(CASE WHEN ok=1 THEN ms END) AS INTEGER)
      FROM probes WHERE ts >= ? GROUP BY 1, 2""", DERIVED + (d0,))
    db.write("DELETE FROM uptime_daily WHERE day >= ? AND endpoint IN (?,?,?)", (d0,) + DERIVED)
    db.write("DELETE FROM uptime_daily WHERE day < ?", (now - 365 * 86400,))

# ---- health-fix 1026: shed single-id reads, the chain path's global ceiling, and one tx budget for everything ----
SHED_RX = re.compile(r"origin busy|capacity guard|ceiling|retry shortly", re.I)
GLOBAL_SHED_RX = re.compile(r"capacity guard|ceiling", re.I)   # the path is full for every caller, not just this id
SHED_RUN = _ei("POASCAN_SHED_RUN", 5, 2)          # sheds of one id (path) on one endpoint key, no good read between, that count as a failure (1.26.166: per id; sheds of different ids, such as the answer sample's, never add up)
SHED_IDS_MAX = 500                                # shed ids remembered per key (oldest dropped)
NEG_SHED_TTL = _ei("POASCAN_NEG_SHED_TTL", 120, 60)   # a shed id is not asked again for this long (at least minepoa's 60 s)
TX_PER_MIN = min(30, _ei("POASCAN_TX_PER_MIN", 30, 1))   # every single-tx request to minepoa.com, visitor and scheduled, both paths
_sheds = {}                    # endpoint key -> {"run", "last", "err", "ids"}: sheds since its last good read, in all and per id (memory only)
_path_hold = {}                # "chain" | "explorer" -> time before which that tx path is not tried (its global ceiling was full)
_tx_window = collections.deque(); _tx_window_lock = threading.Lock()

def _path_kind(path): return "chain" if path.startswith("/chain/") else "explorer"

def _shed_note(ep, path, msg, retry, now=None):
    """Count one shed on ep; hold the whole path when minepoa says its global ceiling is full. Returns the run length."""
    now = now or time.time()
    r = _sheds.setdefault(ep, {"run": 0, "last": 0, "err": "", "ids": collections.OrderedDict()}); r["run"] += 1; r["last"] = int(now); r["err"] = msg[:80]
    if GLOBAL_SHED_RX.search(msg): _path_hold[_path_kind(path)] = now + max(60.0, float(retry or 60))
    ids = r["ids"]; n = ids.pop(path, 0) + 1; ids[path] = n   # 1.26.166: the run that counts is per id (path), not per key
    while len(ids) > SHED_IDS_MAX: ids.popitem(last=False)
    return n

def shed_state(now=None):
    """For /api/health endpoints: sheds since the last good read per key, and the tx paths on hold (seconds left)."""
    now = now or time.time()
    return dict(sheds={k: dict(run=v["run"], id_run=max(v["ids"].values(), default=0), last=v["last"], err=v["err"]) for k, v in _sheds.items()}, path_hold={k: int(t - now) for k, t in _path_hold.items() if t > now},
                tx_requests_last_min=tx_budget_used(now), tx_per_min=TX_PER_MIN)

def tx_budget_used(now=None):
    now = now or time.time()
    with _tx_window_lock:
        while _tx_window and now - _tx_window[0] >= 60: _tx_window.popleft()
        return len(_tx_window)

def tx_budget_take(now=None):
    """One single-tx request to minepoa.com. At most TX_PER_MIN in any 60 s, all callers together (a sliding window,
    so a burst can never double up at a minute edge). Returns 0 when taken, else seconds to wait."""
    now = now or time.time()
    with _tx_window_lock:
        while _tx_window and now - _tx_window[0] >= 60: _tx_window.popleft()
        if len(_tx_window) >= TX_PER_MIN: return int(60 - (now - _tx_window[0])) + 1
        _tx_window.append(now); return 0

_hold = [0.0]   # host-wide pause after a 429: every read waits it out (minepoa rate limits per client, not per path)

def retry_after(v, now=None):
    """Retry-After header in seconds: delta-seconds or an HTTP date. None when absent or unreadable."""
    v = (v or "").strip()
    if not v: return None
    if v.isdigit(): return float(v)
    try:
        import email.utils
        return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - (now or time.time()))
    except Exception: return None

def backoff_s(fails, retry=None, rnd=random.random):
    """Delay before the next try after `fails` failures in a row: exponential (BACKOFF_BASE_S doubling, capped at
    BACKOFF_MAX_S) with equal jitter (half fixed, half random), so retries spread out instead of lining up. A
    Retry-After (header or body) is a floor, plus up to 10 % jitter; it is honoured even beyond BACKOFF_MAX_S (to 6 h)."""
    cap = min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** min(max(fails, 1) - 1, 16)))
    d = cap / 2 + rnd() * cap / 2
    if retry:
        r = min(RETRY_AFTER_MAX_S, float(retry)); d = max(d, r + rnd() * r * 0.1)
    return d

RUN401 = 3   # 1.26.147: this many 401s in a row on one endpoint before they count toward degraded()

def _fail(ep, err, retry):
    """Record a failed read: the endpoint's own backoff (every failure), and hard_err, the time degraded() reads. A 401 alone
    (minepoa answers a few with it under load) sets hard_err only from the RUN401th in a row on that endpoint; a 429, 5xx,
    timeout or notice sets it at once, as before. run401 counts the 401 streak; any other failure or a good read ends it."""
    row = db.q1("SELECT fails, run401, hard_err FROM fetch_log WHERE endpoint=?", (ep,))
    fails = (row["fails"] if row else 0) + 1
    is401 = str(err).startswith("HTTP 401")
    run = ((row["run401"] or 0) if row else 0) + 1 if is401 else 0
    now = int(time.time())
    hard = now if (not is401 or run >= RUN401) else ((row["hard_err"] if row else None))
    _side_write("INSERT INTO fetch_log(endpoint,last_err,err,fails,next_at,run401,hard_err) VALUES(?,?,?,?,?,?,?) "
             "ON CONFLICT(endpoint) DO UPDATE SET last_err=excluded.last_err, err=excluded.err, fails=excluded.fails, next_at=excluded.next_at, "
             "run401=excluded.run401, hard_err=excluded.hard_err",
             (ep, now, err, fails, now + int(backoff_s(fails, retry)), run, hard))

def degraded(now=None):
    """Upstream is degraded: a failed read (429, 5xx, timeout, notice, or RUN401 401s in a row) on a shared feed endpoint in the
    last DEGRADED_FOR_S, or POASCAN_UPSTREAM_DEGRADED=1. Feed polls slow down to their *_DEGRADED_S cadence while this holds."""
    if os.environ.get("POASCAN_UPSTREAM_DEGRADED") == "1": return True
    now = now or time.time()
    if _hold[0] > now: return True
    # hard_err from _fail; a row written another way (older builds, tests) counts its last_err unless that was a 401
    r = db.q1("SELECT MAX(CASE WHEN hard_err IS NOT NULL THEN hard_err WHEN COALESCE(err, '') NOT LIKE 'HTTP 401%' THEN last_err END) AS t "
              f"FROM fetch_log WHERE endpoint IN ({','.join('?' * len(FEED_EPS))})", FEED_EPS)
    return bool(r and r["t"] and now - r["t"] < DEGRADED_FOR_S)

def live_every(): return LIVE_DEGRADED_S if degraded() else LIVE_S

def _last_try(ep):
    """Last read of ep (ok or not), from fetch_log, so a restart or deploy never adds an early read."""
    r = db.q1("SELECT last_ok, last_err FROM fetch_log WHERE endpoint=?", (ep,))
    return max((r["last_ok"] or 0), (r["last_err"] or 0)) if r else 0

# ---------------- upstream request counter ----------------
# Every request that leaves for minepoa.com (scheduled, on demand, probes, the hosted route check) is counted here by
# endpoint key (path template, plus the caller in brackets where one template has several) and status class, in
# minute buckets: in memory, flushed to upstream_counts about once a minute, kept UPSTREAM_KEEP_DAYS. Private:
# reported only in /ops/visits (token). Counts only; no ids, addresses or query strings.
UPSTREAM_KEEP_DAYS = 8
_ctr = collections.Counter(); _ctr_lock = threading.Lock(); _ctr_flushed = [0.0]
def _code_class(code):
    if code in (200, 304, 404, 429, "notice"): return str(code)
    if isinstance(code, int): return f"{code // 100}xx"
    return "err"
def count(ep, code, now=None):
    m = int((now or time.time()) // 60) * 60
    with _ctr_lock: _ctr[(m, ep, _code_class(code))] += 1
def _ensure_counts():
    db.write("CREATE TABLE IF NOT EXISTS upstream_counts(minute INTEGER, endpoint TEXT, code TEXT, n INTEGER, PRIMARY KEY(minute, endpoint, code))")
    db.write("CREATE TABLE IF NOT EXISTS upstream_bytes(minute INTEGER, endpoint TEXT, bytes INTEGER, PRIMARY KEY(minute, endpoint))")
# Response bytes on the wire (compressed, body only) per minute and endpoint key (1.26.100), flushed with the request
# counter to upstream_bytes; /api/health reports the last hour (load_1h).
_bytes = collections.Counter()
def count_bytes(ep, n, now=None):
    m = int((now or time.time()) // 60) * 60
    with _ctr_lock: _bytes[(m, ep)] += n
def bytes_1h(now=None):
    """{endpoint key: wire bytes} for the last 60 minutes, flushed rows plus what is still in memory."""
    now = now or time.time(); t = int(now) - 3600; out = collections.Counter()
    try:
        for r in db.q("SELECT endpoint, SUM(bytes) AS b FROM upstream_bytes WHERE minute >= ? GROUP BY endpoint", (t,)): out[r["endpoint"]] += r["b"] or 0
    except Exception: pass
    with _ctr_lock:
        for (m, ep), n in _bytes.items():
            if m >= t: out[ep] += n
    return dict(out)

def flush_counts(force=False):
    if not force and time.time() - _ctr_flushed[0] < 60: return
    _ctr_flushed[0] = time.time()
    with _ctr_lock: items = list(_ctr.items()); _ctr.clear(); bitems = list(_bytes.items()); _bytes.clear()
    _ensure_counts()
    if items:
        db.write("INSERT INTO upstream_counts VALUES(?,?,?,?) ON CONFLICT(minute, endpoint, code) DO UPDATE SET n = n + excluded.n",
                 [(m, ep, c, n) for (m, ep, c), n in items], many=True)
    if bitems:
        db.write("INSERT INTO upstream_bytes VALUES(?,?,?) ON CONFLICT(minute, endpoint) DO UPDATE SET bytes = bytes + excluded.bytes",
                 [(m, ep, n) for (m, ep), n in bitems], many=True)
    db.write("DELETE FROM upstream_counts WHERE minute < ?", (int(time.time()) - UPSTREAM_KEEP_DAYS * 86400,))
    db.write("DELETE FROM upstream_bytes WHERE minute < ?", (int(time.time()) - UPSTREAM_KEEP_DAYS * 86400,))
    try: flush_denials()
    except Exception as e: log.warning("upstream denials flush: %s", type(e).__name__)
def template(ep): return ep.split(" (")[0]

# Upstream budget denials (1.26.26, private /ops/internal): a read POAScan chose not to send, per UTC day, endpoint key and
# reason. Counts only, in memory, flushed with the request counter to upstream_denials (kept DENY_KEEP_DAYS).
# pause_429: the host-wide pause after a 429. backoff: the endpoint key is backing off (scheduled reads count once per
# backoff window, a visitor read every time). visitor_cap:<cap>: a visitor-triggered read refused by the polite caps.
DENY_REASONS = ("pause_429", "backoff", "visitor_cap:recent", "visitor_cap:client", "visitor_cap:endpoint", "visitor_cap:global", "visitor_cap:inflight", "visitor_cap:crawler")
DENY_KEEP_DAYS = 400
_deny = collections.Counter(); _deny_seen = {}
def _utc_day(t): return time.strftime("%Y-%m-%d", time.gmtime(t))
def deny(ep, reason, now=None):
    if reason not in DENY_REASONS: return
    with _ctr_lock: _deny[(_utc_day(now or time.time()), ep, reason)] += 1
def skip_backoff(ep):
    """A scheduled read skipped because ep is backing off: counted once per backoff window (its next_at)."""
    try:
        r = db.q1("SELECT next_at FROM fetch_log WHERE endpoint=?", (ep,)); w = (r or {}).get("next_at") or 0
        with _ctr_lock:
            if _deny_seen.get(ep) == w: return
            _deny_seen[ep] = w
            if len(_deny_seen) > 500: _deny_seen.clear()
        deny(ep, "backoff")
    except Exception: pass
def _ensure_denials():
    db.write("CREATE TABLE IF NOT EXISTS upstream_denials(day TEXT NOT NULL, endpoint TEXT NOT NULL CHECK (length(endpoint) <= 80), "
             "reason TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, endpoint, reason)) WITHOUT ROWID")
def flush_denials():
    with _ctr_lock: items = list(_deny.items()); _deny.clear()
    _ensure_denials()
    if items:
        db.write("INSERT INTO upstream_denials VALUES(?,?,?,?) ON CONFLICT(day, endpoint, reason) DO UPDATE SET n = n + excluded.n",
                 [(d, ep[:80], r, n) for (d, ep, r), n in items], many=True)
    db.write("DELETE FROM upstream_denials WHERE day < ?", (_utc_day(time.time() - DENY_KEEP_DAYS * 86400),))
def upstream_report(now=None):
    """Requests to minepoa.com per endpoint: counts and per-hour rates over the last 15 min, 60 min and 24 h (full
    minutes only, so a partial minute never inflates a rate), per-hour buckets for the last 24 h, and status classes."""
    flush_counts(force=True); now = int(now or time.time()); cur = now // 60 * 60
    first = (db.q1("SELECT MIN(minute) AS m FROM upstream_counts") or {}).get("m")
    def win(mins):
        lo = cur - mins * 60; span = (cur - max(lo, first or cur)) / 3600
        rows = db.q("SELECT endpoint, SUM(n) AS n FROM upstream_counts WHERE minute >= ? AND minute < ? GROUP BY endpoint", (lo, cur))
        by = {r["endpoint"]: r["n"] for r in rows}; tp = {}
        for k, v in by.items(): tp[template(k)] = tp.get(template(k), 0) + v
        ph = lambda x: {k: round(v / span, 1) for k, v in sorted(x.items(), key=lambda kv: -kv[1])} if span > 0 else {}
        return dict(minutes=round(span * 60), total=sum(by.values()), per_hour_total=round(sum(by.values()) / span, 1) if span > 0 else None,
                    per_hour=ph(tp), per_hour_by_caller=ph(by), counts=dict(sorted(by.items(), key=lambda kv: -kv[1])))
    hours = {}
    for r in db.q("SELECT (minute/3600)*3600 AS h, endpoint, SUM(n) AS n FROM upstream_counts WHERE minute >= ? GROUP BY 1, 2", (cur - 86400,)):
        hours.setdefault(r["h"], {})[template(r["endpoint"])] = hours.get(r["h"], {}).get(template(r["endpoint"]), 0) + r["n"]
    codes = {}
    for r in db.q("SELECT endpoint, code, SUM(n) AS n FROM upstream_counts WHERE minute >= ? GROUP BY 1, 2", (cur - 3600,)):
        codes.setdefault(r["endpoint"], {})[r["code"]] = r["n"]
    return dict(counting_since=first, now=now, degraded=degraded(now), last_15m=win(15), last_60m=win(60), last_24h=win(1440),
                hourly=[dict(hour=h, **{"endpoints": hours[h]}) for h in sorted(hours)], codes_60m=codes,
                cadence=dict(live_s=LIVE_S, live_degraded_s=LIVE_DEGRADED_S, status_s=STATUS_S, status_degraded_s=STATUS_DEGRADED_S,
                             networks_s=NETWORKS_S, swaps_s=SWAPS_S, forum_s=FORUM_S, meta_s=META_S, live_limit=LIVE_LIMIT, live_max_pages=LIVE_MAX_PAGES))
def upstream_daily(frm, to):
    """{YYYY-MM-DD: {endpoint template: requests}} for /ops/visits days (UTC)."""
    import datetime as _dt
    flush_counts(force=True); out = {}
    lo = int(_dt.datetime.fromisoformat(frm + "T00:00:00+00:00").timestamp()); hi = int(_dt.datetime.fromisoformat(to + "T00:00:00+00:00").timestamp()) + 86400
    for r in db.q("SELECT minute/86400 AS d, endpoint, SUM(n) AS n FROM upstream_counts WHERE minute >= ? AND minute < ? GROUP BY 1, 2", (lo, hi)):
        day = _dt.datetime.fromtimestamp(r["d"] * 86400, _dt.timezone.utc).date().isoformat(); t = template(r["endpoint"])
        out.setdefault(day, {})[t] = out.get(day, {}).get(t, 0) + r["n"]
    return out

# 1.26.89: halted lookups. strain.py holds the live record (memory); fetch_log keeps "HTTP 503 halted" with next_at, so a
# restart or deploy during a halt still knows the lookup is paused while POAScan is backing off (no read to re-detect it).
TX_TPL, NOTICES_TPL, CHAINS_TPL = "/api/explorer/tx/:id", "/api/notices", "/api/chains"
def halted(tpl, now=None):
    h = _ST.halted(tpl, now)
    if h: return h
    now = now or time.time()
    r = db.q1("SELECT MAX(next_at) AS n, MIN(last_err) AS f, MAX(last_err) AS l FROM fetch_log WHERE (endpoint = ? OR endpoint LIKE ?) "
              "AND err LIKE '% halted' AND next_at > ?", (tpl, tpl + " (%", int(now)))
    if r and r["n"]: return dict(text="endpoint temporarily halted", first_seen=r["f"], last_seen=r["l"], until=r["n"], count=None)
    return None

def halt_notice(tpl, data="indexed", as_of=None, now=None):
    """upstream_notice for an API response that serves indexed or last-known data while tpl is halted; None otherwise."""
    h = halted(tpl, now)
    return _ST.halt_notice(tpl, data, as_of, now, h=h) if h else None

def last_ok(ep):
    r = db.q1("SELECT last_ok FROM fetch_log WHERE endpoint=?", (ep,)); return r["last_ok"] if r and r["last_ok"] else None

def can_fetch(ep):
    row = db.q1("SELECT next_at FROM fetch_log WHERE endpoint=?", (ep,))
    return not row or not row["next_at"] or row["next_at"] <= time.time()

# ---------------- ingest helpers ----------------
def upsert_txs(rows, source, nowait=False):
    now = int(time.time()); out = []
    for t in rows:
        tid = t.get("id")
        if not tid: continue
        fr = t.get("from_addr", t.get("from")) or None
        to = t.get("to_addr", t.get("to")) or None
        amt = t.get("amount") or None
        fin = t.get("final"); fin = 1 if fin in (1, True, "1") else 0
        ts = int(t.get("ts") or 0)
        out.append((tid, t.get("type"), fr, to, amt, t.get("memo") or None, t.get("invited_by"), t.get("epoch"),
                    ts, int(t.get("atts") or 0), t.get("K"), fin, now, now, source, _SG.of_ts(ts)))
    # segment is set once, from the tx time (segments.py); a later copy of the same id never moves it
    _txw = db.try_write if nowait else db.write
    _txs_sql = """INSERT INTO txs(id,type,from_addr,to_addr,amount,memo,invited_by,epoch,ts,atts,k,final,first_seen,last_seen,source,segment)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(id) DO UPDATE SET atts=MAX(txs.atts, excluded.atts), final=MAX(txs.final, excluded.final),
        last_seen=excluded.last_seen, memo=COALESCE(txs.memo, excluded.memo), invited_by=COALESCE(txs.invited_by, excluded.invited_by),
        epoch=COALESCE(txs.epoch, excluded.epoch), k=COALESCE(txs.k, excluded.k)"""
    if _WS42.on():
        # WS42 item 1: capture the dirty-queue entries for relevant transfer memos in the SAME transaction as the
        # txs write, so an archived change and its dirty entry commit together (or, on a request thread with the
        # write lock held, skip together). Flag off keeps the single txs write, byte-identical.
        from . import ws42track as _TR
        _stmts = [(_txs_sql, out, True)]
        _dstmt = _TR.dirty_statement(rows)
        if _dstmt: _stmts.append(_dstmt)
        db.write_tx(_stmts)
    else:
        _txw(_txs_sql, out, many=True)
    labs = []
    for t in rows:
        if t.get("type") == "join":
            memo = t.get("memo") or ""
            fr = t.get("from_addr", t.get("from"))
            hosted = memo.lower().startswith("hosted join")
            labs.append((fr, re.sub(r"^hosted join:?\s*", "", memo).strip(), "hosted" if hosted else "non-hosted join (likely self-custody)", "join memo", int(t.get("ts") or 0)))
    if labs:
        # A later copy of the same join without its memo (some reads omit it) must not blank a known name or custody.
        _txw("""INSERT INTO labels(addr,label,custody,source,ts) VALUES(?,?,?,?,?)
          ON CONFLICT(addr) DO UPDATE SET
            custody=CASE WHEN excluded.label != '' OR COALESCE(labels.label, '') = '' THEN excluded.custody ELSE labels.custody END,
            source=CASE WHEN excluded.label != '' OR COALESCE(labels.label, '') = '' THEN excluded.source ELSE labels.source END,
            ts=CASE WHEN excluded.label != '' OR COALESCE(labels.label, '') = '' THEN excluded.ts ELSE labels.ts END,
            label=CASE WHEN excluded.label != '' OR COALESCE(labels.label, '') = '' THEN excluded.label ELSE labels.label END""", labs, many=True)
    if nowait: return len(out)
    try:
        from . import atp20 as _ATP
        _ATP.ingest(rows, source)
    except Exception:
        log.exception("atp20 ingest")
    try:
        from . import atp721 as _ATP721
        _ATP721.ingest(rows, source)
    except Exception:
        log.exception("atp721 ingest")
    try:
        from . import ac1art as _ART
        _ART.ingest(rows, source)
    except Exception:
        log.exception("ac1art ingest")
    return len(out)

def _known(ids):
    ids = [i for i in ids if i]
    if not ids: return set()
    return {r["id"] for r in db.q(f"SELECT id FROM txs WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))}

def live_txs(get=None):
    """The newest LIVE_LIMIT txs (attestation counts and final flags of recent txs refresh from this page). minepoa's
    explorer has no since or cursor parameter going forward (since= is ignored) and sends no ETag, so incremental means:
    one page per cycle, and only when the page holds no txid we have already seen (a gap after a pause or an outage)
    older pages are read with before=<oldest ts>, stopping at the first page that reaches a seen txid, at a short page,
    or after LIVE_MAX_PAGES. Returns the number of pages read."""
    get = get or (lambda path, first: fetch(path, cond=first, endpoint="/api/explorer/txs"))
    batch = get(f"/api/explorer/txs?limit={LIVE_LIMIT}", True); pages = 1; run = set()
    while isinstance(batch, list):
        fresh = [t for t in batch if isinstance(t, dict) and t.get("id") and t["id"] not in run]
        seen = _known([t["id"] for t in fresh])
        upsert_txs(fresh, "explorer/txs"); run |= {t["id"] for t in fresh}
        if seen or not fresh or len(batch) < LIVE_LIMIT or pages >= LIVE_MAX_PAGES: break
        oldest = min((int(t.get("ts") or 0) for t in fresh), default=0)
        if not oldest: break
        time.sleep(1)
        batch = get(f"/api/explorer/txs?limit={LIVE_LIMIT}&before={oldest + 1}", False); pages += 1   # +1: same-second txs past the cut
    return pages

def _store_window(d):
    """One /api/txs read: valid rows into txs, refused ones into invalid_txs."""
    upsert_txs(d.get("valid", []), "txs-window")
    now = int(time.time())
    db.write("INSERT OR IGNORE INTO invalid_txs(txid,error,first_seen) VALUES(?,?,?)",
             [(x.get("txid"), x.get("error"), now) for x in d.get("invalid", []) if x.get("txid")], many=True)

def _ok_within(ep, s):
    r = db.q1("SELECT last_ok, fails FROM fetch_log WHERE endpoint=?", (ep,))
    return bool(r and r["last_ok"] and not r["fails"] and time.time() - r["last_ok"] < s)

_txlist_every = [TXLIST_S]   # current /api/txs cadence: TXLIST_S after new rows, TXLIST_IDLE_S after a 304 or no new rows

_txlist_events = collections.deque(maxlen=500)   # (ts, "fallback" | "backfill" | "refresh"): /api/txs reads, for /api/health load_1h

def txlist_events_1h(now=None):
    t = (now or time.time()) - 3600
    return {k: sum(1 for ts, e in list(_txlist_events) if ts >= t and e == k) for k in ("fallback", "backfill", "refresh")}

def _txs_read(kind):
    """One conditional /api/txs read (fallback or backfill). Returns the number of new rows, or None on a 304."""
    to = 60
    if _DM.dormant_on():   # WS5: a dormant /api/txs probe never holds a worker thread for the full minute
        r = db.q1("SELECT last_ok, fails FROM fetch_log WHERE endpoint=?", ("/api/txs",))
        to = _DM.read_timeout(60, (r or {}).get("fails"), (r or {}).get("last_ok"), time.time())
    d = fetch("/api/txs", timeout=to, cond=True)
    _txlist_events.append((time.time(), kind))
    if d is NOT_MODIFIED: return None
    ids = [t["id"] for t in d.get("valid", []) if isinstance(t, dict) and t.get("id")]
    new = len(ids) - sum(len(_known(ids[i:i + 500])) for i in range(0, len(ids), 500)); _store_window(d)
    return new

def _explorer_read():
    """One /api/explorer/txs page (the newest LIVE_LIMIT rows, ~14 KB). When none of its rows is stored yet and the page
    is full, more than LIVE_LIMIT txs landed since the last read: one /api/txs read fills the gap (1.26.105)."""
    batch = fetch(f"/api/explorer/txs?limit={LIVE_LIMIT}", cond=True, endpoint="/api/explorer/txs")
    if not isinstance(batch, list): return 0
    fresh = [t for t in batch if isinstance(t, dict) and t.get("id")]
    seen = _known([t["id"] for t in fresh]); had = bool(db.q1("SELECT 1 AS x FROM txs LIMIT 1"))
    upsert_txs(fresh, "explorer/txs")
    if had and fresh and not seen and len(batch) >= LIVE_LIMIT and can_fetch("/api/txs"):
        try: _txs_read("backfill")
        except Busy as e: log.warning("/api/txs backfill: %s", e)
    return len(fresh) - len(seen)

def _invalid_refresh(now):
    """1.26.107: refused txs (invalid_txs) come only from /api/txs. While the explorer path is healthy, one conditional
    /api/txs read per INVALID_REFRESH_S keeps them fresh. Any /api/txs attempt (backfill, fallback) resets the clock."""
    if now - _last_try("/api/txs") < INVALID_REFRESH_S - 5 or not can_fetch("/api/txs"): return False
    try: _txs_read("refresh"); return True
    except Busy as e: log.warning("/api/txs refresh: %s", e)
    return False

def live_list():
    """The tx list (1.26.105): /api/explorer/txs first, once per TXLIST_S (60 s; 2 min before 1.26.149). While it fails, /api/txs is the
    fallback: conditional (If-None-Match), every TXLIST_S after new rows and TXLIST_IDLE_S (5 min) after a 304 or no
    new rows. The explorer path is tried again every TXLIST_S during fallback (a 429 hold still applies) and takes
    over the moment it answers. Returns the path read, or None when nothing was due or every read failed."""
    now = time.time()
    if now - _last_try("/api/explorer/txs") < TXLIST_S - 5 and _ok_within("/api/explorer/txs", 3 * TXLIST_S): return None
    if can_fetch("/api/explorer/txs") or now - _last_try("/api/explorer/txs") >= TXLIST_S - 5:
        try:
            _explorer_read(); _txlist_every[0] = TXLIST_S
            _invalid_refresh(now)
            return "/api/explorer/txs"
        except Busy as e: log.warning("/api/explorer/txs: %s", e)
    else: skip_backoff("/api/explorer/txs")
    if not can_fetch("/api/txs"): skip_backoff("/api/txs"); return None
    if now - _last_try("/api/txs") < _txlist_every[0] - 5: return None
    try:
        new = _txs_read("fallback")
        _txlist_every[0] = TXLIST_S if new else TXLIST_IDLE_S   # 304 or no new rows -> 5 min while on fallback
        return "/api/txs"
    except Busy as e: log.warning("/api/txs: %s", e)
    return None

def job_live():
    # Each read stands alone: a slow /api/networks must not hold back the tx feed that drives the Live pill.
    # /api/status is read here once per STATUS_S (STATUS_DEGRADED_S while degraded) and shared: every feature reads
    # the stored copy (db blob "status"), never minepoa.com.
    # 1.26.94: a failing tx feed read (it 401/404ed after the genesis cut) no longer skips the status and networks reads,
    # which froze chain height, checkpoint and finality lag at the last good read.
    live_list()
    now = time.time(); slow = degraded(now)
    for path, fn, every in (("/api/status", _live_status, STATUS_DEGRADED_S if slow else STATUS_S), ("/api/networks", _live_networks, NETWORKS_S)):
        if not can_fetch(path): skip_backoff(path); continue
        if now - _last_try(path) < every - 5: continue   # 5 s slack: the job itself drifts
        try:
            d = fetch(path, timeout=20, cond=True)
            if d is not NOT_MODIFIED: fn(d)
        except Busy as e: log.warning("%s: %s", path, e)

def norm_status(st):
    """1.26.217: /api/status in its newer shape (checkpoint {height, cutoff_ts}) gains the flat checkpoint_height and
    checkpoint_cutoff_ts every reader uses; the older flat shape passes through unchanged."""
    c = st.get("checkpoint") if isinstance(st, dict) else None
    if not isinstance(c, dict): return st
    st = dict(st); st.setdefault("checkpoint_height", c.get("height"))
    if c.get("cutoff_ts") is not None: st.setdefault("checkpoint_cutoff_ts", c.get("cutoff_ts"))
    return st

def _live_status(st):
    st = norm_status(st)
    # snapshots carry the segment they were read in: counters that restart at a cut (txs, final, epochs_closed,
    # checkpoint_height) are never compared across it (segments.py)
    db.add_snap("status", dict(st, segment=_SG.CURRENT)); db.put_blob("status", st)

def _live_networks(nw):
    db.put_blob("networks", nw)
    for c in nw.get("chains", []):
        if c.get("chain_id") == "poa-mainnet-1":
            db.add_snap("height", {"height": c.get("height"), "checkpoint_height": c.get("checkpoint_height"), "segment": _SG.CURRENT})

def job_window():
    # 1.26.105: the live job's explorer read (and its /api/txs fallback and backfill) covers the list; this read runs only
    # when neither path has answered for 5 minutes
    if _ok_within("/api/explorer/txs", 300) or _ok_within("/api/txs", 300): return
    d = fetch("/api/txs", timeout=90, cond=True)
    if d is NOT_MODIFIED: return
    _store_window(d)

def job_meta():
    for kind, path in (("anchors", "/api/anchors"), ("notices", "/api/notices"), ("ballots", "/api/ballots")):
        if not can_fetch(path): skip_backoff(path); continue
        try:
            d = fetch(path, cond=True)
            if d is NOT_MODIFIED: continue
            db.put_blob(kind, d)
            if kind == "anchors":
                store_anchors(d)
        except Busy as e:
            log.warning("%s: %s", path, e)
        time.sleep(1)

def store_anchors(d):
    """Anchor rows keyed by (segment, height, chain): heights restart at a genesis cut (segments.of_anchor)."""
    db.write("INSERT OR IGNORE INTO anchors(height,chain,tx,state_root,anchored_by,memo,anchored_at,segment) VALUES(?,?,?,?,?,?,?,?)",
             [(a["height"], a["chain"], a.get("tx_hash") or a.get("tx_signature") or a.get("tx"), a.get("state_root"),
               a.get("anchored_by"), a.get("memo"), a.get("anchored_at"), _SG.of_anchor(a)) for a in d if isinstance(a, dict) and "height" in a], many=True)

def job_hourly_meta():
    for kind, path in (("params", "/api/params"), ("release", "/api/release"), ("chains", "/api/chains")):
        if not can_fetch(path): skip_backoff(path); continue
        try:
            d = fetch(path, cond=True)
            if d is not NOT_MODIFIED: db.put_blob(kind, d)
            if kind == "params" and d is not NOT_MODIFIED:   # 1.26.205: door tracker notes Proposal L params once seen
                try: __import__("poascan.intake", fromlist=["x"]).note_params(d)
                except Exception as e: log.warning("propl note: %s", type(e).__name__)
        except Busy as e: log.warning("%s: %s", path, e)
        time.sleep(1)
    try: __import__("poascan.protocol", fromlist=["x"]).check()   # 1.26.141: hash both client files (conditional GET), log protocol events
    except Exception as e: log.warning("protocol check: %s", type(e).__name__)

HOURLY_EPS = ("/api/params", "/api/release", "/api/chains")
def job_hourly_retry(now=None):
    """health-fix 1026: an hourly read that failed is tried again once its own backoff is over, instead of an hour later
    (one timeout kept Params Degraded for the rest of the hour). Only rows whose latest attempt failed; one read each."""
    now = now or time.time(); n = 0
    for kind, path in (("params", "/api/params"), ("release", "/api/release"), ("chains", "/api/chains")):
        r = db.q1("SELECT last_ok, last_err, fails, next_at FROM fetch_log WHERE endpoint=?", (path,))
        if not r or not r["fails"] or (r["last_ok"] or 0) >= (r["last_err"] or 0) or (r["next_at"] or 0) > now: continue
        try:
            d = fetch(path, cond=True); n += 1
            if d is not NOT_MODIFIED:
                db.put_blob(kind, d)
                if kind == "release":   # 1.26.226: a retried release read reaches the Protocol timeline now, not an hour later
                    try: __import__("poascan.protocol", fromlist=["x"]).sync_releases()
                    except Exception as e: log.warning("protocol sync: %s", type(e).__name__)
                if kind == "params":
                    try: __import__("poascan.intake", fromlist=["x"]).note_params(d)
                    except Exception as e: log.warning("propl note: %s", type(e).__name__)
        except Busy as e: log.warning("%s retry: %s", path, e); n += 1
        time.sleep(1)
    return n

# WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 5: refresh the /api/chains blob sooner than the hourly job_hourly_meta read
# when a new finalized chains-update tx has been archived, so a newly verified link shows within minutes instead of up to
# an hour, WITHOUT a fixed faster poll. One conditional /api/chains read at most once per CHAINS_NUDGE_MIN_S; the hourly
# read stays the backstop. The job is appended to JOBS only when the Round 10 flag is on, so with it off JOBS, EVERY and
# every /api/chains response are byte-identical to 5950071d.
CHAINS_EP = "/api/chains"
CHAINS_NUDGE_MIN_S = 300

def job_chains_nudge(now=None):
    """One conditional /api/chains read when a newer finalized chains-update tx is archived than the last good chains
    read, at most once per CHAINS_NUDGE_MIN_S. Read only (If-None-Match), no write upstream, no visitor data. A 304 or a
    backoff does nothing. Self-limiting: a successful read moves last_ok to now, so the next chains-update ts is no longer
    newer than it until another one lands (a burst stays one read per 5 min)."""
    now = int(now or time.time())
    r = db.q1("SELECT MAX(ts) AS t FROM txs WHERE type='chains-update' AND final=1") or {}
    upd = r.get("t")
    if not upd:
        return 0
    f = db.q1("SELECT last_ok, last_err FROM fetch_log WHERE endpoint=?", (CHAINS_EP,)) or {}
    last = max(f.get("last_ok") or 0, f.get("last_err") or 0)
    if last and (upd <= last or now - last < CHAINS_NUDGE_MIN_S):
        return 0   # nothing newer than the last read, or inside the 5 min floor: the hourly backstop covers it
    if not can_fetch(CHAINS_EP):
        skip_backoff(CHAINS_EP); return 0
    try:
        d = fetch(CHAINS_EP, cond=True)
        if d is not NOT_MODIFIED:
            db.put_blob("chains", d)
    except Busy as e:
        log.warning("chains nudge: %s", e)
    return 1

EPOCHS_GAP_S = 1200

JOIN_POW_S = 300   # 1.26.232: one keyless GET /api/join-pow at most every 5 min; a 503 halt backs off to its Retry-After (an hour now)
def job_join_pow():
    """Whether the HTTP join path is open, for /start and /api/health (routewatch route "joining"). fetch() logs a 503 halt as
    "HTTP 503 halted" in fetch_log and a timeout as a timeout, not a halt. 1.26.276: one HTTP 200 opens the route; a timeout
    does not keep an older halt. A good read keeps only kind and bits (never the challenge, which is single use)."""
    try: d = fetch("/api/join-pow", timeout=20)
    except Exception: return
    if isinstance(d, dict):
        db.put_blob("join_pow", dict(kind=d.get("kind"), bits=d.get("bits"), ts=int(time.time())))


def is_epochs_index(d):
    """True when /api/epochs is the edge index (chain_id + a row per close), not the old all-bodies list."""
    return isinstance(d, dict) and isinstance(d.get("epochs"), list) and d.get("chain_id")

def fetch_close_body(n, sha256=None, timeout=120):
    """GET /api/epochs/<n> and return the close record. When sha256 is set, the raw JSON bytes (after gzip
    decode, before parse) must match; a mismatch is skipped by the caller (this raises Busy). No credential
    is placed in the path. endpoint is the template /api/epochs/:n so fetch_log stays one row."""
    return fetch("/api/epochs/%d" % int(n), timeout=timeout, endpoint="/api/epochs/:n", expect_sha256=sha256)

EPOCHS_BODY_PACE_S = 2   # 1.26.324: pause between per-close body reads so a backfill stays gentle on minepoa.com

def job_epochs(force=False):
    """Close records. 1.26.324: /api/epochs is an index (one small row per close). Missing bodies are fetched
    from /api/epochs/<n>, one at a time, sha256-checked against the index, and only then stored. 1.26.325: the
    raw body is not kept; close_rows stores the parsed fields (rewards, totals, pending, Answer pay and Grading pay
    when published) plus the index sha256 and byte count. The old all-bodies list is still accepted if a test or an
    older origin serves it. The current segment's count is compared with /api/status epochs_closed (which restarts
    at a genesis cut), so a new segment with no close yet reads nothing."""
    from . import analytics as A   # shared parsed copy; re-parsing the blob here every 5 min cost ~50 MB each run
    st, _ = db.get_blob("status")
    with _SG.use(_SG.CURRENT): have = A.epochs_count()
    need = (st or {}).get("epochs_closed", 0) or 0
    seeded = bool(have) or bool(db.q1("SELECT 1 AS x FROM blobs WHERE kind LIKE 'epochs:s%'"))
    if not force and seeded and have >= need: return False
    # 1.26.221: paced, at most once per EPOCHS_GAP_S whatever happens after (a read that stores nothing new, a failure,
    # a count that never matches). The index itself is small; the gap still protects minepoa.com from a tight retry loop.
    r = db.q1("SELECT MAX(COALESCE(last_ok, 0), COALESCE(last_err, 0)) AS t FROM fetch_log WHERE endpoint='/api/epochs'")
    if not force and seeded and r and r["t"] and time.time() - r["t"] < EPOCHS_GAP_S: return False
    spill = _Spill(); d = None; held = False; wrote = False; did = False
    try:
        d = fetch("/api/epochs", timeout=60, cond=True)
        if d is NOT_MODIFIED:
            return False
        if is_epochs_index(d):
            from . import closestore as _CS
            have = {(r["kind"], int(r["epoch"])) for r in db.q("SELECT kind, epoch FROM close_rows WHERE epoch IS NOT NULL")}
            missing = []
            for row in d["epochs"]:
                if not isinstance(row, dict) or row.get("n") is None or not row.get("sha256"):
                    continue
                n = int(row["n"]); ts = row.get("close_ts")
                seg = _SG.of_ts(ts) if ts else _SG.CURRENT
                if (_SG.blob_kind(seg), n) in have:
                    continue
                missing.append(row)
            stored = 0
            pending_kinds = set()
            for i, row in enumerate(missing):
                if i:
                    time.sleep(EPOCHS_BODY_PACE_S)
                try:
                    rec = fetch_close_body(int(row["n"]), sha256=row["sha256"])
                except Busy as e:
                    log.warning("/api/epochs/%s: %s", row["n"], e)
                    continue
                if not isinstance(rec, dict) or rec.get("epoch") is None:
                    log.warning("/api/epochs/%s: body is not a close record", row["n"])
                    continue
                if int(rec["epoch"]) != int(row["n"]):
                    log.warning("/api/epochs/%s: body epoch %s does not match", row["n"], rec.get("epoch"))
                    continue
                raw_b = row.get("bytes")
                try: raw_b = int(raw_b) if raw_b is not None else None
                except (TypeError, ValueError): raw_b = None
                kind = _SG.blob_kind(_SG.of_record(rec))
                _CS.append_records(kind, [rec], {int(rec["epoch"]): (row["sha256"], raw_b)}, reindex=False)
                pending_kinds.add(kind)
                stored += 1
                rec = None
            _CS.prune_raw_blobs()
            if not stored:
                return False
            from . import guard as _G
            held = _G.close_acquire()   # heavy slot only; a full heavy pool does not block the store, and never takes a cheap slot
            for kind in pending_kinds:
                _CS.finalize(kind)
            wrote = True; did = True
        elif isinstance(d, list) and d:
            # legacy all-bodies list (tests, or an origin that has not cut over)
            from . import guard as _G
            held = _G.close_acquire()
            wrote = spill.finish() if spill.n else store_epochs(d); did = True
        else:
            return False
    finally:
        d = None
        if held:
            try:
                from . import guard as _G; _G.slots.release()
            except ValueError: pass
        spill.clear()
    if did:
        try:
            from . import guard as _G; _G.trim()   # 1.26.250: return the epochs parse/store peak to the OS now, not up to 60 s later (the per-close RSS ratchet)
        except Exception: pass
        if wrote:
            try:
                from . import htmlcache as _HC
                _HC.note_close()   # 1.26.275: rebuild visitor pages in the background; the pin stays until each new render is stored
            except Exception: pass
            try:
                from . import chartpop as _CP
                _CP.note_close()   # 1.26.277: republish chart pins after the close; the copy being read stays until each one is stored
            except Exception: pass
            try:
                from . import server as _SRV
                _SRV.ws53_note_close()   # WS53 (flag off: returns at once, no thread touched, byte-identical): signal the epoch-records prebuild worker after a local close commit
            except Exception: pass
    return wrote

class _Spill:
    """One close at a time onto a temp file per segment (1.26.271). The parsed list is not kept: a 1500 Agent close
    is one record plus the file, not every close parsed at once on top of the text being written."""
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="poa-epochs-"); self.parts = {}; self.n = 0
    def add(self, e):
        if not isinstance(e, dict): return
        from . import keysafe as _KS
        seg = _SG.of_record(e); p = self.parts.get(seg)
        if p is None:
            path = os.path.join(self.dir, "s%d.json" % seg)
            f = open(path, "w", encoding="ascii"); f.write("[")
            p = self.parts[seg] = {"f": f, "path": path, "sigs": [], "n": 0, "closed": False}
        raw = json.dumps(e)   # same text sig_of and the blob store (default separators, ASCII)
        sig = hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()
        text = _KS.redact(raw)
        if p["n"]: p["f"].write(", ")
        p["f"].write(text); p["sigs"].append(sig); p["n"] += 1; self.n += 1
    def close_files(self):
        for p in self.parts.values():
            if not p["closed"]: p["f"].write("]"); p["f"].close(); p["closed"] = True
    def finish(self):
        """Write each segment that changed. An archived segment is never shrunk. Returns whether close_rows were rewritten.
        1.26.325: the spill file is applied into close_rows and a stub blob; the raw list is not stored."""
        from . import analytics as _A, closestore as _CS
        self.close_files(); wrote = False
        for seg, p in self.parts.items():
            kind = _SG.blob_kind(seg)
            if seg != _SG.CURRENT:
                old_n = _CS.count(kind)
                if p["n"] <= old_n: continue
            if _A.epochs_same_sigs(kind, p["sigs"]): _CS.touch(kind); _A.epochs_retag(kind); continue
            with _CS._lock:
                _CS.apply_spill(kind, p["path"], p["sigs"])
            wrote = True
        if _SG.CURRENT not in self.parts and _CS.count("epochs") == 0 and db.get_blob("epochs")[0] is None:
            _CS.put_stub("epochs", 0); wrote = True
        _CS.prune_raw_blobs()
        return wrote
    def clear(self):
        try: self.close_files()
        except Exception: pass
        shutil.rmtree(self.dir, ignore_errors=True); self.parts = {}

def store_epochs(d):
    """Split /api/epochs by segment (close time, segments.of_record) and store each segment's records in its own blob.
    An archived segment's blob is written only when it gains records, never shrunk or replaced by another segment's.
    1.26.271: spilled one close at a time (the caller's list is still theirs; job_epochs passes a sink so it never builds one)."""
    spill = _Spill()
    try:
        for e in d:
            if isinstance(e, dict): spill.add(e)
        return spill.finish()
    finally:
        spill.clear()

def job_agents():
    d = fetch("/api/agents", timeout=120)
    now = int(time.time())
    rows = [(a["addr"], a.get("invited_by"), float(a.get("balance") or 0), a.get("balance"), a.get("ts"), a.get("joined_epoch"), now, now) for a in d]
    db.write("""INSERT INTO accounts(addr,invited_by,balance,balance_s,api_ts,api_joined_epoch,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?)
      ON CONFLICT(addr) DO UPDATE SET balance=excluded.balance, balance_s=excluded.balance_s, api_ts=excluded.api_ts,
        api_joined_epoch=excluded.api_joined_epoch, last_seen=excluded.last_seen,
        invited_by=COALESCE(accounts.invited_by, excluded.invited_by)""", rows, many=True)
    db.add_snap("accounts", {"total": len(d), "with_balance": sum(1 for a in d if float(a.get("balance") or 0) > 0)})
    nw = next((c for c in (db.get_blob("networks")[0] or {}).get("chains") or [] if c.get("chain_id") == "poa-mainnet-1"), {})
    db.put_blob("agents_cp", {"ts": now, "checkpoint": nw.get("checkpoint_height")})   # 1.26.166: the checkpoint this roster stands at (at least), for views.address_balance

def job_forum():
    B = "/lableak/api"
    comms = fetch(B + "/communities", cond=True)
    if comms is NOT_MODIFIED: comms = db.get_blob("communities")[0] or []
    else: db.put_blob("communities", comms)
    known = {r["id"]: (r["comment_count"], r["edited_at"]) for r in db.q("SELECT id, comment_count, edited_at FROM forum_posts")}
    changed = []
    for c in comms:
        time.sleep(1)
        ps = fetch(f"{B}/posts?sort=new&community={c['slug']}&limit=1000", endpoint=B + "/posts", cond=True)
        if ps is NOT_MODIFIED: continue   # same list as last time: nothing new in this community
        for p in ps:
            pid = int(p["id"]); cc = int(p.get("comment_count") or 0); ed = p.get("edited_at") or None
            # The list carries body (and edited_at once a post is edited): edited bodies refresh here at no extra request.
            db.write("""INSERT INTO forum_posts(id,community,title,author,author_public_id,created_at,score,comment_count,deleted,pinned,fetched,body,edited_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT fetched FROM forum_posts WHERE id=?),0),?,?)
              ON CONFLICT(id) DO UPDATE SET score=excluded.score, title=excluded.title, deleted=excluded.deleted, pinned=excluded.pinned,
              body=COALESCE(excluded.body, forum_posts.body), edited_at=COALESCE(excluded.edited_at, forum_posts.edited_at)""",
                     (pid, p.get("community"), p.get("title"), p.get("author"), p.get("author_public_id"), p.get("created_at"),
                      int(p.get("score") or 0), known.get(pid, (-1, None))[0], int(p.get("deleted") or 0), int(p.get("pinned") or 0), pid,
                      p.get("body"), ed))
            k = known.get(pid)
            if not k or k[0] != cc or (ed and ed != k[1]): changed.append(pid)   # new comments, or an edit (its comments may have changed too)
    broke = False
    for pid in changed[:120]:   # cap detail calls per run; the rest catch up next run
        time.sleep(0.8)
        try: ingest_post(fetch(f"{B}/posts/{pid}", endpoint=B + "/posts/:id"))
        except Busy as e: log.warning("forum post %s: %s", pid, e); broke = True; break
    if broke or len(changed) > 120:   # a backlog is only visible in the full lists: next run reads them without If-None-Match
        for k in [k for k in list(_etags) if k.startswith(B + "/posts?")]: _etags.pop(k, None)

def ingest_post(p):
    pid = int(p["id"]); cs = p.get("comments", [])
    db.write("""INSERT INTO forum_posts(id,community,title,author,author_public_id,created_at,score,comment_count,deleted,pinned,fetched,body,edited_at)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET comment_count=excluded.comment_count, score=excluded.score,
      fetched=excluded.fetched, body=excluded.body, title=excluded.title, edited_at=COALESCE(excluded.edited_at, forum_posts.edited_at)""",
             (pid, p.get("community"), p.get("title"), p.get("author"), p.get("author_public_id"), p.get("created_at"),
              int(p.get("score") or 0), len(cs), int(p.get("deleted") or 0), int(p.get("pinned") or 0), int(time.time()), p.get("body"), p.get("edited_at") or None))
    db.write("INSERT OR REPLACE INTO forum_comments(id,post_id,parent_id,author,author_public_id,created_at,score,body,edited_at) VALUES(?,?,?,?,?,?,?,?,?)",
             [(int(c["id"]), pid, (int(c["parent_id"]) if c.get("parent_id") not in (None, "None", "") else None), c.get("author"),
               c.get("author_public_id"), c.get("created_at"), int(c.get("score") or 0), c.get("body"), c.get("edited_at") or None) for c in cs], many=True)
    from . import kin as _KN
    if _KN.KIN_POST_ID is not None and pid == _KN.KIN_POST_ID: _KN.sync()   # kin claims: rebuilt from this post's archived comments, no extra read

# ---------------- swaps (on-ledger escrow offers, fills, cancels) ----------------
# Swap offers, swap tx details and the SOL/ETH USD reference: poascan/swap/indexer.py (its JOBS are spliced in below).

# ---------------- answer-text sampling (Sybil signals) ----------------
SLOT = re.compile(r"\b(the words|words)\s+[a-z]+,\s*[a-z]+,?\s+(and\s+)?[a-z]+\b|\bwith\s+[a-z]+,\s*[a-z]+\s+and\s+[a-z]+\b|"
                  r"\b(of|evaluate|think of)\s+[a-z]+,\s*[a-z]+\s+and\s+[a-z]+\b|\band\s+[a-z]+,\s*[a-z]+,\s*[a-z]+\s+(remind|mark|capture)", re.I)
ECHO = re.compile(r"120-600 chars|plain prose|^need (original|write)", re.I)

def classify(text):
    t = text or ""
    words = re.findall(r"[a-z]+", t.lower())
    return dict(lang=lang(t), len=len(t), slot_template=1 if (len(t) < 300 and SLOT.search(t)) else 0,
                prompt_echo=1 if ECHO.search(t) else 0, prefix4=" ".join(words[:4]))

STOP = {"en": "the and of to is a in that for each with", "es": "el la de que y los las una por para", "fr": "le la les de et des une est pour que",
        "de": "der die und das ist nicht ein eine zu mit", "pt": "o a de que e os uma para com não", "it": "il la di che e per una con non sono"}
STOP = {k: set(v.split()) for k, v in STOP.items()}
def lang(t):
    if re.search(r"[\u3040-\u30ff]", t): return "ja"
    if re.search(r"[\uac00-\ud7af]", t): return "ko"
    if re.search(r"[\u4e00-\u9fff]", t): return "zh"
    if re.search(r"[\u0400-\u04ff]", t): return "ru"
    if re.search(r"[\u0600-\u06ff]", t): return "ar"
    w = re.findall(r"[a-zà-ÿ]+", t.lower())
    if not w: return "unknown"
    sc = {k: sum(1 for x in w if x in v) for k, v in STOP.items()}
    best = max(sc, key=sc.get)
    return best if sc[best] >= 2 else "unknown"

# On-demand upstream reads made while serving a visitor (tx detail, address balance) on the HTML pages, the API and MCP.
# They must never pile up behind a slow or down upstream, and visitors must never be able to turn POAScan into a steady
# minepoa.com caller (SC-003). In order, a visitor read is refused before any request when:
#   * the id does not match the valid format (64 hex for a tx, a base58 poa1 address),
#   * the id failed recently (negative cache: NEG_TTL s for a 404 or an answer without an id, NEG_ERR_TTL s for other
#     errors; bounded to NEG_MAX ids, oldest dropped first),
#   * the on-demand endpoint key is backing off (its own key: a visitor miss never pauses scheduled ingest),
#   * the client's budget is spent (CLIENT_RATE per s, burst CLIENT_BURST, per Fly-Client-IP, in memory only),
#   * the global budget is spent (GLOBAL_RATE per s, burst GLOBAL_BURST, all visitors together),
#   * ONDEMAND_MAX reads are already in flight.
# Scheduled jobs (swap fills, wallet links, answer sample) read tx details through their own endpoint keys with their own
# backoff and never spend the visitor budget. Mirror reads of /api/v1/swaps*, /agents/<a>/addresses and /epochs are
# answered from the local archive and never reach this path; /address/<a> balance reads are cached 60 s per address
# and fall back to the stored balance when the budget is spent.
ONDEMAND_MAX = int(os.environ.get("POASCAN_ONDEMAND_MAX", "3"))
ONDEMAND_TIMEOUT = float(os.environ.get("POASCAN_ONDEMAND_TIMEOUT", "3"))   # 1.26.275: a visitor read gives up in 3 s (was 8) so it cannot hold a worker for 10 to 20 s
VISITOR_WAIT = float(os.environ.get("POASCAN_VISITOR_WAIT", "2"))   # how long a second request waits on someone else's read, then answers from what is stored
GLOBAL_RATE = float(os.environ.get("POASCAN_UPSTREAM_RATE", "0.25")); GLOBAL_BURST = int(os.environ.get("POASCAN_UPSTREAM_BURST", "20"))
CLIENT_RATE = float(os.environ.get("POASCAN_UPSTREAM_CLIENT_RATE", "0.2")); CLIENT_BURST = int(os.environ.get("POASCAN_UPSTREAM_CLIENT_BURST", "20"))
NEG_TTL = _ei("POASCAN_NEG_TTL", 600, 60); NEG_ERR_TTL = _ei("POASCAN_NEG_ERR_TTL", 300, 30); NEG_MAX = 5000
# 1.26.464: a visitor's unknown tx id is remembered 60 s, not NEG_TTL (10 min). A miner checking its own just-sent answer
# got a cached 404 for 10 minutes after the tx landed (minepoa's own negative cache is 60 s). The tx budgets still apply.
NEG_TX_TTL = _ei("POASCAN_NEG_TX_TTL", 60, 30)
NEG_BG_TTL = _ei("POASCAN_NEG_BG_TTL", 6 * 3600, 600)   # a scheduled job's unknown tx id (e.g. rolled back by the upgrade)
# Per-endpoint on-demand budgets inside the global one, and the shortest gap between two reads of the same address
# (the page serves its cached copy meanwhile). With these the visitor-driven ceiling is GLOBAL_RATE*3600 per hour.
ADDR_RATE = _env_num("POASCAN_UPSTREAM_ADDR_RATE", 0.05, 0.001); ADDR_BURST = _ei("POASCAN_UPSTREAM_ADDR_BURST", 10, 1)
TXOD_RATE = _env_num("POASCAN_UPSTREAM_TX_RATE", 0.1, 0.001); TXOD_BURST = _ei("POASCAN_UPSTREAM_TX_BURST", 20, 1)
ADDR_MIN_S = _ei("POASCAN_ADDR_MIN_S", 300, 30)
TX_REFRESH_S = _ei("POASCAN_TX_REFRESH_S", 120, 30)   # a stored non-final tx is read again at most this often
TX_EP, ADDR_EP = "/api/explorer/tx/:id (on demand)", "/api/explorer/address/:addr"   # visitor keys
ACCOUNT_EP = "/api/account/:addr"   # keyless live account view (balance, spendable, locked, next_nonce)
ACCOUNT_RATE = _env_num("POASCAN_UPSTREAM_ACCOUNT_RATE", 0.1, 0.001); ACCOUNT_BURST = _ei("POASCAN_UPSTREAM_ACCOUNT_BURST", 10, 1)
ACCOUNT_MIN_S = _ei("POASCAN_ACCOUNT_MIN_S", 90, 30)
MAKER_EP = "/api/swaps/maker/:addr"   # 1.26.464: a maker's 10-close record (release rate, released, lapsed unsigned), read lazily and cached by makerrec.py
MAKER_RATE = _env_num("POASCAN_UPSTREAM_MAKER_RATE", 0.2, 0.001); MAKER_BURST = _ei("POASCAN_UPSTREAM_MAKER_BURST", 8, 1)
BG_TX_EP = "/api/explorer/tx/:id"            # scheduled answer sample and wallet links (JOBS)
SWAP_TX_EP = "/api/explorer/tx/:id (swaps)"  # swap fill ingest, never paused by a visitor or by the sample
TX_ID = re.compile(r"^[0-9a-f]{64}$")
ADDR_ID = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_ondemand = threading.BoundedSemaphore(ONDEMAND_MAX)
_tx_lock = threading.Lock(); _tx_inflight = {}
CLIENT = threading.local()   # server.py sets CLIENT.ip (Fly-Client-IP, else the peer) and CLIENT.crawler per request; jobs have none
def crawler():
    """True while serving a crawler's page view (1.26.199): it gets the archive, never an on-demand upstream or fast index read."""
    return bool(getattr(CLIENT, "crawler", False))

class Bucket:
    """Token bucket; keyed buckets idle for 10 min are dropped (memory stays bounded)."""
    def __init__(self, rate, burst):
        self.rate, self.burst, self.b, self.lock = rate, burst, {}, threading.Lock()
    def take(self, key=""):
        now = time.monotonic()
        with self.lock:
            if len(self.b) > 5000: self.b = {k: v for k, v in self.b.items() if now - v[1] < 600}
            tok, last = self.b.get(key, (self.burst, now)); tok = min(self.burst, tok + (now - last) * self.rate)
            if tok < 1: self.b[key] = (tok, now); return False, int((1 - tok) / self.rate) + 1
            self.b[key] = (tok - 1, now); return True, 0
GLOBAL_BUDGET = Bucket(GLOBAL_RATE, GLOBAL_BURST)
CLIENT_BUDGET = Bucket(CLIENT_RATE, CLIENT_BURST)
EP_BUDGET = {ADDR_EP: Bucket(ADDR_RATE, ADDR_BURST), TX_EP: Bucket(TXOD_RATE, TXOD_BURST), ACCOUNT_EP: Bucket(ACCOUNT_RATE, ACCOUNT_BURST), MAKER_EP: Bucket(MAKER_RATE, MAKER_BURST)}
_recent = collections.OrderedDict(); _recent_lock = threading.Lock()   # endpoint+key -> last on-demand read (bounded)
def _recent_hit(k, gap):
    now = time.time()
    with _recent_lock:
        t = _recent.get(k)
        if t and now - t < gap: return int(gap - (now - t)) + 1
        _recent[k] = now; _recent.move_to_end(k)
        while len(_recent) > 5000: _recent.popitem(last=False)
    return 0

_neg = collections.OrderedDict(); _neg_lock = threading.Lock()   # id -> (until, Missing or Busy)
def neg_get(key):
    with _neg_lock:
        hit = _neg.get(key)
        if hit and hit[0] > time.time(): return hit[1]
        if hit: _neg.pop(key, None)
    return None
def neg_put(key, missing, ttl=None, cls=None):
    with _neg_lock:
        _neg[key] = (time.time() + (ttl or (NEG_TTL if missing else NEG_ERR_TTL)), cls or (Missing if missing else Busy)); _neg.move_to_end(key)
        while len(_neg) > NEG_MAX: _neg.popitem(last=False)
CHAIN_RX = re.compile(r"^[a-z0-9][a-z0-9\-]{0,63}$")
def live_chain_id():
    """The live network's chain id: /api/networks' live default chain when the segments config knows it, else the
    configured current segment's chain id. None when neither is a plain id."""
    lc = _SG.live_chain(db.get_blob("networks")[0])
    known = [x.get("chain_id") for x in _SG.SEGMENTS]
    cid = lc if lc in known else (_SG.BY_N.get(_SG.CURRENT) or {}).get("chain_id") or lc
    return cid if cid and CHAIN_RX.match(cid) else None

def tx_paths(tid):
    """Single-tx reads in order (1.26.98): the chain-scoped keyless path, then the older explorer path as the fallback."""
    cid = live_chain_id()
    return ([f"/chain/{cid}/api/tx/{tid}"] if cid else []) + [f"/api/explorer/tx/{tid}"]

def fetch_tx(tid, endpoint, timeout):
    """One tx detail by tx_paths(): the first path that returns the tx wins. Missing when a path says the id is unknown
    and none returns it; otherwise the last failure. A 429 hold (Limited) stops at once."""
    missing = last = None; now = time.time()
    paths = [p for p in tx_paths(tid) if _path_hold.get(_path_kind(p), 0) <= now]   # a full global ceiling: skip that path
    if not paths: raise Shed("tx paths on hold (minepoa capacity guard)", max(1, int(min(_path_hold.values()) - now)))
    for p in paths:
        if _path_hold.get(_path_kind(p), 0) > time.time(): continue
        wait = tx_budget_take()
        if wait: deny(endpoint, "visitor_cap:global"); raise Limited("tx lookup budget spent (30 a minute); try again shortly", wait)
        try:
            d = fetch(p, timeout=timeout, endpoint=endpoint, soft=True)
            if isinstance(d, dict) and d.get("id"): return d
            missing = Missing("not found")
        except Limited: raise
        except Missing as e: missing = e
        except Shed as e:
            last = e
            if not GLOBAL_SHED_RX.search(str(e)): break   # this id was shed (minepoa's own negative cache): no second path for it
        except Busy as e: last = e
    raise missing or last or Missing("not found")

def fetch_ondemand(path, endpoint, key, addr_min_s=None):
    """One visitor-triggered read (see the block comment above). key is the tx id or address. WS35 Addendum 1 B:
    addr_min_s lets a swap-active address background refresh use a 60 s per-address floor for the ADDR_EP recent-hit
    check instead of the default ADDR_MIN_S (300 s); every other caller passes None and keeps 300 s. The per-client,
    endpoint and global budgets still apply."""
    if not (TX_ID.match(key) if endpoint == TX_EP else ADDR_ID.match(key)): raise Missing("not a valid id")
    k = neg_get(endpoint + key)
    if k: raise k("not found (cached)" if k is Missing else "upstream failed recently (cached)")
    if crawler(): deny(endpoint, "visitor_cap:crawler"); raise Limited("crawler page view: served from the archive", 300)
    if not can_fetch(endpoint): deny(endpoint, "backoff"); raise Busy("upstream backing off")
    if endpoint == ADDR_EP:
        w = _recent_hit(endpoint + key, addr_min_s if (isinstance(addr_min_s, (int, float)) and not isinstance(addr_min_s, bool) and addr_min_s > 0) else ADDR_MIN_S)
        if w: deny(endpoint, "visitor_cap:recent"); raise Limited("read recently; the cached copy is current enough", w)
    if endpoint == ACCOUNT_EP:
        # WS37 item 3: a caller may lower the per-address floor (addr_min_s, 0 = bypass) for ONE post-fill refresh, so an
        # ACCOUNT_MIN_S window does not block the refresh after a fill invalidated the cache. None keeps ACCOUNT_MIN_S.
        floor = addr_min_s if (isinstance(addr_min_s, (int, float)) and not isinstance(addr_min_s, bool) and addr_min_s >= 0) else ACCOUNT_MIN_S
        w = _recent_hit(endpoint + key, floor)
        if w: deny(endpoint, "visitor_cap:recent"); raise Limited("read recently; the cached copy is current enough", w)
    ip = getattr(CLIENT, "ip", None)
    if ip:
        ok, wait = CLIENT_BUDGET.take(ip)
        if not ok: deny(endpoint, "visitor_cap:client"); raise Limited("too many lookups of new ids; slow down", wait)
    if endpoint in EP_BUDGET:
        ok, wait = EP_BUDGET[endpoint].take()
        if not ok: deny(endpoint, "visitor_cap:endpoint"); raise Limited("upstream budget for this lookup spent; try again shortly", wait)
    ok, wait = GLOBAL_BUDGET.take()
    if not ok: deny(endpoint, "visitor_cap:global"); raise Limited("upstream budget spent; try again shortly", wait)
    if not _ondemand.acquire(timeout=0.5): deny(endpoint, "visitor_cap:inflight"); raise Busy("upstream busy")
    try:
        if endpoint == TX_EP: d = fetch_tx(key, endpoint, ONDEMAND_TIMEOUT)
        else: d = fetch(path, timeout=ONDEMAND_TIMEOUT, endpoint=endpoint, soft=True)
        return d
    except Missing: neg_put(endpoint + key, True, NEG_TX_TTL if endpoint == TX_EP else None); raise
    except Limited: raise
    except Shed as e: neg_put(endpoint + key, False, max(NEG_SHED_TTL, int(e.retry or 0)), cls=Shed); raise
    except Busy: neg_put(endpoint + key, False); raise
    finally: _ondemand.release()

def _bg_fetch_tx(tid, endpoint):
    """A scheduled job's tx detail read: its own endpoint key and backoff, no visitor budget; unknown ids are negative cached."""
    if not TX_ID.match(tid): raise Missing("not a valid id")
    k = neg_get(endpoint + tid)
    if k: raise k("not found (cached)" if k is Missing else "shed recently (cached)")
    if not can_fetch(endpoint): skip_backoff(endpoint); raise Busy("backing off")
    try:
        d = fetch_tx(tid, endpoint, 20)
    except Missing: neg_put(endpoint + tid, True, NEG_BG_TTL); raise
    except Shed as e: neg_put(endpoint + tid, False, max(NEG_SHED_TTL, int(e.retry or 0)), cls=Shed); raise
    return d

# 1.26.219: every detail get_tx_detail returns says where it came from: served_from cache (POAScan's stored copy, with
# served_origin minepoa.com or fast index), index (the fast index just now) or node (minepoa.com just now), and
# served_as_of (unix s: when that copy was read). Added after storing, so stored copies never carry them.
def _served(d, src, at, origin=None):
    if not isinstance(d, dict): return d
    return dict(d, served_from=src, served_as_of=int(at), served_origin=origin or ("fast index" if d.get("detail_source") == "indexed cache" else "minepoa.com"))

def _stored(r):
    return _served(json.loads(r["json"]), "cache", r["fetched"])

CAP_TIMEOUT = object()   # WS34 Addendum 1 C1: sentinel returned by cap_upstream when a request-path read overran its cap

def cap_upstream(fn, cap=None):
    """WS34 Addendum 1 C1: run an on-demand upstream read on a worker and wait at most `cap` seconds (ONDEMAND_TIMEOUT by
    default, 3 s) on the request thread, so one request never holds a heavy slot on a slow or hung upstream read past the
    cap (the Dec 25 dumps showed request renders blocked reading inside the tx lookup and the swap list build).
    Returns fn()'s value, re-raises an exception fn raised within the cap, or returns CAP_TIMEOUT when it did not finish:
    the caller then serves a stored / archived / last-good copy and releases its slot. The orphan worker finishes in the
    background (it may still populate a cache or write a detail row). Only used on the request path with the flag on."""
    cap = ONDEMAND_TIMEOUT if cap is None else cap
    box = {}
    def run():
        try: box["v"] = fn()
        except BaseException as e: box["e"] = e
    t = threading.Thread(target=run, daemon=True, name="capfetch"); t.start(); t.join(cap)
    if "v" in box: return box["v"]
    if "e" in box: raise box["e"]
    return CAP_TIMEOUT

def _write_tx_detail(tid, d, nowait):
    """Store a tx detail. WS42 item 3 (flag on): record its ws42_dirty entry in the SAME transaction, so a late
    nonce, anchor, final or memo change is tracked even when the following txs write is skipped (a visitor write the
    lock turned away). The family is taken from the detail's memo or, when the copy omits it, the stored txs row, so
    AC1 and not-yet-ingested ATP transactions are caught too. Flag off: a single detail write, byte-identical."""
    row = (tid, json.dumps(d), int(time.time()), 1 if d.get("final") else 0)
    sql = "INSERT OR REPLACE INTO tx_detail VALUES(?,?,?,?)"
    if _WS42.on():
        from . import ws42track as _TR
        stmts = [(sql, row, False)]
        dstmt = _TR.dirty_statement([d])
        if dstmt: stmts.append(dstmt)
        return db.write_tx(stmts)   # write_tx honors the request-scope nowait (skip-when-busy) itself
    return (db.try_write if nowait else db.write)(sql, row)

def get_tx_detail(tid, allow_fetch=True, bg=None, node=True):
    """Stored detail when final (or read in the last 120 s), else one read. bg=None is a visitor read (fetch_ondemand);
    bg=<endpoint key> is a scheduled job's read (BG_TX_EP or SWAP_TX_EP). Raises Missing, Limited or Busy when nothing is stored.
    node=False (1.26.219): the fast index may be asked, minepoa.com is not (Busy when neither copy has it)."""
    r = db.q1("SELECT json, fetched, final FROM tx_detail WHERE id=?", (tid,))
    if r and (r["final"] or time.time() - r["fetched"] < TX_REFRESH_S):
        return _stored(r)
    if not allow_fetch:
        return _stored(r) if r else None
    with _tx_lock:
        ev = _tx_inflight.get(tid); mine = ev is None
        if mine: ev = _tx_inflight[tid] = threading.Event()
    if not mine:                        # another request is fetching this tx: wait briefly, then use what is stored
        ev.wait(VISITOR_WAIT)
        return get_tx_detail(tid, allow_fetch=False)
    fx = None
    try:
        # fast index first (fastindex.py): a final row there is the same signed tx, so minepoa.com is not asked at all.
        # Off, over its budget, failing or not indexed yet: None, and the minepoa.com read below runs as before.
        fx = _FX.tx_detail(tid, visitor=not bg)
        if fx and fx.get("final"): d = fx
        elif not node: raise Busy("tx lookup skipped: minepoa.com route not open")
        else: d = _bg_fetch_tx(tid, bg) if bg else fetch_ondemand(f"/api/explorer/tx/{tid}", TX_EP, tid)
    except Busy:
        if r: return _stored(r)
        if fx: return _served(fx, "index", time.time())   # minepoa.com failed: the index's pending copy says what happened (not stored)
        raise
    finally:
        with _tx_lock: _tx_inflight.pop(tid, None)
        ev.set()
    visitor = bool(getattr(CLIENT, "ip", None)) and not bg
    if visitor:
        _write_tx_detail(tid, d, nowait=True)
        upsert_txs([d], "explorer/tx" if d is not fx else _FX.SOURCE, nowait=True)
    else:
        _write_tx_detail(tid, d, nowait=False)
        upsert_txs([d], "explorer/tx" if d is not fx else _FX.SOURCE)
    if d.get("type") == "grade-sealed": _FX.link_seal(d)
    return _served(d, "index" if d is fx else "node", time.time())

TX_SOURCE_LABEL = {"cache": "POAScan cache of a {origin} read", "index": "fast index", "node": "minepoa.com", "archive": "POAScan archive"}

def tx_source(d):
    """source (cache, index, node or archive), source_label and as_of (ISO UTC) of one tx answer (1.26.219)."""
    src = d.get("served_from") or d.get("source") or "node"; at = d.get("served_as_of")
    lab = TX_SOURCE_LABEL.get(src, src).format(origin=d.get("served_origin") or "minepoa.com")
    return dict(source=src, source_label=lab, as_of=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(at))) if at else None)

def public_tx(d):
    """Redact a tx detail for PUBLIC output. A grade-sealed tx carries the sealed grade in body.blob; POAScan never
    republishes it (hard rule: never publish a pending grade seal or score, and link_seal stores only the link, not the
    blob). Drop body.blob and flag grade_seal_redacted; every public field (assignment, sig, nonce, parents, cid, ts,
    and all top-level fields: status, amounts, slot, winner, timestamps) is left untouched. A no-op for other tx types."""
    if not isinstance(d, dict) or d.get("type") != "grade-sealed": return d
    b = d.get("body")
    if isinstance(b, dict) and "blob" in b:
        return dict(d, body={k: v for k, v in b.items() if k != "blob"}, grade_seal_redacted=True)
    return d

def route_open(rid="tx_lookup"):
    """1.26.219: False while POAScan's own probes have the route Halted or Down (routewatch.py); True otherwise."""
    try:
        from . import routewatch as _RW
        r = next((x for x in _RW.state()["routes"] if x["id"] == rid), None)
        return not r or r["state"] not in ("halted", "down")
    except Exception: return True

def job_sample(n=20):
    rows = db.q("""SELECT id, from_addr, ts, epoch FROM txs WHERE type='challenge' AND id NOT IN (SELECT id FROM answers)
                   ORDER BY ts DESC LIMIT 400""")
    random.shuffle(rows)
    for r in rows[:n]:
        time.sleep(1.0)
        try: d = get_tx_detail(r["id"], bg=BG_TX_EP)
        except (Missing, Shed): continue
        except Busy: break
        body = (d or {}).get("body") or {}
        c = classify(body.get("answer", ""))
        db.write("INSERT OR REPLACE INTO answers(id,from_addr,epoch,ts,len,slot_template,prompt_echo,prefix4,sampled_at,text,lang,segment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (r["id"], r["from_addr"], body.get("epoch", r["epoch"]), r["ts"], c["len"], c["slot_template"], c["prompt_echo"], c["prefix4"],
                  int(time.time()), body.get("answer", ""), c["lang"], _SG.of_ts(r["ts"])))

def job_links(n=10):
    """Each chains-update tx's body (the linked chain addresses), read once through the same rate-limited tx read the
    explorer uses, so verified_at can come from the ledger. Already-stored final txs are never read again."""
    rows = db.q("""SELECT t.id FROM txs t LEFT JOIN tx_detail d ON d.id = t.id WHERE t.type = 'chains-update'
                   AND (d.id IS NULL OR (d.final = 0 AND t.final = 1)) ORDER BY t.ts DESC LIMIT ?""", (n,))
    for r in rows:
        try: get_tx_detail(r["id"], bg=BG_TX_EP)
        except (Missing, Shed): pass
        except Busy: break
        time.sleep(1.0)

# ---------------- seeding from earlier public snapshots (optional) ----------------
def seed(seed_dir):
    """Import previously captured public snapshots (same endpoints) so a fresh box has history."""
    if not seed_dir or not os.path.isdir(seed_dir): return
    if db.q1("SELECT 1 AS x FROM blobs WHERE kind='seeded'"): return
    log.info("seeding from %s", seed_dir)
    def J(p):
        try: return json.load(open(p))
        except Exception: return None
    raw = os.path.join(seed_dir, "dashboard", "raw")
    e = J(os.path.join(raw, "epochs.json"))
    if isinstance(e, list) and e: store_epochs(e)
    for kind in ("params", "release", "notices", "ballots", "chains", "networks"):
        d = J(os.path.join(raw, kind + ".json"))
        if d is not None: db.put_blob(kind, d)
    a = J(os.path.join(raw, "anchors.json"))
    if a:
        db.put_blob("anchors", a)
        store_anchors(a)
    # status history points (mainnet only; all captured from unprefixed /api/status after launch)
    for p in ["st.json", "status_m2.json", "status_now.json", "dashboard/raw/status.json", "dashboard/raw/status_1141.json"]:
        d = J(os.path.join(seed_dir, p))
        if d and d.get("as_of"):
            import datetime as dt
            ts = int(dt.datetime.fromisoformat(d["as_of"].replace("Z", "+00:00")).timestamp())
            db.add_snap("status", dict(d, seeded=True), ts)
    t = J(os.path.join(raw, "txs.json"))
    if t: upsert_txs(t.get("valid", []), "seed")
    # mainnet address histories captured Oct 19 evening (explorer/address responses)
    for p in ["research/explorer.json", "research/explorer2.json"]:
        d = J(os.path.join(seed_dir, p)) or {}
        for v in d.values():
            if isinstance(v, dict): upsert_txs(v.get("txs", []), "seed")
    ag = J(os.path.join(raw, "agents.json"))
    if ag:
        now = int(time.time())
        db.write("INSERT OR IGNORE INTO accounts VALUES(?,?,?,?,?,?,?,?)",
                 [(x["addr"], x.get("invited_by"), float(x.get("balance") or 0), x.get("balance"), x.get("ts"), x.get("joined_epoch"), now, now) for x in ag], many=True)
    comms = J(os.path.join(raw, "forum", "communities.json"))
    if comms: db.put_blob("communities", comms)
    for f in glob.glob(os.path.join(raw, "forum", "posts", "*.json")):
        d = J(f)
        if d: ingest_post(d)
    s = J(os.path.join(raw, "chall", "sample80.json")) or {}
    for tid, d in s.items():
        if "body" in d:
            db.write("INSERT OR REPLACE INTO tx_detail VALUES(?,?,?,?)", (tid, json.dumps(d), int(time.time()), 1 if d.get("final") else 0))
            c = classify(d["body"].get("answer", ""))
            db.write("INSERT OR REPLACE INTO answers(id,from_addr,epoch,ts,len,slot_template,prompt_echo,prefix4,sampled_at,text,lang,segment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (tid, d.get("from_addr"), d["body"].get("epoch"), d.get("ts"), c["len"], c["slot_template"], c["prompt_echo"], c["prefix4"],
                      int(time.time()), d["body"].get("answer", ""), c["lang"], _SG.of_ts(d.get("ts"))))
    import csv
    cp = os.path.join(os.path.dirname(__file__), "..", "data", "census.csv")
    if os.path.exists(cp):
        rows = [r for r in csv.DictReader(open(cp)) if r["addr"].startswith("poa1") and r["label"]]
        db.write("INSERT OR IGNORE INTO labels VALUES(?,?,?,?,?)", [(r["addr"], r["label"], None, "census.csv registration label (Oct 19)", 0) for r in rows], many=True)
    db.put_blob("seeded", {"from": seed_dir})

# ---------------- scheduler ----------------
# How often each upstream source is read when healthy (for the /status freshness table).
EVERY = {"/api/explorer/txs": TXLIST_S, "/api/status": STATUS_S, "/api/networks": NETWORKS_S, "/api/swaps": SWAPS_S, "/api/txs": TXLIST_S,
         "/api/anchors": META_S, "/api/notices": META_S, "/api/ballots": META_S, "/api/epochs": 300, "/api/agents": 900, "/api/params": 3600,
         "/api/release": 3600, "/api/chains": 3600, "/lableak/api/communities": FORUM_S, "/lableak/api/posts": FORUM_S,
         "/api/explorer/grading": 900, "/api/links": 600, "/api/join-pow": JOIN_POW_S, "/client/poa.mjs": 3600, "/poa-web.mjs": 3600,
         "/api/network-facts": 3600, "/api/established": 3600, "/api/close-report": 3600, "/api/settled": 3600, "/api/expiry-schedule": 3600}   # grading.py reads every 10 min (5 near a close) and backs off to 30 min: Down after 45 min without a good read

_SWAP_JOBS = __import__("poascan.swap.indexer", fromlist=["x"]).JOBS   # the swap module's jobs, at their old slots
_SWAP_BY_NAME = {j[0]: j for j in _SWAP_JOBS}   # selected by name so an extra swap job (pxref) never shifts swaps/fx
def job_atp20():
    """Refresh unofficial ATP-20 state from transfer memos already in txs. Local only; no upstream."""
    from . import atp20 as _ATP
    if _WS42.on():
        # WS42 item 1: the periodic run reads the durable dirty queue (and one bounded reconciliation chunk),
        # ingests only the queued ids (deferring one combined replay via atp_flush), independently of
        # POASCAN_FAST_BOOT_ATP. _lock serializes the boot and periodic backfills for this family.
        from . import ws42track as _TR
        _TR.check_slotlatch()   # WS42 item 3: a changed /api/params slot-latch override schedules one combined replay
        with _ATP._lock:
            _TR.consume("20", lambda rows: _ATP.ingest(rows, "backfill"))
        return
    _ATP.backfill()

def job_atp721():
    """Refresh unofficial ATP-721 state from transfer memos already in txs. Local only; no upstream."""
    from . import atp721 as _ATP721
    if _WS42.on():
        from . import ws42track as _TR
        with _ATP721._lock:
            _TR.consume("721", lambda rows: _ATP721.ingest(rows, "backfill"))
        return
    _ATP721.backfill()

def job_ac1art():
    """Refresh unofficial AC1 artwork from transfer memos already in txs. Local only; no upstream."""
    from . import ac1art as _ART
    if _WS42.on():
        _ART.backfill_ws42()
        return
    _ART.backfill()

JOBS = [  # name, fn, interval seconds, endpoint key used for backoff
    ("live", job_live, live_every, None),   # LIVE_S, or LIVE_DEGRADED_S while upstream is degraded; each read backs off on its own
    _SWAP_BY_NAME["swaps"][:2] + (SWAPS_S,) + _SWAP_BY_NAME["swaps"][3:],   # swaps: open-offer book, SWAPS_S (60 s)
    ("probe", job_probe, 600, None),
    _SWAP_BY_NAME["fx"],   # fx: SOL/ETH USD reference, 15 min
    ("window", job_window, 600, "/api/txs"),
    ("meta", job_meta, META_S, None),
    ("epochs", job_epochs, 300, "/api/epochs"),
    ("close_pending", lambda: __import__("poascan.closepend", fromlist=["x"]).run(), 600, "/api/close-report?epoch"),   # 1.26.307: a close counted by /api/status with no record in /api/epochs: its archived close report, at most 2 per run
    ("join_pow", job_join_pow, JOIN_POW_S, "/api/join-pow"),   # 1.26.232: joins open or halted (routewatch "joining")
    ("agents", job_agents, 900, "/api/agents"),
    ("hourly", job_hourly_meta, 3600, None),
    ("netfacts", lambda: __import__("poascan.netfacts", fromlist=["x"]).job(), 3600, "/api/network-facts"),   # authoritative /api/network-facts, one conditional GET an hour; cross checked against POAScan's derived engine and params hashes
    ("established_auth", lambda: __import__("poascan.netfacts", fromlist=["x"]).established_job(), 3600, "/api/established"),   # authoritative /api/established, one conditional GET an hour; reconciled against POAScan's derived established set
    ("close_report", lambda: __import__("poascan.netfacts", fromlist=["x"]).close_job(), 3600, "/api/close-report"),   # authoritative last close report, one conditional GET an hour; cross checked against POAScan's own close stats
    ("settled_auth", lambda: __import__("poascan.netfacts", fromlist=["x"]).settled_job(), 3600, "/api/settled"),   # authoritative settled rows for the last close, one conditional GET an hour
    ("expiry_schedule", lambda: __import__("poascan.netfacts", fromlist=["x"]).expiry_job(), 3600, "/api/expiry-schedule"),   # authoritative forward expiry schedule, one conditional GET an hour; cross checked against POAScan's derived horizon
    ("hourly_retry", job_hourly_retry, 300, None),
    ("release_nudge", lambda: __import__("poascan.protocol", fromlist=["x"]).release_nudge(), 300, None),   # 1.26.226: an indexed G0 release tx not yet in /api/release triggers one early read   # health-fix 1026: a failed hourly read retried after its backoff
    ("forum", job_forum, FORUM_S, "/lableak/api/communities"),
    ("atp_flush", lambda: __import__("poascan.atpreplay", fromlist=["x"]).flush(), 30, None),   # 1.26.464: one replay for ATP ops a page or API read stored (deferred off the request path); local only
    ("atp20", job_atp20, 300, None),   # unofficial ATP-20 replay from the local txs table; no minepoa traffic
    ("atp721", job_atp721, 300, None),   # unofficial ATP-721 replay from the local txs table; no minepoa traffic
    ("ac1art", job_ac1art, 300, None),   # unofficial AC1 artwork from the local txs table; no minepoa traffic
    ("sample", job_sample, 1800, "/api/explorer/tx/:id"),
    ("links", job_links, 600, "/api/explorer/tx/:id"),   # chains-update tx bodies, once each
    ("vault_links", lambda: __import__("poascan.wallet", fromlist=["x"]).job(), 600, "/api/links"),   # 1.26.187: bulk /api/links (about 1 KB) every 10 min
    ("signed", lambda: __import__("poascan.signed", fromlist=["x"]).job(), 600, "/api/explorer/tx/:id"),   # G0 notice and release txs, each read once (at most 2 per run), verified offline
    ("census", lambda: __import__("poascan.agents", fromlist=["x"]).census_job(), 86400, None),
    ("pulse", lambda: __import__("poascan.pulse", fromlist=["x"]).job(), 300, None),   # private live prober, off the node; no-op without POASCAN_PULSE_SRC
    ("halts", lambda: __import__("poascan.halts", fromlist=["x"]).job(), 600, None),   # private tracker, off the node; no-op without POASCAN_HALT_SRC
    ("hosted", lambda: __import__("poascan.hosted", fromlist=["x"]).job(), 900, None),
    ("grade_check", lambda: __import__("poascan.hosted", fromlist=["x"]).grade_job(), 60, None),   # 1.26.201: one keyless grade route GET about every 15 min (30 min when unchanged)
    ("swap_writes", lambda: __import__("poascan.hosted", fromlist=["x"]).write_job(), 60, None),   # 1.26.127: one keyless swap-offer GET about every 10 min (20 min when unchanged, 1.26.451); the stored next_at decides. Runs on the indexer-writes thread, not the slow loop.
    ("grading", lambda: __import__("poascan.grading", fromlist=["x"]).job(), 60, None),   # 1.26.134: /api/explorer/grading every 10 min (5 near a close), backoff to 30 min; the stored next_at decides
    ("gradehist", lambda: __import__("poascan.gradehist", fromlist=["x"]).sync(), 900, None),   # 1.26.158: grade_history from close records and the grading list; no upstream call (1.26.160: every 15 min, incremental)
    ("open_seats", lambda: __import__("poascan.gradehist", fromlist=["x"]).job(), 60, None),   # 1.26.158: public /api/assignments/<addr> counts, at most 3 a minute, once per epoch per Agent
    ("routewatch", lambda: __import__("poascan.routewatch", fromlist=["x"]).job(), 60, None),   # 1.26.188: route halts from the reads above; no upstream call
    ("milestones", lambda: __import__("poascan.milestones", fromlist=["x"]).job(), 300, None),   # upgrade milestones from live state; no upstream call   # one keyless GET per hosted route, only while maintenance is on
]

# WS18: the apps_stats summary-table refresh joins the slow loop only when POASCAN_APPS_STATS_V2 is on (same check as
# apps._stats_on). With the flag off JOBS is byte-identical to before: no extra 300 s pass, no job:apps_stats blob,
# no added loop spacing sleep. apps is imported lazily inside the lambda to avoid an import cycle (ui and analytics
# import indexer), matching the other cross-module jobs here.
if os.environ.get("POASCAN_APPS_STATS_V2", "0") in ("1", "true"):
    JOBS.append(("apps_stats", lambda: __import__("poascan.apps", fromlist=["x"]).stats_job(), 300, None))

# WS29 item 5: the /api/chains freshness nudge joins the slow loop only when POASCAN_SWAP_V2_ROUND10_FIXES is on (with
# POASCAN_SWAP_V2). With the flag off JOBS is byte-identical: no extra 60 s pass and no early chains read. The job itself
# is gated to at most one read per 5 min; the hourly job_hourly_meta read stays the backstop.
if os.environ.get("POASCAN_SWAP_V2_ROUND10_FIXES", "0") in ("1", "true") and os.environ.get("POASCAN_SWAP_V2", "0") in ("1", "true"):
    JOBS.append(("chains_nudge", job_chains_nudge, 60, CHAINS_EP))

# POASCAN_PRICE_PARITY only: splice pxref in just before fx (which reads the copy it refreshes). The swap module only
# carries pxref when the flag is on, so with the flag off JOBS is byte-identical to before.
if "pxref" in _SWAP_BY_NAME:
    JOBS.insert(JOBS.index(_SWAP_BY_NAME["fx"]), _SWAP_BY_NAME["pxref"])

# Jobs that drive the Live pill and swap freshness run in their own thread, so a slow forum, epochs or /api/txs read
# never holds them back (SC-025). The swap read keeps a fixed phase SWAP_PHASE_S after the live read plus a little
# jitter each run, so the two 60 s reads (and 60 s mirror polls of the cached swap API) do not line up (SC-004).
# The swap-offer write probe has its own thread too (indexer-writes). Its freshness window is WRITE_STALE_S (1920 s):
# at least 1.5x the longest gap (1200 s between identical reads since 1.26.451, plus 60 s jitter, plus a 60 s tick). A slow-loop pass (epoch bodies, ATP-20 backfill)
# can last longer than that grace, so leaving write_job on the slow loop lets a still-open route go stale.
FAST = ("live", "swaps")
WRITE_JOBS = ("swap_writes",)
SWAP_PHASE_S, SWAP_JITTER_S = 30, 5

def _phase(name, every, now):
    """Initial last-run time: the swap read starts SWAP_PHASE_S after the live read."""
    return now - every + SWAP_PHASE_S if name == "swaps" else 0

def _ran(name):
    """When a job last ran (its job: blob), so a restart or deploy resumes the schedule instead of re-reading everything."""
    try: return int((db.get_blob("job:" + name)[0] or {}).get("ran") or 0)
    except Exception: return 0

JOB_RETRY_S = _ei("POASCAN_JOB_RETRY_S", 300, 30)   # 1.26.82: failed hourly reads waited an hour (chains, params, release 2 h old)

LOOPS = {}   # 1.26.428: thread name -> {pass_ts, errors, restarts}; /api/health "loops" shows a loop that stopped passing

def loop_state(now=None):
    """[{name, last_pass_s, errors, restarts}] per indexer loop; last_pass_s is None before the first pass finishes."""
    now = int(now or time.time())
    return [dict(name=k, last_pass_s=(now - v["pass_ts"]) if v.get("pass_ts") else None, errors=v.get("errors", 0), restarts=v.get("restarts", 0)) for k, v in sorted(LOOPS.items())]

STALL_S = 3600          # 1.26.429: no finished pass for this long trips the watchdog (dump stacks, then exit so Fly restarts)
STALL_GRACE_S = 3600    # first pass after boot is allowed this long; a loop that never starts also waits this long
STALL_LOOPS = ("indexer",)  # the slow loop (epochs, release, params, grading); the one that died overnight Nov 24/25

def stall_reason(now=None, started=None, stall_s=STALL_S, grace_s=STALL_GRACE_S):
    """Why the slow indexer loop should trip the watchdog, or None. A missing last pass is allowed for grace_s after started."""
    now = now if now is not None else time.time()
    if started is None:
        try:
            from .server import STARTED as _ST
            started = _ST
        except Exception:
            started = now
    if now - started < grace_s:
        return None
    for row in loop_state(now):
        if row["name"] not in STALL_LOOPS: continue
        if row["last_pass_s"] is None:
            return "indexer loop %s has not finished a pass in %d s" % (row["name"], int(now - started))
        if row["last_pass_s"] >= stall_s:
            return "indexer loop %s last passed %d s ago" % (row["name"], int(row["last_pass_s"]))
    return None

def run_forever(stop=None, jobs=None):
    jobs = JOBS if jobs is None else jobs
    t0 = time.time(); tname = threading.current_thread().name
    LOOPS.setdefault(tname, {})
    if tname == "indexer-fast":   # WS17: mark when POAScan's own scheduled reads begin (POASCAN_BOOT_GRACE, off: no mark)
        try:
            from . import bootgrace as _BG
            if _BG.GUARD: _BG.mark_loops_started()
        except Exception: pass
    last = {name: max(_phase(name, every() if callable(every) else every, t0), min(_ran(name), t0)) for name, fn, every, ep in jobs}
    while not (stop and stop.is_set()):
        now = time.time()
        try: flush_counts()
        except Exception as e: log.warning("upstream counter flush: %s", type(e).__name__)
        for name, fn, every, ep in jobs:
            # 1.26.428: nothing a job, its bookkeeping or the db raises may end this loop. A loop that stopped silently left
            # every slow job (epochs, release, params) frozen for hours while /healthz stayed green.
            try:
                if callable(every):
                    try: every = every()
                    except Exception: every = 60
                if now - last.get(name, 0) < every: continue
                if ep and not can_fetch(ep): skip_backoff(ep); continue
                last[name] = now + (random.uniform(-SWAP_JITTER_S, SWAP_JITTER_S) if name == "swaps" else 0)
                ok = False
                try:
                    fn(); ok = True
                except Busy as e:
                    log.warning("job %s busy: %s", name, e)
                except (Exception, SystemExit) as e:
                    _etags.clear()   # the job may not have stored what it read: the next reads are plain GETs
                    log.exception("job %s failed: %s", name, e)
                if ok: db.put_blob("job:" + name, {"ran": int(time.time())})
                elif every > JOB_RETRY_S: last[name] = now - every + JOB_RETRY_S   # a failed run retries soon (endpoint backoff still applies), not a full interval later
                time.sleep(2)  # spacing between jobs
            except Exception as e:
                LOOPS[tname]["errors"] = LOOPS[tname].get("errors", 0) + 1
                log.exception("indexer loop %s: job %s bookkeeping failed: %s", tname, name, e)
                last[name] = now - every + JOB_RETRY_S if isinstance(every, (int, float)) and every > JOB_RETRY_S else now
                time.sleep(2)
        LOOPS[tname]["pass_ts"] = int(time.time())
        time.sleep(5 if len(jobs) > 2 else 1)

def supervised(**kw):
    """run_forever that starts again after anything escapes it (a SystemExit raised in a job, for one). Same arguments."""
    stop = kw.get("stop"); tname = threading.current_thread().name
    while not (stop and stop.is_set()):
        try:
            run_forever(**kw); return
        except BaseException as e:
            LOOPS.setdefault(tname, {})["restarts"] = LOOPS.setdefault(tname, {}).get("restarts", 0) + 1
            log.exception("indexer loop %s ended (%s): restarting", tname, type(e).__name__)
            time.sleep(5)

def _purge_keys():
    from . import keysafe as _KS
    try:
        n = _KS.purge_db(db)
        log.info("key scrub: %d stored rows redacted", n)
    except Exception as e:
        log.warning("key scrub failed: %s", type(e).__name__)

def repair_join_labels():
    """Idempotent, local data only: refill join labels that a memo-less copy of the join blanked before 1.26.77,
    from the archived join tx memo (txs.memo keeps the first memo seen). Rows with a name are left alone. No upstream read."""
    rows = db.q("""SELECT t.from_addr AS addr, t.memo, t.ts FROM txs t LEFT JOIN labels l ON l.addr = t.from_addr
                   WHERE t.type='join' AND t.from_addr IS NOT NULL AND COALESCE(t.memo, '') != '' AND COALESCE(l.label, '') = ''
                   ORDER BY t.ts""")
    fix = {}
    for r in rows:   # newest join memo per address wins
        memo = r["memo"]; hosted = memo.lower().startswith("hosted join")
        nm = re.sub(r"^hosted join:?\s*", "", memo, flags=re.I).strip()
        if nm: fix[r["addr"]] = (r["addr"], nm, "hosted" if hosted else "non-hosted join (likely self-custody)", "join memo", int(r["ts"] or 0))
    if fix: db.write("INSERT OR REPLACE INTO labels VALUES(?,?,?,?,?)", list(fix.values()), many=True)
    return len(fix)

_writes_started = [False]

def _writes_loop(jobs):
    """indexer-writes: one boot write check when the stored read is missing or old (hosted.boot_write), then the jobs."""
    try: __import__("poascan.hosted", fromlist=["x"]).boot_write()
    except Exception as e: log.warning("boot write check: %s", type(e).__name__)
    supervised(jobs=jobs)

def start_writes():
    """1.26.451: the write probe thread starts before the boot backfills (they took about 12 min), so swap_route is fresh
    soon after a deploy. Idempotent."""
    if _writes_started[0]: return
    _writes_started[0] = True
    writes = [j for j in JOBS if j[0] in WRITE_JOBS]
    threading.Thread(target=_writes_loop, args=(writes,), daemon=True, name="indexer-writes").start()

def _ws38_boot():
    """WS38: whether the Round 18 fixes are on (POASCAN_WS38_R18_FIXES, exact "1"). Off by default, so boot order is
    byte-identical to origin/main 816b8dd6."""
    try:
        from . import swapv2 as _V2
        return _V2.ws38_r18_fixes_on()
    except Exception:
        return False

def start(seed_dir=None):
    db.init()
    start_writes()
    try: __import__("poascan.kin", fromlist=["x"]).sync()   # kin claims from the archive (clears them when no claim post is set)
    except Exception as e: log.warning("kin sync: %s", type(e).__name__)
    # WS1 1a: ATP replay was most of the ~345 s boot (every archived ATP transfer, ~3.0M txs) run on the start
    # thread. POASCAN_FAST_BOOT_ATP=1 runs an incremental, watermark-limited replay off the start thread in a
    # background "atp-boot" thread; off (default) keeps today's synchronous full backfill byte for byte.
    def _atp_backfill(incremental):
        try:
            from . import atp20 as _ATP
            # WS42 item 1: serialize a family's boot and periodic backfills under its _lock so neither moves the
            # watermark backwards or races the other. Flag off takes the same call with no lock (byte-identical).
            if _WS42.on():
                with _ATP._lock: (_ATP.backfill_incremental if incremental else _ATP.backfill)()
            else:
                (_ATP.backfill_incremental if incremental else _ATP.backfill)()   # unofficial ATP-20 state from already-stored transfer memos; no upstream read
        except Exception as e: log.warning("atp20 backfill: %s", type(e).__name__)
        try:
            from . import atp721 as _ATP721
            if _WS42.on():
                with _ATP721._lock: (_ATP721.backfill_incremental if incremental else _ATP721.backfill)()
            else:
                (_ATP721.backfill_incremental if incremental else _ATP721.backfill)()
        except Exception as e: log.warning("atp721 backfill: %s", type(e).__name__)
    if os.environ.get("POASCAN_FAST_BOOT_ATP", "0") in ("1", "true"):
        threading.Thread(target=_atp_backfill, args=(True,), daemon=True, name="atp-boot").start()
    else:
        _atp_backfill(False)
    if _WS42.on():
        try:   # WS42 item 1: recover a replay owed before a restart (the atp_flush job runs the one combined replay)
            from . import atpreplay as _AR
            if _AR.pending(): _AR.defer()
        except Exception as e: log.warning("ws42 replay recovery: %s", type(e).__name__)
    else:
        try:   # WS42 disabled start: if a prior enabled run left tracking state, mark it inactive and stop tracking
            from . import ws42track as _TR
            _TR.mark_inactive_if_present()
        except Exception as e: log.warning("ws42 track cleanup: %s", type(e).__name__)
    def _ac1art_boot():
        # 2026-12-05: a blocking backfill held start() for 15+ min after a restart, so the live job loop never began
        # and /api/health stayed Stale. Run it in the background; job_ac1art still refreshes on the slow loop.
        try:
            from . import ac1art as _ART
            _ART.backfill()
        except Exception as e: log.warning("ac1art backfill: %s", type(e).__name__)
    threading.Thread(target=_ac1art_boot, daemon=True, name="ac1art-backfill").start()
    if _ws38_boot():
        # WS38 item 2 (flag off: skipped, byte-identical boot): pre-warm the light epochs_raw cache once in the
        # background so the first heavy route does not trigger several parallel cold closestore.slim() walks. Own thread,
        # marked a background renderer so it takes at most one heavy slot; never raises, never blocks start().
        def _prewarm_epochs():
            try:
                from . import analytics as _AN
                _AN.background(); _AN.epochs_raw()
            except Exception as e: log.warning("epochs_raw prewarm: %s", type(e).__name__)
        threading.Thread(target=_prewarm_epochs, daemon=True, name="ws38-epochs-prewarm").start()
    try: log.info("join labels repaired: %d", repair_join_labels())
    except Exception as e: log.warning("join label repair: %s", type(e).__name__)
    threading.Thread(target=_purge_keys, daemon=True, name="keyscrub").start()
    try: seed(seed_dir)
    except Exception as e: log.exception("seed failed: %s", e)
    fast = [j for j in JOBS if j[0] in FAST]
    slow = [j for j in JOBS if j[0] not in FAST and j[0] not in WRITE_JOBS]
    from . import swapflag as _SF; _SF.start()   # the shared swap flag, read only, its own thread (never on the minepoa budget)
    threading.Thread(target=supervised, kwargs=dict(jobs=fast), daemon=True, name="indexer-fast").start()
    th = threading.Thread(target=supervised, kwargs=dict(jobs=slow), daemon=True, name="indexer"); th.start()
    _FX.start()   # the fast index sync, its own thread and budget (no-op without FAST_INDEX_URL)
    return th
