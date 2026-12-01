"""1.26.451 Domains: owner leaderboard and name transfers from the trimmed /v1/state cache (counts, names, from, to and
time only; never an amount, price or escrow), 20 a page with Next, view chips Latest, Owners, Transfers, the ?view= key
kept in the page cache key. Usage: python3 tools/domains451_test.py"""
import json, os, sys, tempfile, re
from pathlib import Path
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "d.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, apps as AP, domains as DM, htmlcache as HC
fails = []
def check(n, ok):
    print(("ok   " if ok else "FAIL ") + n); ok or fails.append(n)
db.init()
STATE = json.loads(Path(__file__).with_name("fixtures").joinpath("poadomains_state.json").read_text())
OWNER = "poa169z9r55C33n8bhwUXJwTnMutdATCV8sVR7Lm2SMXXZBC"
DM.reset(); DM.ingest_state(STATE)
rows, total, off = DM.top_owners()
check("owners: most names first, counts match the directory", rows and rows[0]["names"] >= rows[-1]["names"]
      and sum(r["names"] for r in DM.top_owners(200)[0]) == DM.directory_snapshot()["n"] and rows[0]["rank"] == 1)
tr, ttot, _ = DM.transfers()
check(f"transfers: the 3 transfer events, newest first, jake to its owner ({ttot})", ttot == 3 and tr[0]["ts"] >= tr[-1]["ts"]
      and any(t["name"] == "jake" and t["to"] == OWNER for t in tr))
check("transfers keep name, from, to and time only (no amount, asset or price)",
      all(set(t) == {"name", "frm", "to", "ts", "url"} for t in tr) and "amount" not in json.dumps(DM._dir["transfers"]))
names = {}
h_own = AP._domains_list(names, {"tab": ["domains"], "view": ["owners"]})
h_tr = AP._domains_list(names, {"tab": ["domains"], "view": ["transfers"]})
h_rec = AP._domains_list(names, {"tab": ["domains"]})
check("view chips on the list views: Latest, Owners, Transfers, current one marked",
      all(">Latest<" in h and ">Owners<" in h and ">Transfers<" in h for h in (h_own, h_tr, h_rec))
      and 'class="chip on" href="/apps?tab=domains&amp;view=owners"' in h_own)
check("owners view links each count to the owner list", f"owner={OWNER}" in h_own)
check("transfers view lists jake.POA", ">jake<" in h_tr)
check("no price, fee, escrow or dash on the new views", all(("1%" not in h and "escrow" not in h.lower() and "price" not in h.lower()
      and "\u2014" not in h and "\u2013" not in h) for h in (h_own, h_tr)))
check("?view= is part of the /apps cache key", HC.canon_qs("/apps", {"tab": ["domains"], "view": ["owners"]}).get("view") == ["owners"])
DM._dir["owners"] = {f"poa1{'A' * 39}{chr(65 + i % 26)}{i:03d}"[:48]: ["jake"] for i in range(25)}
h2 = AP._domains_list(names, {"tab": ["domains"], "view": ["owners"]})
check("20 a page with Next", "view=owners&amp;offset=20" in h2)
print("PASS" if not fails else f"FAIL {len(fails)}: {fails}")
sys.exit(1 if fails else 0)
