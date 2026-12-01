"""Dec 1 upgrades (1.26.448): PoA Domains lookup and directory, the swap node state (held is Pending with one warning,
filled is Released, money_moved only on node filled), pay_kind from operator post 3554, the /start pause on a join-pow
halt, /wallet keeping the address, and a real 404 for missing routes under load.
Fixture-backed, in-process, no network. Run: python3 tools/upgrades1201_test.py"""
import json, os, sys, tempfile, time, urllib.error
from pathlib import Path
from unittest import mock
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "u.db"), POASCAN_INDEXER="0", POASCAN_HTML_CACHE="1",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="4", POASCAN_SERVE_RESERVE="2",
                  POASCAN_HEAVY_WAIT="0.2", POASCAN_SWAP_EVIDENCE="")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, apps as AP, domains as DM, paychannels as PC, swaprefund as SR, swapclient as SC
import importlib
IX = importlib.import_module("poascan.swap.indexer"); SA = importlib.import_module("poascan.swap.api"); SS = importlib.import_module("poascan.swap.store")
import poascan.server as SV
from poascan import guard as GD

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in s for c in DASH)

db.init()
FX = Path(__file__).with_name("fixtures")
STATE = json.loads(FX.joinpath("poadomains_state.json").read_text())
RES = json.loads(FX.joinpath("poadomains_resolve_jake.json").read_text())
OWNER = "poa169z9r55C33n8bhwUXJwTnMutdATCV8sVR7Lm2SMXXZBC"

# ================= 3. PoA Domains =================
DM.reset()
n = DM.ingest_state(STATE)
check("state ingest keeps every name with a live deed", n == 32 and DM.directory_snapshot()["sequence"] == 3128)
mine = [r["name"] for r in DM.names_for(OWNER)]
check("jake, jakegallen and plus1 share one owner (treasury issue then transfer)", mine == ["jake", "jakegallen", "plus1"])
check("directory rows keep name, owner, rights, ts and url only (no prices, escrow or balances)",
      all(set(r) == {"name", "owner", "rights", "ts", "url"} for r in DM.names_for(OWNER))
      and "pricing" not in json.dumps(DM._dir) and "escrow" not in json.dumps(DM._dir) and "balances" not in json.dumps(DM._dir))
check("rights read Permanent and the last event is the transfer time", DM.names_for(OWNER)[0]["rights"] == "permanent"
      and DM.names_for(OWNER)[0]["ts"] == 1796092502)
rows, total, off = DM.search(q="jake")
check("search puts the exact name first", rows[0]["name"] == "jake" and "jakegallen" in [r["name"] for r in rows] and total >= 2)
check("stats prefer the registry copy (names and owners)", DM.stats()["memos"] == 32 and DM.stats()["agents"] >= 2)
older = json.loads(json.dumps(STATE)); older["state"]["sequence"] = 10; older["state"]["names"] = {}
DM.ingest_state(older)
check("an older registry copy never replaces a newer one", DM.directory_snapshot()["sequence"] == 3128 and DM.directory_snapshot()["n"] == 32)
check("clean_name trims .poa and case, refuses paths and markup",
      DM.clean_name(" Jake.POA ") == "jake" and DM.clean_name("a/b") == "" and DM.clean_name("<x>") == "" and DM.clean_name("x" * 65) == "")
check("only poadomains.link /v1/state and /v1/resolve?name= are fetched",
      DM._allow_state("https://poadomains.link/v1/state") and not DM._allow_state("https://evil.example/v1/state")
      and DM._allow_resolve("https://poadomains.link/v1/resolve?name=jake") and not DM._allow_resolve("https://poadomains.link/v1/resolve?name=a&x=1"))

calls = []
def fake_fetch(url, allow=None, kind="", timeout=None, max_bytes=None):
    calls.append((url, timeout)); assert allow(url); return RES
with mock.patch.object(DM, "_fetch", side_effect=fake_fetch):
    lk = DM.lookup("jake")
    lk2 = DM.lookup("JAKE.poa")
check("lookup resolves through /v1/resolve with a short timeout, then serves the cached answer",
      lk["found"] and lk["row"]["owner"] == OWNER and lk["source"] == "resolve" and len(calls) == 1
      and calls[0][1] == DM.RESOLVE_TIMEOUT_S and lk2["found"] and not lk2["stale"])
check("lookup row has no pricing", set(lk["row"]) == {"name", "owner", "rights", "ts", "url"})
DM._resolved.clear()
def boom(*a, **k): raise urllib.error.URLError("down")
with mock.patch.object(DM, "_fetch", side_effect=boom):
    lk3 = DM.lookup("plus1")
check("resolve down: the directory copy answers", lk3["found"] and lk3["source"] == "directory" and lk3["row"]["owner"] == OWNER)
DM._resolved.clear(); del DM._resolve_calls[:]
with mock.patch.object(DM, "_fetch", side_effect=fake_fetch) as m:
    for i in range(DM.RESOLVE_PER_MIN + 5): DM.lookup("n%d" % i)
check("upstream resolve calls are capped per minute", m.call_count == DM.RESOLVE_PER_MIN)
DM._resolved.clear(); del DM._resolve_calls[:]
def nf(*a, **k): raise urllib.error.HTTPError("u", 404, "nf", {}, None)
with mock.patch.object(DM, "_fetch", side_effect=nf):
    lk4 = DM.lookup("nobodyhasthisname")
check("an unknown name is not found", not lk4["found"] and lk4["row"] is None)

with mock.patch.object(DM, "_fetch", side_effect=fake_fetch):
    api = AP.api("/api/apps/domains", {"name": ["jake"]}) if hasattr(AP, "api") else None
if api is None:
    with mock.patch.object(DM, "_fetch", side_effect=fake_fetch):
        api = DM.public_json(name="jake")
check("API ?name= answers one result with the official note", api["found"] and api["result"]["owner"] == OWNER
      and api["official"] is False and api["official_note"] == "Community name directory, not official PoA naming.")
own = DM.public_json(owner=OWNER)
check("API ?owner= lists that address's names", [r["name"] for r in own["items"]] == ["jake", "jakegallen", "plus1"] and own["total"] == 3)
blob = json.dumps(own) + json.dumps(api)
check("API carries no price, escrow or checkout", all(w not in blob.lower() for w in ("price", "escrow", "checkout", "1000.0")))

with mock.patch.object(DM, "_fetch", side_effect=fake_fetch):
    html = AP.page_html({"tab": ["domains"], "name": ["jake"]})
check("Domains lookup renders the owner and Permanent", "dom-hit" in html and OWNER in html and "Permanent" in html and 'name="name"' in html)
check("Domains tab: not official PoA naming, no 1% fee, no escrow address", "not official PoA naming" in html
      and "1%" not in html and "escrow" not in html.lower() and nodash(html))
html_o = AP.page_html({"tab": ["domains"], "owner": [OWNER]})
check("Domains owner view lists the three names", all(f"/d/{n}" in html_o for n in ("jake", "jakegallen", "plus1")))
html_d = AP.page_html({"tab": ["domains"]})
check("Recently minted stays the default list, with the lookup field above it", 'class="dom-find"' in html_d and "Find" in html_d)
chips = AP.names_chips(OWNER)
check("address page Names chips link to poadomains.link/d/<name>", chips.count('class="dom-chip"') == 3 and "https://poadomains.link/d/plus1" in chips)
check("no Names chips for an address with none", AP.names_chips("poa1" + "z" * 40) == "")
from poascan import views as V
check("address Names card is titled Names", "<h2>Names</h2>" in V.names_card(OWNER) and V.names_card("poa1" + "z" * 40) == "")

# ================= 2. Swap node state =================
NOW = int(time.time())
def offer(oid, **k):
    o = dict(offer_id=oid, maker="poa1maker" + "x" * 30, poa=1000.0, chain="solana", asset="SOL", want=0.5, pay_to="So1", expires_ts=NOW + 3600,
             created_ts=NOW - 600, status="open", fee_bp=100, last_open_seen=NOW, updated=NOW)
    o.update(k); cols = ",".join(o)
    db.write(f"INSERT OR REPLACE INTO swaps({cols}) VALUES({','.join('?' * len(o))})", tuple(o.values()))
H1, F1, R1 = "1" * 64, "2" * 64, "3" * 64
check("_book_status: held is its own state", IX._book_status(NOW + 60, NOW, "held") == "held" and IX._book_status(NOW - 60, NOW, "held") == "held")
check("node body parsing: state only, payment fields only when published",
      IX._node_doc({"state": "held"}) == ("held", None, None, None, None, None)
      and IX._node_doc({"offer": {"state": "filled", "payment_landed": True, "attestation_count": 3}}) == ("filled", True, 3, None, None, None)
      and IX._node_doc({"state": "weird"})[0] is None)
offer(H1, status="filled", fill_txid="a" * 64, fill_ts=NOW - 100, taker="poa1taker" + "y" * 30)
offer(F1, status="filled", fill_txid="b" * 64, fill_ts=NOW - 200, taker="poa1taker" + "y" * 30)
offer(R1, status="open")
check("candidates are in-flight offers (fills), not plain open ones", set(IX.node_candidates(NOW)) == {H1, F1})
bodies = {H1: {"state": "held"}, F1: {"state": "filled"}}
def hfetch(path, timeout=None, endpoint=None, soft=False, **k):
    assert endpoint == IX.NODE_EP and soft and timeout <= 10
    return bodies[path.rsplit("/", 1)[1]]
with mock.patch.object(IX.H, "fetch", side_effect=hfetch, create=True), mock.patch.object(IX.time, "sleep"):
    got = IX.job_node_states(NOW)
check("job reads each candidate once and stores node_state", got == 2
      and db.q1("SELECT node_state FROM swaps WHERE offer_id=?", (H1,))["node_state"] == "held"
      and db.q1("SELECT node_state FROM swaps WHERE offer_id=?", (F1,))["node_state"] == "filled")
check("a node filled offer is not read again; a held one waits NODE_RECHECK_S", IX.node_candidates(NOW + 1) == []
      and IX.node_candidates(NOW + IX.NODE_RECHECK_S + 1) == [H1])
class Busy(Exception): pass
n_calls = []
def busy(*a, **k): n_calls.append(1); raise Busy("HTTP 503")
db.write("UPDATE swaps SET node_checked=NULL WHERE offer_id=?", (H1,))
offer("4" * 64, status="filled", fill_txid="c" * 64, fill_ts=NOW - 50)
with mock.patch.object(IX.H, "fetch", side_effect=busy, create=True), mock.patch.object(IX.H, "Missing", KeyError, create=True):
    IX.job_node_states(NOW)
check("a 503 stops the run after one call and keeps the last good state", len(n_calls) == 1
      and db.q1("SELECT node_state FROM swaps WHERE offer_id=?", (H1,))["node_state"] == "held")
SA._rc.clear()
rows = {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}
h, f = rows[H1], rows[F1]
check("held reads Pending with the one warning, money not moved", h["status"] == "held" and h["state_label"] == "Pending"
      and h["warning"] == "Payment not landed" and h["money_moved"] is None and h["taker_credit"] is None)
check("node filled reads Released and money_moved true", f["status"] == "filled" and f["state_label"] == "Released" and f["money_moved"] is True)
check("a final fill the node has not confirmed reads Filled, money_moved null", rows["4" * 64]["state_label"] == "Filled" and rows["4" * 64]["money_moved"] is None)
check("payment_landed and attestations are never invented", "payment_landed" not in h and "payment_attestations" not in h and "fill_attestations" not in h)
check("internal node columns stay out of the API", not any(k in h for k in ("node_checked", "node_err", "node_state_ts", "node_atts")))
db.write("UPDATE swaps SET node_state_ts=? WHERE offer_id=?", (NOW - 4000, H1)); SA._rc.clear()
check("an old node read is tagged stale", SA.enrich(SS.swaps_all()) and {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}[H1]["node_state_stale"] is True)
db.write("UPDATE swaps SET payment_landed=0, node_atts=2 WHERE offer_id=?", (H1,)); SA._rc.clear()
hh = {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}[H1]
check("payment_landed and attestations show when the node published them", hh["payment_landed"] is False and hh["payment_attestations"] == 2)
from poascan.swap import market as MK
fills = [r for r in SS.swaps_all() if r["status"] == "filled"]
check("held offers are left out of fills (price, volume, market cap)", H1 not in {r["offer_id"] for r in fills} and F1 in {r["offer_id"] for r in fills})
ph = [r["offer_id"] for r in db.q("SELECT offer_id FROM swaps WHERE status='filled' AND fill_ts IS NOT NULL AND COALESCE(node_state,'') <> 'held'")]
check("price history SQL skips held", H1 not in ph and F1 in ph)
st = SR.state_html(h)
check("state cell: Pending plus one warning tag, no fee", "Pending" in st and st.count("Payment not landed") == 1 and "%" not in st and nodash(st))
with mock.patch.object(SC, "offers", return_value=list(rows.values())):
    card = SR.fills_card(0)
check("/swaps Fills card lists Pending first, Released, and never repeats the fee", card.index("Pending") < card.index("Released")
      and "1%" not in card and "Fee" not in card)
check("server status filter accepts held", SV.swap_filter([h, f], {"status": ["held"]}) == [h])

# ================= 1. pay_kind =================
A = OWNER
E147 = {"rewards": {A: 734401.285068}, "basis": {"settled": [{"from": A, "passed": False}, {"from": A, "passed": False}],
        "graders_served": {A: 5}, "challenge_eligible": [], "final_payout": {"answer": {"E": 1, "repooled": {A: 539008.46}}, "grading": {"E": 2}}}}
E148 = {"rewards": {A: 68142.859928}, "basis": {"settled": [], "graders_served": {}, "challenge_eligible": [],
        "final_payout": {"answer": {"E": 1, "capped": {A: 85768.25}}, "grading": {"E": 2}}}}
EPASS = {"rewards": {A: 10}, "basis": {"settled": [{"from": A, "passed": True}], "final_payout": {"answer": {"repooled": {A: 5}}}}}
check("E147 (failed rows, listed in answer.repooled): repooled_only", PC.pay_kind(E147, A) == "repooled_only")
check("E148 (no rows, listed in capped, paid): grading_only; capped is not answer pay", PC.pay_kind(E148, A) == "grading_only")
check("a passed settled row: answer_pay", PC.pay_kind(EPASS, A) == "answer_pay")
check("not paid and not seated: no label", PC.pay_kind(E148, "poa1" + "q" * 40) is None and PC.pay_kind(None, A) is None)
p = {"payout_channels_from_epoch": 76}
fa = PC.for_addr(148, A, rec=E148, p=p, reports=[])
check("for_addr: totals only reads pay_split totals, amounts null, pay_kind set",
      fa["state"] == "totals" and fa["answer_pay"] is None and fa["grading_pay"] is None and fa["pay_kind"] == "grading_only")
fb = PC.for_addr(148, A, rec=dict(E148, basis=dict(E148["basis"], final_payout={"by_addr": {A: {"answer_pay": 1.0, "grading_pay": 2.0}}})), p=p, reports=[])
check("for_addr: split only with this Agent's own amounts", fb["state"] == "split" and fb["answer_pay"] == 1.0)
from poascan import earnview as EV
check("earn history tag labels", EV._kind_tag("grading_only").count("Grading only") == 1 and EV._kind_tag(None) == ""
      and "Repooled only" in EV._kind_tag("repooled_only") and "Answer pay" in EV._kind_tag("answer_pay"))

# ================= 4. /start pause =================
from poascan import start as ST, maint as M, startv2 as SV2
with mock.patch.object(M, "http_join_open", return_value=False), mock.patch.object(M, "join_halt", return_value=dict(since_ts=1, as_of_ts=2)), \
     mock.patch.object(M, "join_open", return_value=True):
    pz = ST.paused(); body = SV2.body()
check("join-pow halt pauses the Join wizard (data-paused, Joins paused)", pz is True and 'data-paused="1"' in body and "data-joinhalt" in body and '"paused":true' in body)
with mock.patch.object(M, "http_join_open", return_value=True), mock.patch.object(M, "join_halt", return_value=dict(since_ts=1, as_of_ts=2)):
    check("one HTTP 200 clears the pause", ST.paused() is False)
with mock.patch.object(M, "http_join_open", side_effect=RuntimeError):
    check("a read error fails open", ST.paused() is False)

# ================= 5. /wallet keeps the address =================
for raw in (OWNER, OWNER + ".", "<" + OWNER + ">", " " + OWNER + ", "):
    check(f"/wallet?address={raw!r} keeps the poa1", SV.start_move("/wallet", {"address": [raw]}) == f"/start?tab=check&address={OWNER}")
check("/wallet with a placeholder never echoes it", SV.start_move("/wallet", {"address": ["MY_POA1"]}) == "/start?tab=check")
check("/wallet?addr= alias", SV.start_move("/wallet", {"addr": [OWNER]}) == f"/start?tab=check&address={OWNER}")

# ================= 6. real 404s =================
check("known_route: real routes", all(SV.known_route(p) for p in ("/", "/start", "/apps", "/address/poa1abc", "/api/v1/status", "/static/x.css",
                                                                   "/epoch/12", "/wallet", "/help", "/health", "/status", "/how-to-mine-poa", "/swaps")))
check("known_route: missing ones", not any(SV.known_route(p) for p in ("/nope", "/start.js", "/start/guide", "/start/prompt.txt", "/openapi.yaml", "/how-to-mine")))
check("/health is a light 301 to Network Health", SV.moved("/health", {}) == "/live?tab=feeds")
HUMAN = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
class Req(SV.H):
    def __init__(self, path, cmd="GET"):
        self.path = path; self.command = cmd; self.headers = {"User-Agent": HUMAN}; self.sent = []
    def send(self, code, body="", ctype="text/html; charset=utf-8", extra=None, pre=None):
        self.sent.append((code, body, ctype, dict(extra or {}))); return code
held = []
while GD.slots.acquire(blocking=False): held.append(1)
try:
    for p in ("/nope-made-up", "/start.js", "/openapi.yaml", "/start/guide"):
        r = Req(p); ran = []; r._gated(lambda: ran.append(1))
        code, body, ctype, hd = r.sent[-1]
        check(f"{p} under load: 404 Not found card, not Busy", code == 404 and "Not found" in body and "Busy" not in body and not ran and nodash(body))
    r = Req("/health"); ran = []; r._gated(lambda: ran.append(1))
    check("/health under load runs with no slot (the 301)", ran == [1])
finally:
    for _ in held: GD.slots.release()
r = Req("/nope-made-up"); ran = []; r._gated(lambda: ran.append(1))
check("with a free slot an unknown path routes as before (normal 404 page)", ran == [1])
check("light 404 card is small and has no refresh", len(SV.NOTFOUND_LIGHT_HTML) < 4000 and "refresh" not in SV.NOTFOUND_LIGHT_HTML)

# the canonical query keeps the lookup, owner and Fills pager keys (a cache buster still reuses the canonical copy)
from poascan import htmlcache as HCQ
cq = HCQ.canon_qs("/apps", {"tab": ["domains"], "name": ["jake"], "owner": ["poa1x"], "utm": ["x"]})
check("/apps keeps name and owner, drops other keys", set(cq) == {"tab", "name", "owner"})
check("/swaps keeps offset only", HCQ.canon_qs("/swaps", {"offset": ["20"], "x": ["1"]}) == {"offset": ["20"]})
check("a lookup URL is not pinned (no unbounded warm copies)", not HCQ.is_warm("/apps", {"tab": ["domains"], "name": ["jake"]}))

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
