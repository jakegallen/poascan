// S11.5 extension item 12 (poascan #323, section 12): checkV2PaymentShape verifies a signed Solana v2 swap payment: exactly one
// System transfer of want.amount to want.to from the taker, plus AT MOST one transfer to the server fee address of at least the fee
// minimum, and nothing else. This test builds its own signed-shape bytes (no @solana/web3.js dependency) and exercises every door.
import { test } from "node:test";
import assert from "node:assert/strict";
import { checkV2PaymentShape, decodeSolanaPayment, expectedV2FeeLamports, SYSTEM_PROGRAM_ID, V2_PAYMENT_REASONS, base58Encode } from "../src/index.js";
import * as browser from "../src/index.browser.js";

// ---- a minimal Solana tx encoder, just enough to produce the shapes the check reads ----
const SYSTEM = base58Encode(new Uint8Array(32)); // 32 zero bytes is the System Program (all ones in base58 = "111...1")
function key(seed) { const b = new Uint8Array(32); b[0] = seed; b[31] = seed; return base58Encode(b); }
const b58 = (s) => { // base58 decode (mirror of the SDK's, for the encoder)
  const A = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"; let n = 0n;
  for (const c of s) n = n * 58n + BigInt(A.indexOf(c));
  const out = []; while (n > 0n) { out.unshift(Number(n % 256n)); n /= 256n; }
  for (const c of s) { if (c === "1") out.unshift(0); else break; }
  return new Uint8Array(out);
};
function shortvec(n) { const o = []; let v = n; do { let b = v & 0x7f; v >>>= 7; if (v) b |= 0x80; o.push(b); } while (v); return o; }
function u64le(n) { const o = []; let v = BigInt(n); for (let i = 0; i < 8; i++) { o.push(Number(v & 0xffn)); v >>= 8n; } return o; }
function transferData(lamports) { return [2, 0, 0, 0, ...u64le(lamports)]; }
const toB64 = (bytes) => { // pure base64 encode
  const A = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"; let s = "";
  for (let i = 0; i < bytes.length; i += 3) {
    const a = bytes[i], b = bytes[i + 1], c = bytes[i + 2];
    s += A[a >> 2] + A[((a & 3) << 4) | ((b ?? 0) >> 4)];
    s += b === undefined ? "=" : A[((b & 15) << 2) | ((c ?? 0) >> 6)];
    s += c === undefined ? "=" : A[c & 63];
  }
  return s;
};

// Build a signed-shape Solana payment from a list of transfers [{ fromKey, toKey, lamports }]. versioned=true adds a v0 prefix and a
// lookups shortvec (lookups>0 to simulate an address table). extraIx adds a non-transfer System instruction (an "extra instruction").
function buildPayment({ keys, transfers, numSignatures = 1, versioned = false, lookups = 0, extraIx = false, badProgram = false }) {
  const idx = (k) => keys.indexOf(k);
  const bytes = [];
  bytes.push(...shortvec(numSignatures));
  for (let i = 0; i < numSignatures; i++) for (let j = 0; j < 64; j++) bytes.push(0); // zero signatures (shape only)
  if (versioned) bytes.push(0x80); // v0 prefix
  bytes.push(1, 0, 1); // header: numReqSig, roSigned, roUnsigned
  bytes.push(...shortvec(keys.length));
  for (const k of keys) bytes.push(...b58(k));
  for (let j = 0; j < 32; j++) bytes.push(7); // recent blockhash
  const ixs = transfers.map((t) => ({ prog: idx(SYSTEM), accts: [idx(t.fromKey), idx(t.toKey)], data: transferData(t.lamports) }));
  if (extraIx) ixs.push({ prog: idx(SYSTEM), accts: [idx(keys[0])], data: [9, 0, 0, 0] }); // a non-Transfer System ix
  if (badProgram) ixs.push({ prog: idx(keys[1]), accts: [idx(keys[0]), idx(keys[1])], data: transferData(1) }); // program is not System
  bytes.push(...shortvec(ixs.length));
  for (const ix of ixs) { bytes.push(ix.prog, ...shortvec(ix.accts.length), ...ix.accts, ...shortvec(ix.data.length), ...ix.data); }
  if (versioned) bytes.push(...shortvec(lookups)); // address-table lookups count (+ nothing after, we only test the count)
  return toB64(new Uint8Array(bytes));
}

const TAKER = key(10), WANT_TO = key(20), FEE_TO = key(30), OTHER = key(40);
const KEYS = [TAKER, WANT_TO, FEE_TO, OTHER, SYSTEM];
const WANT = { chain: "solana", asset: "SOL", to: WANT_TO, lamports: "1000000" };
const FEE = { to: FEE_TO, lamports: "10000" }; // ceil(1000000*100/10000) = 10000

test("the constant and the fee formula are right", () => {
  assert.equal(SYSTEM_PROGRAM_ID, SYSTEM);
  assert.deepEqual(V2_PAYMENT_REASONS, ["payment_mismatch", "chain_unsupported", "hosted_out_of_scope"]);
  assert.equal(expectedV2FeeLamports("1000000"), "10000");
  assert.equal(expectedV2FeeLamports(1), "1");      // floor of 1
  assert.equal(expectedV2FeeLamports(50), "1");     // ceil(50*100/10000)=1
  assert.equal(expectedV2FeeLamports(10001), "101"); // ceil(10001*100/10000)=101
  assert.equal(expectedV2FeeLamports(-1), null);
  assert.equal(expectedV2FeeLamports(1.5), null);
});

test("passes with no fee leg (want transfer only)", () => {
  const p = buildPayment({ keys: KEYS, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, true, v.detail);
  assert.equal(v.want.lamports, "1000000");
  assert.equal(v.fee, null);
});

test("passes with a fee leg at the minimum and above it (same-tx opt-in)", () => {
  for (const feeLamports of ["10000", "15000"]) {
    const p = buildPayment({ keys: KEYS, transfers: [
      { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
      { fromKey: TAKER, toKey: FEE_TO, lamports: feeLamports },
    ] });
    // WS30 item 4: a bundled fee needs the explicit same-tx opt-in; the default refuses it (separate_tx).
    const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER, allowBundledFee: true });
    assert.equal(v.ok, true, `${feeLamports}: ${v.detail}`);
    assert.equal(v.fee.lamports, feeLamports);
    assert.equal(v.fee.to, FEE_TO);
  }
});

test("WS30 item 4: the default refuses a bundled fee, the exact single payment passes", () => {
  const bundled = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
    { fromKey: TAKER, toKey: FEE_TO, lamports: "10000" },
  ] });
  const refused = checkV2PaymentShape({ paymentB64: bundled, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(refused.ok, false);
  assert.match(refused.detail, /separate transaction/);
  const exact = buildPayment({ keys: KEYS, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  assert.equal(checkV2PaymentShape({ paymentB64: exact, want: WANT, feeLeg: FEE, taker: TAKER }).ok, true);
});

test("passes on a v0 message with zero lookups", () => {
  const p = buildPayment({ keys: KEYS, versioned: true, lookups: 0, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  const d = decodeSolanaPayment(p);
  assert.equal(d.ok, true, d.error);
  assert.equal(d.version, 0);
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER }).ok, true);
});

test("fails: fee below the minimum", () => {
  const p = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
    { fromKey: TAKER, toKey: FEE_TO, lamports: "9999" },
  ] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER, allowBundledFee: true });
  assert.equal(v.ok, false);
  assert.equal(v.reason, "payment_mismatch");
  assert.match(v.detail, /below the minimum/);
});

test("fails: fee to the wrong address", () => {
  const p = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
    { fromKey: TAKER, toKey: OTHER, lamports: "10000" },
  ] });
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER, allowBundledFee: true }).ok, false);
});

test("fails: two fee legs", () => {
  const p = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
    { fromKey: TAKER, toKey: FEE_TO, lamports: "10000" },
    { fromKey: TAKER, toKey: FEE_TO, lamports: "10000" },
  ] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.match(v.detail, /more than two transfers/);
});

test("fails: want amount off by one lamport", () => {
  const p = buildPayment({ keys: KEYS, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "999999" }] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.match(v.detail, /not 1000000/);
});

test("fails: a second transfer to want.to (second want transfer)", () => {
  const p = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
  ] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.match(v.detail, /more than one transfer pays want.to/);
});

test("fails: a non-System instruction", () => {
  const p = buildPayment({ keys: KEYS, badProgram: true, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.match(v.detail, /extra or non-System instruction/);
});

test("fails: an extra System instruction that is not a transfer", () => {
  const p = buildPayment({ keys: KEYS, extraIx: true, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER }).ok, false);
});

test("fails: a transfer from a different signer", () => {
  const p = buildPayment({ keys: KEYS, transfers: [{ fromKey: OTHER, toKey: WANT_TO, lamports: "1000000" }] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.match(v.detail, /does not come from the verified taker/);
});

test("fails: a fee leg when none was expected (no feeLeg passed)", () => {
  const p = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" },
    { fromKey: TAKER, toKey: FEE_TO, lamports: "10000" },
  ] });
  const v = checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: null, taker: TAKER, allowBundledFee: true });
  assert.equal(v.ok, false);
  assert.match(v.detail, /no fee leg was expected/);
});

test("fails: address table lookups (v0 with lookups > 0)", () => {
  const p = buildPayment({ keys: KEYS, versioned: true, lookups: 1, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  const d = decodeSolanaPayment(p);
  assert.equal(d.ok, false);
  assert.match(d.error, /lookup/);
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: WANT, feeLeg: FEE, taker: TAKER }).ok, false);
});

test("fails: an EVM input is out of scope", () => {
  const p = buildPayment({ keys: KEYS, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  const v = checkV2PaymentShape({ paymentB64: p, want: { ...WANT, chain: "base" }, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.equal(v.reason, "chain_unsupported");
});

test("fails: a hosted take input is out of scope", () => {
  const p = buildPayment({ keys: KEYS, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  const v = checkV2PaymentShape({ paymentB64: p, want: { ...WANT, custody: "hosted" }, feeLeg: FEE, taker: TAKER });
  assert.equal(v.ok, false);
  assert.equal(v.reason, "hosted_out_of_scope");
});

test("fails closed on garbage base64 and refuses a float want", () => {
  assert.equal(checkV2PaymentShape({ paymentB64: "!!!!", want: WANT, feeLeg: FEE, taker: TAKER }).ok, false);
  assert.equal(decodeSolanaPayment("").ok, false);
  const p = buildPayment({ keys: KEYS, transfers: [{ fromKey: TAKER, toKey: WANT_TO, lamports: "1000000" }] });
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: { ...WANT, lamports: 1.5 }, feeLeg: FEE, taker: TAKER }).ok, false);
});

test("funds exactness: unsafe-integer Numbers are rejected, bigint and string above MAX_SAFE stay exact", () => {
  // At 2^53 and above a Number can no longer hold the value exactly, so a Number must be refused in every lamports slot rather than
  // silently rounded. The exact value is only expressible as a decimal string or a bigint.
  const UNSAFE_NUM = 2 ** 53;              // 9007199254740992, Number.isSafeInteger === false
  const BIG = "9007199254740993";          // 2^53 + 1, exact only as a string or a bigint
  const BIG_FEE = expectedV2FeeLamports(BIG);
  assert.equal(BIG_FEE, "90071992547410"); // ceil(9007199254740993 * 100 / 10000)

  // expectedV2FeeLamports: the unsafe Number is rejected (null); the string and bigint are exact.
  assert.equal(expectedV2FeeLamports(UNSAFE_NUM), null);
  assert.equal(expectedV2FeeLamports(Number.MAX_SAFE_INTEGER + 1), null);
  assert.equal(expectedV2FeeLamports(9007199254740993n), BIG_FEE);

  const p = buildPayment({ keys: KEYS, transfers: [
    { fromKey: TAKER, toKey: WANT_TO, lamports: BIG },
    { fromKey: TAKER, toKey: FEE_TO, lamports: BIG_FEE },
  ] });

  // want.lamports as an unsafe Number is rejected (no silent rounding into a false match).
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: { ...WANT, lamports: UNSAFE_NUM }, feeLeg: { to: FEE_TO, lamports: BIG_FEE }, taker: TAKER }).ok, false);

  // want.lamports as a bigint above MAX_SAFE is exact and passes against the matching on-chain transfer (same-tx opt-in).
  const okBig = checkV2PaymentShape({ paymentB64: p, want: { ...WANT, lamports: 9007199254740993n }, feeLeg: { to: FEE_TO, lamports: BIG_FEE }, taker: TAKER, allowBundledFee: true });
  assert.equal(okBig.ok, true);
  assert.equal(okBig.want.lamports, BIG);

  // feeLeg.lamports as an unsafe Number is rejected; as a string it is accepted.
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: { ...WANT, lamports: BIG }, feeLeg: { to: FEE_TO, lamports: UNSAFE_NUM }, taker: TAKER, allowBundledFee: true }).ok, false);
  assert.equal(checkV2PaymentShape({ paymentB64: p, want: { ...WANT, lamports: BIG }, feeLeg: { to: FEE_TO, lamports: BIG_FEE }, taker: TAKER, allowBundledFee: true }).ok, true);
});

test("the browser entry exports the item 12 check too", () => {
  assert.equal(typeof browser.checkV2PaymentShape, "function");
  assert.equal(typeof browser.decodeSolanaPayment, "function");
  assert.equal(typeof browser.expectedV2FeeLamports, "function");
  assert.equal(browser.SYSTEM_PROGRAM_ID, SYSTEM_PROGRAM_ID);
});
