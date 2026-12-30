"""swap receipt_signed indexed JSON SQL (perf-memory-hotpath fix 3). With POASCAN_SWAP_ENRICH_FAST=1 the set is
computed with one json_extract query (no fill body crosses into Python); it must equal the original _has_receipt
Python scan for every body shape. Usage: python3 tools/swap_receipt_sql_test.py (temp db, no network)."""
import importlib, json, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "r.db"); os.environ["POA_BASE"] = "http://127.0.0.1:9"; os.environ["POASCAN_SWAP_EVIDENCE"] = ""
os.environ["POASCAN_SWAP_ENRICH_FAST"] = "1"

from poascan import db; db.init()
S = importlib.import_module("poascan.swap.store")

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# (offer suffix, body json or raw string, final, dropped, kind) across every receipt shape
cases = [
    ("01", json.dumps({"recv_sig": "abc"}), 1, 0, "swap-fill"),              # top-level recv_sig -> yes
    ("02", json.dumps({"receipt_sig": "zz"}), 1, 0, "swap-fill"),            # top-level receipt_sig -> yes
    ("03", json.dumps({"proof": {"recv_sig": "p1"}}), 1, 0, "swap-fill"),    # proof.recv_sig -> yes
    ("04", json.dumps({"proof": {"receipt_sig": "p2"}}), 1, 0, "swap-fill"), # proof.receipt_sig -> yes
    ("05", json.dumps({"recv_sig": ""}), 1, 0, "swap-fill"),                 # empty string -> no
    ("06", json.dumps({"recv_sig": 123}), 1, 0, "swap-fill"),                # non-string -> no
    ("07", json.dumps({"proof": "not-an-object", "recv_sig": None}), 1, 0, "swap-fill"),  # no
    ("08", json.dumps({"other": "x"}), 1, 0, "swap-fill"),                   # no key -> no
    ("09", "{not valid json", 1, 0, "swap-fill"),                           # malformed -> no
    ("10", "", 1, 0, "swap-fill"),                                          # empty body -> no
    ("11", json.dumps({"recv_sig": "yes-but-not-final"}), 0, 0, "swap-fill"),# not final -> excluded
    ("12", json.dumps({"recv_sig": "yes-but-dropped"}), 1, 1, "swap-fill"),  # dropped -> excluded
    ("13", json.dumps({"recv_sig": "wrong-kind"}), 1, 0, "swap-offer"),      # not a fill -> excluded
    ("14", json.dumps({"recv_sig": "0"}), 1, 0, "swap-fill"),               # "0" is a non-empty string -> yes
    ("15", json.dumps({"proof": {"recv_sig": "", "receipt_sig": "ok"}}), 1, 0, "swap-fill"),  # yes via proof.receipt_sig
]
for i, (suf, body, final, dropped, kind) in enumerate(cases):
    oid = ("%062x" % i) + suf
    db.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?)",
             (("%062x" % (0x500 + i)) + suf, oid, kind, 1000 + i, body, final, dropped))

# the Python reference set (flag-off path)
S._ENRICH_FAST = False
ref = S.receipt_signed()
# the SQL fast set (flag-on path)
S._ENRICH_FAST = True
fast = S.receipt_signed()

check("SQL receipt set exactly equals the Python _has_receipt set", ref == fast)
# spot-check the expected membership too, so a bug that makes both wrong the same way is caught
expect = {("%062x" % i) + suf for i, (suf, *_rest) in enumerate(cases)
          if suf in ("01", "02", "03", "04", "14", "15")}
check("the fast set is exactly the bodies that carry a receipt signature", fast == expect)

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.stdout.flush()
os._exit(1 if fails else 0)
