// S10 item 5: mySwapsPending (POST /my/swaps/pending) read-only batched pending-state lookup over the pinned 1.1.25 spec.
// Offline: a constructed POASwap body plus a 404 for the flag-off host. Read only and keyless: no session, no key, nothing
// in a URL; money (poa) stays a Decimal string; more than 20, a bad shape or a key-shaped field throw before the request leaves.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, pendingSwaps, cleanPendingTakes, MY_SWAPS_PENDING_MAX, MY_SWAPS_PENDING_PATH } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const PENDING = fx("s10_my_swaps_pending");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
const OFFER_A = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90";
const OFFER_B = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff";
const SIG = "5xM8cQe2n2wq5qv9r9f6tQ2d3a4b5c6d7e8f9g2h3j4k5m6n7p8q9r1s2t3u4v5w6x7y8z9ABCDEFGH";

function net(status = 200, body = PENDING) {
  const log = [];
  const f = async (u, init) => {
    const url = new URL(String(u));
    log.push({ path: url.pathname + url.search, method: (init && init.method) || "GET", body: init && init.body });
    if (url.pathname.endsWith("/my/swaps/pending")) return json(body, status);
    return json({ error: "nope" }, 404);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("pendingSwaps: rows in input order, poa a Decimal string, flags strict booleans, payment passed through", () => {
  const r = pendingSwaps(PENDING);
  assert.equal(r.rows.length, 3);
  assert.equal(r.rows[0].offer_id, OFFER_A);
  assert.equal(r.rows[0].offer_state, "open");
  assert.equal(r.rows[0].pending, true);
  assert.equal(r.rows[0].filled, false);
  assert.equal(typeof r.rows[0].poa, "string");
  assert.equal(r.rows[0].poa, "1980000.000000");
  assert.deepEqual(r.rows[0].payment, { ref: SIG, asset: "SOL" });
  // second row uses the legacy "state" key and a numeric poa; state read, poa stringified, no payment key
  assert.equal(r.rows[1].offer_state, "filled");
  assert.equal(r.rows[1].poa, "500000");
  assert.equal(r.rows[1].filled, true);
  assert.ok(!("payment" in r.rows[1]));
  // third row: null poa stays null, refunded true
  assert.equal(r.rows[2].poa, null);
  assert.equal(r.rows[2].refunded, true);
});

test("pendingSwaps: no float anywhere; a JSON-number poa never becomes a float type", () => {
  const r = pendingSwaps(PENDING);
  for (const row of r.rows) assert.ok(row.poa === null || typeof row.poa === "string");
});

test("pendingSwaps: a non-boolean filled/refunded/pending reads as null (unknown), not a silent false", () => {
  const r = pendingSwaps({ rows: [
    { offer_id: OFFER_A, filled: "yes", refunded: 1, pending: null, poa: "1" },   // non-booleans and a missing-shaped null
    { offer_id: OFFER_B, poa: "2" },                                              // flags absent entirely
    { offer_id: OFFER_A, filled: false, refunded: true, pending: false, poa: "3" },  // real booleans still pass through
  ] });
  assert.equal(r.rows[0].filled, null);
  assert.equal(r.rows[0].refunded, null);
  assert.equal(r.rows[0].pending, null);
  assert.equal(r.rows[1].filled, null);
  assert.equal(r.rows[1].pending, null);
  assert.equal(r.rows[2].filled, false);
  assert.equal(r.rows[2].refunded, true);
  assert.equal(r.rows[2].pending, false);
});

test("mySwapsPending: POSTs {takes} to /my/swaps/pending, no session/key in the URL, body carries only offer/ref", async () => {
  const { swap, log } = net();
  const r = await swap.mySwapsPending([{ offer: OFFER_A, ref: SIG }, { offer: OFFER_B }]);
  assert.equal(r.rows.length, 3);
  const call = log.find((c) => c.path.includes("/my/swaps/pending"));
  assert.ok(call);
  assert.equal(call.method, "POST");
  assert.ok(!call.path.includes("?"), "no query string: nothing travels in the URL");
  const sent = JSON.parse(call.body);
  assert.deepEqual(sent, { takes: [{ offer: OFFER_A, ref: SIG }, { offer: OFFER_B }] });
});

test("mySwapsPending: 404 (POASWAP_MY_SWAPS_PENDING off) resolves to { unsupported: true }", async () => {
  const { swap } = net(404, { error: "no_route" });
  const r = await swap.mySwapsPending([{ offer: OFFER_A }]);
  assert.deepEqual(r, { unsupported: true });
});

test("cleanPendingTakes: empty, over-cap, bad offer, bad ref, and key-shaped fields all throw before any request", () => {
  assert.throws(() => cleanPendingTakes([]), /at least one/);
  assert.throws(() => cleanPendingTakes("nope"), /must be an array/);
  const over = Array.from({ length: MY_SWAPS_PENDING_MAX + 1 }, () => ({ offer: OFFER_A }));
  assert.throws(() => cleanPendingTakes(over), /limited to 20/);
  assert.throws(() => cleanPendingTakes([{ offer: "xyz" }]), /64-hex offer id/);
  assert.throws(() => cleanPendingTakes([{ offer: OFFER_A, ref: "not a sig!" }]), /Solana signature/);
  for (const k of ["key", "secret", "seed", "mnemonic", "privkey", "private_key", "token", "session"]) {
    assert.throws(() => cleanPendingTakes([{ offer: OFFER_A, [k]: "leak" }]), /key material/);
  }
});

test("cleanPendingTakes: valid takes reduce to exactly offer and ref, in input order, nothing extra carried", () => {
  const out = cleanPendingTakes([{ offer: OFFER_A, ref: SIG, label: "ignored" }, { offer_id: OFFER_B }]);
  assert.deepEqual(out, [{ offer: OFFER_A, ref: SIG }, { offer: OFFER_B }]);
});

test("mySwapsPending: a key-shaped field in a take throws and sends nothing", async () => {
  const { swap, log } = net();
  await assert.rejects(async () => swap.mySwapsPending([{ offer: OFFER_A, secret: "leak" }]), /key material/);
  assert.equal(log.length, 0);
});

test("MY_SWAPS_PENDING_PATH is the /my/swaps/pending route", () => {
  assert.equal(MY_SWAPS_PENDING_PATH, "/my/swaps/pending");
});
