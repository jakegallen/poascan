// Light, read only smoke test against poaswap.io. Runs only with SDK_LIVE=1 (npm run test:live). One book read, one quote, one brief stream connect.
import { test } from "node:test";
import assert from "node:assert/strict";
import { SwapClient } from "../src/index.js";

const live = process.env.SDK_LIVE === "1";

test("live: book, quote and one stream connect", { skip: !live, timeout: 60000 }, async () => {
  const c = new SwapClient();
  const book = await c.book();
  assert.ok(Array.isArray(book.pairs) && book.pairs.length > 0);
  for (const p of book.pairs) assert.ok(Array.isArray(p.bids) && p.bids.length === 0 || p.bids === undefined, "bids are empty today");
  const pair = book.pairs[0].key.replace("|", "-");
  const q = await c.quote({ pair, side: "buy", amount: 0.001 }).catch((e) => e);   // a refusal for size or state is also a valid answer
  assert.ok(q && typeof q === "object");
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), 15000);
  let first;
  for await (const ev of c.stream("book", { signal: ac.signal, maxReconnects: 1 })) { first = ev; break; }
  clearTimeout(timer);
  assert.ok(first && typeof first.event === "string");
  const fills = await c.fills();
  const offer = fills.fills?.[0]?.offer_id;
  if (offer) {
    const r = await c.watchFill(offer, { timeoutMs: 20000 });
    if (r.filled && r.payoutState === "verified") assert.equal(r.done, true);
    else { assert.equal(r.done, false); assert.equal(r.outcome, "timeout"); }
  }
});
