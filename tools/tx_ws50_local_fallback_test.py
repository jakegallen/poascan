"""WS50 "serve tx lookups from the local index when upstream is paused", behind POASCAN_WS50_TX_LOCAL_FALLBACK (on only
for exact "1"). Server side only (incl. the server-rendered /tx/<id> page). It drives the ACTUAL tx_api, views.tx,
agentapi.t_tx, the server light-path page handler and the swap store/api, all local and off-network. The upstream door
(indexer.fetch_ondemand + the fast index) and the swap upstream doors + H.write are wrapped with TRIPWIRES that count any
call while ARMED, so the WS50 fallback is proven to make NO minepoa / fast-index read and NO DB write during a pause.

Proves, with the production flags on (WS35..WS47, WS49), WS50 off and on:
  1. INCIDENT SHAPE: a v2 swap-fill known ONLY from swaps + swap_node_fills (no txs / tx_detail), lookup paused -> the
     address page lists it; tx_api (both aliases share it) and the /tx page return 200 source:"local" stale:true with a
     stored as_of; WS49 on -> swap.taker_credit 4017295.87251. Repeated with the fill only in swap_events / only in txs /
     only in a stale non-final tx_detail / only in the in-memory address cache.
  2. NOT-YET-INDEXED: a well-formed unknown id while paused -> API 200 code:"not_yet_indexed", found:false, NO top-level
     id, no-store, Retry-After-worthy; page 503 with EXACTLY "Still being indexed. Check the address page." + the address
     link for a known address / ?address= query / same-origin Referer, and none for a malformed or external one.
  3. FINALITY never over-claimed: swap/address evidence alone is never Final; an explicit final swap_events row is final.
  4. WS47: a durable v1 fill returns archived:true by exact id; v2 / unknown are not archived.
  5. WS49: refunded / cancelled / held fills carry null credit; WS49 off omits the credit fields.
  6. NO EXTRA UPSTREAM READS and NO DB WRITES from the fallback (tripwires), count not above flag-off (zero both).
  7. RECOVERY: once upstream answers, the next lookup returns the normal full tx.
  8. FLAG OFF: the paused lookup keeps origin/main's behavior (tx_api raises the paused NotFound; no WS50 field).

No network, temp database. Run: python3 -I tools/tx_ws50_local_fallback_test.py"""
import json, os, sys, tempfile, time, datetime as _dt

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
time.sleep = lambda *a, **k: None

os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws50.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_SWAP_V2_ROUND11_FIXES="1", POASCAN_SWAP_V2_ROUND12_FIXES="1", POASCAN_R15_MM_AND_INDEXING="1",
                  POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1", POASCAN_WS37_R17_FIXES="1",
                  POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS43_SWAPS_FRESHNESS="1",
                  POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1",
                  POASCAN_WS49_FALLBACK_TAKER_CREDIT="1")

from poascan import db
db.init()
from poascan import indexer as I, fastindex as FX, server as S, views as V, agentapi as AG, txlocal as TXL
import poascan.swap.host as H
import poascan.swap.store as SS

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)

FILL = "7d33c81033ccfecd4b59f99abbc17fb63bf2465fd0b103a051689abfb1a6fd7d"
OFFER = "940bf9e9f329243c33b76d86492e8851616015c29aeeaca675c1a243dbdbac03"
MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
FILL_TS = int(_dt.datetime(2026, 12, 31, 15, 12, 30, tzinfo=_dt.timezone.utc).timestamp())
NOW = int(time.time())

def reset_swaps():
    db.write("DELETE FROM swaps"); db.write("DELETE FROM swap_node_fills"); db.write("DELETE FROM swap_events")
    db.write("DELETE FROM txs"); db.write("DELETE FROM tx_detail")

def put_offer(status="filled", poa=4057874.618697, fee_bp=100, fill_txid=FILL, cancel_txid=None, node_state=None):
    db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, taker, fill_txid, fill_ts, "
             "cancel_txid, fee_bp, created_ts, last_open_seen, updated, node_state) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (OFFER, MAKER, poa, "solana", "sol", 10.0, status, TAKER, fill_txid, FILL_TS,
              cancel_txid, fee_bp, FILL_TS - 60, FILL_TS - 60, FILL_TS, node_state))

def put_node_fill():
    db.write("INSERT OR REPLACE INTO swap_node_fills(offer_id, fill_txid, taker, fill_ts, source, created_ts, updated) "
             "VALUES(?,?,?,?,?,?,?)", (OFFER, FILL, TAKER, FILL_TS, "node", FILL_TS, FILL_TS))

# ---- upstream + write tripwires (any call while ARMED is a bug) ----
IO = {"up": 0, "write": 0, "armed": False}
def arm(v=True): IO["armed"] = v
def up_trip(*a, **k):
    if IO["armed"]: IO["up"] += 1
    raise I.Busy("WS50 must not read upstream")
I.fetch_ondemand = up_trip
FX.tx_detail = lambda tid, visitor=True: None   # fast index: never has it in these tests
_orig_write = db.write
# The WS50 fallback must write NONE of the served tx/swap data tables. Scope the tripwire to exactly those tables, so an
# incidental page-chrome write under prod flags (e.g. WS44 persisting a since_fill 'blobs' entry while rendering the /tx
# page) is NOT miscounted as a fallback write. A genuine write to any served table below is still caught.
_WRITE_WATCH = ("tx_detail", "txs", "swaps", "swap_node_fills", "swap_events", "invalid_txs")
def guard_write(*a, **k):
    sql = a[0] if (a and isinstance(a[0], str)) else ""
    if IO["armed"] and any(t in sql for t in _WRITE_WATCH): IO["write"] += 1
    return _orig_write(*a, **k)

# pause controls
PAUSE = {"halted": True, "route": False}
I.route_open = lambda rid="tx_lookup": PAUSE["route"]
I.halted = lambda tpl, now=None: ({"text": "halted", "until": NOW + 3600} if PAUSE["halted"] else None)
I.halt_notice = lambda tpl, data="indexed", as_of=None, now=None: ("tx lookup paused" if PAUSE["halted"] or not PAUSE["route"] else None)

def set_ws50(on):
    if on: os.environ["POASCAN_WS50_TX_LOCAL_FALLBACK"] = "1"
    else: os.environ.pop("POASCAN_WS50_TX_LOCAL_FALLBACK", None)

# ---------------------------------------------------------------- 1. incident shape
def incident(source_setup, label, expect_credit=True):
    reset_swaps(); source_setup()
    set_ws50(True)
    db.write = guard_write; IO.update(up=0, write=0); arm(True)
    try:
        r = S.tx_api(FILL)
    finally:
        arm(False); db.write = _orig_write
    ok = (r.get("found") and r.get("source") == "local" and r.get("stale") is True and r.get("as_of") and r.get("id") == FILL)
    check(f"[{label}] tx_api 200 source:local stale:true with a stored as_of (not request time)", ok and r.get("as_of") != time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW)))
    check(f"[{label}] local_source named + confirmation not over-claimed", r.get("local_source") and r.get("confirmation") in ("unconfirmed", "unknown") and not r.get("final"))
    check(f"[{label}] NO upstream read, NO DB write from the fallback", IO["up"] == 0 and IO["write"] == 0)
    if expect_credit:
        sw = r.get("swap") or {}
        check(f"[{label}] WS49 swap.taker_credit 4017295.87251", sw.get("taker_credit") == 4017295.87251)
    return r

incident(lambda: (put_offer(), put_node_fill()), "swaps+node_fills")
incident(lambda: put_offer(), "swaps only")
def ev_only():
    put_offer()   # offer row so the swap evidence resolves; the event carries the body
    db.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
             "VALUES(?,?,?,?,?,?,?,?,?,?)", (FILL, OFFER, "swap-fill", TAKER, FILL_TS, json.dumps({"offer": OFFER, "v": 2}), 0, 0, 0, FILL_TS))
incident(ev_only, "swap_events body (non-final)")
def txs_only():
    put_offer()
    db.write("INSERT OR REPLACE INTO txs(id, type, from_addr, to_addr, amount, epoch, ts, final, first_seen, last_seen, source) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (FILL, "swap-fill", TAKER, None, None, 7, FILL_TS, 0, FILL_TS, FILL_TS, "explorer/address"))
incident(txs_only, "txs archive row (non-final)")
def stale_detail():
    put_offer()
    db.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,?)",
             (FILL, json.dumps({"id": FILL, "type": "swap-fill", "from_addr": TAKER, "ts": FILL_TS, "final": False, "body": {"offer": OFFER}}), NOW - 9999, 0))
incident(stale_detail, "stale non-final tx_detail")

# ---- fill only in the in-memory address cache ----
reset_swaps(); set_ws50(True)
V._WS50_TX_IDX.clear()
V._ws50_index_addr(TAKER, {"txs": [{"id": FILL, "type": "swap-fill", "from_addr": TAKER, "ts": FILL_TS, "final": True}]}, NOW)
with V._addr_lock:
    V._addr_cache[TAKER] = (NOW + 300, {"txs": []}, NOW)
db.write = guard_write; IO.update(up=0, write=0); arm(True)
try: r = S.tx_api(FILL)
finally: arm(False); db.write = _orig_write
check("[address cache] 200 source:local, from address_cache, never Final (address row is not finality proof)",
      r.get("source") == "local" and r.get("local_source") == "address_cache" and not r.get("final") and r.get("confirmation") == "unconfirmed")
V._WS50_TX_IDX.clear(); V._addr_cache.clear()

# ---------------------------------------------------------------- address page lists the fill (incident)
reset_swaps(); put_offer(); put_node_fill(); set_ws50(True)
try: card = V.swaps_card(TAKER, 1, {})
except Exception as e: card = "ERR " + str(e)
check("address Offers card lists the fill with a /tx link carrying ?address= (WS50 on)",
      ("/tx/" + FILL) in card and ("?address=" + TAKER) in card)

# ---------------------------------------------------------------- /tx page (server light path, no upstream, no slot)
class FakeReq:
    def __init__(self, path, headers=None):
        self.command = "GET"; self.path = path; self.headers = headers or {}
        self.sent = None
    def _path_only(self): return self.path.split("?")[0]
    def _norm(self): return self._path_only()
    def _cf_origin_reject(self): return False
    def _key_guard_reject(self): return False
    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None, pre=None):
        self.sent = (code, body if isinstance(body, str) else str(body), extra or {})
FakeReq._ws50_tx_page_light = S.H._ws50_tx_page_light
FakeReq._ws50_page_address = S.H._ws50_page_address
FakeReq._WS50_TX_RX = S.H._WS50_TX_RX

class Hdrs(dict):
    def get(self, k, d=None): return dict.get(self, k, d)

def page_light(path, headers=None):
    fr = FakeReq(path, Hdrs(headers or {}))
    db.write = guard_write; IO.update(up=0, write=0); arm(True)
    try: handled = fr._ws50_tx_page_light()
    finally: arm(False); db.write = _orig_write
    return handled, fr.sent

reset_swaps(); put_offer(); put_node_fill(); set_ws50(True)
handled, sent = page_light("/tx/" + FILL)
check("/tx page: 200 local copy, X-Stale, no-store, no upstream read, no DB write",
      handled and sent and sent[0] == 200 and sent[2].get("X-Stale") == "true" and sent[2].get("Cache-Control") == "no-store" and IO["up"] == 0 and IO["write"] == 0)
check("/tx page: shows Stale + source + as-of, never Final/Confirmed",
      sent and "Stale" in sent[1] and "local index" in sent[1] and "Final" not in sent[1] and "Confirmed" not in sent[1])

# ---------------------------------------------------------------- 2. not-yet-indexed
UNKNOWN = "a" * 64
reset_swaps(); set_ws50(True)
IO.update(up=0, write=0); db.write = guard_write; arm(True)
try: r = S.tx_api(UNKNOWN)
finally: arm(False); db.write = _orig_write
check("not-yet-indexed API: 200 code+status not_yet_indexed, found:false, NO top-level id, source null, as_of null, retry_after_s 60",
      r.get("code") == "not_yet_indexed" and r.get("status") == "not_yet_indexed" and r.get("found") is False and "id" not in r and r.get("source") is None and r.get("as_of") is None and r.get("retry_after_s") == 60 and r.get("tx") == UNKNOWN)

def not_indexed_page(path, headers=None):
    handled, sent = page_light(path, headers)
    return sent
MSG = "Still being indexed. Check the address page."
sent = not_indexed_page("/tx/" + UNKNOWN)
check("not-yet-indexed page: 503, Retry-After 60, no-store, EXACT message", sent and sent[0] == 503 and sent[2].get("Retry-After") == "60" and sent[2].get("Cache-Control") == "no-store" and MSG in sent[1])
check("not-yet-indexed page: no address link when none known", sent and "/address/" not in sent[1])
sent = not_indexed_page("/tx/" + UNKNOWN + "?address=" + TAKER)
check("not-yet-indexed page: ?address= gives an address link", sent and ("/address/" + TAKER) in sent[1])
sent = not_indexed_page("/tx/" + UNKNOWN, {"Host": "poascan.io", "Referer": "https://poascan.io/address/" + TAKER})
check("not-yet-indexed page: same-origin Referer gives an address link", sent and ("/address/" + TAKER) in sent[1])
sent = not_indexed_page("/tx/" + UNKNOWN, {"Host": "poascan.io", "Referer": "https://evil.example/address/" + TAKER})
check("not-yet-indexed page: external Referer is IGNORED", sent and ("/address/" + TAKER) not in sent[1])
sent = not_indexed_page("/tx/" + UNKNOWN + "?address=poa1BAD!!!")
check("not-yet-indexed page: malformed ?address is ignored", sent and "/address/" not in sent[1])
# related local record (an offer whose fill is not this tx) names the address for an unknown tx
reset_swaps(); put_offer(fill_txid="c" * 64)
sent = not_indexed_page("/tx/" + UNKNOWN)
check("not-yet-indexed page: no false link from an unrelated offer", sent and ("/address/" + TAKER) not in sent[1])

# ---------------------------------------------------------------- 3. finality: explicit final is final
reset_swaps(); put_offer()
db.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
         "VALUES(?,?,?,?,?,?,?,?,?,?)", (FILL, OFFER, "swap-fill", TAKER, FILL_TS, json.dumps({"offer": OFFER, "v": 2}), 1, NOW, 0, FILL_TS))
set_ws50(True)
r = S.tx_api(FILL)
check("explicit final swap_events row -> final:1, confirmation final", r.get("final") == 1 and r.get("confirmation") == "final")

# dropped fill never final
reset_swaps(); put_offer()
db.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
         "VALUES(?,?,?,?,?,?,?,?,?,?)", (FILL, OFFER, "swap-fill", TAKER, FILL_TS, json.dumps({"offer": OFFER}), 0, NOW, 1, FILL_TS))
r = S.tx_api(FILL)
check("dropped swap_events row -> never final", not r.get("final") and r.get("dropped"))

# ---------------------------------------------------------------- 4. WS47 archived by exact id
reset_swaps(); put_offer(); put_node_fill()
SS.ws47_ensure_table()
_orig_write("INSERT OR REPLACE INTO swap_offer_versions(offer_id, version, source, confirmed_ts) VALUES(?,?,?,?)", (OFFER, 1, "body", NOW))
r = S.tx_api(FILL)
check("WS47: a durable-v1 fill returns archived:true by exact id", r.get("archived") is True)
_orig_write("UPDATE swap_offer_versions SET version=2 WHERE offer_id=?", (OFFER,))
r = S.tx_api(FILL)
check("WS47: a durable-v2 fill is NOT archived", not r.get("archived"))

# ---------------------------------------------------------------- 5. WS49 credit nulls on refund/cancel/held + off omits
reset_swaps(); put_offer(status="cancelled", fill_txid=None, cancel_txid=FILL);
r = S.tx_api(FILL)
check("WS49: a cancel tx carries null credit", (r.get("swap") or {}).get("taker_credit") is None)
reset_swaps(); put_offer(status="held")
r = S.tx_api(FILL)
check("WS49: a held fill carries null credit", (r.get("swap") or {}).get("taker_credit") is None)
reset_swaps(); put_offer(); put_node_fill(); set_ws50(True)
os.environ.pop("POASCAN_WS49_FALLBACK_TAKER_CREDIT", None)
r = S.tx_api(FILL)
check("WS49 off: credit fields are omitted from swap", "taker_credit" not in (r.get("swap") or {}))
os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = "1"

# ---------------------------------------------------------------- 6. no-extra-reads parity flag off vs on (both zero)
reset_swaps(); put_offer(); put_node_fill()
set_ws50(False)
IO.update(up=0, write=0); db.write = guard_write; arm(True)
try:
    try: S.tx_api(FILL)
    except Exception: pass
finally: arm(False); db.write = _orig_write
off_up = IO["up"]
set_ws50(True)
IO.update(up=0, write=0); db.write = guard_write; arm(True)
try: S.tx_api(FILL)
finally: arm(False); db.write = _orig_write
check("no extra upstream reads: WS50 on count not above flag-off (both 0 during pause)", IO["up"] <= off_up and IO["up"] == 0 and IO["write"] == 0)

# ---------------------------------------------------------------- 7. recovery
reset_swaps(); put_offer(); put_node_fill(); set_ws50(True)
PAUSE.update(halted=False, route=True)
calls = []
def node_ok(path, ep, key):
    calls.append(key)
    return dict(id=key, type="swap-fill", from_addr=TAKER, ts=FILL_TS, final=True, body={"offer": OFFER})
I.fetch_ondemand = node_ok
r = S.tx_api(FILL)
check("recovery: once upstream answers, the normal full tx returns (source node, final)", r.get("source") == "node" and r.get("final") and calls == [FILL])
I.fetch_ondemand = up_trip
PAUSE.update(halted=True, route=False)

# ---------------------------------------------------------------- 8. flag off byte-identical (paused keeps NotFound)
reset_swaps(); put_offer(); put_node_fill(); set_ws50(False)
raised = None
try: S.tx_api(FILL)
except Exception as e: raised = e
check("flag off: a paused swap-only fill keeps origin/main's paused NotFound (no WS50 200 local)",
      raised is not None and type(raised).__name__ == "NotFound" and getattr(raised, "extra", {}).get("found") is False)

# ---------------------------------------------------------------- 9. review fix 1: conflicting fills -> common fields only, no credit
OFFER2 = "b1b2" + "9" * 60
MAKER2 = "poa1" + "x" * 38
def put_offer2():
    db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, taker, fill_txid, fill_ts, "
             "cancel_txid, fee_bp, created_ts, last_open_seen, updated, node_state) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (OFFER2, MAKER2, 4057874.618697, "solana", "sol", 10.0, "filled", TAKER, FILL, FILL_TS,
              None, 100, FILL_TS - 60, FILL_TS - 60, FILL_TS, None))
reset_swaps(); put_offer(); put_offer2(); set_ws50(True)
r = S.tx_api(FILL); sw = r.get("swap") or {}
check("conflict: two offers claim the fill -> 200 local, found, marked partial",
      bool(r.get("found")) and r.get("source") == "local" and r.get("stale") is True and r.get("partial") is True)
check("conflict: NO taker_credit and NO single offer_id shown (common fields only)",
      "taker_credit" not in sw and sw.get("offer_id") is None)
check("conflict: differing maker dropped, shared taker kept",
      sw.get("maker") is None and sw.get("taker") == TAKER)

# ---------------------------------------------------------------- 10. review fix 2: unknown tx during BACKOFF (not halt) -> not_yet_indexed, not 404
BACKOFF_ID = "d" * 64
reset_swaps(); set_ws50(True)
PAUSE.update(halted=False, route=True)   # not paused/halted: a pure endpoint backoff -> get_tx_detail Busy, node stays "unavailable"
_orig_gtd = I.get_tx_detail
def _boom(t, node=True): raise I.Busy("backing off")
I.get_tx_detail = _boom
try:
    rb = S.tx_api(BACKOFF_ID)
finally:
    I.get_tx_detail = _orig_gtd; PAUSE.update(halted=True, route=False)
check("backoff: unknown tx during backoff/Busy (not halted) -> 200 not_yet_indexed, NOT a plain 404",
      rb.get("code") == "not_yet_indexed" and rb.get("found") is False and rb.get("node") == "unavailable" and "id" not in rb)

# ---------------------------------------------------------------- 11. review fix 3: invalid_txs preserved (not final, no credit); bare invalid id is found
reset_swaps(); put_offer(); put_node_fill(); set_ws50(True)
db.write("INSERT OR REPLACE INTO invalid_txs(txid, error, first_seen) VALUES(?,?,?)", (FILL, "bad-sig", FILL_TS))
r = S.tx_api(FILL); sw = r.get("swap") or {}
check("invalid: an invalid swap-fill is marked invalid, never final, confirmation invalid",
      bool(r.get("found")) and r.get("invalid") is True and r.get("final") == 0 and r.get("confirmation") == "invalid")
check("invalid: no credit and no settled state_label on an invalid fill",
      "taker_credit" not in sw and sw.get("state_label") is None)
reset_swaps(); set_ws50(True)
BARE_INVALID = "e" * 64
db.write("INSERT OR REPLACE INTO invalid_txs(txid, error, first_seen) VALUES(?,?,?)", (BARE_INVALID, "refused", FILL_TS))
r = S.tx_api(BARE_INVALID)
check("invalid: a bare invalid id is served found+invalid (not not_yet_indexed)",
      bool(r.get("found")) and r.get("invalid") is True and r.get("code") != "not_yet_indexed" and r.get("id") == BARE_INVALID)
db.write("DELETE FROM invalid_txs")

print("ALL OK" if not fails else f"FAIL: {len(fails)}: {fails}")
sys.exit(1 if fails else 0)
