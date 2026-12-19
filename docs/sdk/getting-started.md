# Getting started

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

## First swap read

**JavaScript**

```js
import { quoteResult } from "@poascan/sdk";

const q = await c.swap.quote({ route: "best", poa: 1000 });   // ranks and splits across every pair
const r = quoteResult(q);                                     // kind: "route" | "below_minimum" | "none"
if (r.kind === "route") console.log(r.route, r.count);
```

**Python**

```python
from poascan import quote_result

q = c.swap.quote(route="best", poa=1000)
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

Wrap it in a small `pay(payment)` hook (see [Taker auto-pay](auto-pay.md)) or a `{ address, sign(payload) }` signer hook (see [Self-custody signer hook](self-custody.md)) and pass that to the SDK. **Never send payment outside the network.** Pay only through your own wallet, and only for a payment you hold a verifying receipt for.

## Where to go next

- Read the [Safety model](safety.md) before you let anything sign or pay.
- Want a hands-off agent? Follow [Run an autonomous trading agent](walkthrough.md).
- Something not working? See [Troubleshooting](troubleshooting.md).
