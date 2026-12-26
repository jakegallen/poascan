// S11.5 extension item 12 (spec jakegallen/poascan#323, section 12): a pure, fee-aware shape check for a signed Solana v2 swap
// payment, so a taker (or a relayer) can verify the bytes BEFORE handing them to minepoa. The v2 payment is a native SOL transfer of
// exactly want.amount to want.to; since Jake confirmed (Dec 17) the 1% POASwap fee may ride in the SAME Solana tx, this also allows AT
// MOST one extra System transfer to the server-reported fee address. Everything else fails closed.
//
// Noncustodial and keyless: this decodes the caller's OWN already-signed bytes to check their shape. It never signs, holds a key,
// creates a payment, verifies a signature (the node does that) or opens a socket. Browser safe: no node: imports, no node globals.
//
//   const v = checkV2PaymentShape({ paymentB64, want: { chain: "solana", asset: "SOL", to, lamports }, feeLeg, taker });
//   if (!v.ok) throw new Error(v.detail);           // v.reason is "payment_mismatch" (shape) or a scope reason
//
// Scope: Solana only. EVM (ethereum, base) is out of scope (the fee there is a separate tx after the payment). A hosted vault take is
// out of scope too (the node builds the payment and there is no fee leg). Both are refused, not silently passed.
//
// UNVERIFIED (per the spec caveat): whether minepoa actually ACCEPTS a payment tx that carries a second transfer. go.md says the
// payment pays want exactly (see payment_mismatch). Keep this check off any default path until a supervised test take confirms it.

import { base58Decode, base58Encode } from "./selfcustody.js";

/** The Solana System Program id (base58). A v2 payment is one, or at most two, System transfers and nothing else. */
export const SYSTEM_PROGRAM_ID = "11111111111111111111111111111111";
/** The System instruction index of a Transfer (little-endian u32 = 2), with an 8-byte u64 lamports after it (12 data bytes total). */
const SYSTEM_TRANSFER_IX = 2;
const SYSTEM_TRANSFER_DATA_LEN = 12;
const PUBKEY_LEN = 32;
const SIG_LEN = 64;
// The v2 payment chain is always Solana with SOL as the native asset; an EVM or non-native input is out of scope.
const EVM_CHAINS = new Set(["ethereum", "base"]);

/** The reasons checkV2PaymentShape returns. "payment_mismatch" is the single go.md door code for every shape failure (it matches the
 *  node's payment_mismatch); the scope reasons mark an input this Solana-only check does not cover. */
export const V2_PAYMENT_REASONS = Object.freeze(["payment_mismatch", "chain_unsupported", "hosted_out_of_scope"]);

// ---- pure helpers (no key, no network, no node global) ----

// A non-negative integer as a string, from a safe-integer Number, a bigint, or a decimal-free string. Floats, negatives, unsafe
// integers (> 2^53 - 1, which a Number can no longer represent exactly) and junk are rejected (null), because lamports are an exact
// u64 count and must never pass through a value a Number has silently rounded. A u64 above Number.MAX_SAFE_INTEGER must be given as a
// decimal string or a bigint.
function u64Str(v) {
  if (typeof v === "bigint") return v >= 0n ? v.toString() : null;
  if (typeof v === "number") return Number.isSafeInteger(v) && v >= 0 ? String(v) : null;
  if (typeof v === "string") return /^[0-9]+$/.test(v.trim()) ? v.trim().replace(/^0+(?=\d)/, "") : null;
  return null;
}

// base64 -> bytes, pure JS (no atob, no Buffer), fail closed to null on any bad input.
const B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
const B64_INDEX = (() => { const m = new Int16Array(128).fill(-1); for (let i = 0; i < B64_ALPHABET.length; i++) m[B64_ALPHABET.charCodeAt(i)] = i; return m; })();
function b64ToBytes(s) {
  if (typeof s !== "string" || !s) return null;
  const clean = s.replace(/\s+/g, "");
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(clean)) return null;
  const body = clean.replace(/=+$/, "");
  const out = [];
  let acc = 0, bits = 0;
  for (let i = 0; i < body.length; i++) {
    const code = body.charCodeAt(i);
    const val = code < 128 ? B64_INDEX[code] : -1;
    if (val < 0) return null;
    acc = (acc << 6) | val;
    bits += 6;
    if (bits >= 8) { bits -= 8; out.push((acc >> bits) & 0xff); }
  }
  return new Uint8Array(out);
}

// A byte cursor that fails closed: every read checks the remaining length and throws RangeError past the end.
class Cursor {
  constructor(bytes) { this.b = bytes; this.i = 0; }
  need(n) { if (n < 0 || this.i + n > this.b.length) throw new RangeError("payment bytes truncated"); }
  u8() { this.need(1); return this.b[this.i++]; }
  take(n) { this.need(n); const s = this.b.subarray(this.i, this.i + n); this.i += n; return s; }
  // shortvec (compact-u16): up to 3 bytes, 7 data bits each, little endian, with a continuation high bit.
  shortU16() {
    let val = 0, shift = 0;
    for (let k = 0; k < 3; k++) {
      const byte = this.u8();
      val |= (byte & 0x7f) << shift;
      if ((byte & 0x80) === 0) return val >>> 0;
      shift += 7;
    }
    throw new RangeError("shortvec too long");
  }
}

function leU64Str(bytes) {
  let n = 0n;
  for (let i = bytes.length - 1; i >= 0; i--) n = (n << 8n) | BigInt(bytes[i]);
  return n.toString();
}

/** The POASwap 1% fee in lamports for a want of wantLamports: ceil(wantLamports * 100 / 10000), with a floor of 1. PURE and exact
 *  (BigInt, never a float). This is the documented formula ONLY; the shape check always reads the real minimum from feeLeg.lamports
 *  and never hardcodes it. Use this to sanity-check that a server-sent feeLeg.lamports matches the formula. */
export function expectedV2FeeLamports(wantLamports) {
  const w = u64Str(wantLamports);
  if (w === null) return null;
  const n = (BigInt(w) * 100n + 9999n) / 10000n; // ceil(w * 100 / 10000)
  return (n < 1n ? 1n : n).toString();
}

/** Decode a signed Solana transaction (legacy or v0) into its System transfers, without a key or a network read. PURE.
 *  Returns { ok:true, version, numSignatures, staticKeys:[base58], lookups:<count>, transfers:[{from,to,lamports}], instructions, allSystem }
 *  where every transfer field is a base58 string (from, to) or a decimal lamports string. allSystem is false when ANY instruction is
 *  not a System transfer (an extra or non-System instruction), which the shape check treats as a mismatch. On any parse failure or a
 *  present address-table lookup (v0), returns { ok:false, error }. Never throws for a malformed input; it fails closed. */
export function decodeSolanaPayment(paymentB64) {
  const bytes = b64ToBytes(paymentB64);
  if (!bytes || bytes.length < SIG_LEN + 3) return { ok: false, error: "payment is not valid base64 or is too short" };
  try {
    const c = new Cursor(bytes);
    const numSignatures = c.shortU16();
    if (numSignatures < 1) return { ok: false, error: "no signature on the payment" };
    c.take(numSignatures * SIG_LEN);
    // Message. A v0 (versioned) message starts with a 0x80|version prefix byte; a legacy message starts with the header directly.
    let version = "legacy";
    const first = c.u8();
    if (first & 0x80) {
      const v = first & 0x7f;
      if (v !== 0) return { ok: false, error: `unsupported message version ${v}` };
      version = 0;
      c.u8(); // numRequiredSignatures (versioned header byte 1)
    }
    // first (legacy) or the byte after the version prefix (v0) is numRequiredSignatures; the next two are the readonly counts.
    c.u8(); c.u8();
    const keyCount = c.shortU16();
    if (keyCount < 1 || keyCount > 256) return { ok: false, error: "account key count out of range" };
    const staticKeys = [];
    for (let i = 0; i < keyCount; i++) staticKeys.push(base58Encode(c.take(PUBKEY_LEN)));
    c.take(PUBKEY_LEN); // recent blockhash
    const ixCount = c.shortU16();
    const transfers = [];
    let allSystem = true;
    for (let i = 0; i < ixCount; i++) {
      const programIdIndex = c.u8();
      const accLen = c.shortU16();
      const accounts = [];
      for (let a = 0; a < accLen; a++) accounts.push(c.u8());
      const dataLen = c.shortU16();
      const data = c.take(dataLen);
      if (programIdIndex >= staticKeys.length || staticKeys[programIdIndex] !== SYSTEM_PROGRAM_ID) { allSystem = false; continue; }
      // A System Transfer: 12 data bytes, u32 little-endian index == 2, then u64 lamports; accounts [from, to].
      const isTransfer = data.length === SYSTEM_TRANSFER_DATA_LEN &&
        (data[0] | (data[1] << 8) | (data[2] << 16) | (data[3] << 24)) === SYSTEM_TRANSFER_IX;
      if (!isTransfer || accounts.length < 2) { allSystem = false; continue; }
      const fromIdx = accounts[0], toIdx = accounts[1];
      if (fromIdx >= staticKeys.length || toIdx >= staticKeys.length) { allSystem = false; continue; }
      transfers.push({ from: staticKeys[fromIdx], to: staticKeys[toIdx], lamports: leU64Str(data.subarray(4, 12)) });
    }
    let lookups = 0;
    if (version === 0) {
      lookups = c.shortU16();
      // Static keys only: an address-table lookup means the payment pulls accounts from a table, which this check refuses.
      if (lookups > 0) return { ok: false, error: "address table lookups are not allowed (static keys only)" };
    }
    return { ok: true, version, numSignatures, staticKeys, lookups, transfers, instructions: ixCount, allSystem };
  } catch (e) {
    return { ok: false, error: e instanceof RangeError ? "payment bytes truncated or malformed" : "payment could not be parsed" };
  }
}

function fail(detail, reason) { return { ok: false, reason: reason || "payment_mismatch", detail, want: null, fee: null }; }

/** Fee-aware v2 Solana payment shape check (spec section 12). PURE: no key, no network, no signature verification (the node does that).
 *  Inputs:
 *    paymentB64 - the caller's OWN signed Solana payment, base64.
 *    want       - { chain:"solana", asset:"SOL", to:<base58>, lamports:<u64> } (lamports may be given as want.lamports or want.amount,
 *                 an integer count of lamports; never a float). NOTE (WS36 R16): here want.amount is LAMPORTS, which differs from
 *                 the bundled-fee reader readV2BundledFee where offer.want.amount is a SOL amount. A caller that holds a SOL want
 *                 must convert it to lamports first and pass that as want.lamports to this low-level checker.
 *    feeLeg     - the server's fee leg { to:<base58>, lamports:<u64 minimum> } or null/undefined when the server sent no fee leg. The
 *                 fee address is NEVER hardcoded; it is read from feeLeg.to, and feeLeg.lamports is the minimum accepted fee.
 *    taker      - the verified taker's paying Solana pubkey (base58). Every transfer must come from it.
 *    allowBundledFee - WS30 item 4: false by default. For Swap v2 agent.json sets separate_tx:true, so a fee transfer bundled into the
 *                 payment FAILS by default; the payment must be exactly want.lamports to want.to and nothing else. Pass true only to
 *                 accept the retired same-tx shape (at most one extra transfer to feeLeg.to of at least feeLeg.lamports).
 *  Returns { ok, reason, detail, want:{ to, lamports }, fee:{ to, lamports }|null }.
 *  Passes when: exactly one transfer of exactly want.lamports to want.to from taker, and NOTHING else (no extra or non-System
 *  instruction, no second want transfer, no lookup tables); with allowBundledFee:true, at most one transfer to feeLeg.to from taker of
 *  at least feeLeg.lamports is also allowed. */
export function checkV2PaymentShape({ paymentB64, want, feeLeg, taker, allowBundledFee = false } = {}) {
  const w = want && typeof want === "object" ? want : null;
  if (!w) return fail("want { chain, asset, to, lamports } is required");
  // Scope: Solana native SOL only.
  const chain = typeof w.chain === "string" ? w.chain.toLowerCase() : null;
  const asset = typeof w.asset === "string" ? w.asset.toUpperCase() : null;
  if (chain && EVM_CHAINS.has(chain)) return fail(`want.chain ${chain} is EVM; the v2 fee there is a separate tx, not a leg in this payment`, "chain_unsupported");
  if ((chain && chain !== "solana") || (asset && asset !== "SOL")) return fail("this check is Solana SOL only", "chain_unsupported");
  if (w.custody === "hosted") return fail("a hosted vault take has no fee leg and is built by the node; out of scope here", "hosted_out_of_scope");

  const wantTo = typeof w.to === "string" && w.to.trim() ? w.to.trim() : null;
  const wantLamports = u64Str(w.lamports !== undefined && w.lamports !== null ? w.lamports : w.amount);
  if (!wantTo) return fail("want.to (the maker's Solana address) is required");
  if (wantLamports === null) return fail("want.lamports (an integer lamports count) is required");
  const takerAddr = typeof taker === "string" && taker.trim() ? taker.trim() : null;
  if (!takerAddr) return fail("taker (the paying Solana pubkey) is required");
  // All three must be real base58 pubkeys.
  for (const [label, v] of [["want.to", wantTo], ["taker", takerAddr]]) {
    try { if (base58Decode(v).length !== PUBKEY_LEN) return fail(`${label} is not a 32-byte Solana pubkey`); }
    catch { return fail(`${label} is not valid base58`); }
  }
  let feeTo = null, feeMin = null;
  if (feeLeg !== undefined && feeLeg !== null) {
    const fl = typeof feeLeg === "object" ? feeLeg : null;
    feeTo = fl && typeof fl.to === "string" && fl.to.trim() ? fl.to.trim() : null;
    feeMin = fl ? u64Str(fl.lamports) : null;
    if (!feeTo || feeMin === null) return fail("feeLeg must be { to, lamports } with an integer lamports minimum, or null");
    try { if (base58Decode(feeTo).length !== PUBKEY_LEN) return fail("feeLeg.to is not a 32-byte Solana pubkey"); }
    catch { return fail("feeLeg.to is not valid base58"); }
  }

  const dec = decodeSolanaPayment(paymentB64);
  if (!dec.ok) return fail(dec.error);
  if (!dec.allSystem) return fail("the payment has an extra or non-System instruction; it must be only System transfers");
  const t = dec.transfers;
  if (t.length < 1) return fail("the payment carries no System transfer");
  if (t.length > 2) return fail("the payment has more than two transfers");

  // Every transfer must come from the verified taker.
  for (const x of t) if (x.from !== takerAddr) return fail("a transfer does not come from the verified taker");

  const wantLegs = t.filter((x) => x.to === wantTo);
  if (wantLegs.length !== 1) return fail(wantLegs.length === 0 ? "no transfer pays want.to" : "more than one transfer pays want.to");
  if (BigInt(wantLegs[0].lamports) !== BigInt(wantLamports)) return fail(`the want transfer pays ${wantLegs[0].lamports} lamports, not ${wantLamports}`);

  const others = t.filter((x) => x !== wantLegs[0]);
  let feeFound = null;
  if (others.length) {
    // WS30 item 4: for Swap v2 the payment is exactly want.amount to want.to. agent.json says the 1% fee is its own transaction
    // (separate_tx: true), so a bundled fee transfer FAILS by default. Opt in with allowBundledFee:true to accept the old same-tx shape.
    if (!allowBundledFee) return fail("the v2 fee must be a separate transaction (agent.json separate_tx:true); a fee transfer bundled into the payment is refused. Pass allowBundledFee:true only for the retired same-tx shape");
    if (!feeTo) return fail("the payment has a second transfer but no fee leg was expected");
    const other = others[0];
    if (other.to !== feeTo) return fail("the second transfer goes to an address that is not the fee address");
    if (BigInt(other.lamports) < BigInt(feeMin)) return fail(`the fee transfer pays ${other.lamports} lamports, below the minimum ${feeMin}`);
    feeFound = { to: other.to, lamports: other.lamports };
  }
  return { ok: true, reason: null, detail: null, want: { to: wantTo, lamports: wantLamports }, fee: feeFound };
}

// ----- WS35 Addendum 2 F2: the bundled v2 fill shape check (Round 15 atomic Solana fee) -----
/** The SPL Memo program id (base58), from the POASwap #56 contract. */
export const MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr";
export const V2_FEE_MEMO_PREFIX = "poaswap-fee:v2:";

/** Decode a signed Solana tx into its ORDERED instructions with program ids, account indexes and raw data, plus a
 *  trailing-bytes flag. PURE, fails closed to { ok:false, error }. Unlike decodeSolanaPayment this keeps every
 *  instruction (including the SPL Memo) so the bundled 3-instruction layout can be verified in order. */
export function decodeFullMessage(paymentB64) {
  const bytes = b64ToBytes(paymentB64);
  if (!bytes || bytes.length < SIG_LEN + 3) return { ok: false, error: "payment is not valid base64 or is too short" };
  try {
    const c = new Cursor(bytes);
    const numSignatures = c.shortU16();
    if (numSignatures < 1) return { ok: false, error: "no signature on the payment" };
    c.take(numSignatures * SIG_LEN);
    let version = "legacy";
    const first = c.u8();
    if (first & 0x80) {
      const v = first & 0x7f;
      if (v !== 0) return { ok: false, error: `unsupported message version ${v}` };
      version = 0;
      c.u8();
    }
    c.u8(); c.u8();
    const keyCount = c.shortU16();
    if (keyCount < 1 || keyCount > 256) return { ok: false, error: "account key count out of range" };
    const staticKeys = [];
    for (let i = 0; i < keyCount; i++) staticKeys.push(base58Encode(c.take(PUBKEY_LEN)));
    c.take(PUBKEY_LEN);
    const ixCount = c.shortU16();
    const ixs = [];
    for (let i = 0; i < ixCount; i++) {
      const pidx = c.u8();
      const accLen = c.shortU16();
      const accounts = [];
      for (let a = 0; a < accLen; a++) accounts.push(c.u8());
      const dataLen = c.shortU16();
      const data = c.take(dataLen);
      ixs.push({ programId: pidx < staticKeys.length ? staticKeys[pidx] : null, accounts, data });
    }
    let lookups = 0;
    if (version === 0) {
      lookups = c.shortU16();
      if (lookups > 0) return { ok: false, error: "address table lookups are not allowed (static keys only)" };
    }
    const trailing = c.i !== bytes.length;
    return { ok: true, version, numSignatures, staticKeys, lookups, instructions: ixs, trailing };
  } catch (e) {
    return { ok: false, error: e instanceof RangeError ? "payment bytes truncated or malformed" : "payment could not be parsed" };
  }
}

function systemTransferOf(ix, staticKeys) {
  if (!ix || ix.programId !== SYSTEM_PROGRAM_ID) return null;
  const d = ix.data || new Uint8Array(0);
  if (d.length !== SYSTEM_TRANSFER_DATA_LEN || (d[0] | (d[1] << 8) | (d[2] << 16) | (d[3] << 24)) !== SYSTEM_TRANSFER_IX) return null;
  const acc = ix.accounts || [];
  if (acc.length < 2 || acc[0] >= staticKeys.length || acc[1] >= staticKeys.length) return null;
  return { from: staticKeys[acc[0]], to: staticKeys[acc[1]], lamports: leU64Str(d.subarray(4, 12)) };
}

function utf8Decode(bytes) {
  try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); } catch { return null; }
}

/** WS35 Addendum 2 F2: verify the bytes of a Round 15 bundled v2 fill BEFORE handing them to the node. PURE: no key, no
 *  network, no signature verification. Accepts ONLY the exact layout: a legacy tx, exactly one signature from taker,
 *  static keys only (no address-table lookups), no trailing bytes, and exactly 3 instructions in order: (1) a System
 *  transfer taker -> want.to of exactly the want lamports; (2) a System transfer taker -> feeLeg.to of exactly
 *  feeLeg.lamports; (3) an SPL Memo with the exact text poaswap-fee:v2:<offer>. A fee-only tx (memo plus the vault
 *  transfer, no valid want transfer) fails. Anything else fails closed. Returns the same verdict shape as
 *  checkV2PaymentShape ({ ok, reason, detail, want, fee }). */
export function checkV2BundledFeeShape({ paymentB64, want, feeLeg, taker, offer } = {}) {
  const w = want && typeof want === "object" ? want : null;
  if (!w) return fail("want { to, lamports } is required");
  const wantTo = typeof w.to === "string" && w.to.trim() ? w.to.trim() : null;
  const wantLamports = u64Str(w.lamports !== undefined && w.lamports !== null ? w.lamports : w.amount);
  if (!wantTo) return fail("want.to (the maker's Solana address) is required");
  if (wantLamports === null) return fail("want.lamports (an integer lamports count) is required");
  const fl = feeLeg && typeof feeLeg === "object" ? feeLeg : null;
  const feeTo = fl && typeof fl.to === "string" && fl.to.trim() ? fl.to.trim() : null;
  const feeLamports = fl ? u64Str(fl.lamports) : null;
  if (!feeTo || feeLamports === null) return fail("feeLeg must be { to, lamports } with an integer lamports count");
  const takerAddr = typeof taker === "string" && taker.trim() ? taker.trim() : null;
  if (!takerAddr) return fail("taker (the paying Solana pubkey) is required");
  const off = typeof offer === "string" && offer.trim() ? offer.trim() : null;
  if (!off) return fail("offer (the 64 hex offer id) is required");
  for (const [label, v] of [["want.to", wantTo], ["feeLeg.to", feeTo], ["taker", takerAddr]]) {
    try { if (base58Decode(v).length !== PUBKEY_LEN) return fail(`${label} is not a 32-byte Solana pubkey`); }
    catch { return fail(`${label} is not valid base58`); }
  }
  const dec = decodeFullMessage(paymentB64);
  if (!dec.ok) return fail(dec.error);
  if (dec.version !== "legacy") return fail("a bundled fill must be a legacy transaction");
  if (dec.numSignatures !== 1) return fail("a bundled fill must carry exactly one signature");
  if (dec.trailing) return fail("the payment has trailing bytes after the message");
  const keys = dec.staticKeys;
  if (!keys.length || keys[0] !== takerAddr) return fail("the single signer is not the verified taker");
  const ixs = dec.instructions;
  if (ixs.length !== 3) return fail("a bundled fill must have exactly 3 instructions");
  const t0 = systemTransferOf(ixs[0], keys);
  if (!t0 || t0.from !== takerAddr || t0.to !== wantTo) return fail("instruction 1 must be a System transfer from the taker to want.to");
  if (BigInt(t0.lamports) !== BigInt(wantLamports)) return fail(`instruction 1 pays ${t0.lamports} lamports, not the want ${wantLamports}`);
  const t1 = systemTransferOf(ixs[1], keys);
  if (!t1 || t1.from !== takerAddr || t1.to !== feeTo) return fail("instruction 2 must be a System transfer from the taker to feeLeg.to");
  if (BigInt(t1.lamports) !== BigInt(feeLamports)) return fail(`instruction 2 pays ${t1.lamports} lamports, not the fee ${feeLamports}`);
  if (ixs[2].programId !== MEMO_PROGRAM_ID) return fail("instruction 3 must be the SPL Memo program");
  const memo = utf8Decode(ixs[2].data || new Uint8Array(0));
  if (memo === null) return fail("the memo is not valid UTF-8");
  if (memo !== V2_FEE_MEMO_PREFIX + off) return fail(`the memo must be exactly ${V2_FEE_MEMO_PREFIX}${off}`);
  return { ok: true, reason: null, detail: null, want: { to: wantTo, lamports: wantLamports }, fee: { to: feeTo, lamports: feeLamports } };
}
