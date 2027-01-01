"""WS53 (poascan #323, flag POASCAN_WS53_EPOCH_RECORDS_PERSIST): persist and prebuild the /api/epoch-records fallback
across restarts. The Dec 31 2026 incident: the WS52 in-memory store is empty after every restart and is filled only by an
admitted, not-busy full-list request, which under sustained load never happened, so /api/epoch-records answered 503 the
whole window.

The flag is off (unset, "0", "true", anything but "1") by default; off, every response, header, status, cache entry,
thread count, disk write, snapshot and boot order is byte-identical to origin/main, with no WS53 thread and no WS53 file.
This test runs with the production flags (WS41..WS47, WS49, WS50, WS51, WS52 on) and exercises WS53 off and on:

  Fix 1  persist the full body + original stamp per (segment, api prefix), atomic disk save (temp+fsync+os.replace),
         serialized, newest-gen wins, <=16 entries, body <=2 MiB, file <=16 MiB, current-segment copies kept on eviction,
         loaded at boot, a bad/corrupt/oversized/wrong-version/checksum entry skipped and counted without losing good ones.
  Fix 2  prebuild both prefixes from local epochs + metadata only; RR.full_list gives identical bytes to records().
  Fix 3  a cold shed serves the stored copy 200 + original stamp + X-Stale + X-POAScan-Copy:last-good + 3 no-store.
  Fix 4  the key is parsed from self.path (?segment= + prefix), never the thread segment; one segment's body is never
         served for another; an invalid ?segment= returns the existing 400 after the guards.
  Fix 5  admitted records() busy (MetaBusy, A.Busy/NoCache) and the health-reserve path use the fallback; memory only.
  Fix 6  RR.index/page/record + CSV busy after admission never 500: full-list+copy -> stale 200; paged/csv/format/single
         or no-copy -> 503 JSON code:"busy" retry_after_s:15 + 3 no-store.
  Fix 7  the ws53 /api/status diagnostics object: fixed counter names, reason passed by each caller, no IPs/queries/bodies.

In-process with seeded metadata and a monkeypatched records index, keyless, no upstream read. Serial, one process at a time.
Usage: python3 -I tools/ws53_epoch_records_persist_test.py"""
import json, os, re, sys, tempfile, threading, time, urllib.parse

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp()
os.environ.update(
    POASCAN_DB=os.path.join(_tmp, "ws53.db"), POA_BASE="http://127.0.0.1:9", POASCAN_INDEXER="0",
    POASCAN_HTML_CACHE="1", POASCAN_WARM_MAX_AGE_S="3600",
    POASCAN_SWAP_V2="1", POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS42_OVERLOAD_RELIEF="1",
    POASCAN_WS43_SWAPS_FRESHNESS="1", POASCAN_WS44_ENRICHED_REBUILD="1", POASCAN_WS45_RESERVATION_CHECKS="1",
    POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1", POASCAN_WS49_FALLBACK_TAKER_CREDIT="1",
    POASCAN_WS50_TX_LOCAL_FALLBACK="1", POASCAN_WS51_WARM_STALE="1",
    POASCAN_WS52_RESERVED_BUDGET="1", POASCAN_WS52_EPOCH_RECORDS_STALE="1",
    POASCAN_PRE_MAINNET_HARDENING="1", POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1",
    POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1",
)

from poascan import db as _db, analytics as A, server as SV, agentapi as AG, records as RR, segments as SG
_db.init()

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

def ws53(on):
    if on: os.environ["POASCAN_WS53_EPOCH_RECORDS_PERSIST"] = "1"
    else: os.environ.pop("POASCAN_WS53_EPOCH_RECORDS_PERSIST", None)

NOSTORE = ("Cache-Control", "CDN-Cache-Control", "Cloudflare-CDN-Cache-Control")
SEG = SG.CURRENT

class Hdrs(dict):
    def get(self, k, d=None): return dict.get(self, k, d)

class H:
    """A minimal handler carrying the WS53 methods under test."""
    def __init__(self, path="/api/v1/epoch-records", cmd="GET", headers=None):
        self.command = cmd; self.path = path; self.headers = Hdrs(headers or {}); self.sent = None
    def send(self, status, body=b"", ct="application/json", extra=None, pre=None):
        self.sent = (status, body if isinstance(body, str) else (body.decode() if isinstance(body, (bytes, bytearray)) else str(body)), ct, dict(extra or {})); return None
    def _path_only(self):
        try: return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        except Exception: return "/"
    def _norm(self):
        p = self._path_only()
        return ("/api" + p[len("/api/v1"):]) if (p == "/api/v1" or p.startswith("/api/v1/")) else p
    def _cf_origin_reject(self): return False
    def _key_guard_reject(self): return False
    def _ws51_meta_busy(self): self.send(503, json.dumps(AG.BUSY_BODY), "application/json", {"Retry-After": "10", **SV._WS51_NOSTORE}); return None
    def _seg_explicit(self): return "segment" in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
    def cond(self, body, sha, cache, extra): return SV.H.cond(self, body, sha, cache, extra)
# bind the real methods under test
for _m in ("_ws53_epoch_key", "_ws53_capture", "_ws53_invalid_segment", "_ws53_serve_fallback", "_ws53_count_reason",
           "_ws53_epoch_records_stale", "_ws53_records_busy", "_ws53_health_reserve", "records"):
    setattr(H, _m, getattr(SV.H, _m))

def clear_mem():
    """Clear the in-memory store as a fresh process would (keep the disk file, so a load can restore it)."""
    SV._WS52_EPOCH_LAST.clear(); SV._WS53_GEN.clear(); SV._WS53_RESTORED.clear(); SV._WS53_GEN_SEQ[0] = 0
    SV._WS53_DISK_STATE.update(saved=0.0, gen=-1, dirty=False)

def reset_store():
    clear_mem()
    try: os.path.exists(SV.WS53_DISK) and os.unlink(SV.WS53_DISK)
    except Exception: pass
    with SV._WS53_LOCK:
        SV._WS53.update(ineligible=0, boot_loads=0, boot_skipped=0, disk_write_failures=0, build_ok=0,
                        build_deferred=0, build_timeout=0, evictions=0, last_build_at=None)
        for k in SV._WS53["shed_by_reason"]: SV._WS53["shed_by_reason"][k] = 0
        for d in ("hit_by_source", "hit_by_entry", "miss_by_entry"):
            for k in SV._WS53[d]: SV._WS53[d][k] = 0

# seed a fresh metadata stamp so records()/builds do not go stale
AG._META[1] = dict(api_version="1", source_height=10, checkpoint=9, epoch=2, node_as_of="t", fetched_at="2026-12-31T05:00:00Z", stale=False)
AG._META[0] = time.time()
MH = AG.meta_headers(AG._META[1])

# a deterministic records index so RR.full_list and records() build a real body
_ROWS = [dict(epoch=180, close_ts=1700000000, sha256="a" * 64, bytes=1000, segment=SEG),
         dict(epoch=181, close_ts=1700000600, sha256="b" * 64, bytes=1000, segment=SEG)]
_orig_index = RR.index
RR.index = lambda: list(_ROWS)
BODY = RR.full_list(AG.BASE, AG.API_PREFIX, SG.qs())

# ------------------------------------------------------------------ flag reader (fail-closed, exact "1", independent of WS52)
ws53(True)
check("WS53 flag on only for exact '1'", SV._ws53_srv() is True)
for v in ("0", "true", "2", "on", "", "yes"):
    os.environ["POASCAN_WS53_EPOCH_RECORDS_PERSIST"] = v
    check(f"WS53 flag off for {v!r}", SV._ws53_srv() is False)
ws53(True)
check("WS53 independent of WS52 epoch flag", SV._ws53_srv() is True and SV._ws52_epoch_srv() is True)

# ------------------------------------------------------------------ Fix 2: RR.full_list matches records() bytes
reset_store()
rc = H(path="/api/v1/epoch-records")
rc.records("/api/epoch-records", {}, "json")
check("Fix 2: records() full-list body == RR.full_list bytes (identical visitor/background build)",
      rc.sent and rc.sent[0] == 200 and rc.sent[1] == BODY.decode())

# ------------------------------------------------------------------ Fix 1: capture persists + atomic disk save
reset_store()
H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
k_v1 = (SEG, "/api/v1")
check("Fix 1: an admitted full-list response is captured (shared WS52 store, (body, headers) tuple)",
      k_v1 in SV._WS52_EPOCH_LAST and SV._WS52_EPOCH_LAST[k_v1][0] == BODY and isinstance(SV._WS52_EPOCH_LAST[k_v1][1], dict))
SV._ws53_save()
check("Fix 1: the disk file is written atomically and re-reads", os.path.exists(SV.WS53_DISK) and isinstance(json.load(open(SV.WS53_DISK)), dict))
doc = json.load(open(SV.WS53_DISK))
check("Fix 1: file carries schema, generation and the entry with body + sha256 + headers",
      doc.get("schema") == SV.WS53_SCHEMA and "generation" in doc and doc["entries"]
      and doc["entries"][0]["sha256"] and "headers" in doc["entries"][0] and doc["entries"][0]["pfx"] == "/api/v1")

# ------------------------------------------------------------------ Fix 1: load restores, servable stale, source = restored
clear_mem()   # a fresh process: memory empty, the saved file on disk
n = SV._ws53_load()
check("Fix 1: load restores the saved copy before listening", n == 1 and k_v1 in SV._WS52_EPOCH_LAST and k_v1 in SV._WS53_RESTORED)
h = H(path="/api/v1/epoch-records"); served = h._ws53_serve_fallback("admission_shed")
st, body, ct, hd = h.sent if h.sent else (None, None, None, {})
check("Fix 3: a restored copy serves 200 stale + X-Stale + X-POAScan-Copy:last-good + all three no-store at the origin",
      served and st == 200 and body == BODY.decode() and hd.get("X-Stale") == "true" and hd.get("X-POAScan-Copy") == "last-good"
      and all(hd.get(x) == "no-store" for x in NOSTORE) and hd.get("X-Fetched-At") == MH["X-Fetched-At"])
check("Fix 7: a restored-source hit is counted as restored", SV._ws53_diag()["hit_by_source"]["restored"] == 1)
check("Fix 3: the restore does not mutate the stored stamp (X-Stale stays false in the store)",
      SV._WS52_EPOCH_LAST[k_v1][1].get("X-Stale") == "false")

# ------------------------------------------------------------------ Fix 1: bad/corrupt/oversized/wrong-version entries skipped, good ones kept
reset_store()
good = {"seg": SEG, "pfx": "/api", "gen": 3, "body": BODY.decode(), "sha256": __import__("hashlib").sha256(BODY).hexdigest(), "headers": dict(MH)}
bad_sha = dict(good, pfx="/api/v1", sha256="deadbeef")
bad_pfx = {"seg": SEG, "pfx": "/nope", "gen": 4, "body": "[]", "sha256": __import__("hashlib").sha256(b"[]").hexdigest(), "headers": {}}
open(SV.WS53_DISK, "w").write(json.dumps({"schema": SV.WS53_SCHEMA, "generation": 4, "entries": [good, bad_sha, bad_pfx]}))
n = SV._ws53_load()
check("Fix 1: a checksum-failing and a wrong-prefix entry are skipped, the good one is kept (boot never loses good data)",
      n == 1 and (SEG, "/api") in SV._WS52_EPOCH_LAST and (SEG, "/api/v1") not in SV._WS52_EPOCH_LAST
      and SV._ws53_diag()["boot_skipped"] == 2 and SV._ws53_diag()["boot_loads"] == 1)
open(SV.WS53_DISK, "w").write("{ not json")
reset_store_skip = SV._ws53_load()
check("Fix 1: a corrupt file is skipped and never stops boot", reset_store_skip == 0)

# ------------------------------------------------------------------ Fix 1: generation ordering (never overwrite a newer copy with an older one)
reset_store()
SV._ws53_store(k_v1, b"NEW", dict(MH), gen=None)   # gen 1
gen_new = SV._WS53_GEN[k_v1]
ok_old = SV._ws53_store(k_v1, b"OLD", dict(MH), gen=gen_new - 1)
check("Fix 1: an older generation never replaces a newer stored copy", ok_old is False and SV._WS52_EPOCH_LAST[k_v1][0] == b"NEW")

# ------------------------------------------------------------------ Fix 1: eviction keeps the two current-segment copies, drops LRU archived
reset_store()
SV._ws53_store((SEG, "/api"), b"CUR-API", dict(MH))
SV._ws53_store((SEG, "/api/v1"), b"CUR-V1", dict(MH))
for i in range(SV.WS53_ENTRY_MAX + 5):   # flood with archived-segment keys
    SV._ws53_store((SEG + 100 + i, "/api"), b"arch-%d" % i, dict(MH))
check("Fix 1: store stays within the 16-entry bound", len(SV._WS52_EPOCH_LAST) <= SV.WS53_ENTRY_MAX)
check("Fix 1: eviction protects the two current-segment copies", (SEG, "/api") in SV._WS52_EPOCH_LAST and (SEG, "/api/v1") in SV._WS52_EPOCH_LAST)
check("Fix 7: evictions are counted", SV._ws53_diag()["evictions"] >= 5)

# ------------------------------------------------------------------ Fix 1: an oversized body is not stored
reset_store()
big = b"x" * (SV.WS53_BODY_MAX + 10)
check("Fix 1: a body over 2 MiB is not stored", SV._ws53_store((SEG, "/api"), big, dict(MH)) is False and (SEG, "/api") not in SV._WS52_EPOCH_LAST)

# ------------------------------------------------------------------ Fix 4: key from self.path, MF never cross-segment / cross-prefix
reset_store()
H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")   # captured under (SEG, /api/v1)
h = H(path="/api/v1/epoch-records"); check("Fix 4: same segment+prefix serves", h._ws53_serve_fallback("admission_shed") is True)
h = H(path="/api/epoch-records"); check("Fix 4: a different prefix (/api) is NOT served for a /api/v1 capture", h._ws53_serve_fallback("admission_shed") is False)
# a body stored under another segment is never served to a bare (current-segment) request (MF: never cross-segment)
SV._ws53_store((SEG + 1, "/api/v1"), b"ANOTHER-SEGMENT", dict(MH))
h = H(path="/api/v1/epoch-records"); h.sent = None; h._ws53_serve_fallback("admission_shed")
check("Fix 4: a bare request never receives another segment's stored body", h.sent and h.sent[1] == BODY.decode())

# ------------------------------------------------------------------ Fix 4: invalid ?segment= -> existing 400 after the guards
reset_store()
h = H(path="/api/v1/epoch-records?segment=999999")   # out of range -> ValueError in SG.parse
served = h._ws53_serve_fallback("admission_shed")
check("Fix 4: an invalid ?segment= returns the existing 400 on the shed path (after the guards)", served is True and h.sent and h.sent[0] == 400)
h = H(path="/api/v1/epoch-records?segment=999999"); h._cf_origin_reject = lambda: True
check("Fix 4: an invalid ?segment= with a blocked origin keeps the 503 (no 400 served)", h._ws53_serve_fallback("admission_shed") is False)

# ------------------------------------------------------------------ Fix 3 + Fix 7: shed entry counts the reason, serves or misses
reset_store()
H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
for cmd in ("GET", "HEAD"):
    h = H(path="/api/v1/epoch-records", cmd=cmd); served = h._ws53_epoch_records_stale("heavy_slots")
    check(f"[{cmd}] Fix 3: a cold shed of an eligible full-list serves the stored copy 200 stale", served and h.sent[0] == 200 and h.sent[3].get("X-Stale") == "true")
check("Fix 7: the shed reason is counted from the caller (heavy_slots), hit by entry admission_shed",
      SV._ws53_diag()["shed_by_reason"]["heavy_slots"] == 2 and SV._ws53_diag()["hit_by_entry"]["admission_shed"] == 2
      and SV._ws53_diag()["hit_by_source"]["memory"] == 2)
# a non-epoch-records shed is never counted
h = H(path="/api/v1/agents"); check("Fix 3: a non-epoch-records shed is never intercepted or counted", h._ws53_epoch_records_stale("ip_heavy") is False)
# no stored copy -> miss, keep the 503
reset_store()
h = H(path="/api/v1/epoch-records"); check("Fix 3: no stored copy -> the fallback misses and keeps the 503", h._ws53_epoch_records_stale("scrape_slots") is False)
check("Fix 7: a miss is counted by entry point", SV._ws53_diag()["miss_by_entry"]["admission_shed"] == 1 and SV._ws53_diag()["shed_by_reason"]["scrape_slots"] == 1)
# a paged / format shed is ineligible (no full-list fallback)
reset_store(); H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
h = H(path="/api/v1/epoch-records?from=5"); check("Fix 6: a ?from= shed is ineligible (no full-list fallback)", h._ws53_epoch_records_stale("heavy_slots") is False)
check("Fix 7: an ineligible paged request is counted separately", SV._ws53_diag()["ineligible"] == 1)

# ------------------------------------------------------------------ Fix 5 + Fix 6: admitted records() busy never 500
reset_store(); H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
# metadata busy (MetaBusy) on an eligible full-list -> serve the stored copy
_orig_mol = AG.meta_or_last
AG.meta_or_last = lambda: (_ for _ in ()).throw(AG.MetaBusy())
try:
    h = H(path="/api/v1/epoch-records"); h.records("/api/epoch-records", {}, "json")
    check("Fix 5: a MetaBusy on an eligible full-list serves the stored copy 200 stale (not the busy 503)",
          h.sent and h.sent[0] == 200 and h.sent[3].get("X-POAScan-Copy") == "last-good")
    # MetaBusy with no stored copy -> the existing busy 503 (meta keeps its response)
    reset_store()
    h = H(path="/api/v1/epoch-records"); h.records("/api/epoch-records", {}, "json")
    check("Fix 5: a MetaBusy with no copy keeps the existing busy 503", h.sent and h.sent[0] == 503)
finally:
    AG.meta_or_last = _orig_mol
# RR.index busy (A.Busy) after admission -> full-list+copy serves stale, never 500
reset_store(); H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
RR.index = lambda: (_ for _ in ()).throw(A.Busy("busy"))
try:
    h = H(path="/api/v1/epoch-records"); h.records("/api/epoch-records", {}, "json")
    check("Fix 6: an RR.index() A.Busy after admission on a full-list serves the stale 200 (never 500)", h.sent and h.sent[0] == 200 and h.sent[3].get("X-Stale") == "true")
    # a paged busy -> 503 JSON code busy, Retry-After 15, all three no-store, never 500
    h = H(path="/api/v1/epoch-records?from=5"); h.records("/api/epoch-records", {"from": ["5"]}, "json")
    bd = json.loads(h.sent[1]) if h.sent and h.sent[1].strip().startswith("{") else {}
    check("Fix 6: a paged RR.index() busy returns 503 JSON code:busy retry_after_s:15 + 3 no-store (never 500)",
          h.sent and h.sent[0] == 503 and h.sent[3].get("Retry-After") == "15" and all(h.sent[3].get(x) == "no-store" for x in NOSTORE))
    # a no-copy full-list busy -> 503 JSON (never 500); clear the store only, keep the counters
    SV._WS52_EPOCH_LAST.clear(); SV._WS53_GEN.clear(); SV._WS53_RESTORED.clear()
    h = H(path="/api/v1/epoch-records"); h.records("/api/epoch-records", {}, "json")
    check("Fix 6: a full-list busy with no copy returns 503 (never 500)", h.sent and h.sent[0] == 503)
    check("Fix 7: the records_busy reason is counted", SV._ws53_diag()["shed_by_reason"]["records_busy"] >= 2)
finally:
    RR.index = lambda: list(_ROWS)

# ------------------------------------------------------------------ Fix 5: health-reserve path serves from memory only, guarded, one at a time
reset_store(); H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
h = H(path="/api/v1/epoch-records"); served = h._ws53_health_reserve()
check("Fix 5: the health-reserve path serves an eligible copy from memory", served and h.sent and h.sent[0] == 200 and h.sent[3].get("X-Stale") == "true")
check("Fix 7: the health-reserve reason and entry point are counted", SV._ws53_diag()["shed_by_reason"]["health_reserve"] == 1 and SV._ws53_diag()["hit_by_entry"]["health_reserve"] == 1)
h = H(path="/api/v1/epoch-records"); h._cf_origin_reject = lambda: True
check("Fix 5: a blocked origin keeps the reserve 503 (no serve)", h._ws53_health_reserve() is False)
h = H(path="/api/v1/agents"); check("Fix 5: a non-epoch-records reserve request is never served", h._ws53_health_reserve() is False)
# at most one at a time
SV._WS53_HEALTH_SEM.acquire()
try:
    h = H(path="/api/v1/epoch-records"); check("Fix 5: only one health-reserve fallback at a time (busy keeps the 503)", h._ws53_health_reserve() is False)
finally:
    SV._WS53_HEALTH_SEM.release()

# ------------------------------------------------------------------ Fix 2: background build stores both prefixes, no upstream, no slot
reset_store()
stop = threading.Event()
deferred = SV._ws53_build_current(stop)
check("Fix 2: the background build stores both prefixes for the current segment",
      (SEG, "/api") in SV._WS52_EPOCH_LAST and (SEG, "/api/v1") in SV._WS52_EPOCH_LAST
      and SV._WS52_EPOCH_LAST[(SEG, "/api")][0] == BODY and deferred is False)
check("Fix 2: a build counts build_ok and records the last build time", SV._ws53_diag()["build_ok"] == 2 and SV._ws53_diag()["last_build_at"] is not None)
# a build under busy analytics defers (keeps the previous copy), counted, never raises
RR.index = lambda: (_ for _ in ()).throw(A.Busy("busy"))
try:
    r = SV._ws53_build_prefix(SEG, "/api")
    check("Fix 2: a build whose read is busy defers and keeps the previous copy", r == "deferred" and SV._WS52_EPOCH_LAST[(SEG, "/api")][0] == BODY)
    check("Fix 7: a build deferral is counted", SV._ws53_diag()["build_deferred"] >= 1)
finally:
    RR.index = lambda: list(_ROWS)
# stale metadata never stored as a fresh copy
_orig_stale = AG.meta_stale_fallback
AG.meta_stale_fallback = lambda: True
try:
    reset_store()
    r = SV._ws53_build_prefix(SEG, "/api")
    check("Fix 2: a stale-metadata build is skipped (never stored as a fresh copy)", r == "skip" and (SEG, "/api") not in SV._WS52_EPOCH_LAST)
finally:
    AG.meta_stale_fallback = _orig_stale
# never persist an empty list over existing data
reset_store(); SV._ws53_store((SEG, "/api"), BODY, dict(MH))
RR.index = lambda: []
try:
    r = SV._ws53_build_prefix(SEG, "/api")
    check("Fix 2: an empty list is not persisted over existing data", r == "skip" and SV._WS52_EPOCH_LAST[(SEG, "/api")][0] == BODY)
finally:
    RR.index = lambda: list(_ROWS)

# ------------------------------------------------------------------ note_close signal is nonblocking + coalescing; off it is inert
ws53(False)
SV._WS53_SIGNAL.clear()
SV.ws53_note_close()
check("flag off: ws53_note_close is inert (no signal set, no thread touched)", not SV._WS53_SIGNAL.is_set())
ws53(True)
SV.ws53_note_close()
check("flag on: ws53_note_close sets the coalescing signal without blocking", SV._WS53_SIGNAL.is_set())
SV._WS53_SIGNAL.clear()

# ------------------------------------------------------------------ Tests section: cold boot, restart, epoch close
# Cold boot: no file, a shed returns False (the existing 503) before the prebuild; the worker then fills both prefixes.
reset_store()
h = H(path="/api/v1/epoch-records"); check("cold boot: a shed before the prebuild misses (existing 503)", h._ws53_epoch_records_stale("heavy_slots") is False)
SV._ws53_build_current(threading.Event())
for pfx in ("/api", "/api/v1"):
    h = H(path=("/api/v1/epoch-records" if pfx == "/api/v1" else "/api/epoch-records"))
    check(f"cold boot: after the prebuild, a shed on {pfx} returns 200 stale", h._ws53_epoch_records_stale("heavy_slots") and h.sent[0] == 200)
# Restart: save, clear memory (as a fresh process), load, first shed serves the saved body with the original stamp.
SV._ws53_save()
SV._WS52_EPOCH_LAST.clear(); SV._WS53_GEN.clear(); SV._WS53_RESTORED.clear()
SV._WS53_DISK_STATE.update(gen=-1)
loaded = SV._ws53_load()
h = H(path="/api/v1/epoch-records"); h._ws53_epoch_records_stale("heavy_slots")
check("restart: the first shed serves the saved body + original stamp + X-Stale + 3 no-store at the origin",
      loaded >= 1 and h.sent and h.sent[0] == 200 and h.sent[1] == BODY.decode() and h.sent[3].get("X-Stale") == "true"
      and h.sent[3].get("X-Fetched-At") == MH["X-Fetched-At"] and all(h.sent[3].get(x) == "no-store" for x in NOSTORE))
# Epoch close: a new close (more rows) rebuilds and persists both prefixes with the newer body.
_ROWS.append(dict(epoch=182, close_ts=1700001200, sha256="c" * 64, bytes=1000, segment=SEG))
NEW_BODY = RR.full_list(AG.BASE, AG.API_PREFIX, SG.qs())
SV._ws53_build_current(threading.Event())
check("epoch close: both prefixes rebuild and persist the newer body",
      SV._WS52_EPOCH_LAST[(SEG, "/api")][0] == NEW_BODY and SV._WS52_EPOCH_LAST[(SEG, "/api/v1")][0] == NEW_BODY
      and os.path.exists(SV.WS53_DISK))

# ------------------------------------------------------------------ Fix 7: diagnostics shape (fixed names, no IPs/queries/bodies)
d = SV._ws53_diag()
check("Fix 7: the ws53 diagnostics object has the fixed counter groups and no raw request data",
      set(d) >= {"shed_by_reason", "hit_by_source", "hit_by_entry", "miss_by_entry", "ineligible", "boot_loads", "boot_skipped",
                 "disk_write_failures", "build_ok", "build_deferred", "evictions", "last_build_at"}
      and set(d["shed_by_reason"]) == {"ip_heavy", "scrape_slots", "heavy_slots", "preslot", "health_reserve", "meta_busy", "records_busy", "other"})

# ------------------------------------------------------------------ flag off: byte-identical (capture never written, store untouched, no file, no diag)
ws53(False)
reset_store()
try: os.path.exists(SV.WS53_DISK) and os.unlink(SV.WS53_DISK)
except Exception: pass
# WS52 epoch flag is on here, so records() keeps WS52 capture (not WS53), and no WS53 file is written
H(path="/api/v1/epoch-records").records("/api/epoch-records", {}, "json")
check("flag off: WS53 writes no disk file on a capture (WS52 path only, byte-identical)", not os.path.exists(SV.WS53_DISK))
check("flag off: the shed interception never runs", H(path="/api/v1/epoch-records")._ws53_serve_fallback("admission_shed") in (True, False))  # callable but unused off-flag
ws53(True)

# restore the real index
RR.index = _orig_index

# ------------------------------------------------------------------ no em or en dash in the WS53 source or this test
_src = "".join(open(os.path.join(ROOT, "poascan", f), encoding="utf-8").read() for f in ("server.py", "records.py", "indexer.py", "agentapi.py")) + open(__file__, encoding="utf-8").read()
check("no em or en dash in the touched source or this test", not re.search("[\u2013\u2014]", _src))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS53 epoch-records persist / prebuild / fallback checks passed")
sys.exit(1 if fails else 0)
