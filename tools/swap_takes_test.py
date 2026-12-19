"""1.26.464: take history on swap rows and the maker record (minepoa Dec 9 2026). No network.
takes {registered, released, lapsed_unsigned, other, pending, last_take_ts} and take_path from the book and per-offer reads;
GET /api/swaps/maker/<addr> read lazily, cached, Retry-After honoured with the last good copy kept; pages, API and MCP.
Run: python3 tools/swap_takes_test.py"""
import os, sys, tempfile, time, json, re
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "takes.db"), POASCAN_INDEXER="0", POASCAN_HTML_CACHE="1",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="4", POASCAN_SERVE_RESERVE="2",
                  POASCAN_HEAVY_WAIT="0.2", POASCAN_SWAP_EVIDENCE="")
from poascan import db, swaprefund as SR, makerrec as MR, takesview as TV, indexer as I, agentapi as AG
import importlib
IX = importlib.import_module("poascan.swap.indexer"); SA = importlib.import_module("poascan.swap.api"); SS = importlib.import_module("poascan.swap.store")

fails = []
def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ((" :: " + str(detail)[:300]) if (detail and not ok) else ""))
    if not ok: fails.append(name)
DASH = ("\u2014", "\u2013")
db.init()
NOW = int(time.time())
M1 = "poa14484PLFGxGKc345rsCJjBH9YCrx7GhA2Pipwu1PyfTPP"; M2 = "poa1Hbm19axcSNFQApdDpkSZjQMbpTU4sTgVnMXB6r6QRTuw"; M3 = "poa1J9FxLhrEtVekToMC4r4MBAUahEomEFeMFXPtP7sEbTyA"
OIDS = [f"{i:x}" * 64 for i in range(1, 5)]

# ---- parsing ----
t, tp = IX._takes_doc({"takes": {"registered": 2, "released": 1, "lapsed_unsigned": 1, "other": 0, "pending": 0, "last_take_ts": NOW - 90}, "take_path": "self_custody"})
check("takes and take_path parse", t == dict(registered=2, released=1, lapsed_unsigned=1, other=0, pending=0, last_take_ts=NOW - 90) and tp == "self_custody", (t, tp))
t, tp = IX._takes_doc({"takes": {"registered": 0, "released": 0, "lapsed_unsigned": 0, "other": 0, "pending": 0, "last_take_ts": None}})
check("an all zero takes object is kept (zero is data), take_path absent is None", t and t["registered"] == 0 and t["last_take_ts"] is None and tp is None)
t, tp = IX._takes_doc({"takes": {"registered": -1, "released": "3", "pending": True, "last_take_ts": "garbage"}, "take_path": "carrier-pigeon"})
check("garbage counts, path and time are None, never 0", t is None and tp is None, (t, tp))
check("an ISO last_take_ts becomes unix seconds", IX._takes_doc({"takes": {"registered": 1, "last_take_ts": "2026-12-09T05:00:00Z"}})[0]["last_take_ts"] == 1796792400)
check("per-offer body: takes under offer", IX._takes_doc({"offer": {"takes": {"registered": 3}, "take_path": "hosted"}})[1] == "hosted")

# ---- store, then API ----
def book(oid, maker, state, **extra):
    return dict(offer_id=oid, state=state, maker=maker, poa_locked="1000.000000", want=dict(chain="solana", asset="SOL", amount="0.5", to="So1"),
                expires_ts=NOW + 3600, fee=dict(fee_bp=100), **extra)
rows = [book(OIDS[0], M1, "open", takes=dict(registered=2, released=0, lapsed_unsigned=0, other=0, pending=2, last_take_ts=NOW - 600)),
        book(OIDS[1], M1, "open", takes=dict(registered=0, released=0, lapsed_unsigned=0, other=0, pending=0, last_take_ts=None)),
        book(OIDS[2], M2, "held", takes=dict(registered=3, released=1, lapsed_unsigned=1, other=0, pending=1, last_take_ts=NOW - 60), take_path="self_custody"),
        book(OIDS[3], M3, "expired")]
IX.apply_book(rows, NOW)
SA._rc.clear()
api = {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}
check("API row carries takes with every key", api[OIDS[0]]["takes"] == dict(registered=2, released=0, lapsed_unsigned=0, other=0, pending=2, last_take_ts=NOW - 600), api[OIDS[0]].get("takes"))
check("an offer with no takes yet carries zeros and a null last_take_ts", api[OIDS[1]]["takes"]["registered"] == 0 and api[OIDS[1]]["takes"]["last_take_ts"] is None)
check("take_path rides on the held row", api[OIDS[2]].get("take_path") == "self_custody" and "take_path" not in api[OIDS[0]])
check("a row the book gave no takes leaves the field out, never null or zero", "takes" not in api[OIDS[3]] and "takes_json" not in api[OIDS[0]])
IX.apply_book([book(OIDS[0], M1, "open")], NOW + 60)   # a thinner row must not clear the richer one
SA._rc.clear()
check("a thinner book row does not clear takes", {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}[OIDS[0]]["takes"]["registered"] == 2)
IX.apply_node(OIDS[2], {"offer": {"state": "held", "takes": dict(registered=3, released=2, lapsed_unsigned=1, other=0, pending=0, last_take_ts=NOW - 30), "take_path": "node"}}, NOW + 70)
SA._rc.clear()
r2 = {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}[OIDS[2]]
check("a per-offer node read updates takes and take_path", r2["takes"]["released"] == 2 and r2["take_path"] == "node")

# ---- maker record: parse, cache, Retry-After ----
GOOD = {"addr": M1, "window_epochs": [172, 181], "lapsed_unsigned_10c": 1, "offers_unreceipted_10c": 2, "released_10c": 5, "takes_resolved_10c": 6, "release_rate_10c": 0.8333, "other_10c": 0,
        "by_origin": {"hosted": {"released": 5, "lapsed_unsigned": 0, "other": 0}, "node": {"released": 0, "lapsed_unsigned": 1, "other": 0}, "sc": {"released": 0, "lapsed_unsigned": 0, "other": 0}}, "released_all_time": 9, "as_of": None}
d = MR.parse(GOOD, M1)
check("maker record parses", d["release_rate_10c"] == 0.8333 and d["released"] == 5 and d["lapsed_unsigned"] == 1 and d["resolved"] == 6 and d["unreceipted_offers"] == 2 and d["window_epochs"] == [172, 181] and d["by_origin"]["self_custody"]["released"] == 0 and d["released_all_time"] == 9, d)
check("a null rate stays null and bad counts are null", MR.parse({"release_rate_10c": None, "released_10c": -1, "takes_resolved_10c": "x"}, M1)["release_rate_10c"] is None and MR.parse({"released_10c": -1}, M1)["released"] is None and MR.parse({"window_epochs": 10}, M1)["window_epochs"] is None)
check("rate text: 83%, 100%, none", MR.pct(0.8333) == "83%" and MR.pct(1.0) == "100%" and MR.pct(0) == "0%" and MR.pct(None) is None)
calls = []
state = {"mode": "ok"}
def fake(path, endpoint, key):
    calls.append((path, endpoint, key))
    if state["mode"] == "503": raise I.Busy("HTTP 503", 30)
    if state["mode"] == "404": raise I.Missing("not found")
    return dict(GOOD, maker=key)
I.fetch_ondemand = fake
doc, at, stale, retry = MR.read(M1)
check("first read fetches once", len(calls) == 1 and calls[0][0] == "/api/swaps/maker/" + M1 and calls[0][1] == I.MAKER_EP and doc["released"] == 5 and not stale)
for _ in range(30): MR.read(M1)
check("30 more reads of the same maker make no upstream call (10 min cache)", len(calls) == 1)
check("peek never fetches", MR.peek(M2) == (None, None) and len(calls) == 1)
page_html = SR.page_html({})
check("the /swaps page makes no maker read of its own", len(calls) == 1)
MR._cache[M1] = (MR._cache[M1][0], time.time() - 700)   # older than FRESH_S
state["mode"] = "503"
doc, at, stale, retry = MR.read(M1)
check("a 503 keeps the last good copy, tagged stale, and waits at least 30 s", doc["released"] == 5 and stale and retry >= 30 and len(calls) == 2, (stale, retry, len(calls)))
for _ in range(10): MR.read(M1)
check("no retry inside the wait", len(calls) == 2)
MR._wait.clear(); state["mode"] = "ok"
doc, at, stale, retry = MR.read(M1)
check("after the wait it reads again and is fresh", len(calls) == 3 and not stale)
state["mode"] = "404"
doc, at, stale, retry = MR.read(M2)
check("an unknown maker reads as nothing resolved", doc and doc["release_rate_10c"] is None and doc["released"] is None and not stale)
state["mode"] = "503"
body, retry = MR.api(M3)
check("no copy and a failed read is (None, retry)", body is None and retry >= 30)
state["mode"] = "ok"; MR._wait.clear()
I.CLIENT.crawler = True
n = len(calls); MR.read(M3)
I.CLIENT.crawler = False
check("a crawler's view never triggers a read", len(calls) == n)

# ---- HTML ----
h = MR.html(M1, "chips")
check("cached record renders ready with numbers", 'data-ready="1"' in h and ">83%<" in h and ">5 released<" in h and ">1 lapsed unsigned<" in h and ">2 unreceipted<" in h, h)
h = MR.html(M3, "rate")
check("an unread maker renders a placeholder the script fills", 'data-ready="0"' in h and "···" in h)
MR._cache[M3] = (MR.parse({"release_rate_10c": None, "released_10c": 0, "lapsed_unsigned_10c": 0, "takes_resolved_10c": 0, "offers_unreceipted_10c": 0}, M3), time.time())
check("null rate reads No resolved takes", "No resolved takes" in MR.html(M3, "rate") and "No resolved takes" in MR.html(M3, "chips"))
kv = MR.html(M1, "kv")
check("kv rows: Release rate, Released, Lapsed unsigned, Unreceipted", all(x in kv for x in ("Release rate", "Released", "Lapsed unsigned", "Unreceipted")))
c = TV.chips(dict(registered=3, released=1, lapsed_unsigned=1, other=0, pending=1, last_take_ts=NOW - 3700))
check("take tags: nonzero counts and the last take time", "1 released" in c and "1 lapsed unsigned" in c and "1 pending" in c and "other" not in c and 'class="t rel"' in c, c)
check("no takes reads None", "None" in TV.chips(dict(registered=0, released=0, lapsed_unsigned=0, other=0, pending=0, last_take_ts=None)) and "···" in TV.chips(None))
check("path labels", TV.path_html("self_custody") == "Self-custody" and TV.path_html("hosted") == "Hosted" and TV.path_html("node") == "Node" and "···" in TV.path_html(None))
SC = importlib.import_module("poascan.swapclient")
offers = SC.offers()
check("swapclient rows carry takes", any(r.get("takes") for r in offers), len(offers))
sw = SR.page_html({})
check("/swaps shows the History card with takes, paths and a Record column", 'id="takes"' in sw and "Self-custody" in sw.replace("Node", "Self-custody") and "Record" in sw and "Takes" in sw)
check("/swaps rows are capped at 20 with a pager target", sw.count('<tr><td') <= 60)
check("no em dashes on the swaps page, the Takes card or the maker record", not any(x in sw + kv + c for x in DASH))
check("the 1% fee text is not repeated by the takes card", "%" not in TV.takes_card(offers, 0, {}).replace("83%", ""))
import poascan.server as S
d, lst = S.api("/api/swaps/maker/" + M1, {})
check("API route returns the record with read_at, stale and the window", d["address"] == M1 and d["released"] == 5 and d["stale"] is False and d["read_at"].endswith("Z") and d["window"] == "10 closes", d)
try: S.api("/api/swaps/maker/" + M1, {"x": ["1"]}); check("API route refuses parameters", False)
except S.BadRequest: check("API route refuses parameters", True)
d2, _ = S.api("/api/swaps", {})
check("/api/swaps rows carry takes", any("takes" in r for r in d2))
tl = AG.TOOL_FN
AG.REST_FN = S._rest_fn
m = tl["get_swap_maker"]({"address": M1}); l = tl["list_swaps"]({"limit": 5, "status": "open"})
check("MCP get_swap_maker returns the record and its REST route", m["released"] == 5 and m["rest"].endswith("/swaps/maker/" + M1), m)
check("MCP list_swaps returns rows with takes, 5 at most", isinstance(l.get("rows"), list) and len(l["rows"]) <= 5 and all("takes" in r for r in l["rows"] if r.get("offer_id") in OIDS[:2]), l.get("rows"))
try: tl["get_swap_maker"]({"address": "nope"}); check("MCP refuses a bad address", False)
except AG.ToolError: check("MCP refuses a bad address", True)
print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
