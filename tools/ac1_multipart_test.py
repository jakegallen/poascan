"""AC1 multipart records are keyed by (author, msgid); the lowest author nonce holds each slot; later different
writes are contested and never applied. Checks the Posts and Art assembly against the conformance vectors in
tools/fixtures/ac1_multipart_vectors.json, in the given order and reversed.
Usage: python3 tools/ac1_multipart_test.py"""
import json, os, sys, tempfile
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "s.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0", POASCAN_ART_CACHE=tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, apps as AP, ac1art as R, indexer as IX, ac1multi as M

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

def subset(e, g):
    if isinstance(e, list):
        return isinstance(g, list) and len(e) == len(g) and all(subset(x, y) for x, y in zip(e, g))
    if isinstance(e, dict):
        return isinstance(g, dict) and all(k in g and subset(v, g[k]) for k, v in e.items())
    return e == g

VEC = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "ac1_multipart_vectors.json")))

def matches(v, recs):
    if len(recs) != len(v["expect"]):
        return False
    used = set()
    for e in v["expect"]:
        i = next((j for j, g in enumerate(recs) if j not in used and g.get("id") == e.get("id") and subset(e, g)), None)
        if i is None:
            return False
        used.add(i)
    return True

passed = 0
for v in VEC["vectors"]:
    ok = matches(v, M.decode(v["txs"])) and matches(v, M.decode(list(reversed(v["txs"]))))
    passed += ok
    check("vector " + v["name"], ok)
check("all %d vectors match" % len(VEC["vectors"]), passed == len(VEC["vectors"]) == 14)

# ---- Posts and Art on the same vectors, through the archive tables ----
db.init()
def tid(s):
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()

def load(v, reverse=False):
    db.write("DELETE FROM txs", ())
    db.write("DELETE FROM tx_detail", ())
    txs = list(reversed(v["txs"])) if reverse else v["txs"]
    IX.upsert_txs([dict(id=tid(t["id"]), type="transfer", from_addr=t["from_addr"], to_addr=t["to_addr"],
                        amount="0.000001", memo=t["memo"], ts=t["ts"], final=1) for t in txs], "test")
    for t in txs:
        db.write("INSERT OR REPLACE INTO tx_detail VALUES(?,?,?,?)", (tid(t["id"]), json.dumps(
            dict(id=tid(t["id"]), body=dict(nonce=t.get("nonce")))), 0, 1))

byname = {v["name"]: v for v in VEC["vectors"]}
A = "poa1AuthorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
B = "poa1OtherBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"

for rev in (False, True):
    tag = " (reversed)" if rev else ""
    for name in ("foreign-part-later", "foreign-part-earlier"):
        v = byname[name]
        load(v, rev)
        items = AP._posts_index(AP._posts_stamp())
        mine = [p for p in items if p.get("addr") == A and p["kind"] == "m"]
        exp = next(e for e in v["expect"] if e["author"] == A)
        check(name + ": Posts keeps the author's text and byline" + tag,
              len(mine) == 1 and mine[0]["text"] == exp["text"] and not mine[0].get("contested"))
    v = byname["author-rewrite-later"]
    load(v, rev)
    items = [p for p in AP._posts_index(AP._posts_stamp()) if p["kind"] == "m"]
    check("author-rewrite-later: Posts shows the first-written text, flagged contested" + tag,
          len(items) == 1 and items[0]["text"] == "original ending" and items[0].get("contested") is True)
    v = byname["identical-resend"]
    load(v, rev)
    items = [p for p in AP._posts_index(AP._posts_stamp()) if p["kind"] == "m"]
    check("identical-resend: Posts is not contested" + tag,
          len(items) == 1 and items[0]["text"] == "once" and items[0].get("contested") is False)

# Art: a foreign earlier part must not break the author's sealed raster
import base64, hashlib
GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
       b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
URI = "data:image/gif;base64," + base64.b64encode(GIF).decode()
mid = len(URI) // 2
p1, p2 = URI[:mid], URI[mid:]
sha = hashlib.sha256(URI.encode()).hexdigest()
CID = "ab12cd34"
db.write("DELETE FROM txs", ())
IX.upsert_txs([
    dict(id=tid("f1"), type="transfer", from_addr=B, to_addr=A, amount="0.000001", memo=f"AC1|m|{CID}|01/02|squatted ", ts=50, final=1),
    dict(id=tid("a1"), type="transfer", from_addr=A, to_addr=A, amount="0.000001", memo=f"AC1|m|{CID}|01/02|{p1}", ts=100, final=1),
    dict(id=tid("a2"), type="transfer", from_addr=A, to_addr=A, amount="0.000001", memo=f"AC1|m|{CID}|02/02|{p2}", ts=101, final=1),
    dict(id=tid("a3"), type="transfer", from_addr=A, to_addr=A, amount="0.000001", memo=f"AC1|s|{CID}|sha256:{sha}", ts=102, final=1),
    dict(id=tid("f2"), type="transfer", from_addr=B, to_addr=A, amount="0.000001", memo=f"AC1|s|{CID}|sha256:{'0'*64}", ts=40, final=1),
], "test")
got = R.assemble(CID)
check("Art: an earlier part and seal from another address do not break the author's sealed work",
      got["ok"] is True and got["joined_sha"] == sha and got.get("addr") == A and got.get("other_authors") == [B])
w = R.work(CID)
check("Art: the work row carries the contested flag and the other author",
      w.get("ok") is True and w.get("contested") is False and w.get("other_authors") == [B])

# Art: the author rewrites a part later; first written stays, record contested
IX.upsert_txs([
    dict(id=tid("a4"), type="transfer", from_addr=A, to_addr=A, amount="0.000001", memo=f"AC1|m|{CID}|02/02|rewrite", ts=900, final=1),
], "test")
got = R.assemble(CID)
check("Art: a later rewrite by the author is contested and not applied",
      got["ok"] is True and got["joined_sha"] == sha and got.get("contested") is True
      and got["variants"][0]["seq"] == 2 and got["variants"][0]["others"][0]["value"] == "rewrite")

print("all ok" if not fails else "FAILED: " + ", ".join(fails))
sys.exit(1 if fails else 0)
