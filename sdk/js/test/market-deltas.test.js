// S3 (WS14, POASwap #219): live book and trade deltas, the polling fallback over GET /book/deltas, on the pinned 1.1.25 spec.
// Offline: constructed POASwap #219 deltas_json replies. Money stays a string (px exact, poa 6-decimal); want_lamports an integer.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, bookDeltas, BOOK_DELTA_TYPES } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const EV = fx("s3_book_deltas_events"), RS = fx("s3_book_deltas_resync");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

test("bookDeltas: events normalized by type, money stays strings, want_lamports an integer", () => {
  const r = bookDeltas(EV);
  assert.equal(r.v, 42);
  assert.equal(r.resync, false);
  assert.equal(r.snapshot, null);
  assert.equal(r.events.length, 4);
  const [added, changed, removed, trade] = r.events;
  assert.equal(added.type, "offer_added");
  assert.equal(typeof added.px, "string");
  assert.equal(typeof added.poa, "string");
  assert.equal(added.want_lamports, 57730);
  assert.equal(added.created, 1765390000);
  assert.equal(changed.type, "offer_changed");
  assert.equal(changed.px, "0.058000");
  assert.ok(!("exp" in changed));         // offer_changed carries only what moved; an absent field stays absent, never a guess
  assert.ok(!("created" in changed));
  assert.equal(removed.type, "offer_removed");
  assert.equal(removed.reason, "taken");
  assert.ok(!("px" in removed));
  assert.equal(trade.type, "trade");
  assert.equal(trade.ts, 1765399999);
  assert.equal(trade.self_fill, false);
  assert.equal(typeof trade.px, "string");
});

test("bookDeltas: resync carries the whole compact snapshot to reload from", () => {
  const r = bookDeltas(RS);
  assert.equal(r.resync, true);
  assert.deepEqual(r.events, []);
  assert.ok(r.snapshot);
  assert.equal(r.snapshot.pair, "SOL-solana");
  assert.equal(r.snapshot.asks.length, 2);
  assert.equal(typeof r.snapshot.asks[0].px, "string");
  assert.equal(r.snapshot.asks[0].want_lamports, 57730);
  assert.equal(r.snapshot.trades.length, 1);
  assert.equal(typeof r.snapshot.trades[0].poa, "string");
});

test("bookDeltas: a non-object or malformed reply is empty, never a throw", () => {
  assert.deepEqual(bookDeltas(null), { v: null, resync: false, events: [], snapshot: null });
  assert.deepEqual(bookDeltas({ events: "nope" }), { v: null, resync: false, events: [], snapshot: null });
});

test("BOOK_DELTA_TYPES lists the polling event types and is frozen", () => {
  assert.deepEqual([...BOOK_DELTA_TYPES], ["offer_added", "offer_removed", "offer_changed", "trade"]);
  assert.ok(Object.isFrozen(BOOK_DELTA_TYPES));
});

test("client bookDeltas: routes through GET /book/deltas with since and pair, normalized", async () => {
  const log = [];
  const f = async (u) => { const url = new URL(String(u)); log.push(url.pathname + url.search); return json(EV); };
  const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
  const r = await swap.bookDeltas({ since: 40, pair: "SOL-solana" });
  assert.equal(r.events.length, 4);
  assert.ok(log.some((p) => p.includes("/book/deltas") && p.includes("since=40") && p.includes("pair=SOL-solana")));
});

test("client bookDeltas: refuses a fee-override parameter before any request", () => {
  const log = [];
  const f = async (u) => { log.push(String(u)); return json(EV); };
  const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
  assert.throws(() => swap.bookDeltas({ since: 1, skipFee: true }), /anchored server-side/);
  assert.equal(log.length, 0);   // refused client-side: nothing left for the server
});

test("client bookDeltas: { unsupported: true } on 400 or 404 (no POASWAP_BOOK_DELTAS), rethrows other statuses", async () => {
  for (const status of [400, 404]) {
    const swap = new SwapClient({ fetch: async () => json({ error: "no_route" }, status), sleep: async () => {}, updateCheck: false });
    assert.deepEqual(await swap.bookDeltas({ since: 1 }), { unsupported: true });
  }
  const boom = new SwapClient({ fetch: async () => json({ error: "boom" }, 500), sleep: async () => {}, updateCheck: false, maxRetries: 0 });
  await assert.rejects(() => boom.bookDeltas({ since: 1 }));
});
