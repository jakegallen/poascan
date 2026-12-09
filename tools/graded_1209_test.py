"""Graded answers (1.26.465): every settled answer of an address with its outcome and pay, 20 a page with Back and Next,
on the Results tab, /api/v1/address/<addr>/graded and MCP get_graded_answers. Expired, no jury is never a failure.
Close records and the archive only. Usage: python3 tools/graded_1209_test.py"""
import json, os, sys, tempfile, re
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "s.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, ".."))
import fixture
from poascan import db, receipts as RC, outcome as O, analytics as A, agentapi as AG

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

fixture.seed()
A1 = fixture.A1
# 45 more answers by A1, settled at the closes the fixture has: pass, fail, expired in turn
eps = A.epochs_raw(); last = max(int(e["epoch"]) for e in eps)
raw = db.get_blob("epochs")[0] if db.get_blob("epochs")[0] else None
ids = []
for i in range(45):
    t = format(0xabc000 + i, "064x"); ids.append(t); ep = i % (last - 1)
    db.write("INSERT OR IGNORE INTO txs(id, type, from_addr, epoch, ts, final, segment, first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
             (t, "challenge", A1, ep, 1795000000 + i * 60, 1, 2, 1795000000, 1795000000))
recs = json.loads(json.dumps(raw)) if raw is not None else None
check("fixture has close records", recs is not None)
for i, t in enumerate(ids):
    c = (i % (last - 1)) + 1
    k = i % 3
    row = {"answer": t, "from": A1, "passed": k == 0, "jury": [] if k == 2 else [{"grader": "poa1x", "aligned": True}]}
    if k == 2: row["expired"] = True
    for e in recs:
        if int(e["epoch"]) == c: e["basis"]["settled"].append(row)
db.put_blob("epochs", recs)
A._cache.clear() if hasattr(A, "_cache") else None
for f in ("receipt_light", "receipt_closes"):
    try: A.close_memo_clear(f)
    except Exception: pass
g = RC.graded(A1)
check("every graded answer counted", g["total"] >= 45)
check("expired is its own outcome, not failed", g["expired_no_jury"] >= 15 and g["failed"] >= 15 and g["passed"] + g["failed"] + g["expired_no_jury"] == g["total"])
check("20 a page, newest first", len(g["rows"]) == 20 and g["rows"][0]["ts"] >= g["rows"][-1]["ts"] and g["next_offset"] == 20 and g["prev_offset"] is None)
g2 = RC.graded(A1, 20)
check("Next page continues with no overlap", not ({r["tx"] for r in g["rows"]} & {r["tx"] for r in g2["rows"]}) and g2["prev_offset"] == 0)
glast = RC.graded(A1, (g["total"] - 1) // 20 * 20)
check("last page has no Next", glast["next_offset"] is None)
check("limit capped at 100", RC.graded(A1, 0, 1000)["limit"] == 100)
fx = [r for r in g["rows"] + g2["rows"] if r["result"] != O.PASSED]
check("failed and expired carry pay 0", fx and all(r["pay"] == 0.0 for r in fx))
px = [r for r in g["rows"] + g2["rows"] if r["result"] == O.PASSED and r["pay"] is not None]
check("pay splits the close's challenges amount over its passes", px and all(r["pay_shared_by"] >= 1 for r in px))
h = RC.graded_card_html(g)
check("card: totals and pager with Back disabled and Next live", "Expired, no jury" in h and 'data-pg="/fragment/graded?address=' in h and ">Back</button>" in h and "of " in h)
check("card: Outcome labels", "Pass</span>" in h and "Fail</span>" in h)
fr = RC.graded_fragment({"address": [A1], "offset": ["20"]})
check("fragment: rows and a new pager", "<tr" in fr["html"] and "21 to" in fr["pager"])
for bad in ({"address": ["nope"]}, {"address": [A1], "offset": ["-1"]}, {"address": [A1], "offset": ["x"]}):
    try: RC.graded_fragment(bad); check("fragment refuses %r" % bad, False)
    except ValueError: check("fragment refuses %r" % bad, True)
names = [t[0] for t in AG.TOOLS]
check("MCP get_graded_answers listed", "get_graded_answers" in names)
r = AG.t_graded({"address": A1, "offset": 20})
check("MCP result pages and links the Results tab", r["offset"] == 20 and r["url"].endswith("?tab=results"))
check("OpenAPI lists getGradedAnswers", any("graded" in k for k in AG.openapi()["paths"]))
from poascan import views as V
ab = V.about()
check("/about#graded documents outcome and pay", 'id="graded"' in ab and "Expired, no jury (never counted as failed)" in ab)

# ---- over HTTP against this database: the Results tab, the API route and the fragment
import socket, subprocess, time, urllib.request, urllib.error
def _port():
    s_ = socket.socket(); s_.bind(("127.0.0.1", 0)); n = s_.getsockname()[1]; s_.close(); return n
def get(u):
    try:
        with urllib.request.urlopen(u, timeout=30) as f: return f.status, f.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e: return e.code, e.read().decode("utf-8", "replace")
port = _port(); base = f"http://127.0.0.1:{port}"
env = dict(os.environ, PORT=str(port), HOST="127.0.0.1")
pr = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=os.path.join(HERE, ".."), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(100):
        try: get(base + "/healthz"); break
        except Exception: time.sleep(0.2)
    st, b = get(base + f"/address/{A1}?tab=results")
    check("Results tab renders (200) with the Graded card and pager", st == 200 and "Graded" in b and 'data-pg="/fragment/graded' in b and "Expired, no jury" in b)
    check("Results tab chip on the page", "tab=results" in b and ">Results<" in b or "Results" in b)
    st, b = get(base + f"/api/v1/address/{A1}/graded?offset=20")
    d = json.loads(b) if st == 200 else {}
    check("API route pages", st == 200 and d.get("offset") == 20 and isinstance(d.get("rows"), list) and "meta" in d)
    st, _ = get(base + f"/api/v1/address/{A1}/graded?bogus=1")
    check("API route refuses an unknown parameter", st == 400)
    st, b = get(base + f"/fragment/graded?address={A1}&offset=20")
    check("fragment route", st == 200 and "<tr" in json.loads(b)["html"])
    st, _ = get(base + "/fragment/graded?address=nope")
    check("fragment route refuses a bad address", st == 400)
finally:
    pr.terminate(); pr.wait(10)
for f in ("poascan/receipts.py", "tools/graded_1209_test.py", "static/app.js"):
    t = open(os.path.join(HERE, "..", f)).read()
    check(f + ": no em or en dashes", "\u2014" not in t and "\u2013" not in t)
print("FAILED: %d" % len(fails) if fails else "all ok"); sys.exit(1 if fails else 0)
