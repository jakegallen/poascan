// S5 (spec jakegallen/poascan#323): wallet-take stash helpers. Offline: a fake fetch records method, path and body. Nothing signs.
import { test } from "node:test";
import assert from "node:assert/strict";
import { SwapClient, NotFound, Unauthorized, Conflict, buildTakeStash, parseTakeStash, unsupportedStash, isStashTerminal, TAKE_STASH_PATH, TAKE_STASH_STATES, TAKE_STASH_TERMINAL,
  ORDERS_PATH, ORDERS_REVOKABLE_STATES, parseOrdersRevoke, parseOrdersRevokeSubmit, unsupportedRevoke, unsupportedRevokeSubmit } from "../src/index.js";

const OFFER = "a".repeat(64);
const REF = "take:ref:abc123";
const PAY = "AQIDBAUGBwg="; // base64 of some already-signed bytes; the SDK never makes or signs these
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

function net(reply = { ref: REF, status: "waiting_seller", hold_until: 1797000000, expires_ts: 1797003600 }, status = 200) {
  const log = [];
  const f = async (u, init) => {
    log.push({ method: init.method, path: new URL(String(u)).pathname, body: init.body ? JSON.parse(init.body) : null, headers: init.headers || {} });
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

test("cancelTakeStash (S10 item 2): POST /orders/{ref}/revoke, returns an unsigned nonce_advance, never DELETE", async () => {
  const { swap, log } = net({ ref: REF, order: "receipt_ready", nonce_advance: "BASE64_UNSIGNED_ADVANCE" });
  const r = await swap.cancelTakeStash(REF, { session: "orders-session-token" });
  assert.equal(r.ref, REF);
  assert.equal(r.order, "receipt_ready");
  assert.equal(r.nonce_advance, "BASE64_UNSIGNED_ADVANCE");
  assert.equal(log[0].method, "POST");
  assert.equal(log[0].path, `/api/v1/orders/${encodeURIComponent(REF)}/revoke`);
  assert.equal(log[0].headers.Authorization, "Bearer orders-session-token");   // session travels in a header
  assert.ok(!log[0].path.includes("session") && !log[0].path.includes("token"), "the session never goes in the URL");
  await assert.rejects(() => swap.cancelTakeStash(""), /ref is required/);
});

test("cancelTakeStash: never issues a DELETE on /take/stash", async () => {
  const { swap, log } = net({ ref: REF, order: "revoked" });
  await swap.cancelTakeStash(REF, { session: "s" });
  assert.ok(!log.some((e) => e.method === "DELETE"), "a DELETE leaked");
  assert.ok(!log.some((e) => e.path.includes("/take/stash")), "the cancel still hit /take/stash");
});

test("submitTakeStashCancel: POST /orders/{ref}/revoke/submit with the wallet's signed advance; the SDK never signs", async () => {
  const { swap, log } = net({ ref: REF, order: "revoked" });
  const r = await swap.submitTakeStashCancel(REF, "WALLET_SIGNED_ADVANCE", { session: "s2" });
  assert.equal(r.ref, REF);
  assert.equal(r.order, "revoked");
  assert.equal(log[0].method, "POST");
  assert.equal(log[0].path, `/api/v1/orders/${encodeURIComponent(REF)}/revoke/submit`);
  assert.deepEqual(log[0].body, { signed_tx: "WALLET_SIGNED_ADVANCE" });
  assert.equal(log[0].headers.Authorization, "Bearer s2");
  await assert.rejects(() => swap.submitTakeStashCancel(REF, ""), /signedTx is required/);
  await assert.rejects(() => swap.submitTakeStashCancel("", "tx"), /ref is required/);
});

test("orders revoke: 401 maps to Unauthorized naming the poaswap-orders-auth-v1 sign-in, no token echoed", async () => {
  const { swap } = net({ error: "login required", code: "login_required" }, 401);
  let err;
  try { await swap.cancelTakeStash(REF, { session: "secret-session" }); } catch (e) { err = e; }
  assert.ok(err instanceof Unauthorized);
  assert.match(err.message, /poaswap-orders-auth-v1/);
  assert.ok(!String(err.message).includes("secret-session"), "the session leaked into the message");
});

test("orders revoke: 409 already revoked is idempotent success; 409 too_late stays Conflict", async () => {
  const done = net({ ref: REF, order: "revoked", code: "already_revoked" }, 409);
  const r = await done.swap.cancelTakeStash(REF, { session: "s" });
  assert.equal(r.order, "revoked");
  assert.equal(r.ref, REF);
  const late = net({ error: "too late", code: "too_late" }, 409);
  await assert.rejects(() => late.swap.cancelTakeStash(REF, { session: "s" }), Conflict);
});

test("orders revoke: every pinned already-revoked code (any case) is idempotent success; an unrelated 409 code stays Conflict", async () => {
  for (const code of ["already_revoked", "order_revoked", "already_done", "ALREADY_REVOKED", "Order_Revoked"]) {
    const done = net({ ref: REF, order: "revoked", code }, 409);
    const r = await done.swap.cancelTakeStash(REF, { session: "s" });
    assert.equal(r.order, "revoked", `${code} resolves idempotent`);
    assert.equal(r.ref, REF);
  }
  const other = net({ error: "conflict", code: "held_elsewhere" }, 409);
  await assert.rejects(() => other.swap.cancelTakeStash(REF, { session: "s" }), Conflict);
});

test("orders revoke: a caller maxRetries is forced to 0 for both revoke calls (the write is never retried)", async () => {
  // S10 part 2: cancelTakeStash and submitTakeStashCancel force maxRetries 0 even if the caller passes one, and even on a client that
  // would otherwise retry writes (retryWrites true). A revoke is a write and must go out exactly once. Mirrors the Python
  // test_revoke_caller_max_retries_forced_to_zero so the CHANGELOG claim that both languages force 0 holds.
  const calls = [
    (swap) => swap.cancelTakeStash(REF, { session: "s", maxRetries: 5 }),
    (swap) => swap.submitTakeStashCancel(REF, "WALLET_SIGNED_ADVANCE", { session: "s", maxRetries: 5 }),
  ];
  for (const call of calls) {
    const log = [];
    const f = async (u) => { log.push(new URL(String(u)).pathname); return json({ error: "busy", code: "warming" }, 503); };
    const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false, retryWrites: true, maxRetries: 5 });
    await assert.rejects(() => call(swap));   // the 503 surfaces; a correct forced 0 means no retry
    assert.equal(log.length, 1, "a revoke write must be sent exactly once despite retryWrites and a caller maxRetries");
  }
});

test("pure orders revoke parsers and constants", () => {
  assert.equal(ORDERS_PATH, "/orders");
  assert.deepEqual([...ORDERS_REVOKABLE_STATES], ["checked", "registered", "receipt_ready"]);
  assert.deepEqual(parseOrdersRevoke({ ref: REF, order: "checked", nonce_advance: "tx" }), { ref: REF, order: "checked", nonce_advance: "tx", raw: { ref: REF, order: "checked", nonce_advance: "tx" } });
  assert.equal(parseOrdersRevoke({ tx: "advance" }).nonce_advance, "advance");   // tx fallback
  assert.equal(parseOrdersRevoke({ poa_out: "x" }).nonce_advance, null);
  assert.deepEqual(parseOrdersRevoke(null), { ref: null, order: null, nonce_advance: null, raw: {} });
  assert.deepEqual(parseOrdersRevokeSubmit({ ref: REF, order: "revoked" }), { ref: REF, order: "revoked", raw: { ref: REF, order: "revoked" } });
  assert.deepEqual(unsupportedRevoke(REF), { ref: REF, order: null, nonce_advance: null, unsupported: true, raw: {} });
  assert.deepEqual(unsupportedRevokeSubmit(REF), { ref: REF, order: null, unsupported: true, raw: {} });
});

// A fetch stub that answers /openapi.json from `spec` and every other path with `reply`/`status`.
function routed(spec, reply, status) {
  const log = [];
  const f = async (u, init) => {
    const path = new URL(String(u)).pathname;
    log.push({ method: init.method, path });
    if (path.endsWith("/openapi.json")) return json(spec || { error: "boom" }, spec ? 200 : 500);
    return json(reply, status);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("feature detected off: a 404 and no /take/stash in the live spec resolves to unsupported, not NotFound", async () => {
  const { swap, log } = routed({ paths: { "/quote": {}, "/compose": {} } }, { error: "not found" }, 404);
  const r = await swap.takeStashStatus(REF);
  assert.equal(r.unsupported, true);
  assert.equal(r.ref, REF);
  assert.equal(r.status, null);
  assert.equal(r.terminal, false);
  const r2 = await swap.stashTake({ offer: OFFER, taker: "poa1m", ref: REF, paymentB64: PAY });
  assert.equal(r2.unsupported, true);
  const r3 = await swap.cancelTakeStash(REF);
  assert.equal(r3.unsupported, true);
  // the live spec is read at most once per client, on the error path only
  assert.equal(log.filter((e) => e.path.endsWith("/openapi.json")).length, 1);
});

test("feature detected on: a 404 with /take/stash in the live spec stays NotFound (unknown ref)", async () => {
  const { swap } = routed({ paths: { "/take/stash": {}, "/take/stash/{ref}": {} } }, { error: "unknown ref" }, 404);
  await assert.rejects(() => swap.takeStashStatus(REF), NotFound);
  const n2 = routed({ paths: { "/take/stash": {} } }, { error: "unknown ref" }, 404);
  await assert.rejects(() => n2.swap.stashTake({ offer: OFFER, taker: "poa1m", ref: REF, paymentB64: PAY }), NotFound);
});

test("feature unknown: a 404 when the live spec cannot be read stays NotFound, never a fabricated unsupported", async () => {
  const { swap } = routed(null, { error: "not found" }, 404);
  await assert.rejects(() => swap.takeStashStatus(REF), NotFound);
});

test("stashTake failure never leaks the signed payment (422, 409)", async () => {
  for (const status of [422, 409]) {
    const f = async (u, init) => json({ error: "bad", echo: "no payment here" }, status);
    const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
    let err;
    try { await swap.stashTake({ offer: OFFER, taker: "poa1m", ref: REF, paymentB64: PAY }); } catch (e) { err = e; }
    assert.ok(err, "expected an error");
    assert.ok(!String(err.message || "").includes(PAY), "payment leaked into message");
    assert.ok(!String(err.stack || "").includes(PAY), "payment leaked into stack");
    assert.ok(!JSON.stringify(err.body || {}).includes(PAY), "payment leaked into error body");
  }
});

test("unsupportedStash: pure helper shape", () => {
  const u = unsupportedStash(REF);
  assert.deepEqual(u, { ref: REF, status: null, holdUntil: null, expiresTs: null, terminal: false, unsupported: true, raw: {} });
  assert.equal(unsupportedStash(null).ref, null);
  assert.equal(unsupportedStash("").ref, null);
});
