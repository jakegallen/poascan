"""WS51 (poascan #323, flag POASCAN_WS51_WARM_STALE): keep warmed pages and tx metadata serving through warmup.

Five fixes, all on the one flag; off (unset, "0", "true", anything but "1") every response, header, status, cache entry,
thread count, snapshot write and boot order is byte-identical to origin/main. This test runs with the production flags
(WS41..WS47 and WS49 on, POASCAN_WARM_MAX_AGE_S=3600) and exercises the flag both off and on:

  Fix 1  an expired or foreign warmed copy is served stale (200, no slot) with a single-flight background refresh, never
         dropped, until a fresh render replaces it; never past the PIN_MAX_AGE_S hard limit.
  Fix 2  the reserved CHEAP_PATHS refresh on their own short cycle (/start and / first), off the main warm pass.
  Fix 3  the warm-page snapshot is saved incrementally (reserved first), merged with the previous one, serialized.
  Fix 4  a busy metadata build serves the last stamp marked stale, else a JSON busy 503; never a 500.
  Fix 5  diagnostics.ws51 counts stale serves, refreshes, reserved ages, snapshot and metadata-busy; absent off.

Mostly in-process (htmlcache + agentapi + the server handler helpers) with an explicit clock, plus one short subprocess
server for the /api/status diagnostics presence/absence. Keyless, no upstream read (POA_BASE unreachable). Serial, one
process at a time. Usage: python3 tools/ws51_warm_stale_and_meta_busy_test.py"""
import json, os, re, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp()
# Production flags: WS41..WS47 and WS49 on, the warm max age at its Fly value, the HTML cache on with the indexer off.
os.environ.update(
    POASCAN_DB=os.path.join(_tmp, "ws51.db"), POA_BASE="http://127.0.0.1:9", POASCAN_INDEXER="0",
    POASCAN_HTML_CACHE="1", POASCAN_WARM_MAX_AGE_S="3600",
    POASCAN_SWAP_V2="1", POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS42_OVERLOAD_RELIEF="1",
    POASCAN_WS43_SWAPS_FRESHNESS="1", POASCAN_WS44_ENRICHED_REBUILD="1", POASCAN_WS45_RESERVATION_CHECKS="1",
    POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1", POASCAN_WS49_FALLBACK_TAKER_CREDIT="1",
    POASCAN_PRE_MAINNET_HARDENING="1", POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1",
    POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1",
)
os.environ["POASCAN_WS51_WARM_STALE"] = "1"

from poascan import db as _db, htmlcache as HC, agentapi as AG, analytics as A, server as SV
_db.init()   # the blobs table for the snapshot round trip

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

def set_ws51(on):
    os.environ["POASCAN_WS51_WARM_STALE"] = "1" if on else "0"

# ------------------------------------------------------------------ flag reader (fail-closed, exact "1")
check("flag on only for exact '1'", HC.ws51_on() is True)
for v in ("0", "true", "2", "on", "", "yes"):
    os.environ["POASCAN_WS51_WARM_STALE"] = v
    check(f"flag off for {v!r}", HC.ws51_on() is False and SV._ws51_srv() is False)
set_ws51(True)
check("_ws51_srv mirrors htmlcache", SV._ws51_srv() is True)

# ------------------------------------------------------------------ Fix 1: serve stale, single-flight refresh, hard limit
WARM_K = HC.key("/start", {}, None, False)
check("/start is a warmed key", HC._pinned_key(WARM_K))

# An expired warm copy is served stale through render(), not dropped, and the copy stays until a refresh lands.
HC._drop_key(WARM_K)
HC.put(WARM_K, "<html>OLD-START</html>", now=time.time() - 10_000)   # older than WARM_MAX_AGE_S (3600)
n = [0]; ev = threading.Event()
def slow_fresh():
    n[0] += 1; ev.wait(2.0); return "<html>FRESH-START</html>"
HC.take_copy_kind()
out = HC.render(WARM_K, 50, slow_fresh)
check("render serves the expired warm copy stale (old HTML, 200 path)", out == "<html>OLD-START</html>")
check("copy kind is 'stale'", HC.take_copy_kind() == "stale")
check("the copy stays in htmlcache until the refresh completes", HC.last(WARM_K) == "<html>OLD-START</html>")
ev.set(); time.sleep(0.3)
check("after a successful refresh the fresh copy replaced it", HC.last(WARM_K) == "<html>FRESH-START</html>")
check("the replaced copy is no longer stale (fresh, no stale serve)", HC.ws51_is_stale(WARM_K) is False)

# Many concurrent requests for the same expired key start only one refresh.
HC._drop_key(WARM_K)
HC.put(WARM_K, "<html>OLD2</html>", now=time.time() - 10_000)
HC._ws51_refresh_at.clear()
r = [0]; gate = threading.Event()
def one_fresh():
    r[0] += 1; gate.wait(1.5); return "<html>REFRESHED</html>"
ts = [threading.Thread(target=lambda: HC.render(WARM_K, 50, one_fresh)) for _ in range(8)]
[t.start() for t in ts]; [t.join() for t in ts]
gate.set(); time.sleep(0.3)
check("many concurrent stale serves start exactly one refresh", r[0] == 1)

# A failed refresh keeps the old copy AND its timestamp; a 503 tuple is treated the same (not stored).
HC._drop_key(WARM_K); HC._ws51_refresh_at.clear()
old_ts = time.time() - 10_000
HC.put(WARM_K, "<html>KEEP</html>", now=old_ts)
def boom(): raise RuntimeError("render failed")
HC.render(WARM_K, 50, boom); time.sleep(0.3)
check("a failed refresh keeps the old copy", HC.last(WARM_K) == "<html>KEEP</html>")
check("a failed refresh keeps the original timestamp", abs(HC._stored_ts(WARM_K) - old_ts) < 0.01)
HC._ws51_refresh_at.clear()
HC.render(WARM_K, 50, lambda: (503, "busy"))
time.sleep(0.3)
check("a refresh returning a 503 tuple keeps the old copy and ts", HC.last(WARM_K) == "<html>KEEP</html>" and abs(HC._stored_ts(WARM_K) - old_ts) < 0.01)

# LOW 7b: a refresh whose render returns an oversized string (put() refuses it) keeps the old copy AND counts a failure.
HC._drop_key(WARM_K); HC._ws51_refresh_at.clear()
HC.put(WARM_K, "<html>KEEP2</html>", now=time.time() - 10_000)
_f0 = HC._ws51["stale_refresh_failed"]
HC.render(WARM_K, 50, lambda: "x" * (HC.MAX_BYTES // 8 + 1000))   # too big for put()
time.sleep(0.3)
check("a put-refused (oversize) refresh keeps the old copy", HC.last(WARM_K) == "<html>KEEP2</html>")
check("a put-refused refresh counts stale_refresh_failed (LOW 7b)", HC._ws51["stale_refresh_failed"] == _f0 + 1)
check("put() returns True on store, False on refuse", HC.put(HC.key("/live", {}, None, False), "<html>ok</html>") is True and HC.put(HC.key("/live", {}, None, False), "x" * (HC.MAX_BYTES // 8 + 1000)) is False)

# LOW 7a: when the cheap reserve is full the refresh never starts, so no 30 s backoff stamp is recorded (the key stays
# eligible for the reserved cycle / the next visit) and no started/failed count moves.
import threading as _th
_full = _th.BoundedSemaphore(1); _full.acquire()   # a full reserve: acquire(blocking=False) will fail
_save_reserve = HC._reserve; HC._reserve = lambda: _full
HC._drop_key(WARM_K); HC._ws51_refresh_at.clear()
HC.put(WARM_K, "<html>KEEP3</html>", now=time.time() - 10_000)
_s0 = HC._ws51["stale_refresh_started"]
HC.render(WARM_K, 50, lambda: "<html>NEVER</html>"); time.sleep(0.2)
check("slot-full refresh records no backoff stamp (LOW 7a)", WARM_K not in HC._ws51_refresh_at)
check("slot-full refresh starts nothing (count unchanged)", HC._ws51["stale_refresh_started"] == _s0)
HC._reserve = _save_reserve

# Hard age limit: a copy older than PIN_MAX_AGE_S is dropped and rendered cold (never served stale).
HC._drop_key(WARM_K); HC._ws51_refresh_at.clear()
HC.put(WARM_K, "<html>ANCIENT</html>", now=time.time() - HC.PIN_MAX_AGE_S - 100)
check("a copy past the PIN_MAX_AGE_S hard limit is not served stale", HC.ws51_is_stale(WARM_K) is False)
got = HC.render(WARM_K, 50, lambda: "<html>COLD</html>")
check("past the hard limit the page renders cold", got == "<html>COLD</html>")

# / and /chain/txs are warmed too; ws51_warm_hit serves an expired copy within the hard limit (for _html_hit / WS41 path).
for p in ("/", "/chain/txs"):
    k = HC.key(p, {}, None, False); HC._drop_key(k)
    HC.put(k, "<html>x</html>", now=time.time() - 10_000)
    check(f"{p}: expired warm copy still a no-slot hit (ws51_warm_hit)", HC.ws51_warm_hit(k) is True and HC.ws51_is_stale(k) is True)
    HC.put(k, "<html>x</html>", now=time.time() - HC.PIN_MAX_AGE_S - 50)
    check(f"{p}: past the hard limit is not a no-slot hit", HC.ws51_warm_hit(k) is False)

# WARM_MAX_AGE_S == 0 keeps the any-age behaviour (no age-based stale serve), as today.
_save_max = HC.WARM_MAX_AGE_S; HC.WARM_MAX_AGE_S = 0
k0 = HC.key("/about", {}, None, False); HC._drop_key(k0)
HC.put(k0, "<html>ABOUT</html>", now=time.time() - 10_000)
check("WARM_MAX_AGE_S=0: an old warm copy is not treated as stale", HC.ws51_is_stale(k0) is False)
HC.WARM_MAX_AGE_S = _save_max

# ------------------------------------------------------------------ the handler stale headers + busy 503 (contract)
class _FakeH:
    def __init__(self): self.sent = None
    def send(self, status, body=b"", ct="application/json", extra=None):
        self.sent = (status, body, ct, extra or {}); return None
fh = _FakeH()
sh = SV.H._ws51_stale_headers(fh, 123)
check("stale headers: X-Stale true, last-good, age, all three no-store",
      sh.get("X-Stale") == "true" and sh.get("X-POAScan-Copy") == "last-good" and sh.get("X-POAScan-Copy-Age") == "123"
      and sh.get("Cache-Control") == "no-store" and sh.get("CDN-Cache-Control") == "no-store" and sh.get("Cloudflare-CDN-Cache-Control") == "no-store")
SV.H._ws51_meta_busy(fh)
st, body, ct, hd = fh.sent
bj = json.loads(body)
check("busy 503: status, body, Retry-After, code busy, all no-store",
      st == 503 and bj == {"error": "meta busy, retry shortly", "code": "busy", "retry_after_s": 10}
      and hd.get("Retry-After") == "10" and hd.get("Cache-Control") == "no-store"
      and hd.get("CDN-Cache-Control") == "no-store" and hd.get("Cloudflare-CDN-Cache-Control") == "no-store")

# ------------------------------------------------------------------ Fix 4: meta_or_last / MetaBusy / counters
STAMP = dict(api_version="1", source_height=10, checkpoint=9, epoch=2, node_as_of="t", fetched_at="2026-01-01T00:00:00Z", stale=False)
_orig_build = AG._meta_build
def _restore_meta():
    AG._meta_build = _orig_build; AG._META[0] = 0.0; AG._META[1] = None; A.cache_only(False)

# No stamp + busy build -> MetaBusy. LOW 7c: meta_or_last bumps meta_busy but NOT meta_busy_503 (a caller may swallow it);
# meta_busy_503 is only bumped by ws51_meta_note_503() where a 503/MCP-busy is actually sent.
AG._META[0] = 0.0; AG._META[1] = None
AG._meta_build = lambda now: (_ for _ in ()).throw(A.Busy("busy"))
c0 = AG.ws51_meta_counters()
raised = False
try: AG.meta_or_last()
except AG.MetaBusy: raised = True
except A.Busy: raised = "A.Busy leaked"
c1 = AG.ws51_meta_counters()
check("no stamp + busy -> MetaBusy (not A.Busy)", raised is True)
check("meta_busy incremented, meta_busy_503 NOT bumped by a swallowed MetaBusy (LOW 7c)",
      c1["meta_busy"] == c0["meta_busy"] + 1 and c1["meta_busy_503"] == c0["meta_busy_503"])
AG.ws51_meta_note_503()
check("meta_busy_503 bumped only when a 503/MCP-busy is actually sent", AG.ws51_meta_counters()["meta_busy_503"] == c0["meta_busy_503"] + 1)
check("meta_stale_fallback False when no stamp", AG.meta_stale_fallback() is False)

# A last stamp exists + busy build -> the stale stamp, original fetched_at kept, not mutated.
AG._META[1] = dict(STAMP); AG._META[0] = time.time() - 100   # a stored stamp; force a rebuild attempt (age > 5 s) that raises Busy
AG._meta_build = lambda now: (_ for _ in ()).throw(A.Busy("busy"))
c0 = AG.ws51_meta_counters()
m = AG.meta_or_last()
c1 = AG.ws51_meta_counters()
check("busy + stamp -> last stamp marked stale", m.get("stale") is True and m.get("fetched_at") == STAMP["fetched_at"] and m.get("source_height") == 10 and m.get("checkpoint") == 9)
check("the stored stamp is not mutated", AG._META[1]["stale"] is False)
check("meta_stale_fallback True after a busy fallback", AG.meta_stale_fallback() is True)
check("meta_busy_last_served incremented (not 503)", c1["meta_busy_last_served"] == c0["meta_busy_last_served"] + 1 and c1["meta_busy_503"] == c0["meta_busy_503"])

# analytics.NoCache (a Busy subclass) is routed through the same helper.
AG._META[1] = dict(STAMP); AG._META[0] = time.time() - 100
AG._meta_build = lambda now: (_ for _ in ()).throw(A.NoCache("nocache"))
m = AG.meta_or_last()
check("NoCache + stamp -> last stamp stale too", m.get("stale") is True and AG.meta_stale_fallback() is True)
AG._META[1] = None; AG._META[0] = 0.0
AG._meta_build = lambda now: (_ for _ in ()).throw(A.NoCache("nocache"))
rr = False
try: AG.meta_or_last()
except AG.MetaBusy: rr = True
check("NoCache + no stamp -> MetaBusy", rr is True)

# meta_headers() on an empty value routes through the helper (busy + stamp -> X-Stale true).
AG._META[1] = dict(STAMP); AG._META[0] = time.time() - 100
AG._meta_build = lambda now: (_ for _ in ()).throw(A.Busy("busy"))
mh = AG.meta_headers()
check("meta_headers() no-arg on a busy build uses the last stamp (X-Stale true)", mh.get("X-Stale") == "true")

# MUST-FIX 2: /api/epoch-records with a last stamp (busy build) must be no-store on the browser AND both CDNs, even
# though cond()'s cache arg would otherwise set Cache-Control: max-age=60. Drive records() with a fake handler.
class _RecH:
    def __init__(self): self.sent = None; self.headers = {}; self.path = "/api/v1/epoch-records"
    def send(self, status, body=b"", ct="application/json", extra=None):
        self.sent = (status, body, ct, extra or {}); return None
    def _seg_explicit(self): return False
    cond = SV.H.cond
    records = SV.H.records
    _ws51_meta_busy = SV.H._ws51_meta_busy
AG._META[1] = dict(STAMP); AG._META[0] = time.time() - 100
AG._meta_build = lambda now: (_ for _ in ()).throw(A.Busy("busy"))
rh = _RecH()
rh.records("/api/epoch-records", {}, "json")
_rst, _rb, _rct, _rhd = rh.sent
check("epoch-records last-stamp: Cache-Control no-store AND both CDN no-store + X-Stale (MUST-FIX 2)",
      _rst == 200 and _rhd.get("Cache-Control") == "no-store" and _rhd.get("CDN-Cache-Control") == "no-store"
      and _rhd.get("Cloudflare-CDN-Cache-Control") == "no-store" and _rhd.get("X-Stale") == "true")
# a fresh (non-busy) epoch-records response keeps the browser-cacheable max-age=60 (no WS51 override).
AG._META[1] = dict(STAMP); AG._META[0] = time.time()   # fresh stamp, no rebuild -> not a busy fallback
AG._meta_build = _orig_build
rh2 = _RecH(); rh2.records("/api/epoch-records", {}, "json")
check("a fresh epoch-records response keeps max-age=60 (no WS51 override)", rh2.sent[3].get("Cache-Control") == "max-age=60")
_restore_meta()

# Flag off: meta_or_last == meta(); A.Busy propagates, MetaBusy never raised.
set_ws51(False)
AG._META[1] = None; AG._META[0] = 0.0
AG._meta_build = lambda now: (_ for _ in ()).throw(A.Busy("busy"))
off_prop = False
try: AG.meta_or_last()
except A.Busy: off_prop = True
except AG.MetaBusy: off_prop = "MetaBusy leaked off"
check("flag off: meta_or_last propagates A.Busy (byte-identical to meta())", off_prop is True)
check("flag off: meta_stale_fallback always False", AG.meta_stale_fallback() is False)
set_ws51(True)
_restore_meta()

# ------------------------------------------------------------------ Fix 2: reserved cycle (boot renders /start and / first)
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_refresh_at.clear(); HC._ws51_foreign.clear()
HC._ws51_reserved.clear()
rendered = []
rlock = threading.Lock()
def fake_render(path, qs):
    with rlock: rendered.append(path)
    time.sleep(0.02)
    return f"<html>{path}</html>"
stop = threading.Event()
_save_every = HC.WARM_EVERY; HC.WARM_EVERY = 0.2
HC._ws51_loaded[0] = True   # allow checkpoints (load_pins would set this at boot)
rt = threading.Thread(target=lambda: HC.reserved_loop(fake_render, lambda: None, stop), daemon=True); rt.start()
for _ in range(200):
    if all(HC.last(HC.key(p, {}, None, False)) is not None for p in HC.RESERVED_PATHS): break
    time.sleep(0.05)
stop.set(); time.sleep(0.3)
check("reserved cycle rendered /start and /", HC.last(HC.key("/start", {}, None, False)) == "<html>/start</html>" and HC.last(HC.key("/", {}, None, False)) == "<html>/</html>")
check("/start and / were the first two reserved renders", rendered[:2] == ["/start", "/"])
check("every reserved path was rendered", set(HC.RESERVED_PATHS) <= set(rendered))
check("reserved stats recorded ok renders", HC._ws51_reserved.get("/start", {}).get("ok", 0) >= 1)
HC.WARM_EVERY = _save_every

# No key is rendered twice at once: the reserved render is single-flight via _inflight (a held inflight blocks it).
k_inf = HC.key("/agents", {}, None, False); HC._drop_key(k_inf)
with HC._lock: HC._inflight[k_inf] = threading.Event()
did = HC._ws51_reserved_render(fake_render, lambda: None, "/agents")
with HC._lock: HC._inflight.pop(k_inf, None)
check("a reserved render skips a key already in flight", did is False)

# LOW 6: the reset callback runs after a reserved render (so the long-lived thread does not leave the context set).
HC._drop_key(HC.key("/about", {}, None, False))
_reset_hits = [0]
HC._ws51_reserved_render(fake_render, lambda: None, "/about", reset=lambda: _reset_hits.__setitem__(0, _reset_hits[0] + 1))
check("reserved render resets the request context afterwards (LOW 6)", _reset_hits[0] == 1)

# ------------------------------------------------------------------ Fix 3: incremental snapshot (reserved first, merge, foreign)
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear()
HC._ws51_loaded[0] = True; HC._ws51_last_persist[0] = 0.0
# fill the snapshot beyond its byte cap with fresher /apps pages; reserved pages must still be saved.
HC.put(HC.key("/start", {}, None, False), "<html>START</html>", now=time.time() - 50)
HC.put(HC.key("/", {}, None, False), "<html>HOME</html>", now=time.time() - 40)
big = "<html>" + ("z" * 200_000) + "</html>"
for i in range(80):
    HC.put(HC.key("/apps", {"col": [f"c{i}"]}, None, False), big, now=time.time() - i)   # fresher, large, non-reserved
n = HC.persist_pins(force=True)
blob, _ = _db.get_blob(HC.PIN_BLOB)
paths_saved = [e["k"][0] for e in blob["pins"]]
apps_idx = [i for i, p in enumerate(paths_saved) if p == "/apps"]
check("snapshot saved (writes counted)", n >= 2 and HC._ws51["snapshot_writes"] >= 1)
check("reserved /start and / are saved despite the byte cap filled with /apps", "/start" in paths_saved and "/" in paths_saved)
check("some /apps pages were dropped at the byte cap (reserved had priority)", len(apps_idx) < 80)
check("reserved pages come before the remaining pins", apps_idx and paths_saved.index("/") < apps_idx[0] and paths_saved.index("/start") < apps_idx[0])
check("snapshot v:1 format kept", blob.get("v") == 1 and "build" in blob)

# load_pins restores /start; a different build id makes the reloaded copy stale (preserving its original render time).
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear()
_save_build = HC._build_id
HC._build_id = lambda: "sha:OTHERBUILD"   # the blob was written under the real build id -> foreign on reload
loaded = HC.load_pins()
k_start = HC.key("/start", {}, None, False)
check("load_pins restored /start", loaded >= 2 and HC.last(k_start) == "<html>START</html>")
check("a reloaded copy from another build is marked stale", k_start in HC._ws51_foreign and HC.ws51_is_stale(k_start) is True)
HC._build_id = _save_build

# HIGH 2: a foreign copy written to the snapshot must still reload foreign on a SAME-BUILD restart (a secret-only
# restart reloads the same blob under the same build id). Write a snapshot with a foreign key, reload same-build, assert
# it is still foreign / served stale (not reloaded as fresh old-build HTML).
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear(); HC._ws51_last_persist[0] = 0.0
k_fr = HC.key("/start", {}, None, False)
HC.put(k_fr, "<html>FOREIGN-START</html>", now=time.time() - 50)
HC._ws51_foreign.add(k_fr)   # mark this pin as reloaded-from-another-build
HC.persist_pins(force=True)
_fb, _ = _db.get_blob(HC.PIN_BLOB)
_fe = [e for e in _fb["pins"] if e["k"][0] == "/start"][0]
check("a foreign entry is stamped with a non-current build sentinel (HIGH 2)", _fe.get("b") != HC._build_id() and _fe.get("b") is not None)
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear()
HC.load_pins()   # SAME build id (no _build_id override) -> must still be foreign
check("a foreign copy reloads foreign on a same-build restart (not fresh)", k_fr in HC._ws51_foreign and HC.ws51_is_stale(k_fr) is True)

# MED 4: a previous-snapshot reserved entry that is oversized must NOT be merged in (per-pin cap honoured).
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear(); HC._ws51_last_persist[0] = 0.0
# craft a previous blob directly with an oversized /start reserved entry
_db.put_blob(HC.PIN_BLOB, {"v": 1, "saved_at": time.time() - 5, "build": HC._build_id(),
                           "pins": [{"k": HC._key_to_list(HC.key("/start", {}, None, False)), "ts": time.time() - 10, "html": "y" * (HC.MAX_BYTES // 8 + 5000)}]})
HC._ws51_last_persist[0] = 0.0
HC.persist_pins(force=True)   # pins empty; merge should skip the oversized previous /start
_mb, _ = _db.get_blob(HC.PIN_BLOB)
check("merge skips an oversized previous reserved entry (MED 4 per-pin cap)", all(e["k"][0] != "/start" for e in _mb["pins"]))

# a checkpoint before any render does not erase reserved pages from the previous snapshot (merge keeps them).
_db.put_blob(HC.PIN_BLOB, {"v": 1, "saved_at": time.time() - 5, "build": HC._build_id(),
                           "pins": [{"k": HC._key_to_list(HC.key("/start", {}, None, False)), "ts": time.time() - 10, "html": "<html>START</html>"},
                                    {"k": HC._key_to_list(HC.key("/", {}, None, False)), "ts": time.time() - 10, "html": "<html>HOME</html>"}]})
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear()
HC._ws51_last_persist[0] = 0.0
n2 = HC.persist_pins(force=True)   # pins empty now, but the previous snapshot had /start and / (young)
blob2, _ = _db.get_blob(HC.PIN_BLOB)
paths2 = [e["k"][0] for e in blob2["pins"]]
check("a checkpoint before any render keeps the previous reserved pages", "/start" in paths2 and "/" in paths2)

# never save before load_pins ran.
HC._ws51_loaded[0] = False; HC._ws51_last_persist[0] = 0.0
check("no save before load_pins ran", HC.persist_pins(force=True) == 0)
HC._ws51_loaded[0] = True

# MUST-FIX 1: a cold boot with NO snapshot (missing/corrupt blob) still marks load finished, so the reserved cycle's
# first incremental checkpoint writes a snapshot (otherwise diagnostics.ws51.snapshot.writes would stay 0 forever).
_save_gb = _db.get_blob
HC._ws51_loaded[0] = False
_db.get_blob = lambda kind: (None, None)   # simulate a fresh DB with no htmlcache_pins row
HC.load_pins()
_db.get_blob = _save_gb
check("load_pins on a missing snapshot marks load finished (MUST-FIX 1)", HC._ws51_loaded[0] is True)
HC._ws51_loaded[0] = False
_db.get_blob = lambda kind: ({"not": "pins"}, None)   # a corrupt/non-pins blob
HC.load_pins()
_db.get_blob = _save_gb
check("load_pins on a corrupt snapshot also marks load finished", HC._ws51_loaded[0] is True)
# and the first checkpoint actually writes on the fresh DB
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_last_persist[0] = 0.0
_w0 = HC._ws51["snapshot_writes"]
HC.put(HC.key("/start", {}, None, False), "<html>cold-boot</html>", now=time.time())
_ncold = HC.persist_pins(force=True)
check("a cold boot with no prior snapshot writes a first snapshot (MUST-FIX 1)",
      _ncold >= 1 and HC._ws51["snapshot_writes"] == _w0 + 1 and _db.get_blob(HC.PIN_BLOB)[0] is not None)

# MED 5: a 2nd reserved page rendered within 30 s of the 1st is saved on the next soon window (1 write / 30 s overall),
# not left for the 180 s timer. _db has the previous blob; start clean.
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear(); HC._ws51_last_persist[0] = 0.0
_db.put_blob(HC.PIN_BLOB, {"v": 1, "saved_at": 0, "build": HC._build_id(), "pins": []})
HC.put(HC.key("/start", {}, None, False), "<html>s</html>", now=time.time())
HC._ws51_persist(soon=True)   # writes /start
HC.put(HC.key("/", {}, None, False), "<html>h</html>", now=time.time())
check("a soon save within 30 s of the last write is skipped (1 write / 30 s)", HC._ws51_persist(soon=True) == 0)
HC._ws51_last_persist[0] = time.time() - 31   # the 30 s window has passed (what the reserved loop retries toward)
HC._ws51_persist(soon=True)
_p5 = [e["k"][0] for e in _db.get_blob(HC.PIN_BLOB)[0]["pins"]]
check("the 2nd reserved page is saved on the next soon window (MED 5)", "/" in _p5 and "/start" in _p5)

# LOW 7e: a forced SIGTERM flush waits for an in-flight checkpoint lock instead of skipping the final snapshot.
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_last_persist[0] = 0.0
HC.put(HC.key("/start", {}, None, False), "<html>flush</html>", now=time.time())
_held = threading.Event(); _rel = threading.Event()
def _holder():
    HC._ws51_persist_lock.acquire(); _held.set(); _rel.wait(3); HC._ws51_persist_lock.release()
threading.Thread(target=_holder, daemon=True).start(); _held.wait(2)
_res = [None]
def _flusher(): _res[0] = HC.persist_pins(force=True)
_ft = threading.Thread(target=_flusher, daemon=True); _ft.start()
time.sleep(0.4); _rel.set(); _ft.join(6)
check("a forced flush waits for an in-flight checkpoint lock, then writes (LOW 7e)", bool(_res[0]) and _res[0] >= 1)

# ------------------------------------------------------------------ Fix 5: diagnostics object shape + off-absence
d = SV._ws51_diag()
want_keys = {"stale_warm_serves", "stale_warm_serves_by", "stale_refresh_started", "stale_refresh_failed",
             "reserved", "reserved_cycle_last_at", "meta_busy", "meta_busy_last_served", "meta_busy_503", "snapshot"}
check("ws51 diag has every documented key", want_keys <= set(d))
check("reserved carries per-path age/last/ok/fail/inflight", all({"age_s", "last_ok", "last_ms", "ok", "fail", "inflight"} <= set(d["reserved"][p]) for p in HC.RESERVED_PATHS))
check("snapshot carries last_saved_at/writes/failures/reserved_saved", {"last_saved_at", "writes", "failures", "reserved_saved"} <= set(d["snapshot"]))
check("stale_warm_serves_by keyed by reserved path and other", "other" in d["stale_warm_serves_by"] and all(p in d["stale_warm_serves_by"] for p in HC.RESERVED_PATHS))
b0 = d["stale_warm_serves"]
HC.ws51_note_stale_serve("/start"); HC.ws51_note_stale_serve("/tx/zzz")
d2 = SV._ws51_diag()
check("stale serve counter increments (by reserved path and other)", d2["stale_warm_serves"] == b0 + 2 and d2["stale_warm_serves_by"]["/start"] >= 1 and d2["stale_warm_serves_by"]["other"] >= 1)

# ------------------------------------------------------------------ flag off: render drops an expired copy (byte-identical)
set_ws51(False)
koff = HC.key("/network", {}, None, False); HC._drop_key(koff)
HC.put(koff, "<html>OLDOFF</html>", now=time.time() - 10_000)
HC.take_copy_kind()
res = HC.render(koff, 50, lambda: "<html>FRESHOFF</html>")
check("flag off: an expired warm pin renders fresh (dropped, not served stale)", res == "<html>FRESHOFF</html>" and HC.take_copy_kind() != "stale")
check("flag off: reserved_loop is a no-op", (lambda: (HC.reserved_loop(fake_render, lambda: None, threading.Event()) or True))())
set_ws51(True)

# ------------------------------------------------------------------ subprocess server: diagnostics.ws51 present on / absent off
def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
def req(url):
    try:
        with urllib.request.urlopen(url, timeout=20) as f: return f.status, f.read()
    except urllib.error.HTTPError as e: return e.code, e.read()
def run_server(ws51):
    port = free_port(); base = f"http://127.0.0.1:{port}"; tdir = tempfile.mkdtemp()
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tdir, "t.db"),
               POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_WS51_WARM_STALE=("1" if ws51 else "0"))
    p = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env)
    try:
        for _ in range(60):
            try:
                c, _ = req(base + "/api/health")
                if c in (200, 503): break
            except Exception: time.sleep(0.2)
        c, b = req(base + "/api/v1/status")
        diag = (json.loads(b).get("diagnostics") if c == 200 else {}) or {}
        ch, _ = req(base + "/")
        return c, diag, ch
    finally:
        p.terminate()
        try: p.wait(timeout=10)
        except Exception: p.kill()

c_on, diag_on, home_on = run_server(True)
check("server (flag on) boots and answers /api/v1/status", c_on == 200)
check("diagnostics.ws51 present with the flag on", isinstance(diag_on.get("ws51"), dict) and "stale_warm_serves" in diag_on.get("ws51", {}))
check("server (flag on) serves /", home_on == 200)
c_off, diag_off, home_off = run_server(False)
check("server (flag off) boots and answers /api/v1/status", c_off == 200)
check("diagnostics.ws51 absent with the flag off (byte-identical)", "ws51" not in diag_off)
check("server (flag off) serves /", home_off == 200)

# ------------------------------------------------------------------ no em or en dash in the source or this test
_src = open(os.path.join(ROOT, "poascan", "htmlcache.py"), encoding="utf-8").read() + open(__file__, encoding="utf-8").read()
check("no em or en dash in htmlcache.py or this test", not re.search(r"[\u2013\u2014]", _src))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS51 warm-stale and meta-busy checks passed")
sys.exit(1 if fails else 0)
