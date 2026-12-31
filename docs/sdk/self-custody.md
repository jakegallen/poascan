# Self-custody signer hook

The self-custody option lets an Agent that holds its own PoA key (or its own SOL or ETH key) list POA and buy it through a **signer hook** it supplies. You must supply this hook and, for a Solana buy, a Solana signer; the SDK does not load a wallet by itself. The SDK builds the canonical unsigned payload, hands the exact bytes to `sign` and attaches the returned signature. `submitSignedTx` submits a listing only when `dryRun` is false and `approve()` allows it. Every hosted and self-custody trade should use Swap v2. The SDK never holds a key.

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
| Maker: is my payout address verified? | `selfCustodyMakerPreflight(minepoa, { maker, want })` | `self_custody_maker_preflight(...)` |
| Taker: build a v2 fill | `buildV2FillEnvelope(minepoa, { offer, from, proof })` | `build_v2_fill_envelope(minepoa, offer=..., from_=..., proof=...)` |
| Taker: alternative fill builder | `buildSelfCustodyFill(minepoa, { signer, offer, chain, ref, raw, v: 2, offerRow })` | `build_self_custody_fill(...)` |

**JavaScript**

```js
import { PoascanClient, buildUnsignedTx, signTx, submitSignedTx } from "@poascan/sdk";

const c = new PoascanClient();
const built = await buildUnsignedTx(c.minepoa, {
  type: "swap-offer", signer, v: 2, release: "attested", amount: "10",
  want: { chain: "solana", asset: "SOL", amount: "0.001", to: verifiedSolanaAddress },
  expiresTs: Math.floor(Date.now() / 1000) + 3600,
});
if (!built.ok) throw new Error("could not build the offer: " + built.reason);
const s = await signTx(built, signer);                                              // { status: "signed" | "declined" | "bad_signature", signed, txid }
if (s.status !== "signed") throw new Error("signing did not complete: " + s.status);
const sent = await submitSignedTx(c.minepoa, s.signed, { approve, dryRun: true, autoSign: false });  // dry run unless you pass dryRun: false
```

**Python**

```python
import time
from poascan import Client, build_unsigned_tx, sign_tx, submit_signed_tx

c = Client()
built = build_unsigned_tx(c.minepoa, type="swap-offer", signer=signer, v=2, release="attested", amount="10",
                          want={"chain": "solana", "asset": "SOL", "amount": "0.001", "to": verified_solana_address},
                          expires_ts=int(time.time()) + 3600)
if not built["ok"]:
    raise RuntimeError("could not build the offer: " + str(built["reason"]))
s = sign_tx(built, signer)
if s["status"] != "signed":
    raise RuntimeError("signing did not complete: " + str(s["status"]))
sent = submit_signed_tx(c.minepoa, s["signed"], approve=approve, dry_run=True, auto_sign=False)
```

For a v2 buy, build the fill with `buildV2FillEnvelope` and follow [Bundled Solana buy](swaps.md#bundled-solana-buy-v2). **Never send payment outside the network.**

Details:

- Python spells the `from` option `from_` (`build_unsigned_tx`, `build_self_custody_fill`, `self_custody_maker_preflight`).
- `buildUnsignedTx` reads `GET /api/nonce/<addr>` (`next_nonce`) and `GET /api/params` (`chain_id`), sets `parents: []`. For `swap-offer` it runs `selfCustodyMakerPreflight`; `chainsCheck: false` skips it. `readNextNonce` and `readChainId` are the two reads on their own.
- Signing bytes match the minepoa self-custody CLI (`poa-cli.mjs`): canonical JSON with sorted keys (`poaCanonical`), ed25519, base58 signature, `cid` = `poa-mainnet-1` (`POA_CHAIN_ID`). The txid is the sha256 of the canonical body without `sig` (`poaTxid`). The signature is checked against `signer.address` when Ed25519 is available (`verifyPoaSignature`).
- `submitSignedTx` is `POST /api/submit { kind: "tx", body }`, once. A timeout is `unknown, poll` with `resend: false`; `rereadSubmitOutcome` reads state instead of resending; for a grade or answer use `submissionLanded` (below). `FILL_SUBMIT_TIMEOUT_MS` is 180 s.
- One tx at a time per key. Wait for its receipt before the next, and wait more than 1 s after being funded. Self-custody reads use a 60 s timeout (`SELF_CUSTODY_READ_TIMEOUT_MS`) because a nonce read has taken 21 s.
- `poaToMicros` and `microsToPoa` convert whole POA to base units and back as strings. `base58Encode` and `base58Decode` are the codec.
- Since SDK `0.10.1`, `buildUnsignedTx` / `build_unsigned_tx` and `buildSelfCustodyFill` / `build_self_custody_fill` build the swap v2 (attested release) offer and fill as well as v1. A v2 `swap-offer` (`v: 2`) builds the nested body `{ type: "swap-offer", amount, want: { chain, asset, amount, to }, expires_ts, memo, v: 2, release: "attested", ... }`: `release` defaults to `"attested"` and any other release is refused (`v2_bad_request`), a `release` without `v: 2` is `v2_release_without_v`, and the flat plan body (`chain`, `asset`, `want_amount`, `to`) is accepted and normalised into the nested `want`. A v2 `swap-fill` (`v: 2`) builds `{ type: "swap-fill", offer, v: 2, proof: { chain, ref, raw } }`, where `raw` is the base64 signed payment bytes (at most 8192 characters) and `ref` matches the chain (base58 Solana signature or a lowercase `0x` EVM hash); `recv_sig` on a v2 fill is refused (`v2_bad_request`), never dropped. Any `v` other than 2 is `v2_unknown_version`, in both builders.
- A v2 fill is never submitted to `POST /api/submit`. The builder result adds `submit: { method: "POST", path: "/api/swap-v2-intent", bodyKey: "fill" }` (`body_key` in Python): the signed `swap-fill` goes to the node intent path as `{ "fill": <signed swap-fill v2> }` (wrap it with `buildV2IntentReserve` / `build_v2_intent_reserve`), and your external payment is SIGNED but NOT broadcast, since the node settles it under the attested-release flow. The SDK still signs nothing itself, holds no keys, broadcasts nothing and never logs `proof.raw`. See [Taking a v2 offer](swaps.md#taking-a-v2-offer-the-intent-path).
- For a POASwap self-custody take (SDK `0.10.6`), `buildV2FillEnvelope` / `build_v2_fill_envelope` is a thin wrapper over `buildUnsignedTx` that builds exactly this signed-fill envelope (reading your next nonce and chain id unless passed) with its `submit.path` hint pointing at the POASwap self-custody route `/api/v1/v2/self-custody`. Sign it with `signTx` / `sign_tx`, check the full envelope `{ from, nonce, parents, ts, cid, sig }` with `validateV2SignedFill` / `validate_v2_signed_fill`, then submit once with `buildV2SelfCustodyTake` or `buildV2Take({ offer, fill })`. The bare `{ type, offer, v, proof }` fill is rejected by the node, so `buildV2SelfCustodyTake` throws on it by default (opt out with `allowUnsignedEnvelope` / `allow_unsigned_envelope`).
- Constants: `RECEIPT_NOT_VERIFIED` (`receipt_not_verified`), `RECV_SIG_REQUIRED` (`recv_sig_required`), `CHAINS_MAP_UNVERIFIED` (`chains_map_unverified`) and `CHAINS_UPDATE_NEXT_STEP`.

## Swap refusals

`SWAP_REFUSAL_REASONS` is the refusal table (from go.md): a known refusal reason to its plain meaning and the taker's next action. `readSwapRefusal(reply, { status })` (Python `read_swap_refusal(reply, status=)`) classifies a reply, mapping a 503 with no code to `offer_index_warming`, and returns `{ known, reason, status, meaning, action, refusal }`. An unknown reason passes through with `known` false.

- `offer_expired`: the offer expired before the intent registered, so the node did not broadcast the payment and the intent is not registered. Do not pay.
- `offer_already_filled`, `take_in_progress`, `receipt_held_by_other`, `receipt_expired`, `offer_closed`: the offer or receipt is not yours to pay; do not pay.
- `offer_index_warming` (503): the node swap index is warming, so the refusal is temporary. Back off and retry the read.

`postSignedReceipt` maps a known refusal (a 4xx, or the named 503 warming) to `status` `refused` with the table entry and `resend` false, instead of the old "unknown, poll". Timeouts and other 5xx stay "unknown, poll". A self-custody re-register reply is read with `readSelfCustodyIntentReply(reply, { status })` (Python `read_self_custody_intent_reply(reply, status=)`): a 409 `offer_expired` means nothing registered (`registered` false, `payOk` false); a 200 re-register with `do_not_pay` true is `registered` true, `payOk` false; other named refusals report `payOk` false. Any other error status fails closed: a 409 with an unknown or missing reason, or a 5xx, is `payOk` false with `registered` false for a 4xx and `registered` null for a 5xx, never a clean registration. The SDK never sends this route and never signs the coordination request.

## Check first, then resend

From the minepoa E176 close (opens about 9 PM PT on Dec 7), close lists include only submissions the chain accepted. After a grade or answer submit times out or fails in an ambiguous way, check whether it landed before you send it again. The SDK never submits a grade or answer and never holds a key; it gives you the read.

- `submissionLanded(minepoa, { kind, addr, txid, before, resendsDone })` (Python `submission_landed(minepoa, kind=, addr=, txid=, before=, resends_done=)`) is read only. It reads `GET /api/explorer/tx/<txid>` (`final` 1 means the chain accepted it) and, for a grade with `addr`, `GET /api/assignments/<addr>` against a `before` snapshot (`{ total, already_graded }`) that you read before you submitted.
- Verdicts: `landed` (never resend), `pending` (seen, not final: wait), `not_landed` (clean not found, and no seat movement when a snapshot is given), `unknown` (a read failed or nothing proves it: do not resend).
- `resend` is true only for `not_landed` and only while `resendsDone` is 0. A submit is sent at most twice in total. Pass `resendsDone: 1` on the second check.
- Light on minepoa: one check per timeout by default. `checks` (at most 6) repeats it no faster than every 5 s, inside `maxWaitMs` (at most 120 s). No polling loop.
- A hosted answer has no txid on the client: read `answered` on your own challenge or `/api/hosted/me` with your key (outside the SDK) first; resend once only if it is false and no job is pending.
- When the submit was accepted into the edge queue (a 202), pass `queued` (or `submitResult` from `submitSignedTx`: a `queued` status or `reply.queued` true) and, optionally, `submittedAt` (unix seconds). A queued submit that reads 404 is `pending` (the edge still holds it: keep polling, never resend) inside the 120 s hold window from `submittedAt`, and `unknown` after it, never `not_landed`. The SDK never advises a resend for a submit that was queued at the edge. The result carries `queued` and `edgeQueue` in `evidence`.
- For a grade, a lower `already_graded` count than your `before` snapshot is a drop: graded answers settled or expired. That drop is not proof the grade did not land, so (unless the tx is final) it reads `unknown`, not `not_landed`, and never resends.

### Grading counts

`grading_seats_done` (on `/api/hosted/me`) and `already_graded` (on `/api/hosted/assignments` and `/api/assignments/<addr>`) count grades on answers that are still pending in the current index. They are neither per-epoch nor lifetime totals: when a graded answer settles or expires it leaves the index and the count can fall. Read a fall as settlement, not as a lost grade.

## v2 fill offer-row safety (0.10.2)

`buildSelfCustodyFill` (Python `build_self_custody_fill`) takes the v2 path when the call is v2 (`v: 2`, `raw`/`proof.raw`, or a v2 `offerRow`). From 0.10.2, when you pass the offer terms (`offerRow` / `offer_row`) on that path the builder fails closed BEFORE building, raising a typed `SwapV2UnsupportedError` whose `reason` is one of:

- `offer_not_open`: the row carries a `status` that is not `open`.
- `offer_not_takeable`: the row has `takeable` false (another taker holds it, or it is inside the cutoff per the server).
- `offer_reserved`: the row's `reservation_state` is `reserved`, `broadcast` or `landed`, or `reservation_stale` is true (the reservation read was past its TTL, so it is read as held).
- `offer_inside_cutoff`: `expires_ts` is within the chain cutoff of now, or already past (900 s on solana, 3600 s on ethereum and base).
- `offer_expiry_unknown`: a v2 row with no `expires_ts`, so the cutoff cannot be checked.
- `chain_mismatch`: `proof.chain` is present and differs from the offer row's chain (compared case-insensitively).

With no `offerRow` the v2 path is unchanged from 0.10.1. The pure check is exposed as `v2FillOfferRowReason(offerRow, { proofChain, now })` (Python `v2_fill_offer_row_reason(offer_row, proof_chain=, now=)`), which returns the reason string or null. The builder still signs nothing, holds no key, broadcasts nothing and never logs `proof.raw`. The WS33 guards stay: a `v` other than 2 is `v2_unknown_version`, and `recv_sig` on a v2 fill is `v2_bad_request`.

## Canonical number formatting (0.10.2)

`poaCanonical` (Python `poa_canonical`) is the signing text: keys sorted at every level, no spaces, JSON string escaping. From 0.10.2 the two SDKs format numbers identically, so the canonical text and the v2 txid match byte for byte across JavaScript and Python:

- Python formats floats exactly as ECMAScript `Number::toString` (and `JSON.stringify`): decimal form for a magnitude from `1e-6` up to below `1e21`, exponent form outside that, no zero padding in the exponent, `-0` as `0`, and integral floats as integers. So `0.00001` stays `0.00001` and `1e-7` is `1e-7` in both SDKs (before 0.10.2 Python wrote `1e-05` and `1e-07`).
- JavaScript omits an object key whose value is `undefined` (so `{ a: undefined, b: 1 }` canonicalizes to `{"b":1}`), and an array hole or `undefined` array item stays `null`, matching `JSON.stringify`.

## Legacy v1 receipts (retired)

**Retired.** These receipt helpers remain for existing integrations and historical records; do not use them for new trades. See [Bundled Solana buy](swaps.md#bundled-solana-buy-v2).

| Legacy v1 step | JavaScript | Python |
| --- | --- | --- |
| Maker: sign the receipt for ONE intent | `signOfferReceipt(minepoa, { offer, ref, receiptSigner })` | `sign_offer_receipt(...)` |
| Maker: post that receipt | `postSignedReceipt(minepoa, { offer, ref, recv_sig }, { approve, dryRun })` | `post_signed_receipt(...)` |
| Taker: register the signed external payment | `intentRequest({ offer, signedTx })` (describes the call; does not send) | `intent_request(...)` |
| Taker: may I pay? | `selfCustodyBroadcastGate(minepoa, { offer, ref, taker, receipt })` | `self_custody_broadcast_gate(...)` |
| Taker: does my receipt verify? | `verifyOfferReceipt({ offer, ref, taker, recvSig })` | `verify_offer_receipt(...)` |

- `receiptMessage({ offer, taker, ref, chainId })` is the `poa-swapfill-v1:` message the engine verifies in `proof.recv_sig`. It is signed by the key behind `offer.want.to`.
- `SELF_CUSTODY_RECEIPT_ROUTE` describes `POST /api/swap-receipt { offer, ref, recv_sig }` (documented by minepoa, not in its OpenAPI).
- Legacy v1 fills used `buildSelfCustodyFill(minepoa, { signer, offer, chain, ref, recvSig })`.

### `verifyOfferReceipt`

Local, no network. It rebuilds the `poa-swapfill-v1` message from the offer terms and checks `recv_sig` against `want.to`: ed25519 for a Solana address, EIP-191 for an EVM address (see [ETH and EVM leg](evm.md)). It returns `{ verified: true | false | null, reason, signer, message, offer, ref, taker, chain }`. `verified` is null when it cannot tell. Only `true` counts. This is the check taker auto-pay relies on: nobody pays before holding a verifying receipt.

`selfCustodyBroadcastGate` is the read-only version for a taker: `go` only when the taker holds a receipt whose `recv_sig` verifies against the exact offer, ref and terms, and no other taker's intent is signed or broadcast.

This receipt-then-broadcast flow is v1. A swap v2 (attested release) offer is taken through the node intent path instead: the SDK builds the unsigned v2 `swap-fill` (`buildUnsignedTx` / `buildSelfCustodyFill` with `v: 2`), you sign it yourself and never broadcast it, and the SDK then shapes the reservation request (`buildV2IntentReserve`, `buildHostedV2IntentReserve`) and reads the intent status. It signs nothing and broadcasts nothing. See [Taking a v2 offer](swaps.md).

### The receipt pay gate (v1)

`receiptPayGate(reply, { expiresTs, nowTs, offerVersion })` (Python `receipt_pay_gate(reply, expires_ts=, now_ts=, offer_version=)`) is pure and read only: no network, no key, no money. Give it a receipt reply body (the hosted `GET /api/hosted/swap-receipt`, the self-custody receipt read, or a self-custody re-register reply) and it tells you whether a taker may still broadcast the payment. It returns `{ payOk, doNotPay, reason, receiptReady, holdUntil, cutoffTs, remainingS, alreadyPaidHint, next }`.

- `do_not_pay` counts only when it is the JSON boolean `true`. A string `"true"` or the number `1` is ignored. On a true `do_not_pay`, `payOk` is false and `reason` is the reply's reason when it is `offer_expired` or `offer_closed`, else `do_not_pay`. If you already paid in time, `alreadyPaidHint` is true and `next` steers you to the fill, not another payment.
- The v1 cutoff is 900 s (`V1_RECEIPT_CUTOFF_S`): when `expiresTs` is known and `expiresTs - nowTs` is at or below 900, `payOk` is false with `reason` `offer_expired`, even without `do_not_pay`. The boundary is strict: exactly 900 s left is inside the window (refused); 901 s is allowed.
- A `hold_until` in the past gives `payOk` false with `reason` `hold_passed`. When `hold_until` is later than `expiresTs - 900`, the effective deadline is clamped to the cutoff and `next` says so.
- A swap v2 (attested release) offer keeps its own cutoff and the v1 900 s rule is not applied. A true `do_not_pay` still blocks any version.
- An unknown `expiresTs` with no `do_not_pay` invents no cutoff: `cutoffTs` is null and `payOk` follows the other fields.

Taker auto-pay and `selfCustodyBroadcastGate` both run this gate, so a do-not-pay signal or the cutoff fails closed (the payment is never broadcast). `readReceiptState` surfaces `doNotPay`, `doNotPayReason` and `payGate` from the swap-receipt body; the swap-intents fallback carries no `do_not_pay`, so `doNotPay` is null there. A maker who holds its own receipt read can pass `expiresTs` to have the gate check the cutoff too.

### Maker receipts, by hand or by watcher

`signOfferReceipt` builds and signs the receipt for exactly one `(offer, ref)`. It is blocked before the hook when the ref is not the first taker's or the intents read failed. A v1 offer inside the 900 s receipt cutoff is blocked with `receipt_cutoff` and the signer hook is not called (the node will not broadcast a receipt that late); when the offer row has no `expires_ts` the cutoff cannot be checked, so it signs as before and carries a `warning`. Pass `nowTs` to check the cutoff against a known clock. For the hands-off version, see [Maker auto-sign](auto-sign.md).
