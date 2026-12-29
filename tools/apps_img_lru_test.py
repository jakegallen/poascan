"""apps._img_store memory hardening (perf-memory-hotpath fix 1): off by default it is an unbounded dict
(byte-identical to origin/main); with POASCAN_IMG_LRU=1 it is a byte-capped LRU that evicts the oldest
entries past the cap and re-derives them on a later lookup from txs.memo (memo_raster via _img_from_tx).
Usage: python3 tools/apps_img_lru_test.py (temp db, no network)."""
import base64, importlib, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "img.db"); os.environ["POA_BASE"] = "http://127.0.0.1:9"
# small cap so a handful of ~40 KB entries forces eviction
os.environ["POASCAN_IMG_LRU"] = "1"; os.environ["POASCAN_IMG_LRU_BYTES"] = str(100 * 1024)

from poascan import db
db.init()

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

PNG_SIG = b"\x89PNG\r\n\x1a\n"
def png(nbytes):
    return PNG_SIG + b"\x00" * (nbytes - len(PNG_SIG))
def memo_for(nbytes):
    return "AC1|t|data:image/png;base64," + base64.b64encode(png(nbytes)).decode()

TXIDS = ["%064x" % (0xA0 + i) for i in range(6)]   # 6 valid 64-hex txids
for i, t in enumerate(TXIDS):
    db.write("INSERT OR REPLACE INTO txs(id, type, from_addr, memo, final) VALUES(?,?,?,?,1)",
             (t, "transfer", "poa1" + "A" * 40, memo_for(40 * 1024)))

APPS = importlib.import_module("poascan.apps")
check("flag reads on from the environment", APPS._IMG_LRU is True)

# put all six (~40 KB each => ~240 KB, well past the 100 KB cap): the store must stay bounded by bytes
for t in TXIDS:
    img = APPS.memo_image("data:image/png;base64," + base64.b64encode(png(40 * 1024)).decode())
    check("memo_image decodes a png memo", bool(img and img.get("ok")))
    APPS._img_put(t, img)

check("resident bytes stay at or under the cap after inserts", APPS._img_bytes[0] <= APPS._IMG_LRU_BYTES)
check("the store did not keep every entry (eviction happened)", len(APPS._img_store) < len(TXIDS))
check("the newest put survived eviction", TXIDS[-1] in APPS._img_store)
check("the oldest put was evicted", TXIDS[0] not in APPS._img_store)
check("the byte counter equals the sum of resident entries",
      APPS._img_bytes[0] == sum(APPS._img_entry_bytes(v) for v in APPS._img_store.values()))

# an evicted txid re-derives from txs.memo on the next memo_raster call (no process growth, correct bytes)
raw, mime = APPS.memo_raster(TXIDS[0]) or (None, None)
check("an evicted image re-derives from txs.memo on a miss", raw is not None and mime == "image/png")
check("the re-derived bytes match the stored png", raw[:8] == PNG_SIG and len(raw) == 40 * 1024)
check("re-derive put it back and the store is still byte-bounded", APPS._img_bytes[0] <= APPS._IMG_LRU_BYTES)

# a hit bumps recency: touch the newest-but-one so a later insert evicts a different (now-oldest) key
before = list(APPS._img_store.keys())
if len(before) >= 2:
    touched = before[0]
    APPS.memo_raster(touched)   # bump
    check("a hit moves the touched key to the most-recent end", list(APPS._img_store.keys())[-1] == touched)

# a bogus (non-64-hex) txid is ignored by _img_put, exactly as before
n0 = len(APPS._img_store)
APPS._img_put("not-a-txid", {"ok": True, "mime": "image/png", "raw": b"x", "still": b"x", "still_mime": "image/png"})
check("a malformed txid is still rejected by _img_put", len(APPS._img_store) == n0)

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.exit(1 if fails else 0)
