// S9 part 2: the v2 intent-path helpers are pure, offline and sign/broadcast nothing. Hermetic: no fixture, no network;
// the builders only shape a request from inputs the caller already signed, and the readers normalize a reply object. Regression
// matrix for the S9 part 2 tester report. Mirrors sdk/python/tests/test_swapintent.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  V2_INTENT, V2_RESERVE_CODES, isV2Paused, v2MinWant, v2MinGive, validateV2Offer, v2CancelGuard, validateV2Fill,
  buildV2IntentReserve, buildHostedV2IntentReserve, v2IntentStatusPath, hostedV2IntentStatusPath,
  readV2Intent, readV2IntentList, classifyV2FillError, v2PreSignGuard, v2RefSpentGuard, SwapValidationError,
  V2_LATE_PAYMENT_WINDOW_S, v2ReservationTtl, v2CutoffGuard, v2ReservationLife, v2Outcome,
  HOSTED_V2, HOSTED_V2_ROUTES, HOSTED_V2_CODES, hostedV2Decision, classifyHostedV2Reply,
  buildHostedV2SwapTake, readHostedV2SwapTake,
  V2_MAX_TX_AGE_S, V2_MAX_TX_AGE_PARAM, V2_PAUSED_PARAM, v2MaxTxAgeS, v2ReservePauseGuard, v2PauseHeldDecision,
} from "../src/index.js";

const PAR = { external_final_k: 3, swap_v2_settle_grace_s: 600, swap_v2_attest_window_s: 1200, swap_v2_att_skew_s: 300 };
const OFFER_A = "a9d68e89" + "0".repeat(56); // dead-fill audit offer shape
const OFFER_B = "0af4de6a" + "0".repeat(56);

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

test("v2ReservationTtl prefers the reply ttl_s and falls back to the per-chain default", () => {
  assert.deepEqual(v2ReservationTtl("solana", { ttl_s: 600 }), { ttlS: 600, source: "reply" });
  assert.deepEqual(v2ReservationTtl("solana", {}), { ttlS: 900, source: "default" });
  assert.deepEqual(v2ReservationTtl("ethereum", null), { ttlS: 3600, source: "default" });
  assert.deepEqual(v2ReservationTtl("bitcoin", {}), { ttlS: null, source: null });
  // a negative or non-integer ttl_s is ignored in favour of the default
  assert.equal(v2ReservationTtl("base", { ttl_s: -5 }).source, "default");
  // a FRACTIONAL ttl_s is rejected (parity with Python _as_int): falls back to the default, never reads the float
  assert.deepEqual(v2ReservationTtl("solana", { ttl_s: 600.5 }), { ttlS: 900, source: "default" });
  // an array reply is not a status object (parity with isinstance(reply, dict)): no reply ttl, default only
  assert.deepEqual(v2ReservationTtl("solana", [{ ttl_s: 600 }]), { ttlS: 900, source: "default" });
});

test("v2CutoffGuard blocks an offer inside the per-chain intent cutoff and passes one with room", () => {
  const far = v2CutoffGuard({ expiresTs: 10000, nowTs: 1000, chain: "solana" }); // 9000 s left > 900
  assert.equal(far.ok, true);
  assert.equal(far.code, null);
  assert.equal(far.cutoffS, 900);
  assert.equal(far.takeableUntilTs, 9100);
  const near = v2CutoffGuard({ expiresTs: 1800, nowTs: 1000, chain: "solana" }); // 800 s left < 900
  assert.equal(near.ok, false);
  assert.equal(near.code, "v2_cutoff");
  assert.equal(near.remainingS, 800);
  // exactly at the cutoff is still a block (needs strictly more than the cutoff)
  assert.equal(v2CutoffGuard({ expiresTs: 1900, nowTs: 1000, chain: "solana" }).ok, false);
  // ethereum cutoff is 3600
  assert.equal(v2CutoffGuard({ expiresTs: 5000, nowTs: 1000, chain: "ethereum" }).ok, true);
  assert.equal(v2CutoffGuard({ expiresTs: 4000, nowTs: 1000, chain: "ethereum" }).ok, false);
  // unsupported chain and bad timestamps report ok:null, never a false pass
  assert.equal(v2CutoffGuard({ expiresTs: 5000, nowTs: 1000, chain: "bitcoin" }).ok, null);
  assert.equal(v2CutoffGuard({ expiresTs: 5000, nowTs: 1000, chain: "bitcoin" }).code, "chain_unsupported");
  assert.equal(v2CutoffGuard({ nowTs: 1000, chain: "solana" }).ok, null);
  assert.equal(v2CutoffGuard({ expiresTs: 5000, chain: "solana" }).ok, null);
});

test("v2ReservationLife computes reservedUntil, holds while reserved, and frees on a lapse or a dead intent", () => {
  // an active, in-ttl reserved intent holds the offer
  const held = v2ReservationLife({ reply: { state: "reserved", created: 1000, ttl_s: 900 }, chain: "solana", nowTs: 1500 });
  assert.equal(held.holdsOffer, true);
  assert.equal(held.freed, false);
  assert.equal(held.reservedUntilTs, 1900);
  assert.equal(held.remainingS, 400);
  assert.equal(held.expired, false);
  assert.equal(held.ttlSource, "reply");
  assert.equal(held.lateFillWindowS, V2_LATE_PAYMENT_WINDOW_S);
  // a reserved intent past its ttl has lapsed: the offer is freed, nothing paid
  const lapsed = v2ReservationLife({ reply: { state: "reserved", created: 1000 }, chain: "solana", nowTs: 2000 });
  assert.equal(lapsed.ttlSource, "default"); // no ttl_s in the reply -> 900 default
  assert.equal(lapsed.reservedUntilTs, 1900);
  assert.equal(lapsed.expired, true);
  assert.equal(lapsed.holdsOffer, false);
  assert.equal(lapsed.freed, true);
  assert.equal(lapsed.lateFillPossible, true);
  assert.match(lapsed.guidance, /nothing paid/);
  assert.match(lapsed.guidance, /72 h/);
  // a dead intent frees the offer even without timing
  const dead = v2ReservationLife({ reply: { state: "dead" }, chain: "ethereum" });
  assert.equal(dead.freed, true);
  assert.equal(dead.holdsOffer, false);
  assert.match(dead.guidance, /offer released/);
  // a broadcast intent is NOT freed by ttl expiry: the payment is already out
  const bc = v2ReservationLife({ reply: { state: "broadcast", created: 1000, ttl_s: 900 }, chain: "solana", nowTs: 5000 });
  assert.equal(bc.expired, true);
  assert.equal(bc.holdsOffer, true);
  assert.equal(bc.freed, false);
  assert.match(bc.guidance, /never re-sign/);
  // an explicit createdTs overrides the reply's created
  const override = v2ReservationLife({ reply: { state: "reserved", created: 1000, ttl_s: 900 }, createdTs: 5000, chain: "solana", nowTs: 5100 });
  assert.equal(override.createdTs, 5000);
  assert.equal(override.reservedUntilTs, 5900);
  assert.equal(override.holdsOffer, true);
  // an unknown state frees the offer
  const unknown = v2ReservationLife({ reply: { state: "weird" }, chain: "solana", nowTs: 1 });
  assert.equal(unknown.freed, true);
  // a non-object reply reports ok:false and never throws
  assert.equal(v2ReservationLife({ reply: null, chain: "solana" }).ok, false);
  // an ARRAY reply is not a status object (parity with isinstance(reply, dict)): ok:false, never a freed re-sign invite
  const arr = v2ReservationLife({ reply: [{ state: "reserved" }], chain: "solana", nowTs: 1 });
  assert.equal(arr.ok, false);
  assert.equal(arr.state, null);
  assert.equal(arr.freed, false);
  // a FRACTIONAL ttl_s on a reserved intent is rejected, so the per-chain default applies and the verdict does not flip to freed on a bad float
  const frac = v2ReservationLife({ reply: { state: "reserved", created: 1000, ttl_s: 100.5 }, chain: "solana", nowTs: 1200 });
  assert.equal(frac.ttlSource, "default"); // 100.5 dropped -> 900 default
  assert.equal(frac.reservedUntilTs, 1900);
  assert.equal(frac.holdsOffer, true);
  assert.equal(frac.freed, false);
  // a FRACTIONAL created is rejected too: no createdTs, so no reservedUntil and the offer is not freed by a bad float
  const fracCreated = v2ReservationLife({ reply: { state: "reserved", created: 1000.5, ttl_s: 900 }, chain: "solana", nowTs: 1200 });
  assert.equal(fracCreated.createdTs, null);
  assert.equal(fracCreated.reservedUntilTs, null);
  assert.equal(fracCreated.freed, false);
});

// R1 (minepoa v0.159.0-ceiling-2283, POASCAN ask on #323): a v2 payment ref is single-use across ALL offers. A take
// refused with v2_ref_spent registers no intent: nothing is reserved or broadcast, so the refused take must leave no
// reservation state, and the only safe retry is a NEW payment with a fresh ref (never a resend of the spent ref).
test("v2_ref_spent: a refused take leaves no reservation state and needs a fresh ref, never a resend", () => {
  // The refusal reply read back as an intent status: no state is held (not reserved/broadcast/landed), no fill written.
  const refused = readV2Intent({ ok: false, code: "v2_ref_spent", why: "ref spent on another offer" });
  assert.equal(refused.active, false); // no reservation state after the refusal
  assert.equal(refused.state, null);
  assert.equal(refused.release, null);
  assert.equal(refused.fill, null); // nothing broadcast, no fill written
  // The public intent list for the offer carries no row for this taker's spent ref: the refused take left no trace.
  const list = readV2IntentList([{ ref: "OTHERREF", taker: "poa1other", state: "reserved", created: 1000 }]);
  assert.equal(list.rows.some((r) => r.ref === "MYSPENTREF"), false);
  // The reserve-code guidance is single-use-across-all-offers and directs a NEW payment, never a resend of the same ref.
  assert.match(V2_RESERVE_CODES.v2_ref_spent, /single-use across ALL offers/);
  assert.match(V2_RESERVE_CODES.v2_ref_spent, /Nothing was reserved or broadcast/);
  assert.match(V2_RESERVE_CODES.v2_ref_spent, /sign a NEW payment/);
  assert.match(V2_RESERVE_CODES.v2_ref_spent, /never reuse this ref/);
});

// ---------------------------------------------------------------------------
// S11.5 item 3 (revived from #376): the hosted take split. Pure, offline.
// ---------------------------------------------------------------------------
test("hostedV2Decision: vault bearer routes to swap-take and pk_ auth downgrades", () => {
  const offer = { id: "OFR", v: 2, chain: "solana" };
  const vault = hostedV2Decision({ offer, account: { vault: true, auth: "bearer" } });
  assert.equal(vault.ok, true);
  assert.equal(vault.route, HOSTED_V2_ROUTES.vaultTake);
  assert.equal(vault.path, HOSTED_V2.takePath);
  assert.deepEqual(vault.body, { offer: "OFR" });
  // a pk_ auth on a vault account still 401s on the bearer route: refuse with hosted_vault_required
  const pk = hostedV2Decision({ offer, account: { vault: true, auth: "pk" } });
  assert.equal(pk.ok, false);
  assert.equal(pk.reasonCode, "hosted_vault_required");
  assert.equal(pk.guidance, HOSTED_V2.linkAutoPath);
});

test("hostedV2Decision: own verified address, pk_-only, unknown and non-v2", () => {
  const offer = { id: "OFR", release: "attested", want: { chain: "solana" } };
  const byo = hostedV2Decision({ offer, account: { verifiedWantLink: true } });
  assert.equal(byo.ok, true);
  assert.equal(byo.route, HOSTED_V2_ROUTES.byoIntent);
  assert.equal(byo.needsSignedTx, true);
  const pk = hostedV2Decision({ offer, account: {} });
  assert.equal(pk.ok, false);
  assert.equal(pk.reasonCode, "hosted_vault_required");
  // a bare offer-id string is an unknown version: fail closed, do not assume v1
  assert.equal(hostedV2Decision({ offer: "OFR", account: { vault: true } }).reasonCode, "swap_v2_unverified");
  // poascan #323 item 3: the hint points at the live /api/explorer/tx route, never the paused /api/tx one
  assert.match(HOSTED_V2_CODES.swap_v2_unverified, /\/api\/explorer\/tx\//);
  assert.ok(!/\/api\/tx\//.test(HOSTED_V2_CODES.swap_v2_unverified));
  // a known non-2 version routes to the v1 hosted flow
  assert.equal(hostedV2Decision({ offer: { id: "OFR", v: 1 } }).route, HOSTED_V2_ROUTES.v1Hosted);
  // an unsupported want chain
  assert.equal(hostedV2Decision({ offer: { id: "OFR", v: 2, chain: "tron" } }).reasonCode, "chain_unsupported");
});

test("classifyHostedV2Reply: replay, reserve refusal and blockhash expiry", () => {
  assert.equal(classifyHostedV2Reply({ idempotent_replay: true }).idempotentReplay, true);
  const refused = classifyHostedV2Reply({ ok: false, stage: "reserve", code: "v2_offer_reserved" });
  assert.equal(refused.nothingPaid, true);
  assert.equal(refused.dead, false);
  const dead = classifyHostedV2Reply({ code: "blockhash_expired" });
  assert.equal(dead.blockhashExpired, true);
  assert.equal(dead.dead, true);
  assert.equal(dead.resign, true);
  assert.equal(dead.nothingPaid, true);
  assert.equal(classifyHostedV2Reply({ stage: "landed", state: "landed" }).nothingPaid, false);
});

// ---------------------------------------------------------------------------
// S11.5 extension item 8: hosted vault v2 swap-take builder and reply reader.
// ---------------------------------------------------------------------------
test("buildHostedV2SwapTake: bearer request, pk_-only refusal, missing offer throws", () => {
  const req = buildHostedV2SwapTake({ offer: "OFR" });
  assert.deepEqual(req, { ok: true, method: "POST", path: "/api/hosted/swap-take", body: { offer: "OFR" }, auth: "bearer" });
  // accepts an offer object too
  assert.equal(buildHostedV2SwapTake({ offer: { id: "OFR2" } }).body.offer, "OFR2");
  // a pk_-only account (no vault, no verified link): typed refusal, never asks for a key
  const pk = buildHostedV2SwapTake({ offer: "OFR", account: { auth: "pk" } });
  assert.equal(pk.ok, false);
  assert.equal(pk.auth, "bearer");
  assert.equal(pk.reasonCode, "hosted_vault_required");
  assert.equal(pk.path, null);
  assert.doesNotMatch(pk.reason, /pk_[A-Za-z0-9]/); // no key material echoed
  // an own verified-address account (no vault) does NOT use this bearer-only take: typed refusal pointing at the intent path
  const byo = buildHostedV2SwapTake({ offer: "OFR", account: { verifiedWantLink: true } });
  assert.equal(byo.ok, false);
  assert.equal(byo.auth, "bearer");
  assert.equal(byo.reasonCode, "own_verified_use_byo_intent");
  assert.equal(byo.path, null);
  assert.equal(byo.body, null);
  assert.equal(byo.guidance, "/api/hosted/swap-v2-intent");
  // missing offer id throws (nothing is sent)
  assert.throws(() => buildHostedV2SwapTake({ offer: "" }), SwapValidationError);
  assert.throws(() => buildHostedV2SwapTake({}), SwapValidationError);
});

test("readHostedV2SwapTake: v2 reservation kept, v1 never read as a v2 reservation", () => {
  // go.md v2 vault reply shape
  const v2 = readHostedV2SwapTake({ ok: true, stage: "reserved", offer: "OFR", ref: "SIG", state: "reserved", release: "attested", note: "held", next: "poll the intent" });
  assert.equal(v2.version, "v2");
  assert.equal(v2.stage, "reserved");
  assert.equal(v2.note, "held");
  assert.equal(v2.paid, false); // a reservation holds a signed payment, not broadcast
  assert.equal(v2.refusal, null);
  // a v1 pending_receipt reply is version v1 and is NEVER a v2 reservation
  const v1 = readHostedV2SwapTake({ stage: "pending_receipt", ref: "SIG" });
  assert.equal(v1.version, "v1");
  assert.equal(v1.paid, true);
  // a v1 filled reply with broadcast_sig
  const v1f = readHostedV2SwapTake({ stage: "filled", broadcast_sig: "BSIG", fill_txid: "TX" });
  assert.equal(v1f.version, "v1");
  assert.equal(v1f.fillTxid, "TX");
});

test("readHostedV2SwapTake: idempotent replay, refusals and Solana dead pay nothing", () => {
  const idem = readHostedV2SwapTake({ ok: true, stage: "reserved", state: "reserved", release: "attested", idempotent_replay: true });
  assert.equal(idem.idempotentReplay, true);
  // reserve-stage refusal, wrapped { status, body }: nothing paid, typed refusal kind
  const reserve = readHostedV2SwapTake({ status: 409, body: { ok: false, stage: "reserve", code: "v2_offer_reserved" } });
  assert.equal(reserve.paid, false);
  assert.equal(reserve.ok, false);
  assert.equal(reserve.refusal.kind, "reserved");
  // the three extra sign/take codes: paid false with the v2ErrorOf kind
  for (const code of ["take_in_progress", "v2_payer_changed", "vault_sign_failed"]) {
    const r = readHostedV2SwapTake({ ok: false, stage: "sign", code });
    assert.equal(r.paid, false, code);
    assert.equal(r.refusal.code, code);
  }
  // Solana dead after blockhash expiry: nothing paid, a new take allowed
  const dead = readHostedV2SwapTake({ ok: true, stage: "reserved", state: "dead", release: "attested" });
  assert.equal(dead.paid, false);
  assert.match(dead.guidance, /new take is allowed/);
  // a reply with ok:false and no code still refuses, routing by the HTTP status
  const nocode = readHostedV2SwapTake({ ok: false }, { status: 400 });
  assert.equal(nocode.ok, false);
  assert.equal(nocode.refusal.known, false);
  // broadcast/landed states are paid
  assert.equal(readHostedV2SwapTake({ ok: true, stage: "reserved", state: "broadcast", release: "attested" }).paid, true);
  // the raw fill is passed through untouched and never a string the reader built
  const withFill = readHostedV2SwapTake({ ok: true, stage: "reserved", state: "reserved", release: "attested", fill: { type: "swap-fill" } });
  assert.deepEqual(withFill.fill, { type: "swap-fill" });
});

test("readHostedV2SwapTake: a bare 401 is vault-required, and a dead ref spent elsewhere keeps the funds note", () => {
  // a pk_ key on the bearer-only take route 401s: map it to the hosted_vault_required refusal with the vault opt-in guidance
  const unauth = readHostedV2SwapTake({ ok: false }, { status: 401 });
  assert.equal(unauth.ok, false);
  assert.equal(unauth.refusal.code, "hosted_vault_required");
  assert.equal(unauth.refusal.kind, "reauth");
  assert.match(unauth.guidance, /vault/);
  assert.doesNotMatch(unauth.guidance, /pk_[A-Za-z0-9]/);
  // FUNDS: a dead intent whose why says the single-use ref was spent by a fill on ANOTHER offer: never claim nothing was paid
  const spent = readHostedV2SwapTake({ ok: true, stage: "reserved", state: "dead", release: "attested", why: "ref spent by a fill on another offer" });
  assert.equal(spent.paid, false);
  assert.equal(spent.why, "ref spent by a fill on another offer");
  assert.doesNotMatch(spent.guidance, /nothing was paid/);
  assert.match(spent.guidance, /went to the other offer/);
  assert.match(spent.guidance, /NEW payment/);
  // a plain dead (no spent-elsewhere why, e.g. blockhash expiry) still reads nothing paid
  const plainDead = readHostedV2SwapTake({ ok: true, stage: "reserved", state: "dead", release: "attested", why: "blockhash expired before landing" });
  assert.equal(plainDead.why, "blockhash expired before landing");
  assert.match(plainDead.guidance, /nothing was paid/);
});

// ---------- S11.5 extension item 10: v2Outcome (dead-fill outcome reader) ----------
test("v2Outcome: a close escrow refund is a dead fill and wins over a node still reading filled", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 },
    refunds: { refunds: [{ offer: OFFER_A, source: "close_record" }] }, params: PAR, nowTs: 999999 });
  assert.equal(r.outcome, "refunded_dead_fill");
  assert.equal(r.refunded, true);
  assert.equal(r.released, false);
  assert.equal(r.settling, false);
  assert.equal(r.source, "close_record");
});

test("v2Outcome: a POAScan swaps row carrying escrow_refund reads as a dead fill", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled" }, refunds: { offer: OFFER_A, escrow_refund: { maker: "m" } } });
  assert.equal(r.outcome, "refunded_dead_fill");
  assert.equal(r.refunded, true);
});

test("v2Outcome: a refund wins even when the deadline passed and a quorum was reached", () => {
  const r = v2Outcome({ offer: OFFER_B, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000, qualified_attestations: 5 },
    refunds: { refunds: [{ offer: OFFER_B, source: "close_record" }] }, params: PAR, nowTs: 2805 });
  assert.equal(r.outcome, "refunded_dead_fill");
});

test("v2Outcome: a cancel refund (status_refund, with its own txid) is NOT a dead fill", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000, qualified_attestations: 3 },
    refunds: { refunds: [{ offer: OFFER_A, source: "status_refund", refund_txid: "0xcancel" }] }, params: PAR, nowTs: 1500 });
  assert.equal(r.outcome, "released"); // the quorum release stands; the cancel refund is ignored
  assert.equal(r.refunded, false);
});

test("v2Outcome: node filled with fill txids past D plus skew, with a checked refund source, is released", () => {
  // D = 2800 (1000 + 600 + 1200), D + swap_v2_att_skew_s (300) = 3100; refunds supplied (checked, none for the offer)
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 }, refunds: [], params: PAR, nowTs: 3200 });
  assert.equal(r.outcome, "released");
  assert.equal(r.released, true);
  assert.equal(r.deadlineTs, 2800); // 1000 + 600 + 1200 (skew is added to the release gate, not to deadlineTs)
  assert.equal(r.source, "deadline");
});

test("v2Outcome: past D plus skew but no refund source passed is settling (refunds_unknown), never released", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 }, params: PAR, nowTs: 3200 });
  assert.equal(r.outcome, "settling");
  assert.equal(r.released, false);
  assert.equal(r.source, "refunds");
  assert.equal(r.reason.startsWith("refunds_unknown"), true);
});

test("v2Outcome: past D but before D plus skew is settling (a pending dead-fill refund can still land)", () => {
  // now 2900 is past D (2800) but before D + skew (3100)
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 }, refunds: [], params: PAR, nowTs: 2900 });
  assert.equal(r.outcome, "settling");
  assert.equal(r.released, false);
});

test("v2Outcome: a missing swap_v2_att_skew_s keeps the deadline path settling, never guessed", () => {
  const p = { external_final_k: 3, swap_v2_settle_grace_s: 600, swap_v2_attest_window_s: 1200 }; // no skew
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 }, refunds: [], params: p, nowTs: 999999 });
  assert.equal(r.outcome, "settling");
  assert.equal(r.released, false);
});

test("v2Outcome: a qualifying external-final count reaching external_final_k releases before D", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000, qualified_attestations: 3 }, params: PAR, nowTs: 1500 });
  assert.equal(r.outcome, "released");
  assert.equal(r.source, "attestations");
});

test("v2Outcome: filled with too few attesters and before D is settling, never released", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000, qualified_attestations: 1 }, params: PAR, nowTs: 1500 });
  assert.equal(r.outcome, "settling");
  assert.equal(r.released, false);
});

test("v2Outcome: missing params give settling, not released, and leave deadlineTs null", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 }, params: {}, nowTs: 999999 });
  assert.equal(r.outcome, "settling");
  assert.equal(r.deadlineTs, null);
});

test("v2Outcome: a stale node read (filled, no fill txids) never reads released", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: [], expires_ts: 1000 }, params: PAR, nowTs: 999999 });
  assert.equal(r.outcome, "settling");
});

test("v2Outcome: not filled yet is settling", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "reserved", expires_ts: 1000 }, params: PAR, nowTs: 1100 });
  assert.equal(r.outcome, "settling");
});

test("v2Outcome: a v1 reply returns unknown with reason not_v2", () => {
  const r = v2Outcome({ intent: { state: "filled", release: "broadcast", broadcast_sig: "sig" } });
  assert.equal(r.outcome, "unknown");
  assert.equal(r.reason, "not_v2");
  assert.equal(r.source, "version");
});

test("v2Outcome: an explicit v:1 offer is unknown not_v2", () => {
  assert.equal(v2Outcome({ intent: { state: "filled", v: 1, fill_txids: ["t1"] } }).reason, "not_v2");
});

test("v2Outcome: no usable intent is unknown with reason no_intent", () => {
  const r = v2Outcome({ intent: null, refunds: null });
  assert.equal(r.outcome, "unknown");
  assert.equal(r.source, "no_intent");
});

test("v2Outcome: a releaseOf-shaped result (released:true with fillTxids) reads as filled", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { released: true, state: "filled", fillTxids: ["t1"], expires_ts: 1000, qualified_attestations: 3 }, params: PAR, nowTs: 1500 });
  assert.equal(r.outcome, "released");
});

test("v2Outcome: a fractional external_final_k is rejected (never a silently lowered quorum)", () => {
  const p = { ...PAR, external_final_k: 2.5 };
  // 2.5 rejected -> default k=3; a count of 2 is not eligible, before D -> settling
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000, qualified_attestations: 2 }, params: p, nowTs: 1500 });
  assert.equal(r.outcome, "settling");
});

test("v2Outcome: balances never override the close-record evidence", () => {
  const r = v2Outcome({ offer: OFFER_A, intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 },
    refunds: { refunds: [{ offer: OFFER_A, source: "close_record" }] }, balances: { maker_delta: "+1000000" }, params: PAR, nowTs: 2805 });
  assert.equal(r.outcome, "refunded_dead_fill");
});

test("v2Outcome never throws on junk input", () => {
  for (const bad of [undefined, {}, { intent: 5 }, { refunds: "x" }, { params: [] }, { intent: { state: "filled", fill_txids: ["t1"], expires_ts: 1000 }, nowTs: "nope", params: PAR }]) {
    assert.doesNotThrow(() => v2Outcome(bad));
  }
});

test("v2MaxTxAgeS reads the value in force from params, else the documented default", () => {
  assert.equal(V2_MAX_TX_AGE_S, 1800);
  assert.equal(V2_MAX_TX_AGE_PARAM, "max_tx_age_s");
  assert.equal(v2MaxTxAgeS(null), 1800);
  assert.equal(v2MaxTxAgeS({}), 1800);
  assert.equal(v2MaxTxAgeS({ max_tx_age_s: 600 }), 600);
  assert.equal(v2MaxTxAgeS({ max_tx_age_s: "900" }), 900);
  // bad or non-positive values fall back to the default, never 0 or negative
  assert.equal(v2MaxTxAgeS({ max_tx_age_s: 0 }), 1800);
  assert.equal(v2MaxTxAgeS({ max_tx_age_s: -5 }), 1800);
  assert.equal(v2MaxTxAgeS({ max_tx_age_s: 1.5 }), 1800);
  assert.equal(v2MaxTxAgeS({ max_tx_age_s: true }), 1800);
});

test("v2ReservePauseGuard blocks a new reservation while paused, from a reply or the params flag", () => {
  assert.equal(V2_PAUSED_PARAM, "swap_v2_paused");
  assert.equal(v2ReservePauseGuard({}).ok, true);
  assert.equal(v2ReservePauseGuard({ state: {} }).ok, true);
  assert.equal(v2ReservePauseGuard({ state: { code: "v2_paused" } }).ok, false);
  assert.equal(v2ReservePauseGuard({ state: "v2_paused" }).ok, false);
  assert.equal(v2ReservePauseGuard({ params: { swap_v2_paused: true } }).ok, false);
  assert.equal(v2ReservePauseGuard({ params: { swap_v2_paused: "true" } }).ok, false);
  assert.equal(v2ReservePauseGuard({ params: { swap_v2_paused: "1" } }).ok, false);
  assert.equal(v2ReservePauseGuard({ params: { swap_v2_paused: false } }).ok, true);
  const blocked = v2ReservePauseGuard({ state: { code: "v2_paused" } });
  assert.equal(blocked.code, "v2_paused");
  assert.equal(blocked.paused, true);
});

test("v2PauseHeldDecision keeps polling a fresh held fill and re-signs a stale one while the offer is open", () => {
  // not paused: nothing to do here
  const notPaused = v2PauseHeldDecision({ state: {}, fillTs: 1000, nowTs: 2000 });
  assert.equal(notPaused.paused, false);
  assert.equal(notPaused.resign, false);
  assert.equal(notPaused.retry, false);
  // paused, fresh (within default 1800 s): keep polling, never re-sign
  const fresh = v2PauseHeldDecision({ state: { code: "v2_paused" }, fillTs: 1000, nowTs: 1500 });
  assert.equal(fresh.paused, true);
  assert.equal(fresh.ageS, 500);
  assert.equal(fresh.stale, false);
  assert.equal(fresh.retry, true);
  assert.equal(fresh.resign, false);
  // paused, stale (>= max_tx_age_s), offer still open: re-sign
  const stale = v2PauseHeldDecision({ state: { code: "v2_paused" }, fillTs: 1000, nowTs: 1000 + 1800, offerExpiresTs: 9999999999 });
  assert.equal(stale.stale, true);
  assert.equal(stale.resign, true);
  assert.equal(stale.retry, false);
  assert.equal(stale.offerOpen, true);
  // paused, stale, but the offer has closed: cannot be taken, stop (never re-sign a dead offer)
  const closed = v2PauseHeldDecision({ state: { code: "v2_paused" }, fillTs: 1000, nowTs: 5000, offerExpiresTs: 4000 });
  assert.equal(closed.stale, true);
  assert.equal(closed.offerOpen, false);
  assert.equal(closed.resign, false);
  assert.equal(closed.retry, false);
  // paused but age unknown: fail closed to keep-polling, never re-sign blind
  const unknown = v2PauseHeldDecision({ state: { code: "v2_paused" } });
  assert.equal(unknown.paused, true);
  assert.equal(unknown.ageS, null);
  assert.equal(unknown.stale, null);
  assert.equal(unknown.retry, true);
  assert.equal(unknown.resign, false);
  // operator-tuned max age is honored
  const tuned = v2PauseHeldDecision({ state: { code: "v2_paused" }, fillTs: 1000, nowTs: 1700, offerExpiresTs: 9999999999, params: { max_tx_age_s: 600 } });
  assert.equal(tuned.maxTxAgeS, 600);
  assert.equal(tuned.stale, true);
  assert.equal(tuned.resign, true);
});

test("v2PauseHeldDecision honors a params-only pause (swap_v2_paused) with no error reply", () => {
  // a stale held fill, offer open, pause reported only by the GET /api/params flag: re-sign (same as a reply-reported pause)
  const viaParams = v2PauseHeldDecision({ state: {}, fillTs: 1000, nowTs: 1000 + 1800, offerExpiresTs: 9999999999, params: { swap_v2_paused: true } });
  assert.equal(viaParams.paused, true);
  assert.equal(viaParams.stale, true);
  assert.equal(viaParams.resign, true);
  // "1" and "true" string forms also read as paused; a fresh held fill keeps polling
  const freshParams = v2PauseHeldDecision({ fillTs: 1000, nowTs: 1500, params: { swap_v2_paused: "1" } });
  assert.equal(freshParams.paused, true);
  assert.equal(freshParams.retry, true);
  assert.equal(freshParams.resign, false);
  // not paused: a falsey flag leaves the decision un-paused
  const off = v2PauseHeldDecision({ fillTs: 1000, nowTs: 1500, params: { swap_v2_paused: false } });
  assert.equal(off.paused, false);
});

test("v2PauseHeldDecision fails closed on a stale held fill when the offer open state is unknown", () => {
  // stale (age known, >= max) but no offerExpiresTs: offerOpen is unknown, so do NOT re-sign blind
  const noExpiry = v2PauseHeldDecision({ state: { code: "v2_paused" }, fillTs: 1000, nowTs: 1000 + 1800 });
  assert.equal(noExpiry.stale, true);
  assert.equal(noExpiry.offerOpen, null);
  assert.equal(noExpiry.resign, false);
  assert.equal(noExpiry.retry, false);
  // an invalid offerExpiresTs reads the same as omitted (offerOpen unknown, fail closed)
  const badExpiry = v2PauseHeldDecision({ state: { code: "v2_paused" }, fillTs: 1000, nowTs: 2800, offerExpiresTs: "soon" });
  assert.equal(badExpiry.stale, true);
  assert.equal(badExpiry.offerOpen, null);
  assert.equal(badExpiry.resign, false);
  assert.equal(badExpiry.retry, false);
});
