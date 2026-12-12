// S5 (spec jakegallen/poascan#323): wallet-take stash helpers. Offline: a fake fetch records method, path and body. Nothing signs.
import { test } from "node:test";
import assert from "node:assert/strict";
import { SwapClient, NotFound, buildTakeStash, parseTakeStash, isStashTerminal, TAKE_STASH_PATH, TAKE_STASH_STATES, TAKE_STASH_TERMINAL } from "../src/index.js";

const OFFER = "a".repeat(64);
const REF = "take:ref:abc123";
const PAY = "AQIDBAUGBwg="; // base64 of some already-signed bytes; the SDK never makes or signs these
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

function net(reply = { ref: REF, status: "waiting_seller", hold_until: 1797000000, expires_ts: 1797003600 }, status = 200) {
  const log = [];
  const f = async (u, init) => {
    log.push({ method: init.method, path: new URL(String(u)).pathname, body: init.body ? JSON.parse(init.body) : null });
    return json(reply, status);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("constants: path, states and terminal set", () => {
  assert.equal(TAKE_STASH_PATH, "/take/stash");
  assert.deepEqual([...TAKE_STASH_STATES], ["waiting_seller", "receipt_ready", "broadcast", "claim_ready", "filled", "expired", "revoked"]);
  assert.deepEqual([...TAKE_STASH_TERMINAL], ["filled", "expired", "revoked"]);
  assert.equal(isStashTerminal("filled"), true);
  assert.equal(isStashTerminal("revoked"), true);
  assert.equal(isStashTerminal("waiting_seller"), false);
  assert.equal(isStashTerminal("nope"), false);
});

test("buildTakeStash: pure, packages the wallet's own signed payment, omits intent when absent", () => {
  const r = buildTakeStash({ offer: OFFER, taker: "poa1maker", ref: REF, paymentB64: PAY });
  assert.deepEqual(r, { method: "POST", path: "/take/stash", body: { offer: OFFER, taker: "poa1maker", ref: REF, payment_b64: PAY } });
  const r2 = buildTakeStash({ offer: OFFER, taker: "poa1maker", ref: REF, paymentB64: PAY, intent: "intent-7" });
  assert.equal(r2.body.intent, "intent-7");
});

test("buildTakeStash: validates and never signs (rejects non-base64 and bad offer, requires fields)", () => {
  assert.throws(() => buildTakeStash({ offer: "short", taker: "poa1m", ref: REF, paymentB64: PAY }), /64 hex/);
  assert.throws(() => buildTakeStash({ offer: OFFER, taker: "poa1m", ref: REF, paymentB64: "not base64!!" }), /base64/);
  assert.throws(() => buildTakeStash({ offer: OFFER, taker: "", ref: REF, paymentB64: PAY }), /taker is required/);
  assert.throws(() => buildTakeStash({ offer: OFFER, taker: "poa1m", ref: "", paymentB64: PAY }), /ref is required/);
  assert.throws(() => buildTakeStash({ offer: OFFER, taker: "poa1m", ref: REF, paymentB64: "" }), /paymentB64 is required/);
});

test("parseTakeStash: normalizes, unknown status is null, terminal is computed", () => {
  const p = parseTakeStash({ ref: REF, status: "waiting_seller", hold_until: 10, expires_ts: 20 });
  assert.deepEqual(p, { ref: REF, status: "waiting_seller", holdUntil: 10, expiresTs: 20, terminal: false, raw: { ref: REF, status: "waiting_seller", hold_until: 10, expires_ts: 20 } });
  assert.equal(parseTakeStash({ status: "weird" }).status, null);
  assert.equal(parseTakeStash({ status: "filled" }).terminal, true);
  assert.equal(parseTakeStash({ hold_until: -1 }).holdUntil, null);
  assert.deepEqual(parseTakeStash(null), { ref: null, status: null, holdUntil: null, expiresTs: null, terminal: false, raw: {} });
});

test("stashTake: POST /take/stash with the request body, returns the normalized reply", async () => {
  const { swap, log } = net();
  const r = await swap.stashTake({ offer: OFFER, taker: "poa1maker", ref: REF, paymentB64: PAY });
  assert.equal(r.status, "waiting_seller");
  assert.equal(r.ref, REF);
  assert.equal(r.holdUntil, 1797000000);
  assert.equal(log.length, 1);
  assert.equal(log[0].method, "POST");
  assert.equal(log[0].path, "/api/v1/take/stash");
  assert.deepEqual(log[0].body, { offer: OFFER, taker: "poa1maker", ref: REF, payment_b64: PAY });
});

test("takeStashStatus: GET the ref, status only", async () => {
  const { swap, log } = net({ ref: REF, status: "receipt_ready" });
  const r = await swap.takeStashStatus(REF);
  assert.equal(r.status, "receipt_ready");
  assert.equal(log[0].method, "GET");
  assert.equal(log[0].path, `/api/v1/take/stash/${encodeURIComponent(REF)}`);
  assert.equal(log[0].body, null);
  await assert.rejects(() => swap.takeStashStatus(""), /ref is required/);
});

test("cancelTakeStash: DELETE the ref", async () => {
  const { swap, log } = net({ ref: REF, status: "revoked" });
  const r = await swap.cancelTakeStash(REF);
  assert.equal(r.status, "revoked");
  assert.equal(r.terminal, true);
  assert.equal(log[0].method, "DELETE");
  assert.equal(log[0].path, `/api/v1/take/stash/${encodeURIComponent(REF)}`);
  await assert.rejects(() => swap.cancelTakeStash(""), /ref is required/);
});

test("feature detected: a 404 means POASWAP_TAKE_FINISH is off on this host", async () => {
  const { swap } = net({ error: "not found" }, 404);
  await assert.rejects(() => swap.takeStashStatus(REF), NotFound);
  const n2 = net({ error: "not found" }, 404);
  await assert.rejects(() => n2.swap.stashTake({ offer: OFFER, taker: "poa1m", ref: REF, paymentB64: PAY }), NotFound);
});
