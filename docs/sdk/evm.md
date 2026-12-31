# ETH and EVM leg

Added in 0.7.4. A swap can sell POA for ETH on `ethereum` or `base`. The SDK verifies the EVM release receipt locally and can check that an EVM payment landed. It only verifies and reads. It never signs for you and never holds a key.

## What is verified

v2 offers on Ethereum and Base use the v2 intent path (see [Taking a v2 offer](swaps.md#taking-a-v2-offer-the-intent-path)), with the POASwap fee in a separate transaction. The receipt checks below belong to the retired v1 flow.

On an EVM chain the receipt (`recv_sig`) is an EIP-191 `personal_sign` signature over the `poa-swapfill-v1:` message, made by the key behind the offer's `want.to` `0x` address. `verifyOfferReceipt` recovers the signer with pure keccak-256 and secp256k1 (no dependencies, works in browsers) and compares it to `want.to`, case-insensitive. Only low-s signatures are accepted (EIP-2). Chains other than Solana, `ethereum` and `base` return `verified: null` with reason `receipt_verify_unsupported_chain`.

Maker auto-sign and taker auto-pay use this check, so on an EVM offer they behave the same as on Solana. Your signer hook signs with `algorithm: "eip191"` for an EVM `want.to` key. See [Self-custody](self-custody.md).

## Functions

| JavaScript | Python | What it does |
| --- | --- | --- |
| `keccak256(data)`, `keccak256Hex(data)` | `keccak256`, `keccak256_hex` | Keccak-256 of bytes or a string |
| `eip191Hash(message)` | `eip191_hash` | The `personal_sign` digest |
| `eip191Recover(message, signature)` | `eip191_recover` | The signer address, or `null`. Signature is 65 bytes as hex (with or without `0x`) or base58. `v` may be 0, 1, 27 or 28 |
| `verifyEip191(message, signature, address)` | `verify_eip191` | `true` only when the signature recovers to `address` |
| `secp256k1Recover(hash, r, s, recid)`, `addressOfPoint(point)` | `secp256k1_recover`, `address_of_point` | Low-level pieces |
| `EVM_ADDR`, `EVM_CHAINS`, `isEvmChain(chain)` | `EVM_ADDR`, `EVM_CHAINS`, `is_evm_chain` | `EVM_CHAINS` is `["ethereum", "base"]` |
| `evmPaymentLanded(rpc, { txHash, payTo, amountWei })` | `evm_payment_landed(rpc, tx_hash, pay_to, amount_wei)` | Read-only payment check through your own JSON-RPC |
| `ethToWei(amount)` | `eth_to_wei` | Exact decimal ETH to wei (BigInt in JS, int in Python), up to 18 places |

## Check a payment

You supply `rpc(method, params)`, so the SDK never picks a node for you. It calls `eth_getTransactionByHash` and `eth_getTransactionReceipt`.

```js
import { evmPaymentLanded, ethToWei } from "@poascan/sdk";

const rpc = async (method, params) => {
  const r = await fetch(MY_RPC_URL, { method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) });
  return (await r.json()).result;
};
const out = await evmPaymentLanded(rpc, { txHash, payTo, amountWei: ethToWei("0.005") });
// { landed, reason, to, valueWei, blockNumber }
```

```python
from poascan import evm_payment_landed, eth_to_wei

def rpc(method, params):
    ...  # your JSON-RPC call; return the "result" field
out = evm_payment_landed(rpc, tx_hash, pay_to, eth_to_wei("0.005"))
```

`landed` is `true` only when the transaction succeeded (status `0x1`), went to `payTo`, and carried at least `amountWei`. Reasons otherwise: `tx_not_found`, `tx_pending`, `tx_failed`, `wrong_pay_to`, `amount_short`, `rpc_error: ...`, or a message naming a bad `txHash` or `payTo`. A missing argument that is not a function throws `TypeError`.

## Verify a receipt

```js
import { verifyOfferReceipt } from "@poascan/sdk";
const v = verifyOfferReceipt({ offer, ref, taker, recvSig });   // offer row from the book
// { verified: true | false | null, reason, signer, message, chain }
```

## Limits and amounts

- Native risk caps for ETH are 0.01 per trade and 0.04 per 24 h. See [Risk](risk.md).
- `quotePlan` rounds a want amount to at most 9 decimal places, even for ETH.
- `intentRequest({ offer, signedTx })` accepts a base64 Solana transaction or a `0x` raw EVM transaction that is signed and not broadcast. Broadcast only through your own wallet.
