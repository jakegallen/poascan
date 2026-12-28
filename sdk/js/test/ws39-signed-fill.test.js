// WS39 Round 19 (spec jakegallen/poascan PR 323, items 1 to 6): the self-custody signed fill for the v2 take and
// self-custody routes. Pure, offline: no network, no keys, no money. Mirrors sdk/python/tests/test_ws39_signed_fill.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";   // Node 18 has no global crypto.subtle; the SDK uses webcrypto too
import { validateV2SignedFill, validateV2Fill, buildV2FillEnvelope, signTx, buildV2Take, readV2Take,
  buildV2SelfCustodyTake, planV2SelfCustodyTake, readV2SelfCustodyTake, readV2FeeCheck, base58Encode } from "../src/index.js";

const OFFER = "a".repeat(64);
const FROM = "poa1" + "1".repeat(30);
const PROOF = { chain: "solana", ref: "5".repeat(64), raw: "QQ==" };
const SIGNED = { type: "swap-fill", offer: OFFER, v: 2, proof: PROOF, from: FROM, nonce: 7, parents: [], ts: 1700000000, cid: "poa-mainnet-1", sig: "3".repeat(88) };
const BARE = { type: "swap-fill", offer: OFFER, v: 2, proof: PROOF };

const codes = (fill) => validateV2SignedFill(fill).issues.map((i) => i.code);

test("validateV2SignedFill: full envelope passes, validateV2Fill unchanged", () => {
  assert.equal(validateV2SignedFill(SIGNED).ok, true);
  assert.equal(validateV2Fill(SIGNED).ok, true);
  assert.equal(validateV2Fill(BARE).ok, true, "validateV2Fill still accepts the bare shape (unchanged)");
});

test("validateV2SignedFill: each missing envelope field fails by name", () => {
  assert.equal(validateV2SignedFill(BARE).ok, false);
  assert.equal(codes(BARE).length, 6, "all six envelope fields missing");
  for (const f of ["from", "nonce", "parents", "ts", "cid", "sig"]) {
    const { [f]: _drop, ...rest } = SIGNED;
    const r = validateV2SignedFill(rest);
    assert.equal(r.ok, false, `${f} missing must fail`);
    assert.ok(r.issues.some((i) => i.msg.includes(f)), `the issue for ${f} must name it`);
  }
});

test("validateV2SignedFill: bad types rejected (nonce 0, string ts, non-array parents, non-base58 sig)", () => {
  assert.equal(validateV2SignedFill({ ...SIGNED, nonce: 0 }).ok, false);
  assert.equal(validateV2SignedFill({ ...SIGNED, nonce: 1.5 }).ok, false);
  assert.equal(validateV2SignedFill({ ...SIGNED, ts: "1700000000" }).ok, false);
  assert.equal(validateV2SignedFill({ ...SIGNED, parents: {} }).ok, false);
  assert.equal(validateV2SignedFill({ ...SIGNED, cid: "" }).ok, false);
  assert.equal(validateV2SignedFill({ ...SIGNED, sig: "0OIl" }).ok, false, "non-base58 sig");
  assert.deepEqual(codes("not an object"), ["v2_bad_request"]);
});

test("buildV2FillEnvelope: offline build (nonce/cid/ts passed) then signTx yields a valid envelope", async () => {
  const { subtle } = webcrypto;
  const kp = await subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const pub = new Uint8Array(await subtle.exportKey("raw", kp.publicKey));
  const addr = "poa1" + base58Encode(pub);
  const signer = { address: addr, async sign(p) { return base58Encode(new Uint8Array(await subtle.sign({ name: "Ed25519" }, kp.privateKey, p.bytes))); } };
  const built = await buildV2FillEnvelope(null, { offer: OFFER, from: addr, proof: PROOF, nonce: 7, cid: "poa-mainnet-1", ts: 1700000000 });
  assert.equal(built.ok, true);
  assert.equal(built.submit.path, "/api/v1/v2/self-custody", "wrapper points the submit hint at the POASwap route");
  assert.deepEqual(built.unsigned, { type: "swap-fill", offer: OFFER, v: 2, proof: PROOF, from: addr, nonce: 7, parents: [], ts: 1700000000, cid: "poa-mainnet-1" });
  const { status, signed } = await signTx(built, signer);
  assert.equal(status, "signed");
  assert.equal(validateV2SignedFill(signed).ok, true);
});

test("buildV2SelfCustodyTake: bare fill throws by default, passes with the opt-out, full passes", () => {
  assert.throws(() => buildV2SelfCustodyTake({ fill: BARE }), /buildV2FillEnvelope/);
  const optOut = buildV2SelfCustodyTake({ fill: BARE, allowUnsignedEnvelope: true });
  assert.equal(optOut.path, "/api/v1/v2/self-custody");
  const ok = buildV2SelfCustodyTake({ fill: SIGNED, idempotencyKey: OFFER });
  assert.equal(ok.path, "/api/v1/v2/self-custody");
  assert.equal(ok.fallback.path, "/api/swap-v2-intent", "the caller-decided minepoa fallback is kept");
  assert.deepEqual(ok.body, { fill: SIGNED });
  assert.throws(() => buildV2SelfCustodyTake({}), /fill .* is required/);
});

test("buildV2Take: no fill is byte-identical 0.10.5 hosted body", () => {
  const r = buildV2Take({ offer: OFFER, signedTx: "QQ==", idempotencyKey: OFFER });
  assert.deepEqual(r.body, { offer: OFFER, signed_tx: "QQ==" });
  assert.equal(r.path, "/api/v1/v2/take");
  assert.equal(r.headers["Idempotency-Key"], OFFER);
  const withPC = buildV2Take({ offer: OFFER, signedTx: "QQ==", payer: "P", chain: "solana", idempotencyKey: OFFER });
  assert.deepEqual(withPC.body, { offer: OFFER, signed_tx: "QQ==", payer: "P", chain: "solana" });
  assert.throws(() => buildV2Take({ offer: OFFER, idempotencyKey: OFFER }), /signedTx .* is required/);
});

test("buildV2Take: fill modes", () => {
  assert.deepEqual(buildV2Take({ offer: OFFER, fill: SIGNED, idempotencyKey: OFFER }).body, { offer: OFFER, fill: SIGNED });
  const both = buildV2Take({ offer: OFFER, fill: SIGNED, signedTx: "QQ==", idempotencyKey: OFFER });
  assert.deepEqual(both.body, { offer: OFFER, fill: SIGNED, signed_tx: "QQ==" });
  assert.throws(() => buildV2Take({ offer: OFFER, fill: SIGNED, signedTx: "ZZ==", idempotencyKey: OFFER }), /fill.proof.raw must equal signedTx/);
  assert.throws(() => buildV2Take({ offer: "b".repeat(64), fill: SIGNED, idempotencyKey: OFFER }), /fill.offer must equal offer/);
  assert.throws(() => buildV2Take({ offer: OFFER, fill: BARE, idempotencyKey: OFFER }), /buildV2FillEnvelope/);
  const optOut = buildV2Take({ offer: OFFER, fill: BARE, idempotencyKey: OFFER, allowUnsignedEnvelope: true });
  assert.deepEqual(optOut.body, { offer: OFFER, fill: BARE });
});

test("readV2Take: status mapping", () => {
  const scr = readV2Take({ ok: false, code: "self_custody_required", sent: false }, { status: 401 });
  assert.equal(scr.selfCustodyRequired, true);
  assert.equal(scr.sent, false);
  assert.ok(/self_custody_required/.test(scr.guidance));
  const unknown = readV2Take({ ok: false, code: "upstream" }, { status: 502 });
  assert.ok(/outcome unknown/.test(unknown.guidance));
  assert.equal(readV2Take({ ok: false, code: "node_timeout" }, { status: 504 }).guidance.includes("never resend"), true);
  assert.equal(readV2Take({ ok: false, code: "rate_limited", retry_after: 5 }, { status: 429 }).retryAfter, 5);
  assert.ok(/bad_fill/.test(readV2Take({ ok: false, code: "bad_fill" }, { status: 400 }).guidance));
  const landed = readV2Take({ ok: true, ref: "r1", state: "landed", idempotent_replay: true });
  assert.equal(landed.paid, true);
  assert.equal(landed.idempotentReplay, true);
  assert.equal(readV2Take({ code: "not_found" }, { status: 404 }).gated, true);
});

test("planV2SelfCustodyTake: route, checks and fee step", () => {
  const sc = planV2SelfCustodyTake({ offer: OFFER, fill: SIGNED, idempotencyKey: OFFER, maker: "poa1" + "2".repeat(30), nodeTime: 1700000050 });
  assert.equal(sc.ok, true);
  assert.equal(sc.route, "self-custody");
  assert.equal(sc.request.path, "/api/v1/v2/self-custody");
  assert.equal(sc.pollPaths.intent, "/api/swap-v2-intents/" + OFFER);
  assert.equal(sc.pollPaths.offer, "/api/swaps/" + OFFER);
  assert.equal(sc.fee.next, "bundled_fee", "addendum 1 item 4: the confirmed bundled fee step, no open question");
  assert.ok(!("openQuestion" in sc.fee), "the open question is dropped");
  assert.ok(/chain: "solana"/.test(sc.fee.verify), "fee verify names chain solana");
  assert.equal(sc.fallback, null, "never an automatic minepoa fallback");
  assert.equal(sc.checks.makerDistinct.ok, true);
  assert.equal(sc.checks.payerVerified.ok, null, "skipped when not supplied");
  assert.equal(sc.checks.tsFresh.ok, true);

  // addendum 1 item 1: route "take" records the fee-due row from payer, so a "take" plan needs a payer.
  const takeNoPayer = planV2SelfCustodyTake({ offer: OFFER, fill: SIGNED, idempotencyKey: OFFER, route: "take" });
  assert.equal(takeNoPayer.ok, false, "route take with no payer is refused");
  assert.equal(takeNoPayer.request, null, "no request built without a payer on route take");
  const takeWithPayer = planV2SelfCustodyTake({ offer: OFFER, fill: SIGNED, idempotencyKey: OFFER, route: "take", payer: "PayerSol" });
  assert.equal(takeWithPayer.ok, true);
  assert.equal(takeWithPayer.request.path, "/api/v1/v2/take");
  assert.equal(takeWithPayer.request.body.payer, "PayerSol", "the take body carries the payer");

  // Nit: maker equals taker is a hard block (ok:false, request:null), not just an advisory check.
  const makerEq = planV2SelfCustodyTake({ offer: OFFER, fill: SIGNED, maker: FROM });
  assert.equal(makerEq.checks.makerDistinct.ok, false, "maker equals taker rejected");
  assert.equal(makerEq.ok, false, "maker equals taker is a hard block");
  assert.equal(makerEq.request, null, "no request when maker equals taker");
  assert.equal(planV2SelfCustodyTake({ offer: OFFER, fill: SIGNED, payer: "A", verifiedPayer: "B" }).checks.payerVerified.ok, false);
  assert.equal(planV2SelfCustodyTake({ offer: OFFER, fill: SIGNED, nodeTime: 1700000200 }).checks.tsFresh.ok, false, "stale ts");
  const bare = planV2SelfCustodyTake({ offer: OFFER, fill: BARE, idempotencyKey: OFFER });
  assert.equal(bare.ok, false);
  assert.equal(bare.request, null, "no request built for an unsigned envelope");
});

test("addendum 1 item 2: a key-like field name anywhere in the fill is rejected (nested proof.seed)", () => {
  const withSeed = { ...SIGNED, proof: { ...PROOF, seed: "nope" } };
  assert.equal(validateV2SignedFill(withSeed).ok, false, "validateV2SignedFill rejects a nested proof.seed");
  assert.ok(codes(withSeed).includes("v2_keylike_field"));
  assert.throws(() => buildV2SelfCustodyTake({ fill: withSeed, idempotencyKey: OFFER }), /key-like field/);
  assert.throws(() => buildV2Take({ offer: OFFER, fill: withSeed, idempotencyKey: OFFER }), /key-like field/);
  // even the knowingly-bare opt-out never carries a key: the keylike scan runs regardless of allowUnsignedEnvelope.
  assert.throws(() => buildV2Take({ offer: OFFER, fill: { ...BARE, private_key: "x" }, idempotencyKey: OFFER, allowUnsignedEnvelope: true }), /key-like field/);
  // a public-key field name is allowed (not a secret).
  assert.equal(validateV2SignedFill({ ...SIGNED, proof: { ...PROOF, pubkey: "ok" } }).ok, true);
  // the error never echoes the value, only the field name.
  try { buildV2SelfCustodyTake({ fill: withSeed, idempotencyKey: OFFER }); } catch (e) { assert.ok(!/nope/.test(e.message), "the key value is never echoed"); }
});

test("addendum 1 item 3: guidance never offers the other route or the minepoa fallback after an attempt", () => {
  const scr = readV2Take({ ok: false, code: "self_custody_required", sent: false }, { status: 401 });
  assert.ok(!/use the self-custody route/.test(scr.guidance), "no cross-route suggestion");
  assert.ok(/one route/i.test(scr.guidance) && /never retry/i.test(scr.guidance));
  // a /self-custody 502 is outcome unknown: read intent and offer state, never retry the other route or minepoa.
  const sc502 = readV2SelfCustodyTake({ code: "upstream" }, { status: 502 });
  assert.equal(sc502.ok, false);
  assert.equal(sc502.useFallback, false, "a 502 is not the 404 feature-detect fallback");
  assert.ok(/OUTCOME UNKNOWN/.test(sc502.guidance) && /never retry/i.test(sc502.guidance));
});

test("addendum 1 item 4: 503 / pending / stateless fee-check never leads to a fee payment", () => {
  // 503 (and any 5xx) is unresolved: ok false, keep polling, do not pay.
  const r503 = readV2FeeCheck({}, { status: 503 });
  assert.equal(r503.ok, false);
  assert.equal(r503.unresolved, true);
  assert.equal(r503.paid, false);
  // a 200 with no known state is unresolved too (not a silent ok:true).
  const rStateless = readV2FeeCheck({ ok: true });
  assert.equal(rStateless.ok, false);
  assert.equal(rStateless.unresolved, true);
  const rUnknown = readV2FeeCheck({ state: "huh" });
  assert.equal(rUnknown.unresolved, true);
  // a known pending still just waits; paid resolves.
  assert.equal(readV2FeeCheck({ state: "pending" }).pending, true);
  assert.equal(readV2FeeCheck({ state: "pending" }).ok, true);
  assert.equal(readV2FeeCheck({ state: "paid" }).paid, true);
});
