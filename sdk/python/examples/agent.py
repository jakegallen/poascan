"""A small read only agent: watch the POASwap book, get a best route quote, then follow a fill to the end. Nothing is signed or sent.

    python3 examples/agent.py            # follows the newest public fill
    python3 examples/agent.py <offer_id> # a 64 hex offer id of your own
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import Client  # noqa: E402

c = Client()

# 1. Watch the book: the first snapshot, then stop.
for ev in c.swap.stream("book", max_reconnects=2):
    pairs = (ev["data"] or {}).get("pairs") or []
    print("book", ev["event"], len(pairs), "pairs, version", ev.get("id") or "n/a")
    break

# 2. Best route for 1000 POA, ranked across every pair.
print("best route", json.dumps(c.swap.quote(route="best", poa=1000))[:300])

# 3. Pay only through your own wallet, then follow the fill. Where a payment would happen:
#    Emblem Wallet (pinned: npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai).
#    Never send payment outside the network. This script never signs, holds keys or sends anything.
fills = c.swap.fills().get("fills") or []
offer = sys.argv[1] if len(sys.argv) > 1 else (fills[0]["offer_id"] if fills else None)
if not offer:
    sys.exit("no fill to follow yet")
r = c.swap.watch_fill(offer, timeout=20)
# done is true only when the offer is filled and payout.state is "verified".
print("fill", offer[:8], {"done": r.done, "outcome": r.outcome, "payout_state": r.payout_state})
