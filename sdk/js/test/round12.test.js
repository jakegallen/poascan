// WS33 (SDK 0.10.1): item 1 spendable precedence, item 2 v2 builders, and the version bump. Offline and hermetic: no
// network, nothing signed, sent or submitted. The cross-language parity vectors live in sdk/parity/ (spendable_pick).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { VERSION, sdkUserAgent, spendableFromRow, spendablePoa, preflight, buildUnsignedTx, buildSelfCustodyFill,
  poaCanonical, SwapValidationError, SwapV2UnsupportedError } from "../src/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const ADDR = "poa1" + "1".repeat(30);

// ---------- test 17: versions are 0.10.1 ----------
test("WS33 17: VERSION and package.json are 0.10.1, default UA carries poascan-sdk/0.10.2", () => {
  assert.equal(VERSION, "0.10.2");
  assert.equal(JSON.parse(readFileSync(join(HERE, "..", "package.json"), "utf8")).version, "0.10.2");
  assert.equal(sdkUserAgent("myapp/1.0"), "myapp/1.0 poascan-sdk/0.10.2");
});

// ---------- test 12: spendable precedence ----------
test("WS33 12: spendable precedence picks the first usable value in order", () => {
  assert.equal(spendableFromRow(ADDR, { spendable_est: 0, spendable: 8155.47 }).spendable, 8155.47);
  const s = spendableFromRow(ADDR, { spendable_est: 0, spendable: 8155.47 });
  assert.equal(s.spendableSource, "spendable"); assert.equal(s.poa, 8155.47);
  assert.equal(spendableFromRow(ADDR, { spendable_est: null, spendable: 5 }).spendable, 5);
  assert.equal(spendableFromRow(ADDR, { account: { spendable: 7 } }).spendable, 7);
  assert.equal(spendableFromRow(ADDR, { account: { spendable: 7 } }).spendableSource, "account.spendable");
  // account.stale skips account.spendable, falls to spendable_est
  const sk = spendableFromRow(ADDR, { account: { spendable: 7, stale: true }, spendable_est: 9 });
  assert.equal(sk.spendable, 9); assert.equal(sk.spendableSource, "spendable_est");
  // a light copy with spendable_est null -> null with a warning
  const ln = spendableFromRow(ADDR, { served: "light", spendable_est: null, stale: true });
  assert.equal(ln.spendable, null); assert.equal(ln.poa, null); assert.ok(ln.warning);
  // a light copy with a 0 -> 0 but stale true (never a confirmed real 0)
  const lz = spendableFromRow(ADDR, { served: "light", spendable_est: 0, stale: true });
  assert.equal(lz.spendable, 0); assert.equal(lz.stale, true);
  // a numeric string with commas is usable
  assert.equal(spendableFromRow(ADDR, { spendable: "8,155.47" }).spendable, 8155.47);
  // booleans and empty strings are not usable
  assert.equal(spendableFromRow(ADDR, { spendable: true, spendable_est: 3 }).spendable, 3);
});

test("WS33 12: spendablePoa reads the row through a scan and applies the precedence", async () => {
  const scan = { getAddress: async () => ({ spendable_est: 0, spendable: 8155.47 }) };
  const r = await spendablePoa(null, ADDR, { scan });
  assert.equal(r.spendable, 8155.47); assert.equal(r.spendableSource, "spendable");
});

// ---------- test 13: preflight uses the corrected spendable ----------
test("WS33 13: preflight with spendable_est 0 and spendable 8155.47 and size 20 passes the spendable check", async () => {
  const client = { swapsStatus: async () => ({ available: true }), getAddress: async () => ({ spendable_est: 0, spendable: 8155.47 }) };
  const pf = await preflight(client, { address: ADDR, size: 20, side: "sell" });
  const bal = pf.checks.find((c) => c.name === "poa_balance");
  assert.ok(bal && bal.ok === true, "poa_balance check should pass");
});

// ---------- test 14: v2 swap-offer build ----------
const OFFER_ARGS = { from: ADDR, nonce: 1, cid: "poa-mainnet-1", chainsCheck: false, expiresTs: Math.floor(Date.now() / 1000) + 3600, memo: "" };
test("WS33 14: v2 swap-offer builds nested, attested, v: 2; flat plan body is normalized; refusals are typed", async () => {
  const nested = await buildUnsignedTx(null, { type: "swap-offer", amount: "5", want: { chain: "solana", asset: "SOL", amount: "0.01", to: "So11111111111111111111111111111111111111112" }, v: 2, ...OFFER_ARGS });
  assert.equal(nested.ok, true); assert.equal(nested.version, 2); assert.equal(nested.unsigned.v, 2); assert.equal(nested.unsigned.release, "attested");
  assert.deepEqual(nested.unsigned.want, { chain: "solana", asset: "SOL", amount: "0.01", to: "So11111111111111111111111111111111111111112" });
  // a flat plan body (chain/asset/want_amount/to) normalizes to the same nested want
  const flat = await buildUnsignedTx(null, { type: "swap-offer", amount: "5", chain: "solana", asset: "SOL", want_amount: "0.01", to: "So11111111111111111111111111111111111111112", v: 2, ...OFFER_ARGS });
  assert.equal(flat.unsigned.want.amount, "0.01"); assert.equal(flat.unsigned.want.chain, "solana");
  // refusals
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-offer", amount: "5", want: { chain: "solana", asset: "SOL", amount: "0.01", to: "x" }, release: "receipt", v: 2, ...OFFER_ARGS }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_bad_request");
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-offer", amount: "5", want: { chain: "solana", asset: "USDC", amount: "1", to: "So11111111111111111111111111111111111111112" }, v: 2, ...OFFER_ARGS }),
    (e) => e instanceof SwapValidationError);   // token want refused (v2_non_native_want)
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-offer", amount: "5", want: { chain: "solana", asset: "SOL", amount: "0.0005", to: "So11111111111111111111111111111111111111112" }, v: 2, ...OFFER_ARGS }),
    (e) => e instanceof SwapValidationError);   // want below the v2 minimum (v2_want_below_min)
});

// ---------- test 15: v2 swap-fill build ----------
test("WS33 15: v2 swap-fill builds { type, offer, v: 2, proof }, submit points at the intent path, refusals typed, proof.raw not echoed", async () => {
  const built = await buildUnsignedTx(null, { type: "swap-fill", from: ADDR, nonce: 1, cid: "poa-mainnet-1", offer: "a".repeat(64), v: 2, proof: { chain: "solana", ref: "5".repeat(80), raw: "QUJD" } });
  assert.equal(built.version, 2);
  assert.deepEqual(built.submit, { method: "POST", path: "/api/swap-v2-intent", bodyKey: "fill" });
  assert.deepEqual(built.unsigned.proof, { chain: "solana", ref: "5".repeat(80), raw: "QUJD" });
  assert.ok(!built.unsigned.proof.recv_sig, "no recv_sig on a v2 fill");
  assert.ok(!built.note.includes("QUJD"), "proof.raw must not be echoed in the note");
  // buildSelfCustodyFill v2 path (raw, no recv_sig) builds the same
  const b2 = await buildSelfCustodyFill(null, { from: ADDR, offer: "a".repeat(64), nonce: 1, cid: "poa-mainnet-1", v: 2, chain: "ethereum", ref: "0x" + "b".repeat(64), raw: "QUJDRA==" });
  assert.equal(b2.ok, true); assert.equal(b2.submit.path, "/api/swap-v2-intent"); assert.equal(b2.unsigned.proof.chain, "ethereum");
  // refusals: uppercase EVM ref, over-long raw, recv_sig
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-fill", from: ADDR, nonce: 1, cid: "poa-mainnet-1", offer: "a".repeat(64), v: 2, proof: { chain: "ethereum", ref: "0X" + "a".repeat(64), raw: "QUJD" } }),
    (e) => e instanceof SwapValidationError);
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-fill", from: ADDR, nonce: 1, cid: "poa-mainnet-1", offer: "a".repeat(64), v: 2, proof: { chain: "solana", ref: "5".repeat(80), raw: "A".repeat(8193) } }),
    (e) => e instanceof SwapValidationError);
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-fill", from: ADDR, nonce: 1, cid: "poa-mainnet-1", offer: "a".repeat(64), v: 2, chain: "solana", ref: "5".repeat(80), raw: "QUJD", recvSig: "x" }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_bad_request");
});

// ---------- test 16: v1 byte-identical, v: 3 unknown ----------
test("WS33 16: v1 builds carry no v2 fields; v: 3 is v2_unknown_version", async () => {
  const v1offer = await buildUnsignedTx(null, { type: "swap-offer", amount: "5", want: { chain: "solana", asset: "SOL", amount: "0.01", to: "So11111111111111111111111111111111111111112" }, ...OFFER_ARGS });
  assert.ok(!("v" in v1offer.unsigned) && !("release" in v1offer.unsigned) && v1offer.version === undefined);
  assert.ok(!poaCanonical(v1offer.unsigned).includes('"v":2'));
  const v1fill = await buildUnsignedTx(null, { type: "swap-fill", from: ADDR, nonce: 1, cid: "poa-mainnet-1", offer: "a".repeat(64), chain: "solana", ref: "r".repeat(40), recvSig: "11111111" });
  assert.ok(!("v" in v1fill.unsigned) && v1fill.unsigned.proof.recv_sig === "11111111");
  const cancel = await buildUnsignedTx(null, { type: "swap-cancel", from: ADDR, nonce: 1, cid: "poa-mainnet-1", offer: "a".repeat(64) });
  assert.deepEqual(Object.keys(cancel.unsigned).sort(), ["cid", "from", "nonce", "offer", "parents", "ts", "type"]);
  await assert.rejects(() => buildUnsignedTx(null, { type: "swap-offer", amount: "5", want: { chain: "solana", asset: "SOL", amount: "0.01", to: "So11111111111111111111111111111111111111112" }, v: 3, ...OFFER_ARGS }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_unknown_version");
});

// ---------- WS33 item 6: buildSelfCustodyFill refuses any v other than 2 ----------
test("WS33 item 6: buildSelfCustodyFill with v: 3 is v2_unknown_version (recvSig and raw)", async () => {
  // v: 3 with recvSig and no raw: before the fix this fell through to a v1 recv_sig fill
  await assert.rejects(() => buildSelfCustodyFill(null, { from: ADDR, offer: "a".repeat(64), nonce: 1, cid: "poa-mainnet-1", v: 3, chain: "solana", ref: "r".repeat(40), recvSig: "11111111" }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_unknown_version");
  // v: 3 with raw: before the fix this was silently rebuilt as a v2 fill
  await assert.rejects(() => buildSelfCustodyFill(null, { from: ADDR, offer: "a".repeat(64), nonce: 1, cid: "poa-mainnet-1", v: 3, chain: "ethereum", ref: "0x" + "b".repeat(64), raw: "QUJDRA==" }),
    (e) => e instanceof SwapV2UnsupportedError && e.reason === "v2_unknown_version");
});
