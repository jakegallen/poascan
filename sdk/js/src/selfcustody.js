// 0.7.0: additive self-custody option for the coordinated swap flow (minepoa self-custody path, Dec 4 2026).
// The SDK builds canonical UNSIGNED payloads (PoA ledger txs and the maker release receipt message), hands the exact bytes to a
// CALLER-SUPPLIED signer hook, attaches the returned signature and submits only when the caller says so and approve() allows it.
// The SDK never receives, stores or logs a private key: a signer object that carries key material is refused.
// The hosted bearer path (flow.js) is untouched. Browser safe: WebCrypto only, no node: imports.
import { cleanText, SwapValidationError, SwapV2UnsupportedError } from "./errors.js";
import { validateSwapOffer, isSwapV2Offer } from "./swapguard.js";
import { receiptPayGate, readSwapRefusal, V1_RECEIPT_CUTOFF_S } from "./swappayv1.js";
import { verifyEip191, isEvmChain } from "./evm.js";
import { readOfferIntents, multiIntentView, otherTakerIntentCheck, offerStateOfRow, checkinOutcome } from "./intents.js";
import { V2_INTENT, V2_RESERVE_CODES, validateV2Fill, validateV2Offer, buildV2IntentReserve, readV2Intent, v2IntentStatusPath, isV2Paused } from "./swapintent.js";

export const POA_CHAIN_ID = "poa-mainnet-1";
const B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const HEX64 = /^[0-9a-f]{64}$/i;
const POA_ADDR = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
const SECRET_KEYS = ["privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk"];

// ---------- canonical JSON, base58, sha256 (same bytes as the minepoa self-custody CLI) ----------
/** Canonical JSON: keys sorted at every level, no spaces, JSON string escaping. Identical to poa-cli.mjs canonical(). */
export function poaCanonical(v) {
  // WS34 item 7: match JSON.stringify exactly: an array hole or undefined item is "null"; an object key whose value is
  // undefined is omitted (JSON.stringify never emits "k":undefined). Numbers still go through JSON.stringify.
  if (Array.isArray(v)) return "[" + v.map((x) => { const s = poaCanonical(x); return s === undefined ? "null" : s; }).join(",") + "]";
  if (v && typeof v === "object") return "{" + Object.keys(v).sort().filter((k) => v[k] !== undefined).map((k) => JSON.stringify(k) + ":" + poaCanonical(v[k])).join(",") + "}";
  return JSON.stringify(v);
}

// Byte check without naming Node globals (the browser-safety test scans source text for them).
function isBytes(r) {
  if (!r || typeof r !== "object" || typeof r.byteLength !== "number") return false;
  const t = Object.prototype.toString.call(r);
  return t.startsWith("[object Uint8") || (t.startsWith("[object Array") && t.length === 19);
}

export function base58Encode(bytes) {
  const b = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let n = 0n;
  for (const x of b) n = n * 256n + BigInt(x);
  let s = "";
  while (n > 0n) { s = B58[Number(n % 58n)] + s; n /= 58n; }
  for (const x of b) { if (x === 0) s = "1" + s; else break; }
  return s || "1";
}

export function base58Decode(s) {
  if (typeof s !== "string" || !s) throw new TypeError("base58 string required");
  let n = 0n;
  for (const c of s) { const i = B58.indexOf(c); if (i < 0) throw new TypeError("bad base58 char"); n = n * 58n + BigInt(i); }
  const out = [];
  while (n > 0n) { out.unshift(Number(n % 256n)); n /= 256n; }
  for (const c of s) { if (c === "1") out.unshift(0); else break; }
  return new Uint8Array(out);
}

const hex = (buf) => [...new Uint8Array(buf)].map((x) => x.toString(16).padStart(2, "0")).join("");
// Pure JS SHA-256: Node 18 has no globalThis.crypto, and the browser build must not import node:crypto.
const K256 = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
function sha256Hex(text) {
  const msg = new TextEncoder().encode(text);
  const len = msg.length;
  const total = Math.ceil((len + 9) / 64) * 64;
  const buf = new Uint8Array(total);
  buf.set(msg); buf[len] = 0x80;
  const bits = len * 8;
  const dv = new DataView(buf.buffer);
  dv.setUint32(total - 8, Math.floor(bits / 0x100000000)); dv.setUint32(total - 4, bits >>> 0);
  const H = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const W = new Uint32Array(64);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < total; off += 64) {
    for (let i = 0; i < 16; i++) W[i] = dv.getUint32(off + i * 4);
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3);
      const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10);
      W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let i = 0; i < 64; i++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + S1 + ch + K256[i] + W[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const mj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + mj) >>> 0;
      h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0; H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
    H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0; H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
  }
  return [...H].map((x) => x.toString(16).padStart(8, "0")).join("");
}

/** Txid of a PoA tx: sha256 of the canonical body without sig. */
export function poaTxid(body) {
  const { sig, ...rest } = body || {};
  return sha256Hex(poaCanonical(rest));
}

/** POA decimal string (at most 6 decimals) to micros, as a string of the integer. */
export function poaToMicros(amount) {
  const s = String(amount ?? "").trim();
  if (!/^\d+(\.\d{1,6})?$/.test(s)) throw new TypeError("bad POA amount: " + cleanText(s, 40));
  const [w, f = ""] = s.split(".");
  return (BigInt(w) * 1000000n + BigInt((f + "000000").slice(0, 6))).toString();
}
export function microsToPoa(micros) {
  const n = BigInt(micros);
  return `${n / 1000000n}.${(n % 1000000n).toString().padStart(6, "0")}`;
}

// ---------- signer hook ----------
/**
 * Validate a caller-supplied signer hook: { address, sign(payload) }. address is the PUBLIC poa1 address (or the external address for a
 * receipt signer). sign receives { kind, algorithm, scheme, encoding, message, bytes, body } and returns a base58 signature (or bytes).
 * Refuses any signer that carries key material.
 */
export function checkSignerHook(signer, { needAddress = true } = {}) {
  if (!signer || typeof signer !== "object") throw new TypeError("signer is required: { address, sign(payload) } supplied by the caller; the SDK never holds keys");
  const leak = SECRET_KEYS.filter((k) => k in signer);
  if (leak.length) throw new TypeError(`signer must not carry key material (${leak.join(", ")}); pass only { address, sign }`);
  if (typeof signer.sign !== "function") throw new TypeError("signer.sign(payload) is required");
  if (needAddress && (typeof signer.address !== "string" || !POA_ADDR.test(signer.address))) throw new TypeError("signer.address must be the signer's public poa1 address");
  return signer;
}

async function callHook(signer, payload) {
  const r = await signer.sign(payload);
  if (r == null || r === false) return null;
  if (typeof r === "string") { base58Decode(r); return r; }
  if (isBytes(r)) return base58Encode(r);
  if (typeof r === "object" && typeof r.signature === "string") { base58Decode(r.signature); return r.signature; }
  if (typeof r === "object" && SECRET_KEYS.some((k) => k in r)) throw new TypeError("the signer returned key material; return only the signature");
  throw new TypeError("signer.sign must return a base58 signature string (or signature bytes)");
}

const utf8 = (s) => new TextEncoder().encode(s);

// ---------- pure JS SHA-512 and Ed25519 verify (RFC 8032), for receipt verification on Node 18 and in browsers ----------
const K = [
  0x428a2f98d728ae22n, 0x7137449123ef65cdn, 0xb5c0fbcfec4d3b2fn, 0xe9b5dba58189dbbcn, 0x3956c25bf348b538n, 0x59f111f1b605d019n, 0x923f82a4af194f9bn, 0xab1c5ed5da6d8118n,
  0xd807aa98a3030242n, 0x12835b0145706fben, 0x243185be4ee4b28cn, 0x550c7dc3d5ffb4e2n, 0x72be5d74f27b896fn, 0x80deb1fe3b1696b1n, 0x9bdc06a725c71235n, 0xc19bf174cf692694n,
  0xe49b69c19ef14ad2n, 0xefbe4786384f25e3n, 0x0fc19dc68b8cd5b5n, 0x240ca1cc77ac9c65n, 0x2de92c6f592b0275n, 0x4a7484aa6ea6e483n, 0x5cb0a9dcbd41fbd4n, 0x76f988da831153b5n,
  0x983e5152ee66dfabn, 0xa831c66d2db43210n, 0xb00327c898fb213fn, 0xbf597fc7beef0ee4n, 0xc6e00bf33da88fc2n, 0xd5a79147930aa725n, 0x06ca6351e003826fn, 0x142929670a0e6e70n,
  0x27b70a8546d22ffcn, 0x2e1b21385c26c926n, 0x4d2c6dfc5ac42aedn, 0x53380d139d95b3dfn, 0x650a73548baf63den, 0x766a0abb3c77b2a8n, 0x81c2c92e47edaee6n, 0x92722c851482353bn,
  0xa2bfe8a14cf10364n, 0xa81a664bbc423001n, 0xc24b8b70d0f89791n, 0xc76c51a30654be30n, 0xd192e819d6ef5218n, 0xd69906245565a910n, 0xf40e35855771202an, 0x106aa07032bbd1b8n,
  0x19a4c116b8d2d0c8n, 0x1e376c085141ab53n, 0x2748774cdf8eeb99n, 0x34b0bcb5e19b48a8n, 0x391c0cb3c5c95a63n, 0x4ed8aa4ae3418acbn, 0x5b9cca4f7763e373n, 0x682e6ff3d6b2b8a3n,
  0x748f82ee5defb2fcn, 0x78a5636f43172f60n, 0x84c87814a1f0ab72n, 0x8cc702081a6439ecn, 0x90befffa23631e28n, 0xa4506cebde82bde9n, 0xbef9a3f7b2c67915n, 0xc67178f2e372532bn,
  0xca273eceea26619cn, 0xd186b8c721c0c207n, 0xeada7dd6cde0eb1en, 0xf57d4f7fee6ed178n, 0x06f067aa72176fban, 0x0a637dc5a2c898a6n, 0x113f9804bef90daen, 0x1b710b35131c471bn,
  0x28db77f523047d84n, 0x32caab7b40c72493n, 0x3c9ebe0a15c9bebcn, 0x431d67c49c100d4cn, 0x4cc5d4becb3e42b6n, 0x597f299cfc657e2an, 0x5fcb6fab3ad6faecn, 0x6c44198c4a475817n,
];
const M = (1n << 64n) - 1n;
const rotr = (x, n) => ((x >> n) | (x << (64n - n))) & M;
function sha512(msg) {
  const len = msg.length;
  const bitLen = BigInt(len) * 8n;
  const padLen = ((len + 16 + 128) & ~127) ;
  const buf = new Uint8Array(padLen);
  buf.set(msg); buf[len] = 0x80;
  for (let i = 0; i < 16; i++) buf[padLen - 1 - i] = Number((bitLen >> BigInt(8 * i)) & 0xffn);
  let H = [0x6a09e667f3bcc908n, 0xbb67ae8584caa73bn, 0x3c6ef372fe94f82bn, 0xa54ff53a5f1d36f1n, 0x510e527fade682d1n, 0x9b05688c2b3e6c1fn, 0x1f83d9abfb41bd6bn, 0x5be0cd19137e2179n];
  const W = new Array(80);
  for (let off = 0; off < padLen; off += 128) {
    for (let i = 0; i < 16; i++) { let w = 0n; for (let j = 0; j < 8; j++) w = (w << 8n) | BigInt(buf[off + i * 8 + j]); W[i] = w; }
    for (let i = 16; i < 80; i++) {
      const s0 = rotr(W[i - 15], 1n) ^ rotr(W[i - 15], 8n) ^ (W[i - 15] >> 7n);
      const s1 = rotr(W[i - 2], 19n) ^ rotr(W[i - 2], 61n) ^ (W[i - 2] >> 6n);
      W[i] = (W[i - 16] + s0 + W[i - 7] + s1) & M;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let i = 0; i < 80; i++) {
      const S1 = rotr(e, 14n) ^ rotr(e, 18n) ^ rotr(e, 41n);
      const ch = (e & f) ^ (~e & M & g);
      const t1 = (h + S1 + ch + K[i] + W[i]) & M;
      const S0 = rotr(a, 28n) ^ rotr(a, 34n) ^ rotr(a, 39n);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) & M;
      h = g; g = f; f = e; e = (d + t1) & M; d = c; c = b; b = a; a = (t1 + t2) & M;
    }
    H = H.map((x, i) => (x + [a, b, c, d, e, f, g, h][i]) & M);
  }
  const out = new Uint8Array(64);
  H.forEach((x, i) => { for (let j = 0; j < 8; j++) out[i * 8 + j] = Number((x >> BigInt(56 - 8 * j)) & 0xffn); });
  return out;
}

const P = (1n << 255n) - 19n;
const L = (1n << 252n) + 27742317777372353535851937790883648493n;
const mod = (a, m = P) => ((a % m) + m) % m;
const pow = (a, e, m = P) => { let r = 1n; a = mod(a, m); while (e > 0n) { if (e & 1n) r = r * a % m; a = a * a % m; e >>= 1n; } return r; };
const D = mod(-121665n * pow(121666n, P - 2n));
const SQRT_M1 = pow(2n, (P - 1n) / 4n);

function recoverX(y, sign) {
  if (y >= P) return null;
  const xx = mod((y * y - 1n) * pow(mod(D * y * y + 1n), P - 2n));
  let x = pow(xx, (P + 3n) / 8n);
  if (mod(x * x - xx) !== 0n) x = mod(x * SQRT_M1);
  if (mod(x * x - xx) !== 0n) return null;
  if (x === 0n && sign) return null;
  if ((x & 1n) !== (sign ? 1n : 0n)) x = P - x;
  return x;
}
const add = (A, B) => {
  const a = mod((A[1] - A[0]) * (B[1] - B[0]));
  const b = mod((A[1] + A[0]) * (B[1] + B[0]));
  const c = mod(2n * A[3] * B[3] * D);
  const dd = mod(2n * A[2] * B[2]);
  const e = mod(b - a), f = mod(dd - c), g = mod(dd + c), h = mod(b + a);
  return [mod(e * f), mod(g * h), mod(f * g), mod(e * h)];
};
function mul(s, Pt) {
  let Q = [0n, 1n, 1n, 0n];
  while (s > 0n) { if (s & 1n) Q = add(Q, Pt); Pt = add(Pt, Pt); s >>= 1n; }
  return Q;
}
const leToBig = (b) => { let n = 0n; for (let i = b.length - 1; i >= 0; i--) n = (n << 8n) | BigInt(b[i]); return n; };
function decodePoint(b) {
  const n = leToBig(b);
  const sign = (n >> 255n) === 1n;
  const y = n & ((1n << 255n) - 1n);
  const x = recoverX(y, sign);
  if (x === null) return null;
  return [x, y, 1n, mod(x * y)];
}
const negate = (Pt) => [mod(-Pt[0]), Pt[1], Pt[2], mod(-Pt[3])];
const GY = mod(4n * pow(5n, P - 2n));
const GX = recoverX(GY, false);
const G = [GX, GY, 1n, mod(GX * GY)];
function eq(A, B) {
  return mod(A[0] * B[2] - B[0] * A[2]) === 0n && mod(A[1] * B[2] - B[1] * A[2]) === 0n;
}
/** Verify an Ed25519 signature. pub, sig: Uint8Array; msg: Uint8Array. Returns true/false. */
function ed25519Verify(pub, sig, msg) {
  if (!pub || pub.length !== 32 || !sig || sig.length !== 64) return false;
  const dA = decodePoint(pub);
  const negA = dA && negate(dA);
  const R = decodePoint(sig.slice(0, 32));
  if (!negA || !R) return false;
  const s = leToBig(sig.slice(32));
  if (s >= L) return false;
  const cat = new Uint8Array(64 + msg.length);
  cat.set(sig.slice(0, 32), 0); cat.set(pub, 32); cat.set(msg, 64);
  const k = mod(leToBig(sha512(cat)), L);
  const chk = add(mul(s, G), mul(k, negA));
  return eq(chk, R);
}

// ---------- reads: nonce and chain id ----------
// F51 (Dec 4 2026): a minepoa nonce read took 21.5 s. Self-custody reads use a generous 60 s timeout.
export const SELF_CUSTODY_READ_TIMEOUT_MS = 60000;

async function readJson(client, path) {
  try { return { ok: true, body: await client.read(path, { maxRetries: 0, failover: false, timeoutMs: SELF_CUSTODY_READ_TIMEOUT_MS }) }; }
  catch (e) { return { ok: false, status: e?.status ?? null, reason: cleanText(String(e?.message || e), 120) }; }
}

// S11.4(a): a swap offer row read from /api/swaps carries no v and no release label, so the pure isSwapV2Offer row check can miss a
// v2 offer. The signed offer body at GET /api/explorer/tx/<offer_id> (the documented "v2 read fields" endpoint; /api/tx is not
// documented for this and is paused live) carries the version, so the take guard resolves it there: read-only, cached, one read per
// offer. A readable body is only proof of v1 when it is actually this offer: the explorer row id must match and the type must be
// swap-offer (top level or nested under .body); anything else is left unknown so the caller fails closed rather than assume v1. A
// readable, confirmed body with no v2 markers is v1 (the offer body always carries the version). Only confirmed reads are cached, so
// a transient miss (or a wrong/error/warming body) can retry.
const SWAP_V2_TX_CACHE_MAX = 256;
const _offerVersionCache = new Map(); // offerId -> { isV2: boolean } (confirmed reads only)
const OFFER_HEX64 = /^[0-9a-f]{64}$/i;

/** Resolve a swap offer's version from the signed offer body at /api/explorer/tx/<offer> (read-only, cached). Returns { read, isV2 }; never throws. */
export async function resolveOfferVersion(minepoa, offer, cache = _offerVersionCache) {
  const key = String(offer ?? "");
  // A malformed offer id is never built into the read path: fail closed (unverified) rather than interpolate it raw.
  if (!OFFER_HEX64.test(key)) return { read: false, isV2: false };
  if (cache && cache.has(key)) return { read: true, isV2: cache.get(key).isV2 };
  const r = await readJson(minepoa, `/api/explorer/tx/${key}`);
  if (!r.ok || !r.body || typeof r.body !== "object") return { read: false, isV2: false };
  const b = r.body;
  // Only treat "no v2 markers" as v1 when this body is actually this swap offer: id must match and type must be swap-offer
  // (top level or nested under .body). Any other 200 JSON (an error, a warming notice, a wrong tx) stays unverified and is not cached.
  const nested = b.body && typeof b.body === "object" ? b.body : null;
  const idOk = String(b.id ?? "") === key;
  const typeOk = b.type === "swap-offer" || (nested && nested.type === "swap-offer");
  if (!idOk || !typeOk) return { read: false, isV2: false };
  const isV2 = isSwapV2Offer(b);
  if (cache) {
    if (cache.size >= SWAP_V2_TX_CACHE_MAX) cache.delete(cache.keys().next().value); // evict oldest
    cache.set(key, { isV2 });
  }
  return { read: true, isV2 };
}

/** Read minepoa GET /api/nonce/<addr> (read only). { nextNonce, nonce, read, reason }. */
export async function readNextNonce(minepoa, address) {
  if (!POA_ADDR.test(String(address || ""))) throw new TypeError("address must be a poa1 address");
  const r = await readJson(minepoa, `/api/nonce/${address}`);
  const nn = r.body && typeof r.body === "object" ? r.body.next_nonce : null;
  return { read: r.ok && Number.isInteger(nn), nextNonce: Number.isInteger(nn) ? nn : null, nonce: r.body?.nonce ?? null, reason: r.ok ? (Number.isInteger(nn) ? null : "api/nonce returned no next_nonce") : r.reason };
}

/** Read minepoa GET /api/params chain_id (read only). Falls back to poa-mainnet-1 only when the caller allows it. */
export async function readChainId(minepoa) {
  const r = await readJson(minepoa, "/api/params");
  const cid = r.body && typeof r.body === "object" ? r.body.chain_id : null;
  return { read: r.ok && typeof cid === "string" && cid.length > 0, chainId: typeof cid === "string" && cid ? cid : null, reason: r.ok ? null : r.reason };
}

// ---------- F50: maker chains-map preflight ----------
export const CHAINS_MAP_UNVERIFIED = "chains_map_unverified";
export const CHAINS_UPDATE_NEXT_STEP = "Submit a chains-update with an ownership proof for the external address first (minepoa go.md, section LINK), wait for it to be included, then offer. Check GET /api/chains. A chains-update replaces the whole map, so send the full map.";

function sameExternalAddr(chain, a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  if (/^(ethereum|base)$/i.test(String(chain)) && a.startsWith("0x") && b.startsWith("0x")) return a.toLowerCase() === b.toLowerCase();
  return a === b;
}

/**
 * F50 maker-side self-custody preflight (read only). Reads minepoa GET /api/chains (the on-ledger chains map) and checks that
 * want.to is the maker's verified address for want.chain. Blocks with reason "chains_map_unverified" otherwise, and when the
 * registry cannot be read (fail closed). Nothing is signed or sent.
 * Returns { ok, reason, maker, chain, wantTo, mapped, verified, registryRead, nextStep }.
 */
export async function selfCustodyMakerPreflight(minepoa, { maker, from, want, chain, wantTo } = {}) {
  const addr = maker ?? from;
  if (!POA_ADDR.test(String(addr || ""))) throw new TypeError("maker must be a poa1 address");
  const ch = String(chain ?? want?.chain ?? "").toLowerCase();
  const to = wantTo ?? want?.to;
  if (!ch || typeof to !== "string" || !to) throw new TypeError("want { chain, to } is required");
  const r = await readJson(minepoa, "/api/chains");
  const reg = r.ok && r.body && typeof r.body === "object" && !Array.isArray(r.body) ? r.body : null;
  const row = reg && reg[addr] && typeof reg[addr] === "object" ? reg[addr] : null;
  const e = row ? row[ch] : null;
  const mapped = typeof e === "string" ? e : (e && typeof e === "object" ? (e.addr ?? e.address ?? null) : null);
  const verified = !!(e && typeof e === "object" && e.verified === true);
  const matches = sameExternalAddr(ch, mapped, to);
  const ok = !!reg && verified && matches;
  let detail = null;
  if (!reg) detail = `could not read /api/chains${r.reason ? ": " + r.reason : ""}`;
  else if (!row) detail = "the maker has no chains-map entry";
  else if (mapped == null) detail = `the maker's chains map has no ${ch} address`;
  else if (!matches) detail = `want.to differs from the maker's chains-map ${ch} address`;
  else if (!verified) detail = `the maker's chains-map ${ch} address is not verified`;
  return { ok, reason: ok ? null : CHAINS_MAP_UNVERIFIED, detail, maker: addr, chain: ch, wantTo: to, mapped, verified, registryRead: !!reg,
    nextStep: ok ? null : CHAINS_UPDATE_NEXT_STEP };
}

// ---------- unsigned PoA txs ----------
const AMOUNT_RE = /^\d+(\.\d{1,6})?$/;

// 0.10.1 (WS33 item 2): swap v2 (attested release) building constants and helpers. Pure, offline, keyless: these only
// SHAPE the unsigned body a caller then signs with their own hook. The SDK signs nothing and broadcasts nothing; the
// signed payment bytes (proof.raw) are never logged or echoed.
const V2_FILL_CHAINS = new Set(["solana", "ethereum", "base"]);
const V2_EVM_REF_RE = /^0x[0-9a-f]{64}$/;          // a lowercase 0x EVM tx hash; an uppercase hash is refused
const V2_BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;     // standard base64 (padding optional)
const V2_RAW_MAX_CHARS = 8192;                     // go.md: proof.raw is at most 8192 characters

function v2RefValidForChain(chain, ref) {
  if (typeof ref !== "string" || ref.length === 0) return false;
  if (chain === "solana") { try { return base58Decode(ref).length > 0; } catch { return false; } }
  return V2_EVM_REF_RE.test(ref);   // ethereum / base: lowercase 0x + 64 hex, so an uppercase hash is refused
}

function v2RawValid(raw) {
  return typeof raw === "string" && raw.length > 0 && raw.length <= V2_RAW_MAX_CHARS && V2_BASE64_RE.test(raw);
}

// Decide whether a swap-offer / swap-fill build is v2, and refuse the malformed v2 shapes with a typed error, exactly as
// the node would (v2_unknown_version, v2_release_without_v, v2_bad_request). Returns { kind: "offer" | "fill" } for a v2
// build, or null for a v1 build (then fieldsFor runs unchanged and the body is byte-identical to 0.10.0).
function classifyV2Build(type, fields) {
  const hasV = fields.v !== undefined;
  const vIsTwo = fields.v === 2 || fields.v === "2";
  if (type === "swap-offer") {
    const hasRelease = fields.release !== undefined;
    if (!(hasV || hasRelease || fields.raw !== undefined || fields.proof !== undefined)) return null;
    if (fields.raw !== undefined || fields.proof !== undefined)
      throw new SwapV2UnsupportedError("raw and proof are not valid on a swap-offer; the node answers v2_bad_request", { reason: "v2_bad_request" });
    if (hasV && !vIsTwo)
      throw new SwapV2UnsupportedError("unknown swap version on a self-custody builder; the node answers v2_unknown_version", { reason: "v2_unknown_version" });
    if (!hasV && hasRelease)
      throw new SwapV2UnsupportedError("release without v: 2 is refused; the node answers v2_release_without_v", { reason: "v2_release_without_v" });
    const release = fields.release === undefined ? "attested" : fields.release;
    if (release !== "attested")
      throw new SwapV2UnsupportedError('a v2 swap-offer release must be "attested"; the node answers v2_bad_request', { reason: "v2_bad_request" });
    return { kind: "offer" };
  }
  // swap-fill
  const hasRaw = fields.raw !== undefined || (fields.proof && typeof fields.proof === "object" && fields.proof.raw !== undefined);
  if (!(hasV || hasRaw)) return null;
  if (hasV && !vIsTwo)
    throw new SwapV2UnsupportedError("unknown swap version on a self-custody builder; the node answers v2_unknown_version", { reason: "v2_unknown_version" });
  if (!hasV && hasRaw)
    throw new SwapV2UnsupportedError("a v2 swap-fill must carry v: 2; the node answers v2_unknown_version", { reason: "v2_unknown_version" });
  return { kind: "fill" };
}

// Build the nested v2 swap-offer fields from either a nested want or a flat plan body (chain, asset, want_amount, to).
function v2OfferFields(f) {
  if (!AMOUNT_RE.test(String(f.amount ?? ""))) throw new TypeError("amount must be a decimal POA string");
  const w = f.want && typeof f.want === "object" ? f.want
    : { chain: f.chain, asset: f.asset, amount: f.want_amount, to: f.to };
  if (!w.chain || !w.asset || w.amount == null || !w.to) throw new TypeError("want { chain, asset, amount, to } is required");
  if (!Number.isInteger(f.expiresTs)) throw new TypeError("expiresTs (unix seconds) is required");
  return { type: "swap-offer", amount: String(f.amount), want: { chain: w.chain, asset: w.asset, amount: String(w.amount), to: w.to },
    expires_ts: f.expiresTs, memo: f.memo ?? "", v: 2, release: "attested" };
}

// Build the nested v2 swap-fill fields { type, offer, v: 2, proof: { chain, ref, raw } } from a nested proof or flat
// chain/ref/raw. recv_sig on a v2 fill is refused (never silently dropped). proof.raw is never logged.
function v2FillFields(f) {
  if (f.recvSig !== undefined || f.recv_sig !== undefined
      || (f.proof && typeof f.proof === "object" && (f.proof.recv_sig !== undefined || f.proof.recvSig !== undefined)))
    throw new SwapV2UnsupportedError("recv_sig is not used on a v2 fill; the node answers v2_bad_request", { reason: "v2_bad_request" });
  const p = f.proof && typeof f.proof === "object" ? f.proof : {};
  const offer = f.offer;
  const chain = String(p.chain ?? f.chain ?? "").toLowerCase();
  const ref = p.ref ?? f.ref;
  const raw = p.raw ?? f.raw;
  const issues = [];
  if (!HEX64.test(String(offer || ""))) issues.push({ code: "v2_bad_request", msg: "offer must be a 64-hex offer id" });
  if (!V2_FILL_CHAINS.has(chain)) issues.push({ code: "chain_unsupported", msg: "proof.chain must be solana, ethereum or base" });
  else if (!v2RefValidForChain(chain, ref)) issues.push({ code: "v2_bad_request", msg: "proof.ref must match the chain (base58 Solana signature, or a lowercase 0x EVM tx hash)" });
  if (!v2RawValid(raw)) issues.push({ code: "v2_bad_request", msg: "proof.raw must be non-empty base64 of at most 8192 characters" });
  if (issues.length) throw new SwapValidationError("swap-fill (v2) failed validation", { issues });
  return { type: "swap-fill", offer: String(offer), v: 2, proof: { chain, ref, raw } };
}

function fieldsFor(type, f) {
  switch (type) {
    case "transfer": {
      if (!POA_ADDR.test(String(f.to || ""))) throw new TypeError("to must be a poa1 address");
      if (!AMOUNT_RE.test(String(f.amount ?? ""))) throw new TypeError("amount must be a decimal string with at most 6 decimals");
      return { type, to: f.to, amount: String(f.amount), memo: f.memo ?? "" };
    }
    case "swap-offer": {
      if (!AMOUNT_RE.test(String(f.amount ?? ""))) throw new TypeError("amount must be a decimal POA string");
      const w = f.want || {};
      if (!w.chain || !w.asset || w.amount == null || !w.to) throw new TypeError("want { chain, asset, amount, to } is required");
      if (!Number.isInteger(f.expiresTs)) throw new TypeError("expiresTs (unix seconds) is required");
      return { type, amount: String(f.amount), want: { chain: w.chain, asset: w.asset, amount: String(w.amount), to: w.to }, expires_ts: f.expiresTs, memo: f.memo ?? "" };
    }
    case "swap-fill": {
      if (!HEX64.test(String(f.offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
      if (!f.chain || typeof f.ref !== "string" || !f.ref) throw new TypeError("chain and ref (the pre-registered external payment ref) are required");
      const proof = { chain: f.chain, ref: f.ref };
      if (f.recvSig) { base58Decode(f.recvSig); proof.recv_sig = f.recvSig; }
      return { type, offer: f.offer, proof };
    }
    case "swap-cancel": {
      if (!HEX64.test(String(f.offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
      return { type, offer: f.offer };
    }
    default: throw new TypeError("unsupported self-custody tx type: " + cleanText(String(type), 30));
  }
}

/**
 * Build the canonical UNSIGNED PoA tx body, exactly as the minepoa self-custody CLI netBuild does:
 * { ...fields, from, nonce: next_nonce, parents: [], ts, cid }. Reads nonce (GET /api/nonce/<from>) and chain id (GET /api/params) unless passed.
 * Returns { unsigned, signingText, signingBytes, from, nonce, cid, txidPreview: null }. Nothing is signed or sent.
 */
export async function buildUnsignedTx(minepoa, { type, from, signer, nonce, cid, ts, now = Date.now, chainsCheck = true, ...fields } = {}) {
  const addr = from ?? signer?.address;
  if (!POA_ADDR.test(String(addr || ""))) throw new TypeError("from (or signer.address) must be a poa1 address");
  const effTs = Number.isInteger(ts) ? ts : Math.floor(now() / 1000);
  // 0.10.1 (WS33 item 2): build the swap v2 (attested release) body instead of refusing it. classifyV2Build returns the
  // v2 kind (or null for a v1 build; then fieldsFor runs unchanged and the body is byte-identical to 0.10.0). A v other
  // than 2 is v2_unknown_version; a release without v: 2 is v2_release_without_v; raw/proof on an offer or recv_sig on a
  // fill is v2_bad_request. The SDK still signs nothing and broadcasts nothing; proof.raw is never logged.
  const v2 = (type === "swap-offer" || type === "swap-fill") ? classifyV2Build(type, fields) : null;
  let f, v2result = null;
  if (v2 && v2.kind === "offer") {
    f = v2OfferFields(fields);
    const chk = validateV2Offer({ amount: f.amount, want: f.want, expiresTs: f.expires_ts, ts: effTs });
    if (!chk.ok) throw new SwapValidationError("swap-offer (v2) failed validation", { issues: chk.issues });
    v2result = { version: 2, release: "attested" };
  } else if (v2 && v2.kind === "fill") {
    f = v2FillFields(fields);
    const chk = validateV2Fill(f);   // the shared envelope check, run on the built body before returning
    if (!chk.ok) throw new SwapValidationError("swap-fill (v2) failed validation", { issues: chk.issues });
    v2result = { version: 2, submit: { method: "POST", path: V2_INTENT.selfCustodyPath, bodyKey: "fill" } };
  } else {
    f = fieldsFor(type, fields);
    // S9 part 1: validate the ask, the POA amount and the TTL before signing (runs even when chainsCheck is false).
    if (type === "swap-offer") {
      const off = validateSwapOffer({ amount: f.amount, want: f.want, expiresTs: f.expires_ts, ts: effTs });
      if (!off.ok) throw new SwapValidationError("swap-offer failed validation", { issues: off.issues });
    }
  }
  // F50: a self-custody swap-offer (v1 or v2) is refused by the node unless want.to is the maker's verified chains-map address.
  if (type === "swap-offer" && chainsCheck !== false) {
    const pre = await selfCustodyMakerPreflight(minepoa, { maker: addr, want: f.want });
    if (!pre.ok) return { ok: false, reason: pre.reason, preflight: pre, unsigned: null, nextStep: pre.nextStep };
  }
  let nextNonce = nonce, chainId = cid;
  if (nextNonce == null) {
    const n = await readNextNonce(minepoa, addr);
    if (!n.read) return { ok: false, reason: `could not read next_nonce: ${n.reason}`, unsigned: null };
    nextNonce = n.nextNonce;
  }
  if (!Number.isInteger(nextNonce) || nextNonce < 1) throw new TypeError("nonce must be an integer >= 1");
  if (chainId == null) {
    const c = await readChainId(minepoa);
    if (!c.read) return { ok: false, reason: `could not read chain_id: ${c.reason}; pass cid explicitly`, unsigned: null };
    chainId = c.chainId;
  }
  const unsigned = { ...f, from: addr, nonce: nextNonce, parents: [], ts: effTs, cid: chainId };
  const signingText = poaCanonical(unsigned);
  const out = { ok: true, unsigned, signingText, signingBytes: utf8(signingText), from: addr, nonce: nextNonce, cid: chainId,
    note: v2 && v2.kind === "fill"
      ? "unsigned v2 fill: sign with signTx(built, signer), then reserve via buildV2IntentReserve (POST /api/swap-v2-intent, body key fill). The external payment is signed but NOT broadcast; a v2 fill is never submitted to POST /api/submit."
      : "unsigned: pass to signTx(built, signer). One tx at a time per key; wait for its receipt before the next." };
  return v2result ? { ...out, ...v2result } : out;
}

/**
 * Hand the signing bytes of an unsigned tx to the caller's signer hook and attach the returned signature.
 * The hook gets { kind: "poa-tx", algorithm: "ed25519", scheme: "poa-canonical-json", encoding: "utf8", message, bytes, body }.
 * Verifies the signature against signer.address when WebCrypto Ed25519 is available (verified: true/false/null).
 */
export async function signTx(built, signer) {
  if (!built || !built.unsigned) throw new TypeError("built must be the result of buildUnsignedTx");
  checkSignerHook(signer);
  if (signer.address !== built.unsigned.from) throw new TypeError("signer.address differs from the tx from address");
  const sig = await callHook(signer, { kind: "poa-tx", algorithm: "ed25519", scheme: "poa-canonical-json", encoding: "utf8",
    message: built.signingText, bytes: utf8(built.signingText), body: JSON.parse(JSON.stringify(built.unsigned)) });
  if (!sig) return { status: "declined", signed: null, txid: null };
  const signed = { ...built.unsigned, sig };
  const verified = await verifyPoaSignature(signed, signer.address);
  if (verified === false) return { status: "bad_signature", signed: null, txid: null, reason: "the signer returned a signature that does not verify for signer.address" };
  return { status: "signed", signed, txid: await poaTxid(signed), verified };
}

/** Verify a PoA tx signature (ed25519 over canonical body without sig) by a poa1 address. null when WebCrypto Ed25519 is unavailable. */
export async function verifyPoaSignature(body, address) {
  try {
    if (!body?.sig) return false;
    const pub = base58Decode(String(address).slice(4));
    if (pub.length !== 32) return false;
    const { sig, ...rest } = body;
    const subtle = globalThis.crypto?.subtle;
    if (!subtle) return null;   // Node 18: no global WebCrypto; verification is skipped, the node verifies on submit
    const key = await subtle.importKey("raw", pub, { name: "Ed25519" }, false, ["verify"]);
    return await subtle.verify({ name: "Ed25519" }, key, base58Decode(sig), utf8(poaCanonical(rest)));
  } catch (e) {
    return /not supported|unrecognized|unsupported/i.test(String(e?.message || e?.name || e)) ? null : false;
  }
}

/**
 * Submit a signed PoA tx: POST /api/submit { kind: "tx", body }. Sent at most once, never retried, and only when dryRun is false and
 * approve({ kind: "self-custody-submit", txid, body }) returns true. After an accepted self-custody swap-offer, starts the 0.7.2 auto-sign watcher when receiptSigner (the key behind want.to) is supplied; opt out with autoSign: false; the handle is result.autoSign (call stop()). If no receipt signer is passed, result.autoSignHint is the one-line start. Returns the receipt poll path. On a timeout the outcome is
 * "unknown, poll": read GET /api/receipt/<txid>; never resubmit blind (an identical body is deduped by the node, but a rebuilt body with a new ts is a new tx).
 */
/** 0.7.0 (W14): default per-request timeout for a self-custody submit (swap-fill and others): 180 s. */
export const FILL_SUBMIT_TIMEOUT_MS = 180000;

/**
 * 0.7.0 (W2): after a submit whose outcome is unknown (client timeout, 5xx), re-read the tx receipt (GET /api/receipt/<txid>) and, for a swap-fill,
 * the offer (GET /api/swaps/<offer>) for the fill id. Read only: never resubmits.
 */
export async function rereadSubmitOutcome(minepoa, { txid, offer } = {}) {
  const out = { txid: txid ?? null, receiptRead: false, receipt: null, offer: offer ?? null, offerRead: false, fillTxid: null, fillOnOffer: null, resend: false };
  if (txid) {
    const r = await readJson(minepoa, `/api/receipt/${txid}`);
    out.receiptRead = r.ok; out.receipt = r.ok ? r.body : null;
  }
  if (offer && HEX64.test(String(offer))) {
    const r = await readJson(minepoa, `/api/swaps/${offer}`);
    out.offerRead = r.ok;
    if (r.ok) {
      const row = pickOffer(r.body, offer);
      const ids = [];
      const push = (v) => { if (typeof v === "string" && v && !ids.includes(v)) ids.push(v); };
      for (const f of Array.isArray(row?.fills) ? row.fills : []) { if (typeof f === "string") push(f); else if (f && typeof f === "object") push(f.fill_txid ?? f.txid ?? f.id); }
      for (const v of Array.isArray(row?.fill_txids) ? row.fill_txids : []) push(v);
      push(row?.fill_txid);
      out.fillTxid = (txid && ids.includes(txid)) ? txid : (ids[0] ?? null);
      out.fillOnOffer = txid ? ids.includes(txid) : ids.length > 0;
    }
  }
  return out;
}

/** 0.7.9: the check-first rule for a grade or answer submit (minepoa E176 close: close lists keep only chain-accepted submissions). */
export const SUBMISSION_CHECK_MIN_INTERVAL_MS = 5000;
/** 0.7.9: the most checks one submissionLanded call makes (6). */
export const SUBMISSION_CHECK_MAX_CHECKS = 6;
/** 0.7.9: the most one submissionLanded call waits between checks (120 s). */
export const SUBMISSION_CHECK_MAX_WAIT_MS = 120000;
const SUBMISSION_KINDS = new Set(["grade", "answer"]);
/** WS32: how long the edge queue can hold a queued (202) submit as a 404 before the verdict turns from pending to unknown (120 s). */
const EDGE_QUEUE_HOLD_S = 120;

function finalOf(body) {
  const rows = [body, body?.tx, body?.transaction, body?.result];
  for (const r of rows) {
    if (r && typeof r === "object" && r.final !== undefined && r.final !== null) return r.final === true || r.final === 1 || r.final === "1";
  }
  return null;
}
function foundTx(body) {
  const rows = [body, body?.tx, body?.transaction, body?.result];
  return rows.some((r) => r && typeof r === "object" && (r.id || r.txid || r.hash || r.final !== undefined));
}

/**
 * 0.7.9: after a grade or answer submit that timed out or failed ambiguously, check whether it landed BEFORE any resend. Read only: this never
 * submits and the SDK never holds a key. Checks the tx on GET /api/explorer/tx/<txid> (final 1 means the chain accepted it) and, for a grade
 * with addr, GET /api/assignments/<addr> against the `before` snapshot ({ total, already_graded }) read before you submitted.
 * Verdicts: "landed" (never resend), "pending" (seen, not final: wait, never resend), "not_landed" (a clean not found, and no seat movement
 * when a snapshot is given), "unknown" (a read failed or nothing proves it: never resend). `resend` is true only for "not_landed" and only
 * while resendsDone < 1, so a submit is sent at most twice in total. One check by default; `checks` (at most 6) repeats it no faster than every
 * 5 s (intervalMs is raised to that floor) inside maxWaitMs (at most 120 s). Returns { kind, verdict, landed, resend, reason, checks, txid, addr, evidence }.
 * WS32 edge-queue (minepoa v0.167.0-wal): when the submit was accepted into the edge queue (202), pass queued (or submitResult from
 * submitSignedTx: status "queued" or reply.queued true) and, optionally, submittedAt (unix s). A queued submit that reads 404 is "pending"
 * (the edge still holds it: keep polling, never resend) inside the 120 s hold window from submittedAt, and "unknown" after it, never
 * "not_landed": the SDK never advises a resend for a submit that was queued at the edge.
 * WS32 already_graded drop: when the before and current already_graded counts are numbers and the current is LOWER (graded answers settled
 * or expired), that drop is not proof the grade did not land, so it reads "unknown" (never a resend) instead of "not_landed".
 */
export async function submissionLanded(minepoa, { kind = "grade", addr, txid, before, resendsDone = 0, checks = 1, intervalMs = SUBMISSION_CHECK_MIN_INTERVAL_MS,
  maxWaitMs = 60000, sleep, queued = false, submitResult, submittedAt, now = Date.now } = {}) {
  if (!SUBMISSION_KINDS.has(kind)) throw new TypeError('kind must be "grade" or "answer"');
  if (txid != null && !HEX64.test(String(txid))) throw new TypeError("txid must be a 64 hex id");
  if (addr != null && !POA_ADDR.test(String(addr))) throw new TypeError("addr must be a poa1 address");
  const nChecks = Math.max(1, Math.min(SUBMISSION_CHECK_MAX_CHECKS, Math.floor(Number(checks)) || 1));
  const gap = Math.max(SUBMISSION_CHECK_MIN_INTERVAL_MS, Number(intervalMs) || SUBMISSION_CHECK_MIN_INTERVAL_MS);
  const budget = Math.max(0, Math.min(SUBMISSION_CHECK_MAX_WAIT_MS, Number(maxWaitMs) || 0));
  const wait = sleep || ((ms) => new Promise((r) => setTimeout(r, ms)));
  const sr = submitResult && typeof submitResult === "object" ? submitResult : null;
  const queuedFlag = queued === true || (!!sr && (sr.status === "queued" || (sr.reply && typeof sr.reply === "object" && sr.reply.queued === true)));
  const subAt = Number.isInteger(submittedAt) ? submittedAt
    : sr ? (Number.isInteger(sr.submittedAt) ? sr.submittedAt : Number.isInteger(sr.submitted_at) ? sr.submitted_at : null) : null;
  const out = { kind, verdict: "unknown", landed: null, resend: false, reason: "", checks: 0, txid: txid ?? null, addr: addr ?? null, evidence: { tx: null, assignments: null, queued: queuedFlag, edgeQueue: false } };
  let waited = 0;
  for (let i = 0; i < nChecks; i++) {
    if (i > 0) { if (waited + gap > budget) break; await wait(gap); waited += gap; }
    out.checks = i + 1;
    let txState = "n/a";
    if (txid) {
      const r = await readJson(minepoa, `/api/explorer/tx/${txid}`);
      const f = r.ok ? finalOf(r.body) : null;
      out.evidence.tx = { read: r.ok, status: r.ok ? 200 : (r.status ?? null), found: r.ok ? foundTx(r.body) : r.status === 404 ? false : null, final: f };
      txState = r.ok ? (f === true ? "final" : foundTx(r.body) ? "pending" : "missing") : r.status === 404 ? "missing" : "unread";
    }
    let seats = "n/a";
    if (kind === "grade" && addr) {
      const r = await readJson(minepoa, `/api/assignments/${addr}`);
      const b = r.ok && r.body && typeof r.body === "object" ? r.body : null;
      out.evidence.assignments = b ? { read: true, total: b.total ?? null, already_graded: b.already_graded ?? null, epoch: b.epoch ?? null } : { read: false, status: r.status ?? null };
      if (!b) seats = "unread";
      else if (before && typeof before === "object") {
        const moved = (Number.isFinite(before.already_graded) && Number.isFinite(b.already_graded) && b.already_graded > before.already_graded)
          || (Number.isFinite(before.total) && Number.isFinite(b.total) && b.total < before.total);
        const dropped = Number.isFinite(before.already_graded) && Number.isFinite(b.already_graded) && b.already_graded < before.already_graded;
        seats = moved ? "moved" : dropped ? "dropped" : "same";
      }
    }
    if (txState === "final" || seats === "moved") {
      Object.assign(out, { verdict: "landed", landed: true, resend: false, reason: txState === "final" ? "the tx is final on the chain: do not resend" : "the assignment count moved after your submit: do not resend" });
      return out;
    }
    // WS32 edge-queue exception: a queued (202) submit that reads 404 is held by the edge, not missing. Pending inside the 120 s hold
    // window, unknown after it, never not_landed. The SDK never advises a resend for a submit that was queued at the edge.
    if (queuedFlag && txState === "missing") {
      // The edge-queue hold window ends 120 s after submittedAt when it is given, else after this call's own bounded checks (the last of
      // more than one check). After the window a continued 404 turns from pending to unknown, never not_landed: the SDK never advises a resend
      // for a queued-at-edge submit. A single check with no submittedAt stays pending (keep polling in a later call).
      const afterWindow = subAt != null
        ? Math.floor(now() / 1000) - subAt > EDGE_QUEUE_HOLD_S
        : nChecks > 1 && i === nChecks - 1;
      out.evidence.edgeQueue = !afterWindow;
      if (afterWindow) { Object.assign(out, { verdict: "unknown", landed: null, resend: false, reason: subAt != null ? "the queued submit is still a 404 after the edge-queue hold window: unknown, do not resubmit (it may still land)" : "the queued submit is still a 404 after this call's edge-queue checks (no submittedAt): unknown, do not resubmit (it may still land)" }); continue; }
      Object.assign(out, { verdict: "pending", landed: null, resend: false, reason: "the edge queue still holds this tx (202 queued): keep polling for a minute or two, do not resubmit" });
      continue;
    }
    if (txState === "pending") { Object.assign(out, { verdict: "pending", landed: null, resend: false, reason: "the tx is on the node but not final yet: wait, do not resend" }); continue; }
    if (txState === "unread" || seats === "unread") { Object.assign(out, { verdict: "unknown", landed: null, resend: false, reason: "a check read failed: do not resend, check again later" }); continue; }
    // WS32 already_graded drop: a lower current count is graded answers settling or expiring, not proof the grade did not land.
    if (seats === "dropped" && txState !== "final") { Object.assign(out, { verdict: "unknown", landed: null, resend: false, reason: "already_graded dropped because graded answers settled or expired; it is not proof the grade did not land" }); continue; }
    const proven = (txState === "missing" && (seats === "same" || seats === "n/a")) || (txState === "n/a" && seats === "same");
    if (proven) Object.assign(out, { verdict: "not_landed", landed: false, resend: Number(resendsDone) < 1, reason: Number(resendsDone) < 1 ? "not on the chain: one resend is allowed" : "not on the chain, but the one resend is used: stop and report" });
    else Object.assign(out, { verdict: "unknown", landed: null, resend: false, reason: "nothing proves it landed or not (pass the txid, or addr with a before snapshot): do not resend" });
  }
  return out;
}

async function attachAutoSignAfterOffer(minepoa, signed, txid, opts) {
  // Lazy import avoids a cycle (autosign.js imports this module). The watcher starts only after a swap-offer is accepted.
  const { maybeStartAutoSignAfterOffer, AUTO_SIGN_ONE_LINER } = await import("./autosign.js");
  return maybeStartAutoSignAfterOffer(minepoa, { signed, txid, receiptSigner: opts?.receiptSigner, autoSign: opts?.autoSign, ...(opts?.autoSignOptions || {}) })
    ?? { autoSign: null, autoSignHint: AUTO_SIGN_ONE_LINER, autoSignStarted: false };
}

export async function submitSignedTx(minepoa, signed, { approve, dryRun = true, send, signal, timeoutMs = FILL_SUBMIT_TIMEOUT_MS, receiptSigner, autoSign, autoSignOptions } = {}) {
  if (!signed || typeof signed !== "object" || !signed.sig) throw new TypeError("signed must be a signed PoA tx body (with sig)");
  const txid = await poaTxid(signed);
  const request = { method: "POST", path: "/api/submit", body: { kind: "tx", body: signed } };
  const poll = `/api/receipt/${txid}`;
  const offerHint = signed.type === "swap-offer" && autoSign !== false
    ? { autoSign: null, autoSignHint: "autoSignReceipts(minepoa, { offer: txid, terms: signedOffer, signer: receiptSigner })", autoSignStarted: false }
    : {};
  if (dryRun !== false) return { status: "dry_run", txid, request, poll, sent: false, ...offerHint };
  if (typeof approve !== "function") throw new TypeError("approve is required to submit: nothing is sent without it");
  const a = await approve({ kind: "self-custody-submit", txid, body: signed });
  if (!(a === true || a?.ok === true)) return { status: "declined", txid, request, poll, sent: false, reason: cleanText(a?.reason || "not approved", 200), ...offerHint };
  let result;
  try {
    const data = send ? await send(request) : await minepoa.request("POST", "/api/submit", { body: request.body, signal, maxRetries: 0, timeoutMs });
    const queued = data && typeof data === "object" && data.queued === true;
    result = { status: data?.duplicate === true ? "duplicate" : queued ? "queued" : "accepted", txid, request, poll, sent: true, reply: data ?? null, resend: false };
  } catch (e) {
    const st = e?.status ?? null;
    const status = st != null && st >= 400 && st < 500 && st !== 408 && st !== 429 ? "rejected" : "unknown, poll";
    const reread = status === "unknown, poll" ? await rereadSubmitOutcome(minepoa, { txid, offer: signed.type === "swap-fill" ? signed.offer : null }) : null;
    result = { status, txid, request, poll, sent: true,
      httpStatus: st, nextNonce: e?.body?.next_nonce ?? null, reason: cleanText(String(e?.body?.error || e?.message || e), 200), resend: false,
      ...(reread ? { reread } : {}),
      next: `read GET ${poll} before any retry` };
  }
  if (signed.type === "swap-offer" && result.sent && (result.status === "accepted" || result.status === "queued" || result.status === "duplicate")) {
    return { ...result, ...(await attachAutoSignAfterOffer(minepoa, signed, txid, { receiptSigner, autoSign, autoSignOptions })) };
  }
  return { ...result, ...offerHint };
}

// ---------- S11.5 item 2: self-custody v2 intake client (the only path that submits a signed v2 fill) ----------
/** A v2 self-custody fill is stale once it is older than this many seconds: re-sign with the same proof, your next nonce and a fresh ts. */
export const V2_FILL_MAX_AGE_S = 90;
/** A fill ts further than this ahead of the node clock is treated as a bad clock (refused, not sent): re-sign with a fresh ts. */
export const V2_FILL_CLOCK_SKEW_S = 120;

/**
 * null/undefined -> null (the staleness guard is skipped). A finite number -> floored (so Date.now()/1000's float is accepted, not
 * silently ignored). Any other value (boolean, string, NaN, Infinity, ...) throws: a bad ts must not quietly skip the guard and let a
 * stale fill through.
 */
function coerceFillTs(value, label) {
  if (value === null || value === undefined) return null;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`${label} must be a finite unix-seconds number or null`);
  }
  return Math.floor(value);
}

/** Reference clock in unix seconds: a finite nodeNowTs number is floored and used; anything else falls back to now(). */
function refNowTs(nodeNowTs, now) {
  if (typeof nodeNowTs === "number" && Number.isFinite(nodeNowTs)) return Math.floor(nodeNowTs);
  return Math.floor(now() / 1000);
}

/** Read a go.md code from a v2 reply or error body. Never throws. */
function v2ReplyCode(x) {
  for (const src of [x, x?.body]) {
    if (typeof src === "string") return src;
    if (src && typeof src === "object") {
      for (const k of ["code", "error", "reason"]) {
        const v = src[k];
        if (typeof v === "string" && /^[a-z0-9_]{3,40}$/.test(v)) return v;
      }
    }
  }
  return null;
}

/**
 * S11.5 item 2: the self-custody v2 intake client. POSTs { fill: <your signed swap-fill v2> } to /api/swap-v2-intent and NEVER to
 * /api/submit: a v2 payment made outside the intent path cannot release the escrow and PoA cannot reverse it, so any path that would
 * POST /api/submit is refused here (a hard broadcast guard). At most once, never retried, only when dryRun=false and approve() allows.
 * The SDK holds no key and signs nothing: the caller hands in an already-signed, NOT-broadcast fill; the node broadcasts the payment
 * ONCE and writes the fill. Guards before sending: the fill envelope is validated (validateV2Fill, v: 2 required) and a misshaped fill
 * is refused without sending; when fillTs is given (unix seconds), a fill older than maxFillAgeS (default 90 s) against nodeNowTs (else
 * now()) is "stale" and NOT sent (re-sign with the same proof, your next nonce and a fresh ts), and a fillTs far ahead of the node
 * clock (> V2_FILL_CLOCK_SKEW_S) is refused as clock skew. The payment ref is single-use: a reply of v2_ref_known, v2_offer_reserved or
 * v2_intent_yours reports the refusal with resend false (read the public intent status, do not resend). v2_ref_spent means the ref is
 * single-use across ALL offers (spent, or held on another offer): nothing is reserved, the refusal carries newRef true and steers to
 * signing a NEW payment with a fresh ref (never reuse the ref). The reply is normalized by
 * readV2Intent, exposing idempotentReplay (a safe re-POST of the same fill) and fillErrorKind (temporary: the node retries, keep
 * polling; permanent: re-sign). On a timeout or 5xx the outcome is "unknown, poll": re-read GET /api/swap-v2-intents/<offer>; never
 * resubmit blind. While the intent is unwritten, send no other PoA tx from that address. Nothing is broadcast by this SDK.
 */
export async function submitV2Intent(minepoa, signedFill, { approve, dryRun = true, send, signal, timeoutMs = FILL_SUBMIT_TIMEOUT_MS, fillTs, nodeNowTs, now = Date.now, maxFillAgeS = V2_FILL_MAX_AGE_S } = {}) {
  const v = validateV2Fill(signedFill);
  if (!v.ok) throw new SwapValidationError("will not submit a v2 intent with a misshaped signed fill", { issues: v.issues });
  const request = buildV2IntentReserve(signedFill);
  // Hard broadcast guard: this client only ever reaches the intent path. A /api/submit here would broadcast the payment outside the
  // intent path, which cannot release the escrow and cannot be reversed. Refuse rather than send.
  if (request.path !== V2_INTENT.selfCustodyPath || request.path.includes("/api/submit")) {
    throw new Error("refusing to submit a v2 fill anywhere but the intent path (never /api/submit): a v2 payment outside the intent path cannot release the escrow and PoA cannot reverse it");
  }
  const offer = signedFill?.offer ?? null;
  const poll = offer ? v2IntentStatusPath(offer) : null;
  const base = { offer, request, poll, sent: false, resend: false };
  const fillTsNum = coerceFillTs(fillTs, "fillTs");
  if (fillTsNum !== null) {
    const refNow = refNowTs(nodeNowTs, now);
    const age = refNow - fillTsNum;
    if (age > maxFillAgeS) {
      return { ...base, status: "stale", resign: true, ageS: age,
        reason: `the signed fill is ${age}s old (over ${maxFillAgeS}s): re-sign with the same proof, your next nonce and a fresh ts, then submit` };
    }
    if (age < -V2_FILL_CLOCK_SKEW_S) {
      return { ...base, status: "clock_skew", resign: true, ageS: age,
        reason: `the signed fill ts is ${-age}s ahead of the node clock (over ${V2_FILL_CLOCK_SKEW_S}s): re-sign with a fresh ts, then submit` };
    }
  }
  if (dryRun !== false) return { ...base, status: "dry_run" };
  if (typeof approve !== "function") throw new TypeError("approve is required to submit a v2 intent: nothing is sent without it");
  const a = await approve({ kind: "self-custody-v2-intent", offer });
  if (!(a === true || a?.ok === true)) return { ...base, status: "declined", reason: cleanText(a?.reason || "not approved", 200) };
  let data;
  try {
    data = send ? await send(request) : await minepoa.request("POST", request.path, { body: request.body, signal, maxRetries: 0, timeoutMs });
  } catch (e) {
    const st = e?.status ?? null;
    const code = v2ReplyCode(e) ?? v2ReplyCode(e?.body);
    const rejected = st != null && st >= 400 && st < 500 && st !== 408 && st !== 429;
    if (code && code in V2_RESERVE_CODES) {
      const newRef = code === "v2_ref_spent";
      return { ...base, sent: true, status: code, httpStatus: st, resend: false, reason: V2_RESERVE_CODES[code], ...(newRef ? { newRef: true } : {}),
        next: newRef ? "sign a NEW payment (a fresh ref) and resubmit; this ref is single-use across all offers, never resend it"
          : poll ? `read GET ${poll} for the live intent state; do not resend` : "read the public intent state; do not resend" };
    }
    const status = rejected ? "rejected" : "unknown, poll";
    let reread = null;
    if (status === "unknown, poll" && poll) { const r = await readJson(minepoa, poll); reread = r.ok ? readV2Intent(r.body) : null; }
    return { ...base, sent: true, status, httpStatus: st, paused: isV2Paused(e) || isV2Paused(e?.body),
      reason: cleanText(String(e?.body?.error || e?.message || e), 200),
      ...(reread ? { reread } : {}),
      next: poll ? `read GET ${poll} before any retry; never resubmit blind` : "read the public intent state before any retry" };
  }
  const intent = readV2Intent(data);
  const code = v2ReplyCode(data);
  if (code && code in V2_RESERVE_CODES) {
    const newRef = code === "v2_ref_spent";
    return { ...base, sent: true, status: code, intent, reason: V2_RESERVE_CODES[code], ...(newRef ? { newRef: true } : {}),
      next: newRef ? "sign a NEW payment (a fresh ref) and resubmit; this ref is single-use across all offers, never resend it"
        : poll ? `read GET ${poll} for the live intent state; do not resend` : "read the public intent state; do not resend" };
  }
  const status = intent.idempotentReplay ? "duplicate" : (intent.state || "accepted");
  return { ...base, sent: true, status, reply: data ?? null, intent,
    next: poll ? `poll GET ${poll} for the intent state (reserved, broadcast, landed); never resubmit blind` : "poll the public intent state; never resubmit blind" };
}

// ---------- maker release receipt (single offer, single ref) ----------
/**
 * The maker release receipt message, exactly as the engine verifies it (poa-cli externalReceiptMsg):
 * "poa-swapfill-v1:" + canonical({ chain_id, offer, maker, taker, poa_amount, want_chain, want_asset, want_amount, want_to, expires_ts, ref }).
 * offer: the offer row or offer tx body { maker, amount, want: { chain, asset, amount, to }, expires_ts }. amount may be a POA decimal string
 * (tx body) or micros (pass amountMicros). The receipt is signed by the key behind want.to (Solana ed25519, or EVM EIP-191).
 */
export function receiptMessage({ offer, offerId, taker, ref, chainId = POA_CHAIN_ID, amountMicros } = {}) {
  const o = offer && typeof offer === "object" ? (offer.body && typeof offer.body === "object" ? offer.body : offer) : null;
  if (!o) throw new TypeError("offer is required");
  const id = offerId ?? o.offer_id ?? o.id;
  if (!HEX64.test(String(id || ""))) throw new TypeError("offerId must be a 64-hex offer id");
  const maker = typeof o.maker === "string" ? o.maker : o.maker?.addr ?? o.from;
  if (!POA_ADDR.test(String(maker || ""))) throw new TypeError("offer.maker must be a poa1 address");
  if (!POA_ADDR.test(String(taker || ""))) throw new TypeError("taker must be a poa1 address");
  if (typeof ref !== "string" || !ref) throw new TypeError("ref (the intent's payment ref) is required");
  const w = o.want || {};
  const wantTo = w.to ?? o.pay_to;
  if (!w.chain || !w.asset || w.amount == null || !wantTo) throw new TypeError("offer.want { chain, asset, amount, to } is required");
  const expires = o.expires_ts ?? o.expiresTs;
  if (!Number.isInteger(expires)) throw new TypeError("offer.expires_ts must be an integer");
  const micros = amountMicros != null ? String(amountMicros) : poaToMicros(o.amount ?? o.poa_locked ?? o.poa);
  const msg = "poa-swapfill-v1:" + poaCanonical({
    chain_id: chainId, offer: id, maker, taker, poa_amount: microsToPoa(micros),
    want_chain: w.chain, want_asset: w.asset, want_amount: String(w.amount), want_to: wantTo, expires_ts: expires, ref,
  });
  return msg;
}

/** The documented self-custody receipt route (go.md: "self-custody makers POST a locally-signed receipt to /api/swap-receipt"). */
export const SELF_CUSTODY_RECEIPT_ROUTE = Object.freeze({
  method: "POST", path: "/api/swap-receipt", documented: true, inOpenapi: false, bodyConfirmed: false,
  signedBy: "the key behind offer.want.to (Solana ed25519 raw message, or EVM EIP-191 personal_sign)",
  message: "poa-swapfill-v1: + canonical({chain_id, offer, maker, taker, poa_amount, want_chain, want_asset, want_amount, want_to, expires_ts, ref})",
});

/**
 * Maker side, self-custody: prepare and sign the release receipt for exactly ONE intent (offer, ref) through the caller's receipt signer hook.
 * Guards (0.6.8): reads minepoa /api/swap-intents/<offer> once; the multi-intent view orders candidates by first taker; when the named ref is not the
 * first taker's, or the intents read failed, status is "blocked" and the hook is NOT called (pass allowLater: true only as the maker's explicit choice).
 * The SDK never calls the unscoped GET /api/hosted/swap-pending-receipts. Nothing is posted: the result carries the signed receipt and the
 * POST /api/swap-receipt request shape for postSignedReceipt().
 */
export async function signOfferReceipt(minepoa, { offer, offerId, ref, taker, receiptSigner, chainId, allowLater = false, intentsRead, nowTs, now = Date.now, signal } = {}) {
  const id = offerId ?? (typeof offer === "string" ? offer : offer?.offer_id ?? offer?.id);
  if (!HEX64.test(String(id || ""))) throw new TypeError("offerId must be a 64-hex offer id");
  if (typeof ref !== "string" || !ref) throw new TypeError("ref is required: the single-offer receipt path signs one named intent");
  checkSignerHook(receiptSigner, { needAddress: false });
  const ir = intentsRead || await readOfferIntents(minepoa, id, signal);
  const mv = multiIntentView(ir);
  const row = mv.candidates.find((c) => c.ref === ref) || null;
  const firstRef = mv.firstTaker?.ref ?? null;
  const reasons = [];
  if (!ir.read) reasons.push(ir.warming ? "intents_warming: minepoa intents read is warming; retry later, do not sign" : "intents_unreadable: could not read minepoa intents; do not sign");
  else if (!row) reasons.push("intent_not_on_offer: the ref is not an intent on this offer");
  if (ir.read && firstRef && firstRef !== ref && !allowLater) reasons.push(`multi_intent: the named intent is not the first taker's (first: ${firstRef.slice(0, 8)}); sign only the first taker's`);
  const view = { offer: id, ref, multiIntent: mv.multiIntent, intentCount: mv.intentCount, candidates: mv.candidates, firstTaker: mv.firstTaker, recommend: mv.recommend,
    requestedIsFirst: row && firstRef ? firstRef === ref : null, scoped: true, unscopedRouteCalled: false };
  if (reasons.length) return { ...view, status: "blocked", signed: false, receipt: null, request: null, reasons };
  const takerAddr = taker ?? row?.taker;
  let offerRow = typeof offer === "object" ? offer : null;
  if (!offerRow) {
    const r = await readJson(minepoa, `/api/swaps/${id}`);
    offerRow = r.ok ? pickOffer(r.body, id) : null;
    if (!offerRow) return { ...view, status: "blocked", signed: false, receipt: null, request: null, reasons: ["offer_unreadable: could not read the offer row to build the receipt message"] };
  }
  // WS32: a v1 offer inside the 900 s receipt cutoff cannot have its receipt broadcast; block before calling the signer hook. v2 keeps its
  // own cutoff. When the offer row carries no expires_ts the cutoff cannot be checked, so sign as before but carry a warning.
  const ob = offerRow && typeof offerRow === "object" && offerRow.body && typeof offerRow.body === "object" ? offerRow.body : offerRow;
  const expiresTs = ob && Number.isInteger(ob.expires_ts) ? ob.expires_ts : null;
  const nowS = Number.isInteger(nowTs) ? nowTs : Math.floor(now() / 1000);
  let cutoffWarning = null;
  if (expiresTs == null) cutoffWarning = "no_expires_ts: the offer row has no expires_ts; the 900 s receipt cutoff could not be checked";
  else if (!isSwapV2Offer(offerRow) && (expiresTs - nowS) <= V1_RECEIPT_CUTOFF_S) {
    return { ...view, status: "blocked", signed: false, receipt: null, request: null, reasons: [`receipt_cutoff: the offer is inside the ${V1_RECEIPT_CUTOFF_S} s receipt cutoff; do not sign a release receipt (the node will not broadcast it)`] };
  }
  const message = receiptMessage({ offer: offerRow, offerId: id, taker: takerAddr, ref, chainId: chainId ?? POA_CHAIN_ID });
  const sig = await callHook(receiptSigner, { kind: "swap-receipt", offer: id, ref, taker: takerAddr, algorithm: receiptSigner.algorithm ?? "ed25519",
    scheme: "poa-swapfill-v1", encoding: "utf8", message, bytes: utf8(message) });
  if (!sig) return { ...view, status: "declined", signed: false, receipt: null, request: null, reasons: ["the receipt signer declined"] };
  const receipt = { offer: id, ref, recv_sig: sig };
  return { ...view, status: "signed", signed: true, receipt, message, warning: cutoffWarning,
    request: { method: "POST", path: "/api/swap-receipt", body: { offer: id, ref, recv_sig: sig },
    note: "documented in go.md for self-custody makers. Unauthenticated probe Dec 4 08:16 PT: the route exists (400 unknown or closed offer for an empty body, no 401). Body fields are not in openapi.yaml (unconfirmed)." },
    reasons: [] };
}

function pickOffer(body, id) {
  if (!body || typeof body !== "object") return null;
  if (Array.isArray(body)) return body.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  for (const k of ["offer", "swap", "row"]) if (body[k] && typeof body[k] === "object") return body[k];
  if (Array.isArray(body.offers)) return body.offers.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  if (Array.isArray(body.swaps)) return body.swaps.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  return body;
}

/**
 * Post a locally signed receipt for one intent to POST /api/swap-receipt. Sent at most once, only when dryRun is false and approve() allows it.
 * The reply is classified with the 0.6.8 checkinOutcome: a timeout or missing body is "unknown, poll" with resend false.
 */
export async function postSignedReceipt(minepoa, receipt, { approve, dryRun = true, send, signal } = {}) {
  if (!receipt || !HEX64.test(String(receipt.offer || "")) || typeof receipt.ref !== "string" || typeof receipt.recv_sig !== "string") throw new TypeError("receipt { offer, ref, recv_sig } is required");
  const request = { method: "POST", path: "/api/swap-receipt", body: { offer: receipt.offer, ref: receipt.ref, recv_sig: receipt.recv_sig } };
  if (dryRun !== false) return { status: "dry_run", request, sent: false, resend: false };
  if (typeof approve !== "function") throw new TypeError("approve is required to post a receipt");
  const a = await approve({ kind: "self-custody-receipt", offer: receipt.offer, ref: receipt.ref });
  if (!(a === true || a?.ok === true)) return { status: "declined", request, sent: false, resend: false };
  let reply = null, error = null;
  try { reply = send ? await send(request) : await minepoa.request("POST", "/api/swap-receipt", { body: request.body, signal, maxRetries: 0 }); }
  catch (e) { error = e; reply = e?.body ?? null; }
  // WS32: a known swap refusal (a 4xx, or the named 503 warming) is a "refused" verdict with the table entry and resend false, instead of
  // the old "unknown, poll". Timeouts and other 5xx stay "unknown, poll" (checkinOutcome).
  const st = error?.status ?? null;
  const sr = readSwapRefusal(error ? (error.body ?? reply) : reply, { status: st });
  if (error && sr.known && (st === 503 || (st != null && st >= 400 && st < 500))) {
    return { status: "refused", request, sent: true, reply, refusal: sr, resend: false,
      next: sr.action || "do not pay; read the public swap state, do not resend" };
  }
  const outcome = checkinOutcome({ offer: receipt.offer, reply, error });
  return { status: outcome.outcome, request, sent: true, reply, outcome, resend: false,
    next: "poll receipt state: read minepoa GET /api/swap-intents/<offer> (receipt_ready) for this ref; never resend blind" };
}

// ---------- taker side: coordinated self-custody take ----------
/** Step 1 request: register the taker's SIGNED (not broadcast) external payment. Body { offer, signed_tx }. */
export function intentRequest({ offer, signedTx } = {}) {
  if (!HEX64.test(String(offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
  if (typeof signedTx !== "string" || !signedTx) throw new TypeError("signedTx (base64 Solana tx or 0x raw EVM tx, signed and not broadcast) is required");
  return { method: "POST", path: "/api/hosted/swap-intent", body: { offer, signed_tx: signedTx } };
}

// ---------- receipt verification (team #120, minepoa operator, Dec 4 09:03 and 09:14 PT) ----------
export const RECEIPT_NOT_VERIFIED = "receipt_not_verified";
export const RECV_SIG_REQUIRED = "recv_sig_required";

/**
 * Verify a maker release receipt the taker holds (local, no network). The message is rebuilt from the offer terms:
 * poa-swapfill-v1: + canonical({chain_id, offer, maker, taker, poa_amount, want_chain, want_asset, want_amount, want_to, expires_ts, ref}).
 * verified is true only when recv_sig is a valid signature by the key behind offer.want.to over exactly that message (Solana ed25519).
 * 0.7.4: EVM (ethereum, base) receipts are EIP-191 personal_sign by the want.to 0x address and are verified too. Other chains: verified null.
 */
export function verifyOfferReceipt({ offer, offerId, ref, taker, receipt, recvSig, chainId = POA_CHAIN_ID } = {}) {
  const sig = recvSig ?? (typeof receipt === "string" ? receipt : receipt?.recv_sig ?? receipt?.recvSig);
  const base = { verified: false, reason: null, signer: null, message: null, offer: null, ref: ref ?? null, taker: taker ?? null };
  const o = offer && typeof offer === "object" ? (offer.body && typeof offer.body === "object" ? offer.body : offer) : null;
  const id = offerId ?? o?.offer_id ?? o?.id ?? (typeof offer === "string" ? offer : null);
  base.offer = id ?? null;
  if (!o) return { ...base, reason: "offer_terms_missing: pass the offer row (maker, amount, want, expires_ts)" };
  if (!HEX64.test(String(id || ""))) return { ...base, reason: "offerId must be a 64-hex offer id" };
  if (typeof ref !== "string" || !ref) return { ...base, reason: "ref is required" };
  if (!POA_ADDR.test(String(taker || ""))) return { ...base, reason: "taker must be a poa1 address" };
  if (typeof sig !== "string" || !sig) return { ...base, reason: "no receipt: the taker does not hold a recv_sig" };
  let message;
  try { message = receiptMessage({ offer: o, offerId: id, taker, ref, chainId }); }
  catch (e) { return { ...base, reason: `offer_terms_missing: ${cleanText(String(e?.message || e), 120)}` }; }
  const w = o.want || {};
  const wantTo = w.to ?? o.pay_to;
  const chain = String(w.chain || "").toLowerCase();
  const out = { ...base, signer: wantTo ?? null, message, chain };
  if (isEvmChain(chain)) {
    // 0.7.4 ETH leg: EIP-191 personal_sign by the want.to 0x address, verified locally (pure JS secp256k1 recovery).
    let okE = false;
    try { okE = verifyEip191(message, sig, String(wantTo)); } catch { okE = false; }
    return { ...out, verified: okE, reason: okE ? null : "recv_sig does not verify (EIP-191) against the want.to address for this offer, ref and terms" };
  }
  if (chain && !/^(solana)$/.test(chain)) return { ...out, verified: null, reason: `receipt_verify_unsupported_chain: ${chain} receipts are not verified by the SDK` };
  let ok = false;
  try { ok = ed25519Verify(base58Decode(String(wantTo)), base58Decode(sig), utf8(message)); } catch { ok = false; }
  return { ...out, verified: ok, reason: ok ? null : "recv_sig does not verify against the want.to key for this offer, ref and terms" };
}

/**
 * Taker side, self-custody payment gate (0.6.8 other_taker_intent guard, plus receipt verification).
 * Self-custody take (team #120, confirmed by the Round 17 live buys): a self-custody taker cannot use /api/hosted/swap-intent (hosted credential required). It pays on
 * the other chain itself, then submits a swap-fill through POST /api/submit with proof.recv_sig (required on mainnet).
 * go is true only when the taker HOLDS a receipt whose recv_sig verifies against the want.to key and the exact offer, ref and terms,
 * no other taker's intent is signed or broadcast, and the offer is open. A verifying receipt blocks the maker's cancel and the auto-refund.
 * Nobody should pay before holding a verifying receipt. Read only; nothing is sent.
 */
export async function selfCustodyBroadcastGate(minepoa, { offer, ref, taker, receipt, recvSig, receiptReply, offerRow, chainId, nowTs, now = Date.now, signal } = {}) {
  if (!HEX64.test(String(offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
  if (typeof ref !== "string" || !ref) throw new TypeError("ref is required");
  const ir = await readOfferIntents(minepoa, offer, signal);
  const or = await readJson(minepoa, `/api/swaps/${offer}`);
  const row = offerRow ?? (or.ok ? pickOffer(or.body, offer) : null);
  const offerState = offerStateOfRow(or.ok ? or.body : null, offer);
  const otc = otherTakerIntentCheck(ir.intents, { ref, taker, read: ir.read, warming: ir.warming, offerState });
  const mine = ir.intents.find((x) => x.ref === ref) || null;
  const rv = verifyOfferReceipt({ offer: row, offerId: offer, ref, taker, receipt, recvSig, chainId: chainId ?? POA_CHAIN_ID });
  // WS32: the pure pay gate reads the receipt reply (or the receipt object) for do_not_pay and applies the v1 900 s cutoff from the
  // offer row expires_ts. go is false on any do-not-pay signal or the cutoff. v2 keeps its own cutoff (not applied here).
  const rowBody = row && typeof row === "object" && row.body && typeof row.body === "object" ? row.body : row;
  const expiresTs = rowBody && Number.isInteger(rowBody.expires_ts) ? rowBody.expires_ts : null;
  const nowS = Number.isInteger(nowTs) ? nowTs : Math.floor(now() / 1000);
  const gateReply = receiptReply ?? (receipt && typeof receipt === "object" ? receipt : {});
  const payGate = receiptPayGate(gateReply, { expiresTs: expiresTs ?? undefined, nowTs: nowS, offerVersion: isSwapV2Offer(row) ? 2 : undefined });
  const reasons = [];
  if (rv.verified !== true) reasons.push(`${RECEIPT_NOT_VERIFIED}: ${rv.reason || "receipt not verified"}; do not pay before holding a verifying receipt`);
  if (payGate.payOk === false) reasons.push(`pay_gate ${payGate.reason}: ${payGate.next}`);
  if (!otc.ok) reasons.push(otc.detail);
  if (mine && mine.broadcast === true) reasons.push("your payment is already broadcast: go to the fill, do not broadcast again");
  const go = reasons.length === 0;
  return { go, offer, ref, taker: taker ?? null, receiptVerified: rv.verified === true, receiptCheck: rv, payGate, intent: mine, otherTakerIntent: otc, offerState,
    intentsRead: { read: ir.read, warming: ir.warming }, experimental: true,
    fill: { method: "POST", path: "/api/submit", note: "after your external payment lands: build the swap-fill with buildSelfCustodyFill (proof.recv_sig required on mainnet), sign with your hook, submit once" },
    broadcastRequest: { method: "GET", path: "/api/hosted/swap-broadcast", query: { offer, ref }, note: "hosted route only; a self-custody taker broadcasts its own signed external payment on its chain, only when go is true" },
    reasons, sent: false };
}

// WS34 item 4 (0.10.2): the per-chain v2 fill cutoff (seconds), matching poascan/swapv2.py V2_CUTOFF_S. An offer expiring
// within this window (or already past) is inside the cutoff and must not be filled. An unknown chain has no cutoff.
const V2_FILL_CUTOFF_S = { solana: 900, ethereum: 3600, base: 3600 };
const V2_HOLD_STATES = new Set(["reserved", "broadcast", "landed"]);

/**
 * WS34 item 4 (0.10.2): fail-closed safety check for a v2 self-custody fill when the caller supplies an offerRow. Returns
 * a SwapV2UnsupportedError reason string, or null when the row is safe to build. Pure: reads only the offer row fields;
 * never signs, holds a key, broadcasts or logs proof.raw. Reasons (in order): offer_not_open (status present and not
 * "open"); offer_not_takeable (takeable === false); offer_reserved (reservation_state reserved/broadcast/landed, or
 * reservation_stale === true); offer_inside_cutoff (expires_ts within the chain cutoff of now, or past); offer_expiry_unknown
 * (expires_ts missing on a v2 row); chain_mismatch (proof.chain present and different from the offer row's chain,
 * case-insensitive). With no offerRow the caller skips this (behavior unchanged from 0.10.1).
 */
export function v2FillOfferRowReason(offerRow, { proofChain, now } = {}) {
  if (!offerRow || typeof offerRow !== "object") return null;
  const body = offerRow.body && typeof offerRow.body === "object" ? offerRow.body : offerRow;
  const status = offerRow.status;
  if (status !== undefined && status !== null && status !== "open") return "offer_not_open";
  if (offerRow.takeable === false) return "offer_not_takeable";
  if (V2_HOLD_STATES.has(offerRow.reservation_state) || offerRow.reservation_stale === true) return "offer_reserved";
  const chain = String(offerRow.chain ?? body.chain ?? "").toLowerCase();
  const cutoff = V2_FILL_CUTOFF_S[chain];
  const expiresTs = offerRow.expires_ts ?? body.expires_ts;
  const nowS = Math.floor((typeof now === "number" ? now : Date.now()) / 1000);
  if (expiresTs !== undefined && expiresTs !== null) {
    if (cutoff !== undefined && (Number(expiresTs) - nowS) <= cutoff) return "offer_inside_cutoff";
  } else {
    return "offer_expiry_unknown";
  }
  if (proofChain !== undefined && proofChain !== null && String(proofChain) !== "" && chain
      && String(proofChain).toLowerCase() !== chain) return "chain_mismatch";
  return null;
}

/**
 * Build the unsigned self-custody swap-fill tx for POST /api/submit. proof.recv_sig is REQUIRED (mainnet: without it the fill never releases).
 * When offer terms are passed (offerRow), recv_sig must verify against the want.to key for this offer, ref and taker, else blocked.
 * Returns { ok: false, reason: "recv_sig_required" | "receipt_not_verified" } when blocked. Nothing is signed or sent.
 */
export async function buildSelfCustodyFill(minepoa, { signer, from, offer, chain, ref, recvSig, receipt, taker, offerRow, nonce, cid, ts, now = Date.now, chainId, v, raw, proof, offerVersionCache } = {}) {
  // 0.10.1 (WS33 item 2): build the v2 fill instead of refusing it when the call is v2 (v: 2, raw/proof.raw, or a v2
  // offerRow). recv_sig is not used on a v2 fill (refused, never dropped). The built fill goes to the intent path
  // (POST /api/swap-v2-intent) via buildV2IntentReserve, never to POST /api/submit; the payment is signed, not broadcast.
  // WS33 item 6: any v other than 2 is refused with v2_unknown_version, matching buildUnsignedTx/classifyV2Build. Before
  // this guard, v: 3 with no raw fell through to a v1 recv_sig fill, and v: 3 with raw was silently rebuilt as v2.
  if (v !== undefined && v !== 2 && v !== "2")
    throw new SwapV2UnsupportedError("unknown swap version on a self-custody builder; the node answers v2_unknown_version", { reason: "v2_unknown_version" });
  const wantsV2 = v === 2 || v === "2" || raw !== undefined
    || (proof && typeof proof === "object" && proof.raw !== undefined) || isSwapV2Offer(offerRow);
  if (wantsV2) {
    if (recvSig !== undefined)
      throw new SwapV2UnsupportedError("recv_sig is not used on a v2 fill; the node answers v2_bad_request", { reason: "v2_bad_request" });
    // WS34 item 4 (0.10.2): when offer terms are supplied, fail closed BEFORE building if the offer is not open/takeable,
    // is reserved or reservation-stale, is inside its chain cutoff or has an unknown expiry, or the proof chain differs.
    // No offerRow: behavior unchanged from 0.10.1. Nothing is signed; proof.raw is never read or logged here.
    if (offerRow) {
      const pchain = (proof && typeof proof === "object" && proof.chain !== undefined) ? proof.chain : chain;
      const reason = v2FillOfferRowReason(offerRow, { proofChain: pchain, now: typeof now === "function" ? now() : now });
      if (reason) throw new SwapV2UnsupportedError(`v2 fill refused by the offer-row safety check (${reason}); do not pay`, { reason });
    }
    const built = await buildUnsignedTx(minepoa, { type: "swap-fill", signer, from, offer, v: 2,
      proof: proof && typeof proof === "object" ? proof : { chain, ref, raw }, nonce, cid, ts, now });
    return { ...built, offerRow: offerRow ?? null, experimental: true };
  }
  // S11.4(a): the offerRow above may be a /api/swaps row that carries no v/release, so the pure check cannot confirm v1. For a live
  // take (a usable minepoa client), resolve the version from the signed offer body at /api/explorer/tx/<offer> and never assume v1 when it is unknown.
  if (offer && minepoa && typeof minepoa.read === "function") {
    const ver = await resolveOfferVersion(minepoa, offer, offerVersionCache ?? _offerVersionCache);
    if (!ver.read) {
      return { ok: false, reason: "swap_v2_unverified", offerRow, unsigned: null,
        detail: "could not read the offer version at /api/explorer/tx to confirm swap v1; refusing to build a v1-shaped fill that could lose funds on a v2 offer. Retry when minepoa is reachable, or take it through the node intent path (POST /api/swap-v2-intent)." };
    }
    if (ver.isV2) {
      return { ok: false, reason: "swap_v2_unsupported", offerRow, unsigned: null,
        detail: "this offer is swap v2 (attested release) per /api/explorer/tx; this SDK version does not build the v2 fill yet. Take it through the node intent path (POST /api/swap-v2-intent)." };
    }
  }
  const sig = recvSig ?? (typeof receipt === "string" ? receipt : receipt?.recv_sig ?? receipt?.recvSig);
  if (typeof sig !== "string" || !sig) {
    return { ok: false, reason: RECV_SIG_REQUIRED, unsigned: null,
      detail: "proof.recv_sig is required on mainnet: without it the fill never releases. Hold the maker's verifying receipt before you pay." };
  }
  let receiptCheck = null;
  if (offerRow) {
    receiptCheck = verifyOfferReceipt({ offer: offerRow, offerId: offer, ref, taker: taker ?? from ?? signer?.address, recvSig: sig, chainId: chainId ?? POA_CHAIN_ID });
    if (receiptCheck.verified !== true) return { ok: false, reason: RECEIPT_NOT_VERIFIED, receiptCheck, unsigned: null };
  }
  const built = await buildUnsignedTx(minepoa, { type: "swap-fill", signer, from, offer, chain, ref, recvSig: sig, nonce, cid, ts, now });
  return { ...built, receiptCheck, experimental: true };
}
