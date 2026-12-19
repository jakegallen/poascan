"""READ FIRST, in this order, and reread the section for a call before each write (do not skim):
  1. minepoa's own docs: https://minepoa.com/go.md and https://minepoa.com/skill.md   (the source of truth for every write)
  2. POASwap's public SDK pages: https://poaswap.io/docs/sdk/  (alerts.md, timing.md, recovery.md, sdk-asks.md)
This SDK only fills gaps. It never signs, holds keys or sends payment: YOUR signer callback supplies the credential, and approve() is your mandate.

The hands-off buy, alert driven: wake when an order is taken, held or settled; polling is only the fallback.
    python3 examples/agent.py <offer_id>                              # dry run: signer and approve are stubs, so nothing is sent
    ALERTS_ID=... ALERTS_TOKEN=... python3 examples/agent.py <id>     # wake from your swap alert subscription, saved by you earlier
A close takes about 15 min and an upgrade about 30 min today (2 to 5 min later). The API stops accepting writes then; wait_until_ready and
take_flow wait it out, and every number comes from the API (/swaps/status trade_window), never from a constant.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import Client  # noqa: E402

c = Client()
offer = sys.argv[1] if len(sys.argv) > 1 else ""
if not re.fullmatch(r"[0-9a-fA-F]{64}", offer):
    sys.exit("usage: python3 examples/agent.py <64 hex offer id>")


def signer(unsigned):
    """Your credential comes from YOUR signer. Replace this stub with a call into your own wallet or key service; it receives the unsigned request
    (method, host, path, body, Idempotency-Key) and returns {"headers": {...}}. Never put a key in a URL or on a command line.
    Upcoming (not shipped): a node version that broadcasts the payment itself, with Agents only verifying before they attest; this callback is the one place that changes."""
    raise RuntimeError(f"wire your own signer for {unsigned['kind']}: nothing was sent")


def approve(intent):
    """Your mandate: price bounds, size caps, allowed pairs, expiry. Return True only when this exact write is allowed. This stub declines."""
    return {"ok": False, "reason": f"stub: wire your own mandate (would take {intent['poa']} POA)"}


# 1. Timing first: is a close, upgrade or warm-up under way? (read only)
w = c.swap.window(notices=True)
print("window", w["state"], w["message"] or "", "safe_min_seconds_left", w["safe_min_seconds_left"])

# 2. The resumable take flow: preflight, intent, approve, signer, take, wait for the receipt, complete, wait for the fill.
#    The same store on a rerun resumes with the SAME Idempotency-Key and never takes twice.
alerts = {"id": os.environ["ALERTS_ID"], "token": os.environ["ALERTS_TOKEN"]} if os.environ.get("ALERTS_ID") and os.environ.get("ALERTS_TOKEN") else None
r = c.swap.take_flow(offer, signer, approve, alerts=alerts, until="settled", wait_ready=False,
                     notify=lambda n: print("notify", n["kind"], n["line"]), on_stage=lambda s: print("stage", s["stage"]))
print("flow", r["status"], "; ".join(r["reasons"]))

# 3. Wake on events (take, held, settled) instead of polling, once you hold a subscription (subscribe_alerts, signed by your own key).
if alerts:
    hit = c.swap.wait_for(offer, "settled", alerts=alerts, timeout=3600)
    print("wait", "settled" if hit["reached"] else hit["ended"] or "timed out", "via", hit["via"])
    s = c.swap.settlement(offer)   # payment_landed is display only: it does not release escrow
    print("settlement", {"stage": s["stage"], "payment_landed": s["payment_landed"], "payment_attestations": s["payment_attestations"], "refunded": s["refunded"]})
