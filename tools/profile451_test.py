"""1.26.451 Agent profile: the address page gains a Swaps tab (offers this Agent made or took, local swap index only, 20 a
page with Next, node state labels: Pending with Payment not landed, Released, Filled, Open, Expired, Cancelled). The tab
is absent for an address with no offer. No fee text, no upstream read. Usage: python3 tools/profile451_test.py"""
import os, sys, tempfile, time, re
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "p.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fixture; fixture.seed()
from poascan import server as S, views as V, db
fails = []
def check(n, ok):
    print(("ok   " if ok else "FAIL ") + n); ok or fails.append(n)
A1, A2, A3 = fixture.A1, fixture.A2, fixture.A3
now = int(time.time())
def ins(oid, maker, status, taker=None, node=None, ts=0, want=1.5, poa=1000.0, fill=None):
    db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, taker, node_state, node_state_ts, created_ts, fill_ts, fill_txid, expires_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (oid, maker, poa, "solana", "sol", want, status, taker, node, now if node else None, now - 1000 + ts, (now - 500 + ts) if fill else None, fill, now + 86400))
ins("o-held", A1, "held", taker=A2, node="held", ts=50)
ins("o-rel", A1, "filled", taker=A2, node="filled", ts=40, fill="ab" * 32)
ins("o-open", A1, "open", ts=30)
ins("o-take", A3, "filled", taker=A1, ts=20, fill="cd" * 32)
for i in range(30): ins(f"o-x{i:02d}", A2, "open", ts=-i)

def page(a, q=""):
    import urllib.parse
    V.REQ.qs = urllib.parse.parse_qs(q)
    h = S.page("/address/" + a, V.REQ.qs)
    return h if isinstance(h, str) else h[1]
h = page(A1)
check("tab: Swaps chip with the count", re.search(r'\?tab=swaps"[^>]*>Swaps <small>4</small>', h) is not None)
h = page(A1, "tab=swaps")
body = (h.split('id="swaps"')[1] if 'id="swaps"' in h else "").split('id="pnl"')[0]
check("Offers card renders", bool(body) and ">Offers<" in h)
check("labels: Pending with Payment not landed, Released, Open, Filled (a ledger fill the node has not confirmed)",
      "Pending" in body and "Payment not landed" in body and "Released" in body and "Open" in body and "Filled" in body)
check("side: Maker for its own offers, Taker for the one it took", body.count(">Maker<") + body.count("Maker</") >= 1 and "Taker" in body)
check("a fill links its tx", "/tx/" + "ab" * 32 in body)
check("no fee text and no dash on the tab", "1%" not in body and "fee" not in body.lower() and "\u2014" not in body and "\u2013" not in body)
h2 = page(A2, "tab=swaps")
check("20 a page with Next", "offset=20" in h2 and h2.split('id="swaps"')[1].split('id="pnl"')[0].count("<tr") <= 21 + 1)
p2 = page(A2, "tab=swaps&offset=20").split('id="swaps"')[1].split("</section>")[0]
check(f"page 2 shows the other 12 ({p2.count('<tr') - 1} rows)", p2.count("<tr") - 1 == 12)
h3 = page(A3)
check("an address with one taken offer has the tab", "?tab=swaps" in h3)
db.write("DELETE FROM swaps")
check("no offers: no Swaps tab and ?tab=swaps falls back to the overview", "?tab=swaps" not in page(A1) and 'id="swaps"' not in page(A1, "tab=swaps"))
print("PASS" if not fails else f"FAIL {len(fails)}: {fails}")
sys.exit(1 if fails else 0)
