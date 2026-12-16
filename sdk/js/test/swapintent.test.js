// S9 part 2 (unreleased): the v2 intent-path helpers are pure, offline and sign/broadcast nothing. Hermetic: no fixture, no network;
// the builders only shape a request from inputs the caller already signed, and the readers normalize a reply object. Regression
// matrix for the S9 part 2 tester report. Mirrors sdk/python/tests/test_swapintent.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  V2_INTENT, V2_RESERVE_CODES, isV2Paused, v2MinWant, v2MinGive, validateV2Offer, v2CancelGuard, validateV2Fill,
  buildV2IntentReserve, buildHostedV2IntentReserve, v2IntentStatusPath, hostedV2IntentStatusPath,
  readV2Intent, readV2IntentList, classifyV2FillError, v2PreSignGuard, v2RefSpentGuard, SwapValidationError,
} from "../src/index.js";

const goodFill = () => ({ type: "swap-fill", offer: "OFFER1", v: 2, proof: { chain: "solana", ref: "SIG1", raw: "YmFzZTY0" } });
const codes = (r) => r.issues.map((i) => i.code);

test("V2_INTENT constants are frozen with the documented paths and minimums", () => {
  assert.equal(V2_INTENT.selfCustodyPath, "/api/swap-v2-intent");
  assert.equal(V2_INTENT.hostedReservePath, "/api/hosted/swap-v2-intent");
  assert.equal(V2_INTENT.publicStatusBase, "/api/swap-v2-intents");
  assert.equal(V2_INTENT.minWant.solana, "0.001");
  assert.equal(V2_INTENT.minWant.ethereum, "0.0001");
  assert.equal(V2_INTENT.minWant.base, "0.00001");
  assert.equal(V2_INTENT.maxSignedTxChars, 12000);
  assert.throws(() => { V2_INTENT.maxSignedTxChars = 1; });
  assert.ok(typeof V2_RESERVE_CODES.v2_offer_reserved === "string");
});

test("isV2Paused reads the code from a reply, an error-like object and a bare string", () => {
  assert.equal(isV2Paused({ code: "v2_paused" }), true);
  assert.equal(isV2Paused({ body: { code: "v2_paused" } }), true);
  assert.equal(isV2Paused("v2_paused"), true);
  assert.equal(isV2Paused({ code: "v2_cutoff" }), false);
  assert.equal(isV2Paused(null), false);
});

test("v2MinWant falls back to the documented default and prefers a params value", () => {
  const def = v2MinWant("solana");
  assert.equal(def.amount, "0.001");
  assert.equal(def.asset, "SOL");
  assert.equal(def.source, "default");
  assert.equal(def.units, 1000000n); // 0.001 SOL in lamports
  const fromParams = v2MinWant("solana", { swap_v2_min_want: { solana: "0.002" } });
  assert.equal(fromParams.amount, "0.002");
  assert.equal(fromParams.source, "params");
  assert.equal(fromParams.units, 2000000n);
  assert.equal(v2MinWant("dogecoin").asset, null); // unsupported chain
  assert.equal(v2MinWant("ethereum").asset, "ETH");
});

test("validateV2Offer enforces the v2 minimum want, native asset and supported chain", () => {
  const ok = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "SOL", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.equal(ok.ok, true);
  const below = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "SOL", amount: "0.0005" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(below).includes("v2_want_below_min"));
  const wrongAsset = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "USDC", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(wrongAsset).includes("v2_non_native_want"));
  const badChain = validateV2Offer({ amount: "10.000000", want: { chain: "bitcoin", asset: "BTC", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(badChain).includes("chain_unsupported"));
});

test("v2MinWant falls back to the default when a params value does not parse (never disables the floor)", () => {
  const bad = v2MinWant("solana", { swap_v2_min_want: "abc" });
  assert.equal(bad.amount, "0.001");
  assert.equal(bad.source, "default");
  assert.equal(bad.units, 1000000n); // the floor stays in force, not null
  const badMap = v2MinWant("solana", { swap_v2_min_want: { solana: "not-a-number" } });
  assert.equal(badMap.source, "default");
  assert.equal(badMap.units, 1000000n);
});

test("validateV2Offer rejects a want with the native asset missing (does not fail open)", () => {
  const noAsset = validateV2Offer({ amount: "10.000000", want: { chain: "solana", amount: "1" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(noAsset).includes("v2_non_native_want"));
  // and the earlier fail-open probe: tiny want under an unparseable params floor is still caught
  const tiny = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "SOL", amount: "0.0000001" }, expiresTs: 2000, ts: 1000, params: { swap_v2_min_want: "abc" } });
  assert.ok(codes(tiny).includes("v2_want_below_min"));
});

test("v2MinGive reads the POA floor from params and defaults to 1 POA", () => {
  const def = v2MinGive();
  assert.equal(def.asset, "POA");
  assert.equal(def.amount, "1");
  assert.equal(def.source, "default");
  assert.equal(def.units, 1000000n); // 1 POA at 6 decimals
  const fromParams = v2MinGive({ swap_v2_min_give: "2.5" });
  assert.equal(fromParams.amount, "2.5");
  assert.equal(fromParams.source, "params");
  assert.equal(fromParams.units, 2500000n);
  const badParam = v2MinGive({ swap_v2_min_give: "nope" });
  assert.equal(badParam.source, "default"); // unparseable value falls back, floor never disabled
  assert.equal(badParam.units, 1000000n);
});

test("validateV2Offer flags a POA give below the v2 minimum", () => {
  const below = validateV2Offer({ amount: "0.5", want: { chain: "solana", asset: "SOL", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(below).includes("v2_give_below_min"));
  assert.equal(below.minGive.amount, "1");
  const atFloor = validateV2Offer({ amount: "1.000000", want: { chain: "solana", asset: "SOL", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.ok(!codes(atFloor).includes("v2_give_below_min"));
  const tunedUp = validateV2Offer({ amount: "1.000000", want: { chain: "solana", asset: "SOL", amount: "0.5" }, expiresTs: 2000, ts: 1000, params: { swap_v2_min_give: "2" } });
  assert.ok(codes(tunedUp).includes("v2_give_below_min"));
});

test("v2CancelGuard reports unknown when the grace is not in params, and in/after the grace otherwise", () => {
  const unknown = v2CancelGuard({ expiresTs: 1000, nowTs: 5000, params: {} });
  assert.equal(unknown.ok, null);
  assert.match(unknown.reason, /grace_unknown/);
  const inGrace = v2CancelGuard({ expiresTs: 1000, nowTs: 1100, params: { swap_v2_settle_grace_s: 600 } });
  assert.equal(inGrace.ok, false);
  assert.equal(inGrace.code, "v2_cancel_in_grace");
  assert.equal(inGrace.cancelAfterTs, 1600);
  const past = v2CancelGuard({ expiresTs: 1000, nowTs: 2000, params: { swap_v2_settle_grace_s: 600 } });
  assert.equal(past.ok, true);
  assert.equal(past.cancelAfterTs, 1600);
});

test("validateV2Fill checks the envelope and buildV2IntentReserve throws on a misshaped fill", () => {
  assert.equal(validateV2Fill(goodFill()).ok, true);
  assert.ok(codes(validateV2Fill({ ...goodFill(), v: 1 })).includes("v2_unknown_version"));
  assert.ok(codes(validateV2Fill({ ...goodFill(), type: "swap-offer" })).includes("v2_bad_request"));
  assert.ok(codes(validateV2Fill({ ...goodFill(), proof: { chain: "solana", ref: "x" } })).includes("v2_bad_request")); // raw missing
  assert.ok(codes(validateV2Fill({ ...goodFill(), proof: { chain: "bitcoin", ref: "x", raw: "y" } })).includes("chain_unsupported"));
  const req = buildV2IntentReserve(goodFill());
  assert.deepEqual(req, { method: "POST", path: "/api/swap-v2-intent", body: { fill: goodFill() } });
  assert.throws(() => buildV2IntentReserve({ type: "swap-fill", v: 1 }), SwapValidationError);
});

test("buildHostedV2IntentReserve validates offer and signed_tx size", () => {
  const req = buildHostedV2IntentReserve({ offer: "OFFER1", signedTx: "AQID" });
  assert.deepEqual(req, { method: "POST", path: "/api/hosted/swap-v2-intent", body: { offer: "OFFER1", signed_tx: "AQID" } });
  assert.throws(() => buildHostedV2IntentReserve({ offer: "", signedTx: "AQID" }), SwapValidationError);
  assert.throws(() => buildHostedV2IntentReserve({ offer: "O", signedTx: "" }), SwapValidationError);
  assert.throws(() => buildHostedV2IntentReserve({ offer: "O", signedTx: "A".repeat(12001) }), SwapValidationError);
});

test("status path builders encode the segment and the query", () => {
  assert.equal(v2IntentStatusPath("OFFER 1"), "/api/swap-v2-intents/OFFER%201");
  assert.equal(hostedV2IntentStatusPath({ offer: "O1", ref: "R1" }), "/api/hosted/swap-v2-intent?offer=O1&ref=R1");
  assert.equal(hostedV2IntentStatusPath({}), "/api/hosted/swap-v2-intent");
});

test("readV2Intent normalizes states, passes the fill through and reads attestations", () => {
  const r = readV2Intent({ ok: true, offer: "O1", ref: "R1", state: "landed", release: "attested", fill: { secret: 1 },
    fill_txid: "TX1", ttl_s: 900, idempotent_replay: true,
    attestations: { external_final_signers: 3, k: 5, deadline_ts: 2000, escrow_open: true } });
  assert.equal(r.state, "landed");
  assert.equal(r.active, true);
  assert.equal(r.idempotentReplay, true);
  assert.equal(r.ttlS, 900);
  assert.deepEqual(r.fill, { secret: 1 }); // untouched
  assert.equal(r.attestations.externalFinalSigners, 3);
  assert.equal(r.attestations.k, 5);
  assert.equal(readV2Intent({ state: "dead", why: "no landing" }).active, false);
  assert.equal(readV2Intent({ state: "reserved" }).active, true);
});

test("readV2IntentList marks the offer spoken for while any row holds it", () => {
  const list = readV2IntentList([{ ref: "R1", taker: "poa1a", state: "broadcast", created: 1000 }, { ref: "R2", taker: "poa1b", state: "dead" }]);
  assert.equal(list.ok, true);
  assert.equal(list.rows.length, 2);
  assert.equal(list.activeCount, 1);
  assert.equal(list.spokenFor, true);
  assert.equal(list.rows[0].hasFill, false);
  const empty = readV2IntentList([{ state: "dead" }]);
  assert.equal(empty.spokenFor, false);
  assert.equal(readV2IntentList(null).ok, false);
});

test("classifyV2FillError tells keep-polling from re-sign, and treats a bare pause as temporary", () => {
  const temp = classifyV2FillError({ fill_error_kind: "temporary" });
  assert.equal(temp.retry, true);
  assert.equal(temp.resign, false);
  const perm = classifyV2FillError({ fill_error_kind: "permanent" });
  assert.equal(perm.retry, false);
  assert.equal(perm.resign, true);
  const paused = classifyV2FillError({ code: "v2_paused" });
  assert.equal(paused.kind, "temporary");
  assert.equal(paused.paused, true);
  assert.equal(paused.resign, false);
  // a pause longer than max_tx_age_s surfaces as fill_error_kind permanent and wins over the pause
  const pausedPerm = classifyV2FillError({ code: "v2_paused", fill_error_kind: "permanent" });
  assert.equal(pausedPerm.resign, true);
  assert.equal(classifyV2FillError({}).kind, null);
});

test("v2PreSignGuard blocks signing when the offer is spoken for, names a yours hold, and fails closed on an unreadable list", () => {
  // free: only a dead row, nothing holds it -> ok true, safe to sign
  const free = v2PreSignGuard({ list: [{ ref: "R0", taker: "poaX", state: "dead" }], taker: "poaMe" });
  assert.equal(free.ok, true);
  assert.equal(free.spokenFor, false);
  assert.equal(free.code, null);
  assert.equal(free.activeCount, 0);

  // another taker holds it -> ok false, v2_offer_reserved, held ref surfaced for polling
  const other = v2PreSignGuard({ list: [{ ref: "R1", taker: "poaOther", state: "reserved", created: 10 }], taker: "poaMe" });
  assert.equal(other.ok, false);
  assert.equal(other.code, "v2_offer_reserved");
  assert.equal(other.byYou, false);
  assert.deepEqual(other.heldRefs, ["R1"]);

  // the active hold is yours by taker -> v2_intent_yours (poll, do not reserve again)
  const mineByTaker = v2PreSignGuard({ list: [{ ref: "R2", taker: "poaMe", state: "broadcast" }], taker: "poaMe" });
  assert.equal(mineByTaker.code, "v2_intent_yours");
  assert.equal(mineByTaker.byYou, true);

  // yours by ref even when the taker string is unknown to us
  const mineByRef = v2PreSignGuard({ list: [{ ref: "R3", taker: "poaOther", state: "landed" }], ref: "R3" });
  assert.equal(mineByRef.code, "v2_intent_yours");
  assert.equal(mineByRef.byYou, true);

  // a dead row does not hold; a landed row by another does
  const mixed = v2PreSignGuard({ list: [{ ref: "D", state: "dead" }, { ref: "R4", taker: "poaOther", state: "landed" }], taker: "poaMe" });
  assert.equal(mixed.ok, false);
  assert.equal(mixed.code, "v2_offer_reserved");
  assert.equal(mixed.activeCount, 1);

  // unreadable list -> ok null, never a false pass, spokenFor null
  const bad = v2PreSignGuard({ list: null, taker: "poaMe" });
  assert.equal(bad.ok, null);
  assert.equal(bad.spokenFor, null);
  assert.equal(bad.code, null);

  // accepts an already-normalized readV2IntentList result
  const norm = readV2IntentList([{ ref: "R5", taker: "poaOther", state: "reserved" }]);
  assert.equal(v2PreSignGuard({ list: norm, taker: "poaMe" }).code, "v2_offer_reserved");

  // no taker and no ref: another active row still blocks (reserved, not yours)
  assert.equal(v2PreSignGuard({ list: [{ ref: "R6", taker: "poaOther", state: "reserved" }] }).code, "v2_offer_reserved");

  // fail closed on any row the SDK cannot classify: a false pass here signs a wasted v2 payment
  // missing state
  const missing = v2PreSignGuard({ list: [{ ref: "a" }], taker: "poaMe" });
  assert.equal(missing.ok, null);
  assert.equal(missing.spokenFor, null);
  assert.equal(missing.code, null);
  // wrong case ("Reserved" != "reserved")
  const wrongCase = v2PreSignGuard({ list: [{ state: "Reserved", ref: "a", taker: "t" }], taker: "poaMe" });
  assert.equal(wrongCase.ok, null);
  // unknown state the SDK does not know yet
  assert.equal(v2PreSignGuard({ list: [{ ref: "a", state: "pending" }], taker: "poaMe" }).ok, null);
  // a non-object row is dropped, not silently ignored
  assert.equal(v2PreSignGuard({ list: { intents: [null, "x"] }, taker: "poaMe" }).ok, null);
  // one unknown row poisons an otherwise readable list
  assert.equal(v2PreSignGuard({ list: [{ ref: "R", taker: "poaOther", state: "reserved" }, { ref: "U", state: "pending" }], taker: "poaMe" }).ok, null);
});

test("v2RefSpentGuard (R1): a single-use ref already spent or held across offers refuses with v2_ref_spent and leaves no reservation", () => {
  // the ref holds a live reservation on another offer -> spent, sign a NEW payment
  const held = v2RefSpentGuard({ list: [{ ref: "REFX", taker: "poaOther", state: "reserved", created: 1 }], ref: "REFX" });
  assert.equal(held.ok, false);
  assert.equal(held.code, "v2_ref_spent");
  assert.equal(held.spent, true);
  assert.equal(held.newRef, true);
  assert.equal(held.matchCount, 1);
  // a refused take reserves nothing: the guard is pure and returns no intent/reservation object
  assert.equal(held.intent, undefined);

  // the ref was spent by a completed fill (landed with a fill present) -> spent
  const byFill = v2RefSpentGuard({ list: [{ ref: "REFY", taker: "poaMe", state: "landed", fill: { secret: 1 } }], ref: "REFY" });
  assert.equal(byFill.code, "v2_ref_spent");
  assert.equal(byFill.spent, true);

  // the ref appears only on a dead row (no active hold, no fill) -> not spent, safe to use
  const free = v2RefSpentGuard({ list: [{ ref: "REFZ", taker: "poaOther", state: "dead" }], ref: "REFZ" });
  assert.equal(free.ok, true);
  assert.equal(free.spent, false);
  assert.equal(free.matchCount, 1);

  // the ref is nowhere in the view -> not spent (zero matches)
  const absent = v2RefSpentGuard({ list: [{ ref: "OTHER", taker: "poaOther", state: "reserved" }], ref: "MINE" });
  assert.equal(absent.ok, true);
  assert.equal(absent.matchCount, 0);

  // a missing ref cannot be checked -> ok null, fail closed, never a pass
  const noRef = v2RefSpentGuard({ list: [{ ref: "REFX", state: "reserved" }] });
  assert.equal(noRef.ok, null);
  assert.equal(noRef.spent, null);

  // an unreadable list -> ok null, fail closed
  const bad = v2RefSpentGuard({ list: null, ref: "REFX" });
  assert.equal(bad.ok, null);

  // accepts an already-normalized readV2IntentList result
  const norm = readV2IntentList([{ ref: "REFN", taker: "poaOther", state: "broadcast" }]);
  assert.equal(v2RefSpentGuard({ list: norm, ref: "REFN" }).code, "v2_ref_spent");

  // fail closed on any row the SDK cannot classify, even when the ref itself is not matched
  assert.equal(v2RefSpentGuard({ list: [{ state: "PENDING", ref: "r" }], ref: "r" }).ok, null);
  assert.equal(v2RefSpentGuard({ list: [{ ref: "r", taker: "t" }], ref: "r" }).ok, null); // missing state
  assert.equal(v2RefSpentGuard({ list: [{ ref: "r", state: "Reserved" }], ref: "r" }).ok, null); // wrong case
  assert.equal(v2RefSpentGuard({ list: { intents: [null, "x"] }, ref: "r" }).ok, null); // non-object row

  // the reserve-code string is published for callers
  assert.ok(typeof V2_RESERVE_CODES.v2_ref_spent === "string");
});
