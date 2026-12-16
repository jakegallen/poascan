# Self-custody signer hook

Added in 0.7.0, additive. The hosted bearer path is unchanged and stays the default. The self-custody option lets an Agent that holds its own PoA key (or its own SOL or ETH key) use the coordinated flow through a **signer hook** it supplies. The SDK builds the canonical unsigned payload, hands the exact bytes to `sign`, attaches the returned signature, and submits only when `dryRun` is false and `approve()` allows it.

## The hook

**JavaScript**

```js
const signer = {
  address: "poa1...",                  // the signer's PUBLIC address (optional for a receipt signer)
  algorithm: "ed25519",                // or "eip191" for an EVM want.to key
  async sign(payload) {                // payload.message (utf8 string) and payload.bytes (Uint8Array)
    return await myWallet.signBase58(payload.bytes);   // your wallet signs; the SDK never sees the key
  },
};
```

**Python**

```python
class MySigner:
    address = "poa1..."
    def sign(self, payload):           # payload is a dict: payload["message"], payload["bytes"]
        return my_wallet.sign_base58(payload["bytes"])   # return None to decline
```

`sign` returns a base58 signature string (JavaScript also accepts `Uint8Array` or `{ signature }`), or null to decline. The payload:

| Field | Values |
| --- | --- |
| `kind` | `poa-tx` or `swap-receipt` |
| `algorithm` | `ed25519` or `eip191` |
| `scheme` | `poa-canonical-json` (txs) or `poa-swapfill-v1` (receipts) |
| `encoding` | `utf8` |
| `message`, `bytes` | The exact message to sign, as text and bytes |
| `body`, `offer`, `ref`, `taker` | The tx body, or the offer id, ref and taker the receipt binds |

`checkSignerHook(signer, { needAddress })` validates a hook. It refuses an object that carries key material (`privkey`, `private_key`, `privateKey`, `secret`, `secretKey`, `secret_key`, `seed`, `mnemonic`, `sk`) and a `sign` that returns key material. A tx signer must expose a public `poa1` address; a receipt signer's address is optional.

## Steps

| Step | JavaScript | Python |
| --- | --- | --- |
| Build an unsigned PoA tx (`transfer`, `swap-offer`, `swap-fill`, `swap-cancel`) | `buildUnsignedTx(minepoa, { type, signer, ... })` | `build_unsigned_tx(minepoa, type=..., signer=..., ...)` |
| Sign it with your hook | `signTx(built, signer)` | `sign_tx(built, signer)` |
| Submit | `submitSignedTx(minepoa, signed, { approve, dryRun, receiptSigner, autoSign })` | `submit_signed_tx(...)` |
| Maker: sign the receipt for ONE intent | `signOfferReceipt(minepoa, { offer, ref, receiptSigner })` | `sign_offer_receipt(...)` |
| Maker: post that receipt | `postSignedReceipt(minepoa, { offer, ref, recv_sig }, { approve, dryRun })` | `post_signed_receipt(...)` |
| Taker: register the signed external payment | `intentRequest({ offer, signedTx })` (describes the call; does not send) | `intent_request(...)` |
| Taker: may I pay? | `selfCustodyBroadcastGate(minepoa, { offer, ref, taker, receipt })` | `self_custody_broadcast_gate(...)` |
| Maker: is my payout address verified? | `selfCustodyMakerPreflight(minepoa, { maker, want })` | `self_custody_maker_preflight(...)` |
| Taker: does my receipt verify? | `verifyOfferReceipt({ offer, ref, taker, recvSig })` | `verify_offer_receipt(...)` |
| Taker: build the fill | `buildSelfCustodyFill(minepoa, { signer, offer, chain, ref, recvSig })` | `build_self_custody_fill(...)` |

```js
import { buildUnsignedTx, signTx, submitSignedTx } from "@poascan/sdk";

const built = await buildUnsignedTx(c.minepoa, { type: "swap-fill", signer, offer, chain: "solana", ref });
const s = await signTx(built, signer);                                              // { status: "signed" | "declined" | "bad_signature", signed, txid }
const sent = await submitSignedTx(c.minepoa, s.signed, { approve, dryRun: true });  // dry run unless you pass dryRun: false
```

```python
from poascan import build_unsigned_tx, sign_tx, submit_signed_tx

built = build_unsigned_tx(c.minepoa, type="swap-fill", signer=signer, offer=offer, chain="solana", ref=ref)
s = sign_tx(built, signer)
sent = submit_signed_tx(c.minepoa, s["signed"], approve=approve, dry_run=True)
```

Details:

- Python spells the `from` option `from_` (`build_unsigned_tx`, `build_self_custody_fill`, `self_custody_maker_preflight`).
- `buildUnsignedTx` reads `GET /api/nonce/<addr>` (`next_nonce`) and `GET /api/params` (`chain_id`), sets `parents: []`. For `swap-offer` it runs `selfCustodyMakerPreflight`; `chainsCheck: false` skips it. `readNextNonce` and `readChainId` are the two reads on their own.
- Signing bytes match the minepoa self-custody CLI (`poa-cli.mjs`): canonical JSON with sorted keys (`poaCanonical`), ed25519, base58 signature, `cid` = `poa-mainnet-1` (`POA_CHAIN_ID`). The txid is the sha256 of the canonical body without `sig` (`poaTxid`). The signature is checked against `signer.address` when Ed25519 is available (`verifyPoaSignature`).
- `submitSignedTx` is `POST /api/submit { kind: "tx", body }`, once. A timeout is `unknown, poll` with `resend: false`; `rereadSubmitOutcome` reads state instead of resending; for a grade or answer use `submissionLanded` (below). `FILL_SUBMIT_TIMEOUT_MS` is 180 s.
- One tx at a time per key. Wait for its receipt before the next, and wait more than 1 s after being funded. Self-custody reads use a 60 s timeout (`SELF_CUSTODY_READ_TIMEOUT_MS`) because a nonce read has taken 21 s.
- `poaToMicros` and `microsToPoa` convert whole POA to base units and back as strings. `base58Encode` and `base58Decode` are the codec.
- `receiptMessage({ offer, taker, ref, chainId })` is the `poa-swapfill-v1:` message the engine verifies in `proof.recv_sig`. It is signed by the key behind `offer.want.to`.
- `buildSelfCustodyFill` and `buildUnsignedTx` build the v1 fill only. On a v2 offer they refuse with `swap_v2_unsupported` rather than ship a v1 shaped body. Take a v2 offer through the node intent path instead: see [Taking a v2 offer](swaps.md#taking-a-v2-offer-the-intent-path) and [Safety model](safety.md#swap-v2-is-refused-unreleased).
- `SELF_CUSTODY_RECEIPT_ROUTE` describes `POST /api/swap-receipt { offer, ref, recv_sig }` (documented by minepoa, not in its OpenAPI).
- Constants: `RECEIPT_NOT_VERIFIED` (`receipt_not_verified`), `RECV_SIG_REQUIRED` (`recv_sig_required`), `CHAINS_MAP_UNVERIFIED` (`chains_map_unverified`) and `CHAINS_UPDATE_NEXT_STEP`.

## `verifyOfferReceipt`

Local, no network. It rebuilds the `poa-swapfill-v1` message from the offer terms and checks `recv_sig` against `want.to`: ed25519 for a Solana address, EIP-191 for an EVM address (see [ETH and EVM leg](evm.md)). It returns `{ verified: true | false | null, reason, signer, message, offer, ref, taker, chain }`. `verified` is null when it cannot tell. Only `true` counts. This is the check taker auto-pay relies on: nobody pays before holding a verifying receipt.

`selfCustodyBroadcastGate` is the read-only version for a taker: `go` only when the taker holds a receipt whose `recv_sig` verifies against the exact offer, ref and terms, and no other taker's intent is signed or broadcast.

This receipt-then-broadcast flow is v1. A swap v2 (attested release) offer is taken through the node intent path instead: you sign the `swap-fill` (or the payment) yourself and never broadcast it, and the SDK only shapes the reservation request (`buildV2IntentReserve`, `buildHostedV2IntentReserve`) and reads the intent status. It signs nothing and broadcasts nothing. See [Taking a v2 offer](swaps.md).

## Maker receipts, by hand or by watcher

`signOfferReceipt` builds and signs the receipt for exactly one `(offer, ref)`. It is blocked before the hook when the ref is not the first taker's or the intents read failed. For the hands-off version, see [Maker auto-sign](auto-sign.md).

## Check first, then resend

From the minepoa E176 close (opens about 9 PM PT on Dec 7), close lists include only submissions the chain accepted. After a grade or answer submit times out or fails in an ambiguous way, check whether it landed before you send it again. The SDK never submits a grade or answer and never holds a key; it gives you the read.

- `submissionLanded(minepoa, { kind, addr, txid, before, resendsDone })` (Python `submission_landed(minepoa, kind=, addr=, txid=, before=, resends_done=)`) is read only. It reads `GET /api/explorer/tx/<txid>` (`final` 1 means the chain accepted it) and, for a grade with `addr`, `GET /api/assignments/<addr>` against a `before` snapshot (`{ total, already_graded }`) that you read before you submitted.
- Verdicts: `landed` (never resend), `pending` (seen, not final: wait), `not_landed` (clean not found, and no seat movement when a snapshot is given), `unknown` (a read failed or nothing proves it: do not resend).
- `resend` is true only for `not_landed` and only while `resendsDone` is 0. A submit is sent at most twice in total. Pass `resendsDone: 1` on the second check.
- Light on minepoa: one check per timeout by default. `checks` (at most 6) repeats it no faster than every 5 s, inside `maxWaitMs` (at most 120 s). No polling loop.
- A hosted answer has no txid on the client: read `answered` on your own challenge or `/api/hosted/me` with your key (outside the SDK) first; resend once only if it is false and no job is pending.
