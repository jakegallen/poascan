"""WS48 "WS47 follow-up: archive gaps", behind POASCAN_WS47_RETIRE_V1_SWAPS (on only for exact "1") and effective only
with POASCAN_SWAP_V2 (no new flag: the five fixes apply UNDER the already-live WS47 flag). Server side only. Drives the
ACTUAL store, api, indexer and swaprefund paths, all local and off-network; the two bounded resolver doors
(H.swap_explorer_tx / H.swap_node_offer) are stubbed with counters so the repair can be proven to make NO upstream read.

  1. THE STORED TX DETAIL IS LOCAL OFFER-BODY EVIDENCE. When swap_events has no swap-offer body, the local classifier
     reads tx_detail (batched, local, no resolver budget) and classifies with the strict rule: five cached-v1 offers with
     no swap_events body archive locally after the backfill with NO upstream read; ff48e896 (tx_detail present non-thin,
     release attested, no v==2) stays unknown + visible.
  2. THE ESCROW REFUNDS CARD routes through the shared durable confirmed-v1 exclusion BEFORE grouping/counting/pagination:
     the five archived ids are dropped, unknown + v2 refunds stay, the total + Next reflect the filtered set, records kept.
  3/4. SAFE RE-CLASSIFICATION: a durable v1 with no confirming local body (d3c43e24, 1c2660b3: open, no events, tx missing)
     is CLEARED back to unknown + visible with no archived:true on its detail; 4bf54fff (tx_detail now present non-thin v1)
     stays archived; a confirmed v2 is never cleared. The repair is a local backfill (no upstream read); a no-op batch does
     NOT bump the classification generation.
  5. DIAGNOSTICS: swap_ws47 is present with the counters (resolver_reads_last_cycle <= 3) when WS47 is on, absent off.
  FLAG OFF: every WS48 transform is a no-op and makes no extra read (byte-identical to origin/main).

No network, temp database. Run: python3 -I tools/swap_ws48_archive_gaps_test.py"""
import json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
time.sleep = lambda *a, **k: None

os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws48.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND10_FIXES="1", POASCAN_SWAP_V2_ROUND11_FIXES="1",
                  POASCAN_SWAP_V2_ROUND12_FIXES="1", POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1",
                  POASCAN_WS36_R16_ITEM2_FILLS="1", POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1",
                  POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1")

from poascan import db
db.init()
import poascan.swap.host as H
import poascan.swap.store as S
import poascan.swap.indexer as I
import poascan.swapv2 as V2
import poascan.swaprefund as SR
import poascan.swapclient as SC
import importlib
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())
MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38

# ---- stubbed upstream resolver doors, with counters: the repair must never touch these ----
READS = {"explorer": 0, "node": 0}
def fake_explorer(oid):
    READS["explorer"] += 1
    return None
def fake_node(oid):
    READS["node"] += 1
    return None
H.swap_explorer_tx = fake_explorer
H.swap_node_offer = fake_node

S.ws47_ensure_table()   # create the durable tables up front (lazy on a real box; the test clears them between sections)

V1BODY = {"want": {"asset": "SOL", "chain": "solana"}, "amount": 1000}            # non-thin, no "v": reads v1
V2BODY = {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana", "amount": 1.0}, "amount": 1000}
ATTEST_NO_V = {"release": "attested", "want": {"asset": "SOL", "chain": "solana"}, "amount": 1000}   # attested, no v==2
NODEBODY = {"status": "open", "want": {"asset": "SOL", "chain": "solana"}}   # a node/state body (served_from=node), NOT a swap-offer tx

def put_swap(oid, status="open", created_ts=None, maker=MAKER, taker=None, fill_ts=None):
    H.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, taker, fill_ts, created_ts, "
            "fill_usd, last_open_seen, updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, maker, 1000, "solana", "SOL", 5.0, status, taker, fill_ts, created_ts, None, NOW, NOW))

def put_swap_event_offer(oid, body):
    tx = (oid + "f" * 64)[:64]
    H.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
            "VALUES(?,?,?,?,?,?,1,1,0,?)", (tx, oid, "swap-offer", MAKER, NOW, json.dumps(body), NOW))

def put_tx_detail(oid, body, typ="swap-offer"):
    H.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,?)",
            (oid, json.dumps({"type": typ, "body": body, "final": True}), NOW, 1))

def reset_cursors():
    S.ws47_set_backfill_cursor("", False)
    S.ws48_set_repair_cursor("", False)

# ================= fix 1: the stored tx detail is LOCAL offer-body evidence =================
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events"); H.write("DELETE FROM swap_offer_versions")
H.write("DELETE FROM tx_detail")
FIVE = ["c0e24b3a", "a73a2c9a", "0bc3cd88", "3ea4bb93", "e37b2404"]   # no swap_events body; tx_detail present non-thin v1
for oid in FIVE:
    put_swap(oid, "open", created_ts=NOW - 100)
    put_tx_detail(oid, V1BODY)
put_swap("ff48e896", "open", created_ts=NOW - 100); put_tx_detail("ff48e896", ATTEST_NO_V)   # attested, no v==2 -> unknown
reset_cursors()
READS["explorer"] = READS["node"] = 0

# the host hook reads tx_detail bodies batched and local
td = H.swap_tx_detail_bodies(FIVE + ["ff48e896"])
check("fix1: swap_tx_detail_bodies batched-reads the stored tx bodies", all(oid in td for oid in FIVE) and td.get("c0e24b3a") == V1BODY)

n = I._ws47_backfill(NOW)
dv = S.ws47_versions(FIVE + ["ff48e896"])
check("fix1: five cached-v1 offers archive locally after the backfill (durable v1)", all(dv.get(o) == 1 for o in FIVE))
check("fix1: the backfill made NO upstream read for the tx_detail evidence", READS["explorer"] == 0 and READS["node"] == 0)
check("fix1: ff48e896 (attested, no v==2) stays UNKNOWN (not v1)", "ff48e896" not in dv)
_rows = [{"offer_id": o, "status": "open", "version": 1} for o in FIVE] + [{"offer_id": "ff48e896", "status": "open", "version": 1}]
default_ids = {r["offer_id"] for r in A.ws47_filter([dict(r) for r in _rows])}
only1_ids = {r["offer_id"] for r in A.ws47_filter([dict(r) for r in _rows], "1")}
check("fix1: the five are ABSENT from the default list, ff48e896 stays visible", default_ids == {"ff48e896"})
check("fix1: the five are PRESENT in ?version=1 (archived confirmed v1 only)", only1_ids == set(FIVE))

# ================= fix 3/4: safe re-classification of rows stored wrong =================
# d3c43e24, 1c2660b3: durable v1 but no confirming local body (no swap_events, tx_detail missing) -> cleared to unknown.
# 4bf54fff: durable v1 and tx_detail present non-thin v1 -> stays archived. A confirmed v2 is never cleared.
BAD = ["d3c43e24", "1c2660b3"]
for oid in BAD:
    put_swap(oid, "open", created_ts=None)        # open, book-learned (created_ts null), no events, no tx_detail
    S.ws47_record(oid, 1, "wrongly-archived")     # simulate the durable v1 WS48 must clear
put_swap("4bf54fff", "open", created_ts=NOW - 50); put_tx_detail("4bf54fff", V1BODY); S.ws47_record("4bf54fff", 1, "prior")
o_v2keep = "00ffv2keep"
put_swap(o_v2keep, "filled", fill_ts=NOW - 10); S.ws47_record(o_v2keep, 2, "durable-v2")
S.ws48_set_repair_cursor("", False)
READS["explorer"] = READS["node"] = 0
g_before = S.ws47_gen()
I._ws48_repair(NOW)
check("fix3: durable v1 with no confirming body is CLEARED (unknown again)", S.ws47_version("d3c43e24") is None and S.ws47_version("1c2660b3") is None)
check("fix3: a cleared offer is visible on the default list again",
      {r["offer_id"] for r in A.ws47_filter([{"offer_id": o, "status": "open", "version": 1} for o in BAD])} == set(BAD))
det_bad = A.ws47_mark_archived_detail({"offer": {"offer_id": "d3c43e24", "version": 1, "v": 1}, "events": []})
check("fix3: a cleared offer's detail has NO archived:true", "archived" not in det_bad["offer"])
check("fix4: 4bf54fff (tx_detail confirms v1) stays archived", S.ws47_version("4bf54fff") == 1)
check("fix4: a confirmed v2 is never cleared by the repair", S.ws47_version(o_v2keep) == 2)
check("fix4: the repair made NO upstream read", READS["explorer"] == 0 and READS["node"] == 0)
check("fix4: the repair bumped the generation once (a classification changed)", S.ws47_gen() > g_before)

# a second repair pass over now-correct rows is a NO-OP: it does not bump the generation
S.ws48_set_repair_cursor("", False)
g_noop = S.ws47_gen()
READS["explorer"] = READS["node"] = 0
I._ws48_repair(NOW)
check("fix4: a no-op repair batch does NOT bump the generation", S.ws47_gen() == g_noop)
check("fix4: the no-op repair made NO upstream read", READS["explorer"] == 0 and READS["node"] == 0)

# ===== MUST-FIX (re-review): a durable v1 STAYS archived only on STORED EVIDENCE, never the bare source string =====
# d3c43e24 and 1c2660b3 ALSO carry source "resolver:offer_body" (the resolver is the only writer that could have marked
# them v1), but their tx read is a node/served_from=node body that NEVER confirms v1, so no confirming OFFER body was ever
# persisted for them. They MUST return to unknown. A GENUINE resolver v1 is told apart ONLY by a persisted confirm-body
# (store.ws47_record_confirm_body), which re-confirms LOCALLY in the repair with NO upstream read and NO loop.

# ---- (a) d3c43e24 / 1c2660b3: source "resolver:offer_body", NO swap_events, NO persisted body, but their ONLY stored tx
#         read is a node/served_from=node body (type != swap-offer) that NEVER confirmed the offer -> POSITIVE local
#         evidence the v1 is unsupported -> CLEARED. (Round 4: the bare source alone no longer clears; the node-body
#         footprint is the positive distinguisher from a genuine pre-existing resolver v1 - see section (e).) ----
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events"); H.write("DELETE FROM swap_offer_versions")
H.write("DELETE FROM tx_detail"); H.write("DELETE FROM swap_offer_version_bodies")
RESBAD = ["d3c43e24", "1c2660b3"]
for oid in RESBAD:
    put_swap(oid, "open", created_ts=NOW - 30)
    put_tx_detail(oid, NODEBODY, typ="swap")        # served_from=node footprint: a non-swap-offer tx body, can NEVER confirm v1
    S.ws47_record(oid, 1, "resolver:offer_body")    # the bare resolver source, but NO confirming OFFER body was ever persisted
check("mustfix(a): d3c43e24 / 1c2660b3 carry source resolver:offer_body with NO persisted confirm-body", S.ws47_confirm_bodies(RESBAD) == {})
check("mustfix(a): their only stored tx is a node/non-swap-offer body (positive unsupported evidence)",
      H.swap_tx_detail_nonoffer(RESBAD) == set(RESBAD) and H.swap_tx_detail_bodies(RESBAD) == {})
reset_cursors(); S.ws48_set_repair_cursor("", False)
READS["explorer"] = READS["node"] = 0
I._ws48_repair(NOW)
check("mustfix(a): d3c43e24 / 1c2660b3 (resolver:offer_body + node-body footprint) CLEAR to unknown + visible",
      S.ws47_version("d3c43e24") is None and S.ws47_version("1c2660b3") is None)
check("mustfix(a): the clearing repair made NO upstream read", READS["explorer"] == 0 and READS["node"] == 0)
det_a = A.ws47_mark_archived_detail({"offer": {"offer_id": "d3c43e24", "version": 1, "v": 1}, "events": []})
check("mustfix(a): a cleared offer's detail has NO archived:true", "archived" not in det_a["offer"])

# ---- (b) a genuine resolver v1 identified by a PERSISTED confirm-body (STORED EVIDENCE) stays archived, no read, no loop ----
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_offer_version_bodies")
GENSEED = "gen5eed1"
put_swap(GENSEED, "open", created_ts=NOW - 25)         # no swap_events / tx_detail body of its own
S.ws47_record(GENSEED, 1, "resolver:offer_body"); S.ws47_record_confirm_body(GENSEED, V1BODY, NOW)   # the STORED EVIDENCE
S.ws48_set_repair_cursor("", False)
READS["explorer"] = READS["node"] = 0
I._ws48_repair(NOW)
check("mustfix(b): a durable v1 with a persisted confirm-body STAYS archived across the repair", S.ws47_version(GENSEED) == 1)
check("mustfix(b): the repair re-confirmed it LOCALLY with NO upstream read", READS["explorer"] == 0 and READS["node"] == 0)
READS["explorer"] = READS["node"] = 0   # the following resolver cycle: it is durable, so the resolver scan excludes it -> no loop
I._ws47_resolver(NOW)
check("mustfix(b): it stays durable v1 across the following resolver cycle (no clear -> re-confirm loop)", S.ws47_version(GENSEED) == 1)
check("mustfix(b): the resolver made NO read (a durable v1 is excluded from the resolver scan)", READS["explorer"] == 0 and READS["node"] == 0)

# ---- (c) the RESOLVER write path: an explorer v1 confirmation PERSISTS the confirm-body, so the next repair keeps it ----
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_offer_version_bodies")
GENV1 = "gen1uine1"
put_swap(GENV1, "open", created_ts=NOW - 15)           # unknown, no durable row, no local body
def explorer_v1_body(oid):
    READS["explorer"] += 1
    return dict(V1BODY)                                # the offer's OWN present non-thin v1 explorer body
_orig_expl = H.swap_explorer_tx
H.swap_explorer_tx = explorer_v1_body
READS["explorer"] = READS["node"] = 0
try:
    I._ws47_resolver(NOW)
    check("mustfix(c): the resolver confirms the genuine v1 from the explorer offer body", S.ws47_version(GENV1) == 1)
    check("mustfix(c): the resolver PERSISTED the confirming offer body as local evidence", GENV1 in S.ws47_confirm_bodies([GENV1]))
finally:
    H.swap_explorer_tx = _orig_expl   # back to the no-op counting stub: the repair must read nothing
S.ws48_set_repair_cursor("", False)
READS["explorer"] = READS["node"] = 0
I._ws48_repair(NOW)
check("mustfix(c): the resolver-persisted v1 STAYS archived in the repair with NO upstream read",
      S.ws47_version(GENV1) == 1 and READS["explorer"] == 0 and READS["node"] == 0)

# ---- (d) a LOCAL v2 body upgrades a resolver-source durable v1; the nit (thin swap_events + non-thin tx_detail v1) stays v1 ----
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events"); H.write("DELETE FROM swap_offer_versions")
H.write("DELETE FROM tx_detail"); H.write("DELETE FROM swap_offer_version_bodies")
UPG = "upg2v2aa"                                        # durable v1 (resolver source) but a LOCAL v2 body now -> upgrades to v2
put_swap(UPG, "open", created_ts=NOW - 20); put_tx_detail(UPG, V2BODY); S.ws47_record(UPG, 1, "resolver:offer_body")
NITOID = "n1thin01"                                     # durable v1, NON-resolver source: only the nit prevents a wrong-clear
put_swap(NITOID, "open", created_ts=NOW - 40); put_swap_event_offer(NITOID, {"epoch": None}); put_tx_detail(NITOID, V1BODY)
S.ws47_record(NITOID, 1, "prior")
S.ws48_set_repair_cursor("", False)
READS["explorer"] = READS["node"] = 0
I._ws48_repair(NOW)
check("mustfix(d): a LOCAL v2 body still upgrades a resolver-source durable v1 to v2", S.ws47_version(UPG) == 2)
check("nit: a thin swap_events placeholder + non-thin tx_detail v1 body stays v1 (tx_detail preferred, not cleared)",
      S.ws47_version(NITOID) == 1)
check("mustfix(d): the repair made NO upstream read", READS["explorer"] == 0 and READS["node"] == 0)

# ---- (e) a PRE-EXISTING resolver v1 (persisted BEFORE the confirm-body table): source "resolver:offer_body", NO
#         confirm-body, NO local offer body (no swap_events / tx_detail), and NO contradicting node tx body. It is a
#         genuine archived v1 whose offer body simply was not persisted, so it STAYS archived with NO upstream read and NO
#         resolver-ledger reset - including a FINAL (expired) offer already at the 3-attempt resolver cap, which must stay
#         archived with ZERO resolver reads across several cycles (the keep-unless-positive-evidence rule; it differs from
#         d3c43e24 / 1c2660b3 ONLY by the absence of their node-body footprint). ----
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events"); H.write("DELETE FROM swap_offer_versions")
H.write("DELETE FROM tx_detail"); H.write("DELETE FROM swap_offer_version_bodies"); H.write("DELETE FROM swap_version_probe")
PREEX = "pre3x1st"                                     # open pre-existing resolver v1: no body of any kind, no node tx
put_swap(PREEX, "open", created_ts=NOW - 60); S.ws47_record(PREEX, 1, "resolver:offer_body")
PREEXF = "pre3xfin"                                    # FINAL (expired) pre-existing resolver v1, already at the attempt cap
put_swap(PREEXF, "expired", created_ts=NOW - 9000); S.ws47_record(PREEXF, 1, "resolver:offer_body")
for _ in range(I.WS47_FINAL_MAX_ATTEMPTS):             # drive the probe ledger to the final cap, as a restart would have persisted it
    S.ws47_record_probe(PREEXF, NOW, NOW + 600, True)
check("mustfix(e): neither pre-existing resolver v1 has a persisted confirm-body or a contradicting node tx body",
      S.ws47_confirm_bodies([PREEX, PREEXF]) == {} and H.swap_tx_detail_nonoffer([PREEX, PREEXF]) == frozenset())
pf = S.ws47_probes([PREEXF]).get(PREEXF) or {}
check("mustfix(e): the final pre-existing resolver v1 is at the 3-attempt resolver cap",
      (pf.get("attempts") or 0) >= I.WS47_FINAL_MAX_ATTEMPTS)
READS["explorer"] = READS["node"] = 0
g_e = S.ws47_gen()
for _ in range(3):                                     # several repair + resolver cycles: it must never flicker, re-read or loop
    S.ws48_set_repair_cursor("", False)
    I._ws48_repair(NOW)
    I._ws47_resolver(NOW)
check("mustfix(e): a PRE-EXISTING resolver v1 (no body, no node tx) STAYS durable v1 across repair + resolver cycles",
      S.ws47_version(PREEX) == 1 and S.ws47_version(PREEXF) == 1)
check("mustfix(e): neither the repair nor the resolver made ANY upstream read (no re-read, no loop)",
      READS["explorer"] == 0 and READS["node"] == 0)
check("mustfix(e): the no-op keep did NOT bump the classification generation", S.ws47_gen() == g_e)
pf2 = S.ws47_probes([PREEXF]).get(PREEXF) or {}
check("mustfix(e): the repair did NOT reset or advance the final offer's resolver ledger",
      (pf2.get("attempts") or 0) == (pf.get("attempts") or 0))
det_e = A.ws47_mark_archived_detail({"offer": {"offer_id": PREEX, "version": 1, "v": 1}, "events": []})
check("mustfix(e): the kept pre-existing resolver v1 is still marked archived on its detail", det_e["offer"].get("archived") is True)

# ================= fix 2: the Escrow refunds card routes through the shared exclusion =================
ARCH5 = ["3f6c9e7a", "c0a3ef94", "701e1702", "2215e13f", "da8c60e5"]
H.write("DELETE FROM swap_offer_versions")
for oid in ARCH5:
    put_swap(oid, "refunded", fill_ts=NOW - 5); S.ws47_record(oid, 1, "archived-v1")
KEPT = ["k%06x" % i for i in range(25)]   # 25 unknown/v2 refund offers that must remain (proves count + Next after filter)
def _refund_row(oid):
    return dict(offer=oid, maker=MAKER, amount=1000, close_height=100, refund_txid=None, epoch=7,
                close_ts=NOW - 1000, segment=None)
synthetic = [_refund_row(o) for o in ARCH5] + [_refund_row(o) for o in KEPT]
_orig_all = SR._all_refunds
SR._all_refunds = lambda: [dict(r) for r in synthetic]
try:
    filtered = {r.get("offer") for r in SR._ws47_refunds(SR._all_refunds())}
    check("fix2: _ws47_refunds drops the five archived confirmed v1, keeps the rest", filtered == set(KEPT))
    html = SR.refunds_card(0)
    check("fix2: the refunds card HTML omits all five archived ids", not any(("/tx/" + o) in html for o in ARCH5))
    check("fix2: the card keeps unknown/v2 refunds (first page rows present)", ("/tx/" + KEPT[0]) in html)
    check("fix2: total + Next reflect the FILTERED set (25 kept -> page 2 Next link)", "roffset=20" in html)
finally:
    SR._all_refunds = _orig_all

# ================= fix 5: diagnostics swap_ws47 present on, absent off =================
stats = A.ws47_stats()
need = {"confirmed_v1", "confirmed_v2", "unknown", "archived", "resolver_reads_last_cycle", "resolver_reads_total",
        "resolver_retries", "backfill_classified", "reclassified_from_tx_detail", "unarchived_unsupported_v1"}
check("fix5: swap_ws47 present with every counter when WS47 is on", isinstance(stats, dict) and need <= set(stats))
check("fix5: archived == confirmed_v1", stats.get("archived") == stats.get("confirmed_v1"))
check("fix5: resolver_reads_last_cycle <= 3", stats.get("resolver_reads_last_cycle") <= 3)
check("fix5: counters reflect the repair work (reclassified_from_tx_detail > 0, unarchived > 0)",
      stats.get("reclassified_from_tx_detail") > 0 and stats.get("unarchived_unsupported_v1") > 0)
check("fix5: gate ws47_on() is True when WS47 is on", A.ws47_on() is True)

# ================= FLAG OFF: every WS48 transform is a no-op, no extra read =================
os.environ["POASCAN_WS47_RETIRE_V1_SWAPS"] = "0"
try:
    check("flag off: ws47_stats() is None (swap_ws47 absent)", A.ws47_stats() is None and A.ws47_on() is False)
    check("flag off: ws47_archived_ids empty", A.ws47_archived_ids(ARCH5) == frozenset() and SC.ws47_archived_ids(ARCH5) == frozenset())
    off_refunds = [dict(r) for r in synthetic]
    check("flag off: _ws47_refunds is identity (same object)", SR._ws47_refunds(off_refunds) is off_refunds)
    check("flag off: swap_tx_detail_bodies returns {}", H.swap_tx_detail_bodies(FIVE) == {})
    check("flag off: swap_tx_detail_nonoffer returns empty (no read, byte-identical)", H.swap_tx_detail_nonoffer(RESBAD) == frozenset())
    check("flag off: ws47_clear_version / version_counts no-op", S.ws47_clear_version("4bf54fff") is False
          and S.ws47_version_counts() == {"confirmed_v1": 0, "confirmed_v2": 0, "unknown": 0})
    check("flag off: confirm-body helpers no-op (no table)", S.ws47_record_confirm_body("x", V1BODY) is False
          and S.ws47_confirm_bodies(["x"]) == {})
    READS["explorer"] = READS["node"] = 0
    check("flag off: repair no-op, no read", I._ws48_repair(NOW) == 0 and READS["explorer"] == 0 and READS["node"] == 0)
finally:
    os.environ["POASCAN_WS47_RETIRE_V1_SWAPS"] = "1"

print("\nALL PASS" if not fails else "\n%d FAILED" % len(fails))
sys.exit(1 if fails else 0)
