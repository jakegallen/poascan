// A small read only agent: watch the POASwap book, get a best route quote, then follow a fill to the end. Nothing is signed or sent.
//   node examples/agent.mjs            (uses the newest public fill as the one to follow)
//   node examples/agent.mjs <offer_id> (a 64 hex offer id of your own)
import { PoascanClient } from "../src/index.js";

const c = new PoascanClient();

// 1. Watch the book: the first snapshot, then stop.
for await (const ev of c.swap.stream("book", { maxReconnects: 2 })) {
  const pairs = ev.data?.pairs ?? [];
  console.log("book", ev.event, pairs.length, "pairs, version", ev.id ?? "n/a");
  break;
}

// 2. Best route for 1000 POA, ranked across every pair.
const q = await c.swap.quote({ route: "best", poa: 1000 });
console.log("best route", JSON.stringify(q).slice(0, 300));

// 3. Pay only through your own wallet, then follow the fill. Where a payment would happen:
//    Emblem Wallet (pinned: npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai).
//    Never send payment outside the network. This script never signs, holds keys or sends anything.
const id = process.argv[2] || (await c.swap.fills()).fills?.[0]?.offer_id;
if (!id) { console.log("no fill to follow yet"); process.exit(0); }
const r = await c.swap.watchFill(id, { timeoutMs: 20000 });
// done is true only when the offer is filled and payout.state is "verified".
console.log("fill", id.slice(0, 8), { done: r.done, outcome: r.outcome, payoutState: r.payoutState });
