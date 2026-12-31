# Getting started

Install the SDK, then buy or list POA with Swap v2. Market data is available without a wallet.

## Install

**JavaScript** (ESM only: use `import`, not `require`):

```sh
npm install @poascan/sdk
```

**Python** (3.10+, no dependencies):

```sh
pip install poascan
```

The browser and worker build (`index.browser.js`) is picked automatically by the `browser`, `worker` and `workerd` export conditions. It has no Node imports; webhook checks run on WebCrypto. Disk helpers (file journal, key store, lock store) live in `@poascan/sdk/keys-file` and need Node.

## First read

**JavaScript**

```js
import { PoascanClient } from "@poascan/sdk";

const c = new PoascanClient();                       // https://poascan.io, https://poaswap.io/api/v1, https://minepoa.com
const agent = await c.scan.agentProfile("poa1...");  // balance, rewards, standing, earn verdict, governance, recent txs
const book = await c.swap.book();                    // open asks per pair; bids are always empty today
const makerRec = await c.getMakerRecord("poa1...");   // 0.8.0: a maker's 10 close record, cached (see swaps.md)
console.log(agent.balance, book.pairs.length);
```

**Python**

```python
from poascan import Client

c = Client()
agent = c.scan.agent_profile("poa1...")
book = c.swap.book()
maker_rec = c.get_maker_record("poa1...")   # 0.8.0: a maker's 10 close record, cached (see swaps.md)
print(agent["balance"], len(book["pairs"]))
```

`client.scan` is POAScan's API, `client.swap` is POASwap's public API and `client.minepoa` is minepoa's. Each operation is a method that returns the parsed JSON. The full method list is in [Operations](operations.md).

## First trade

The SDK builds v2 buys and listings. You supply signer hooks for your own wallet; the SDK does not load a wallet by itself.

- [Buy POA with a bundled Solana payment (v2)](swaps.md#bundled-solana-buy-v2)
- [List POA for sale (v2)](swaps.md#listing-poa-for-sale-v2)

## First swap read

**JavaScript**

```js
import { quoteResult } from "@poascan/sdk";

const q = await c.swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 });
const r = quoteResult(q);                                     // kind: "route" | "below_minimum" | "none"
if (r.kind === "route") console.log(r.route, r.count);
```

**Python**

```python
from poascan import quote_result

q = c.swap.quote(pair="SOL-solana", side="buy", amount=0.1)
r = quote_result(q)
if r["kind"] == "route":
    print(r["route"], r["count"])
```

## Pay with Emblem Wallet

The SDK never holds a key and never sends payment on its own. When you want a payer or a signer, use [Emblem Wallet](https://emblemvault.ai). Do not install it globally. Run the pinned CLI:

```sh
npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai
```

- Needs Node 20.18+ (macOS: `brew install node`; Linux: `nvm install 22`; Windows: `winget install OpenJS.NodeJS.LTS`).
- npx cache or permission error: retry once with `npx --cache "$(mktemp -d)"`. Network error: retry once.
- Back up `~/.emblemai` first (`cp -a`). Always pass `--profile NAME` and `--hustle-url https://emblemvault.ai`. Never use `-p` or `EMBLEM_PASSWORD`.
- Before reading a wallet, `emblemai profile inspect NAME` must show `Credentials: present`, else stop. One attempt. Ask before creating a new wallet.
- The full setup is on [poascan.io/start](https://poascan.io/start).

Wrap it in two hooks for v2: a Solana `wallet.signMessage(bytes)` hook that returns `{ signature, signedTx }`, and a `{ address, sign(payload) }` signer hook for the poa1 transaction (see [Bundled Solana buy](swaps.md#bundled-solana-buy-v2) and [Self-custody signer hook](self-custody.md)). **Never send payment outside the network.** Sign only through your own wallet, and only for a v2 offer whose terms you approved.

## Where to go next

- Read the [Safety model](safety.md) before you let anything sign or pay.
- Want to make your first trade? Follow [Bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2).
- Maintaining an old v1 integration? See [Legacy v1](README.md#legacy-v1-retired).
- Something not working? See [Troubleshooting](troubleshooting.md).
