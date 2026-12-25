// S9 part 1: the swap guards fail closed on a bad ask, a bad TTL and every swap v2 flow. Offline and hermetic: the pure
// validators touch nothing, and the builder cases pass nonce and cid in and use a minepoa stub whose read() throws, so a test that
// reaches the network fails. Nothing is signed, sent or submitted. Regression matrix for the S9 part 1 tester report.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  SWAP_LIMITS, SWAP_V2_FIELDS, validateSwapAsk, validateSwapTtl, validateSwapOffer, isSwapV2Offer,
  SWAP_V2_MIN_WANT, swapV2MinWant, checkSwapV2MinWant, SWAP_V2_MIN_GIVE, swapV2MinGive, checkSwapV2MinGive, swapV2CancelAfter, checkSwapV2CancelGrace,
  SwapValidationError, SwapV2UnsupportedError, isSwapV2Unsupported, PoascanError,
  buildUnsignedTx, buildSelfCustodyFill,
} from "../src/index.js";

const V = JSON.parse(readFileSync(new URL("./fixtures/selfcustody_vectors.json", import.meta.url), "utf8"));

// A minepoa stub that throws on any read: proves the guards run offline, before any network call.
const noNet = { read: () => { throw new Error("network must not be touched in a guard test"); }, account: () => { throw new Error("no net"); } };
const codes = (r) => r.issues.map((i) => i.code);
const askOk = (asset, amount) => validateSwapAsk({ chain: "solana", asset, amount });

test("SWAP_LIMITS is frozen with the shared floor and ceiling", () => {
  assert.equal(SWAP_LIMITS.ttlMin, 61);
  assert.equal(SWAP_LIMITS.ttlMax, 2592000);
  assert.equal(SWAP_LIMITS.decimals.SOL, 9);
  assert.equal(SWAP_LIMITS.decimals.ETH, 18);
  assert.throws(() => { SWAP_LIMITS.ttlMin = 1; });
  assert.ok(SWAP_V2_FIELDS.includes("v") && SWAP_V2_FIELDS.includes("raw") && SWAP_V2_FIELDS.includes("proof"));
});

test("validateSwapAsk accepts a plain decimal and keeps the exact signed string", () => {
  const r = askOk("SOL", "0.010000000");
  assert.equal(r.ok, true);
  assert.equal(r.canonical, "0.010000000"); // trailing zeros kept: the string is signed content
  assert.equal(r.units, 10000000n);
  assert.equal(r.decimals, 9);
  assert.equal(askOk("SOL", "0.000000001").ok, true); // one lamport
  assert.equal(askOk("SOL", "0.0000000001").ok, false); // sub-lamport
});

test("validateSwapAsk rejects zero, sign, exponent, hex, whitespace, underscores, dangling dots and non-ASCII", () => {
  for (const bad of ["0", "0.0", "0.000000000", "-1", "+1", ".5", "1.", "1e-3", "1E3", "0x10", " 1", "1_0", "١", "", "abc"]) {
    const r = askOk("SOL", bad);
    assert.equal(r.ok, false, `ask ${JSON.stringify(bad)} should be refused`);
  }
  assert.equal(askOk("SOL", null).ok, false);
  assert.equal(askOk("SOL", undefined).ok, false);
});

test("validateSwapAsk: numbers only when their plain form fits; bool, NaN, Infinity and float noise refuse", () => {
  assert.equal(validateSwapAsk({ asset: "SOL", amount: 0.5 }).ok, true);
  const noise = validateSwapAsk({ asset: "SOL", amount: 0.1 + 0.2 });
  assert.equal(noise.ok, false);
  assert.ok(codes(noise).includes("bad_ask_number"));
  assert.equal(validateSwapAsk({ asset: "SOL", amount: 1e-7 }).ok, false);
  assert.equal(validateSwapAsk({ asset: "SOL", amount: 1e21 }).ok, false);
  assert.equal(validateSwapAsk({ asset: "SOL", amount: NaN }).ok, false);
  assert.equal(validateSwapAsk({ asset: "SOL", amount: Infinity }).ok, false);
  assert.equal(validateSwapAsk({ asset: "SOL", amount: true }).ok, false);
  assert.equal(validateSwapAsk({ asset: "SOL", amount: 2n }).ok, true); // BigInt whole base units
});

test("validateSwapAsk upper bounds: SDK max, and the 2^64 lamport ceiling is SOL only", () => {
  assert.equal(askOk("SOL", "1000000000").ok, true); // exactly the SDK whole-asset cap
  assert.ok(codes(askOk("SOL", "1000000001")).includes("ask_over_max"));
  // the 2^64 ceiling is lamports, so it is SOL only: a SOL ask at 2^64 lamports reports ask_over_u64
  assert.ok(codes(askOk("SOL", "18446744073.709551616")).includes("ask_over_u64")); // 2^64 lamports exactly
  // ETH has 18 decimals, so base units cross 2^64 at ~18.44 ETH, but that is NOT a u64 error: ETH is bounded by maxAsk alone
  assert.equal(askOk("ETH", "18").ok, true);
  assert.equal(askOk("ETH", "19").ok, true); // was wrongly refused as ask_over_u64 before S9 part 1
  assert.equal(askOk("ETH", "100.5").ok, true);
  assert.ok(!codes(askOk("ETH", "19")).includes("ask_over_u64"));
  // 19 decimals on an 18-decimal asset is refused by the format rule
  assert.equal(askOk("ETH", "0.0000000000000000001").ok, false);
});

test("validateSwapAsk maxAsk override parses with the asset's decimal rules, not whole-unit truncation", () => {
  // a fractional cap of 0.5 ETH must not truncate to 0 and reject every ask
  assert.equal(validateSwapAsk({ asset: "ETH", amount: "0.4", maxAsk: "0.5" }).ok, true);
  assert.ok(codes(validateSwapAsk({ asset: "ETH", amount: "0.6", maxAsk: "0.5" })).includes("ask_over_max"));
  assert.equal(validateSwapAsk({ asset: "ETH", amount: "0.5", maxAsk: 0.5 }).ok, true); // number cap too
});

test("validateSwapAsk warns on an unknown asset but still validates its precision", () => {
  const r = validateSwapAsk({ asset: "FOO", amount: "1.5" });
  assert.equal(r.ok, true);
  assert.ok(codes(r).includes("unknown_asset_precision"));
  assert.equal(r.decimals, 18);
});

test("validateSwapTtl holds the [61, 2592000] window and rejects non-integers", () => {
  assert.equal(validateSwapTtl(60).ok, false);
  assert.equal(validateSwapTtl(61).ok, true);
  assert.equal(validateSwapTtl(2592000).ok, true);
  assert.equal(validateSwapTtl(2592001).ok, false);
  assert.equal(validateSwapTtl(61.5).ok, false);
  assert.equal(validateSwapTtl("61").ok, false);
  assert.equal(validateSwapTtl(null).ok, false);
});

test("validateSwapOffer rejects a past expiry, an equal expiry and a millisecond expiry", () => {
  const base = { amount: "1000.000000", want: { chain: "solana", asset: "SOL", amount: "0.01" } };
  assert.equal(validateSwapOffer({ ...base, ts: 1796500000, expiresTs: 1796600000 }).ok, true);
  assert.equal(validateSwapOffer({ ...base, ts: 1796500000, expiresTs: 1796500000 }).ok, false); // equal
  assert.equal(validateSwapOffer({ ...base, ts: 1796500000, expiresTs: 1796400000 }).ok, false); // past
  assert.ok(codes(validateSwapOffer({ ...base, ts: 1796500000, expiresTs: 1796500000000 })).includes("bad_expiry_ms"));
  assert.ok(codes(validateSwapOffer({ ...base, ts: 0, expiresTs: 100, amount: "0" })).includes("poa_amount_not_positive"));
});

test("isSwapV2Offer detects v, release and nested offers; a v1 row is false", () => {
  assert.equal(isSwapV2Offer({ v: 2 }), true);
  assert.equal(isSwapV2Offer({ v: "2" }), true);
  assert.equal(isSwapV2Offer({ release: "attested" }), true);
  assert.equal(isSwapV2Offer({ offer: { v: 2 } }), true);
  assert.equal(isSwapV2Offer({ v: 1 }), false);
  assert.equal(isSwapV2Offer({ release: "immediate" }), false);
  assert.equal(isSwapV2Offer(null), false);
});

test("buildUnsignedTx builds a swap v2 offer, refuses malformed v2 and a bad ask, offline", async () => {
  const o = V.offer.body, args = { from: V.maker, nonce: 1, cid: "poa-mainnet-1", chainsCheck: false, want: o.want, expiresTs: o.expires_ts, memo: "", ts: o.ts };
  // a v1 offer still builds, byte-identical
  const good = await buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args });
  assert.equal(good.ok, true);
  // 0.10.1 (WS33 item 2): a v2 offer (v: 2, native want) now BUILDS, nested and attested
  const v2 = await buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args, v: 2 });
  assert.equal(v2.ok, true); assert.equal(v2.version, 2); assert.equal(v2.release, "attested");
  assert.equal(v2.unsigned.v, 2); assert.equal(v2.unsigned.release, "attested");
  // release without v: 2 is the node's v2_release_without_v
  await assert.rejects(() => buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args, release: "attested" }),
    (e) => isSwapV2Unsupported(e) && e instanceof SwapV2UnsupportedError && e.reason === "v2_release_without_v");
  // raw/proof are not valid on a swap-offer: v2_bad_request, no silent drop
  for (const extra of [{ raw: "AA==" }, { proof: { chain: "solana", ref: "x" } }]) {
    await assert.rejects(() => buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args, ...extra }),
      (e) => isSwapV2Unsupported(e) && e instanceof SwapV2UnsupportedError && e.reason === "v2_bad_request");
  }
  // an explicit non-2 version is the node's v2_unknown_version
  await assert.rejects(() => buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args, v: 3 }), (e) => e.reason === "v2_unknown_version");
  // a zero ask throws a typed validation error
  await assert.rejects(() => buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args, want: { ...o.want, amount: "0" } }),
    (e) => e instanceof SwapValidationError && e.code === "swap_validation");
  // a sub-lamport ask (the 0.9.0 exponent/sub-lamport hole) throws
  await assert.rejects(() => buildUnsignedTx(noNet, { type: "swap-offer", amount: o.amount, ...args, want: { ...o.want, amount: "1e-3" } }),
    (e) => e instanceof SwapValidationError);
});

test("buildSelfCustodyFill builds a v2 fill from raw and refuses recv_sig on v2, offline", async () => {
  const offer = V.receipt.offerId ?? "a".repeat(64);
  const net = { from: V.maker, offer, nonce: 1, cid: "poa-mainnet-1", chain: "solana", ref: "5".repeat(80), raw: "QUJD" };
  // 0.10.1 (WS33 item 2): a v2 fill (v: 2, raw, no recv_sig) now BUILDS, pointed at the intent path
  const built = await buildSelfCustodyFill(noNet, { ...net, v: 2 });
  assert.equal(built.ok, true); assert.equal(built.version, 2); assert.equal(built.submit.path, "/api/swap-v2-intent");
  assert.equal(built.unsigned.proof.chain, "solana");
  // recv_sig is not used on a v2 fill: refused, never silently dropped
  await assert.rejects(() => buildSelfCustodyFill(noNet, { ...net, v: 2, recvSig: "11111111" }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_bad_request");
  // a v2 offerRow with a v1-style recv_sig call is refused (funds guard)
  await assert.rejects(() => buildSelfCustodyFill(noNet, { ...net, recvSig: "11111111", offerRow: { v: 2, release: "attested" } }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_bad_request");
});

test("SwapValidationError is a TypeError and SwapV2UnsupportedError is a PoascanError, so old catch blocks still catch", () => {
  assert.ok(new SwapValidationError("x") instanceof TypeError);
  assert.ok(new SwapV2UnsupportedError() instanceof PoascanError);
  assert.equal(isSwapV2Unsupported(new SwapV2UnsupportedError()), true);
  assert.equal(isSwapV2Unsupported({ code: "swap_v2_unsupported" }), true);
  assert.equal(isSwapV2Unsupported(new Error("nope")), false);
});

// S11.5 item 5: v2 want minimum and cancel grace (pure, offline).
test("SWAP_V2_MIN_WANT is frozen with the per (asset, chain) minimums", () => {
  assert.equal(SWAP_V2_MIN_WANT.SOL.solana, "0.001");
  assert.equal(SWAP_V2_MIN_WANT.ETH.ethereum, "0.0001");
  assert.equal(SWAP_V2_MIN_WANT.ETH.base, "0.00001");
  assert.throws(() => { SWAP_V2_MIN_WANT.SOL = {}; });
});

test("swapV2MinWant resolves the pair or null, case-insensitive on chain and asset", () => {
  assert.equal(swapV2MinWant("SOL", "solana"), "0.001");
  assert.equal(swapV2MinWant("eth", "BASE"), "0.00001");
  assert.equal(swapV2MinWant("ETH", "ethereum"), "0.0001");
  assert.equal(swapV2MinWant("USDC", "solana"), null);   // no v2 minimum for USDC
  assert.equal(swapV2MinWant("ETH", "polygon"), null);   // chain not published
  assert.equal(swapV2MinWant(undefined, undefined), null);
});

test("checkSwapV2MinWant refuses below-min, an unsupported asset and an unparsable want; accepts at or above", () => {
  // at the minimum and above: ok
  assert.equal(checkSwapV2MinWant({ asset: "SOL", chain: "solana", want: "0.001" }).ok, true);
  assert.equal(checkSwapV2MinWant({ asset: "SOL", chain: "solana", want: "1" }).ok, true);
  assert.equal(checkSwapV2MinWant({ asset: "ETH", chain: "base", want: 0.0001 }).ok, true);
  // below the minimum: refused, carries min_want, asset, chain
  const low = checkSwapV2MinWant({ asset: "SOL", chain: "solana", want: "0.0009" });
  assert.equal(low.ok, false);
  assert.equal(low.issues[0].code, "v2_want_below_min");
  assert.equal(low.issues[0].min_want, "0.001");
  assert.equal(low.issues[0].chain, "solana");
  assert.equal(low.minWant, "0.001");
  // USDC default / unset asset: refused with v2_asset_required
  assert.equal(checkSwapV2MinWant({ asset: "USDC", chain: "solana", want: "5" }).issues[0].code, "v2_asset_required");
  assert.equal(checkSwapV2MinWant({ chain: "solana", want: "5" }).issues[0].code, "v2_asset_required");
  // the asset gate runs first: a node-published minWant cannot smuggle a want into an unaccepted asset (USDC)
  const smuggle = checkSwapV2MinWant({ asset: "USDC", chain: "solana", want: "5", minWant: "1" });
  assert.equal(smuggle.ok, false);
  assert.equal(smuggle.issues[0].code, "v2_asset_required");
  assert.equal(smuggle.minWant, null);
  // unparsable want: fail closed
  assert.equal(checkSwapV2MinWant({ asset: "SOL", chain: "solana", want: "0x10" }).issues[0].code, "v2_want_unparsable");
  assert.equal(checkSwapV2MinWant({ asset: "SOL", chain: "solana", want: 1e-12 }).issues[0].code, "v2_want_unparsable"); // exponent string
  // a node-published min_want overrides the constant
  const over = checkSwapV2MinWant({ asset: "SOL", chain: "solana", want: "0.01", minWant: "0.02" });
  assert.equal(over.ok, false);
  assert.equal(over.issues[0].min_want, "0.02");
});

test("checkSwapV2MinGive refuses a new offer below the 1 POA minimum, skips existing offers, fails closed on an unparsable give", () => {
  assert.equal(SWAP_V2_MIN_GIVE, "1");
  assert.equal(swapV2MinGive(), "1");
  // at and above the minimum: ok
  assert.equal(checkSwapV2MinGive({ give: "1" }).ok, true);
  assert.equal(checkSwapV2MinGive({ give: "5" }).ok, true);
  assert.equal(checkSwapV2MinGive({ give: 1 }).ok, true);
  // below the minimum: refused, carries min_give
  const low = checkSwapV2MinGive({ give: "0.5" });
  assert.equal(low.ok, false);
  assert.equal(low.issues[0].code, "v2_give_below_min");
  assert.equal(low.issues[0].min_give, "1");
  assert.equal(low.minGive, "1");
  // existing offers are not re-checked: skipped even below the minimum
  assert.equal(checkSwapV2MinGive({ give: "0.1", existing: true }).ok, true);
  // unparsable give: fail closed (no network, pure)
  assert.equal(checkSwapV2MinGive({ give: "0x10" }).issues[0].code, "v2_give_unparsable");
  assert.equal(checkSwapV2MinGive({ give: 1e-12 }).issues[0].code, "v2_give_unparsable"); // exponent string
  assert.equal(checkSwapV2MinGive({ give: "1.0000001" }).issues[0].code, "v2_give_unparsable"); // more than 6 POA decimals
  // a node-published min_give overrides the default
  const over = checkSwapV2MinGive({ give: "1.5", minGive: "2" });
  assert.equal(over.ok, false);
  assert.equal(over.issues[0].min_give, "2");
});

test("swapV2CancelAfter and checkSwapV2CancelGrace block a cancel inside the grace, fail closed on unknowns", () => {
  assert.equal(swapV2CancelAfter(1000, 3600), 4600);
  assert.equal(swapV2CancelAfter(1000, -1), null);
  assert.equal(swapV2CancelAfter(1.5, 3600), null);
  // before the grace end: blocked, carries cancel_after_ts
  const inGrace = checkSwapV2CancelGrace({ expiresTs: 1000, settleGraceS: 3600, now: 4599 });
  assert.equal(inGrace.ok, false);
  assert.equal(inGrace.issues[0].code, "v2_cancel_in_grace");
  assert.equal(inGrace.issues[0].cancel_after_ts, 4600);
  assert.equal(inGrace.cancelAfterTs, 4600);
  // at or after: allowed
  assert.equal(checkSwapV2CancelGrace({ expiresTs: 1000, settleGraceS: 3600, now: 4600 }).ok, true);
  // uncomputable grace or now: fail closed
  assert.equal(checkSwapV2CancelGrace({ expiresTs: 1000, settleGraceS: null, now: 9999 }).issues[0].code, "v2_cancel_grace_unknown");
  assert.equal(checkSwapV2CancelGrace({ expiresTs: 1000, settleGraceS: 3600, now: null }).issues[0].code, "v2_cancel_grace_unknown");
});
