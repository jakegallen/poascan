"""WS31 (swap v2 Round 11 fixes) item 2d: the per-row "Stale" tag rule in poascan/swaprefund.state_html (which the
History card via poascan/takesview.takes_card, the Open v2 card and the /tx offer detail in poascan/market.py all render
through). With POASCAN_SWAP_V2_ROUND11_FIXES on, a settled row (the node says filled, or a final fill is linked) no
longer prints a per-row Stale tag; a genuinely-unknown-and-old row keeps it; the JSON node_state_stale field is
untouched. Flag off is byte-identical. No network; a temp database.

Tests (spec jakegallen/poascan#323 test 7). Usage: python3 tools/swap_v2_round11_stale_tag_test.py"""
import os, sys, tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r11t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db   # noqa: E402
db.init()
from poascan import swaprefund as SR, takesview as TV   # noqa: E402

STALE = "Showing a saved copy"   # the unique text of the per-row Stale tag

def flags(round11):
    os.environ["POASCAN_SWAP_V2"] = "1"
    if round11:
        os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND11_FIXES", None)
def clear_flags():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND11_FIXES"):
        os.environ.pop(k, None)

FILLED_NODE = dict(offer_id="a" * 64, status="filled", state_label="Filled", node_state="filled",
                   node_state_stale=True, node_state_at="2026-01-01T00:00:00Z")
FILLED_TXID = dict(offer_id="b" * 64, status="filled", state_label="Filled", node_state=None, fill_txid="c" * 64,
                   node_state_stale=True, node_state_at="2026-01-01T00:00:00Z")
UNKNOWN_OLD = dict(offer_id="d" * 64, status="held", state_label="Pending", node_state=None,
                   node_state_stale=True, node_state_at="2026-01-01T00:00:00Z")

# ===================================================== flag on =======================================================
flags(True)
check("7: a filled row (node_state filled) has NO per-row Stale tag", STALE not in SR.state_html(dict(FILLED_NODE)))
check("7: a settled row with a linked fill_txid has NO per-row Stale tag", STALE not in SR.state_html(dict(FILLED_TXID)))
check("7: a genuinely-unknown-and-old row KEEPS the Stale tag", STALE in SR.state_html(dict(UNKNOWN_OLD)))
# the JSON node_state_stale field is not changed by rendering
o = dict(FILLED_NODE); SR.state_html(o)
check("7: state_html does not change the JSON node_state_stale field", o.get("node_state_stale") is True)
# integration: the History card (takes_card) renders a filled row with a take and shows no per-row Stale tag
row = dict(FILLED_NODE, takes={"registered": 1, "released": 1, "last_take_ts": 1_700_000_000}, maker="poa1" + "A" * 40,
           poa=1000.0, take_path="hosted")
card = TV.takes_card([row])
check("7: the History card (takes_card) shows no per-row Stale tag for a filled row", STALE not in card)

# ===================================================== flag off (byte-identical) =====================================
flags(False)
check("7: flag off, a filled row KEEPS the Stale tag (today's behavior, byte-identical)", STALE in SR.state_html(dict(FILLED_NODE)))
check("7: flag off, an unknown-and-old row keeps the Stale tag", STALE in SR.state_html(dict(UNKNOWN_OLD)))
clear_flags()

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
