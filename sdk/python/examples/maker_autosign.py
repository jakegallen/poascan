"""Maker auto-sign (SDK 0.7.1) for self-custody makers: watch ONE offer and sign and post the release receipt when exactly one intent is on it.
Live by default: signs and posts the receipt when exactly one matching intent is on the offer. Add --dry-run to report only, nothing posted.
python examples/maker_autosign.py <offer_id> [--dry-run]
The signer hook below is a stub that declines. Replace it with your wallet's hook for the key behind offer.want.to.
Never put a private key in this file or pass one to the SDK."""
import json
import re
import signal
import sys

from poascan import MinepoaClient, auto_sign_receipts


class StubSigner:
    def sign(self, payload):
        print("signer stub: declining to sign", payload.get("kind"), payload.get("ref"))
        return None   # return a base58 signature from your wallet here


def main():
    args = [a for a in sys.argv[1:] if a != "--live"]
    live = "--live" in sys.argv[1:]
    if not args or not re.match(r"^[0-9a-fA-F]{64}$", args[0]):
        print("usage: python examples/maker_autosign.py <offer_id> [--dry-run]", file=sys.stderr)
        return 2
    mp = MinepoaClient(base_url="https://minepoa.com")
    log = lambda e: print(json.dumps({"kind": e["kind"], "reason": e.get("reason"), "ref": e.get("ref"), "detail": e.get("detail")}))
    w = auto_sign_receipts(mp, offer=args[0], signer=StubSigner(), enabled=True, live=live, on_dry_run=log, on_skip=log, on_signed=log,
                           on_stop=lambda s: print(json.dumps({"stopped": s["reason"], "polls": s["polls"], "signed_refs": s["signed_refs"]})))
    signal.signal(signal.SIGINT, lambda *_: w.stop("sigint"))
    w.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
