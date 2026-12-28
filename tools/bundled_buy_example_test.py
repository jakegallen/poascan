#!/usr/bin/env python3
"""WS37 Round 17 item 7 (spec jakegallen/poascan PR 323): run the documented bundled-buy example end to end against
mocked HTTP responses with the real response shapes. Hermetic, deterministic, no network, no keys, no money.

Proves the example in sdk/python/examples/bundled_buy.py (mirrored in sdk/python/README.md and poascan/sdk_docs.md) runs
start to finish with:
  - a list row whose `want` is a NUMBER (POASCAN list shape), filtered on the row's top-level chain;
  - taker as a poa1 identity and payer as the Solana paying wallet, passed separately to prepare-take;
  - a Solana RPC whose get_latest_blockhash() exposes .value.blockhash;
  - a fee-check reply read as paid and a GET /swaps/{offer_id} body shaped { offer, events } whose filled offer carries status "filled" (no state_label);
  - a stub wallet and transport, so nothing is signed, sent or broadcast.
Usage: PYTHONPATH=sdk/python python3 tools/bundled_buy_example_test.py"""
import base64
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python"))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "examples"))
import bundled_buy as example  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ((" :: " + str(detail)[:400]) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


# Real Solana base58 values (shared with tools/ws37_sdk_serialize_test.py): a want-to, a fee vault, the paying wallet and
# a blockhash. OFFER is a 64-hex offer id. TAKER is a poa1 identity (the buyer), distinct from the Solana payer.
WANT = "2M59vuWgsiuHAqQVB6KvuXuaBCJR8138gMAm4uCuR6EF"
FEE = "327EPrmXp5rRFkcEG8zProMrmHx8BW4CX2Fe6rJrd8qs"
PAYER = "gCr8XkSUeFUxTpZE8HrZMGC98XdGGVyakeocBNTDibJ"
BH = "EWo1KkENqJgXTfLz6tGRqfu8XJVsELwmkHHUgPtHB1sc"
OFFER = "a" * 64
TAKER = "poa1buyeridentityxxxxxxxxxxxxxxxxxxxxxxxxx"

# A prepare-take reply that advertises a supported Solana bundled fee (same shape ws37_sdk_serialize_test pins), with
# funds.payer so planV2TakePayment / serialize resolve the payer. want 0.012 SOL -> 12000000 lamports, fee 120000.
PREPARE_REPLY = {
    "chain": "solana",
    "offer": {"offer_id": OFFER, "want": {"to": WANT, "amount": "0.012", "chain": "solana", "asset": "SOL"}},
    "fee": {"to": FEE, "lamports": 120000},
    "funds": {"payer": PAYER},
    "bundled_fee": {"supported": True, "chain": "solana", "tx_version": "legacy", "signer": "payer",
                    "fee_check": {"route": "POST /api/wallet/v2/fee-check"},
                    "instructions": [
                        {"program": "system", "type": "transfer", "to": WANT, "lamports": 12000000},
                        {"program": "system", "type": "transfer", "to": FEE, "lamports": 120000},
                        {"program": "spl-memo", "program_id": "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
                         "memo": "poaswap-fee:v2:" + OFFER}]}}

POSTS = []


def mock_post(req):
    """Route an SDK-built request to a canned reply by path. Records the taker/payer it saw on prepare-take."""
    path = req.get("path", "")
    POSTS.append(req)
    if "prepare-take" in path:
        body = req.get("body") or {}
        check("prepare-take taker is the poa1 identity, not the Solana payer", body.get("taker") == TAKER, body)
        check("prepare-take carries the Solana payer separately", body.get("payer") == PAYER, body)
        return dict(PREPARE_REPLY)
    if "fee-check" in path:
        return {"state": "paid"}
    # self-custody take (and its fallback): the node reserves and will broadcast once.
    return {"ok": True, "state": "reserved"}


class StubWallet:
    """A signer stub: returns a base58-looking signature and base64 wire bytes. It never holds or reveals a key."""

    def __init__(self):
        self.calls = 0

    def sign_message(self, message_bytes):
        self.calls += 1
        if not isinstance(message_bytes, (bytes, bytearray)) or len(message_bytes) == 0:
            raise AssertionError("wallet.sign_message must receive the decoded message bytes")
        signature = "5" + "1" * 86  # a 64-byte base58 Solana signature is ~87-88 chars
        signed_tx = base64.b64encode(b"\x00" * 64 + bytes(message_bytes)).decode()
        return signature, signed_tx


class _Blockhash:
    def __init__(self, bh):
        self.value = type("V", (), {"blockhash": bh})()


class StubRpc:
    def get_latest_blockhash(self):
        return _Blockhash(BH)


class StubScan:
    def list_swaps(self, status=None, limit=None):
        # a real POASCAN open row: `want` is a NUMBER, the chain is top-level. An old want.get("chain") read would raise.
        return [{"offer_id": OFFER, "v": 2, "chain": "solana", "want": 5000, "maker": "poa1maker"}]


class StubSwap:
    def swaps_by_offer_id(self, offer):
        # GET /swaps/{offer_id} returns { offer, events }. A LIVE filled offer carries status "filled" (offer_state
        # "filled", fill_final true) and NO state_label (state_label is a POAScan list-row field, e.g. "Released").
        # The example must read offer.status, not state_label; this mock has no state_label so a state_label read fails.
        return {"offer": {"offer_id": offer, "status": "filled", "offer_state": "filled", "fill_final": True},
                "events": [{"type": "fill"}]}


class StubMinepoa:
    """A read-only minepoa stub: answers the two reads build_v2_fill_envelope needs (next nonce, chain id). No network."""

    def read(self, path, **_kw):
        if path.startswith("/api/nonce/"):
            return {"next_nonce": 7}
        if path == "/api/params":
            return {"chain_id": "poa-mainnet-1"}
        raise AssertionError(f"unexpected minepoa read: {path}")


class StubClient:
    scan = StubScan()
    swap = StubSwap()
    minepoa = StubMinepoa()


# A poa1 signer hook stub: signs the fill envelope and returns a base58 ed25519 signature. It never holds or reveals a key.
# (WS39: the Python sign_tx does not verify the signature, so a well-formed base58 stub is enough for this hermetic test.)
SIGNER = {"address": TAKER, "sign": lambda payload: "5" + "1" * 86}

wallet = StubWallet()
result = example.bundled_buy(mock_post, wallet, SIGNER, StubRpc(), TAKER, PAYER, client=StubClient())

check("example reported the offer it took", result["offer"] == OFFER, result)
check("example signed exactly once (one bundled payment)", wallet.calls == 1, wallet.calls)
check("example read the fee-check as paid", result["paid"] is True, result)
check("example read status off filled.offer", result["status"] == "filled", result)
check("example resolved done (paid and status filled)", result["done"] is True, result)
check("example posted prepare-take, self-custody take and fee-check (3 writes)", len(POSTS) == 3, [p.get("path") for p in POSTS])

# The live filled offer carries no state_label: a reverted state_label read would see None and never resolve done.
check("the mocked filled offer has no state_label (live shape)", "state_label" not in StubSwap().swaps_by_offer_id(OFFER)["offer"])

# The want on the list row is a number: proves the example never did want.get("chain") on an int.
check("the mocked list row stores want as a number", isinstance(StubScan().list_swaps()[0]["want"], int))

# A list with no open v2 Solana offer raises a clear error, not an AttributeError.
class EmptyScan(StubScan):
    def list_swaps(self, status=None, limit=None):
        return [{"offer_id": "b" * 64, "v": 1, "chain": "solana", "want": 5000}]


class EmptyClient:
    scan = EmptyScan()
    swap = StubSwap()
    minepoa = StubMinepoa()


try:
    example.bundled_buy(mock_post, StubWallet(), SIGNER, StubRpc(), TAKER, PAYER, client=EmptyClient())
    check("no open v2 offer raises RuntimeError", False, "no error raised")
except RuntimeError:
    check("no open v2 offer raises RuntimeError", True)
except Exception as e:  # noqa: BLE001
    check("no open v2 offer raises RuntimeError", False, f"raised {type(e).__name__}: {e}")

print(f"\n{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failing")
sys.exit(1 if FAILS else 0)
