// 0.7.4 ETH leg: pure JS keccak-256, secp256k1 public key recovery and EIP-191 (personal_sign) verification.
// No dependencies and browser safe. Used to verify EVM (ethereum, base) release receipts locally. Verify only: never signs, never holds a key.

const MASK64 = (1n << 64n) - 1n;
const RC = [
  0x0000000000000001n, 0x0000000000008082n, 0x800000000000808an, 0x8000000080008000n, 0x000000000000808bn, 0x0000000080000001n,
  0x8000000080008081n, 0x8000000000008009n, 0x000000000000008an, 0x0000000000000088n, 0x0000000080008009n, 0x000000008000000an,
  0x000000008000808bn, 0x800000000000008bn, 0x8000000000008089n, 0x8000000000008003n, 0x8000000000008002n, 0x8000000000000080n,
  0x000000000000800an, 0x800000008000000an, 0x8000000080008081n, 0x8000000000008080n, 0x0000000080000001n, 0x8000000080008008n];
const ROT = [0, 1, 62, 28, 27, 36, 44, 6, 55, 20, 3, 10, 43, 25, 39, 41, 45, 15, 21, 8, 18, 2, 61, 56, 14];
const rotl = (x, n) => (n === 0 ? x : ((x << BigInt(n)) | (x >> BigInt(64 - n))) & MASK64);

function keccakF(A) {
  for (let r = 0; r < 24; r++) {
    const C = new Array(5);
    for (let x = 0; x < 5; x++) C[x] = A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20];
    for (let x = 0; x < 5; x++) { const D = C[(x + 4) % 5] ^ rotl(C[(x + 1) % 5], 1); for (let y = 0; y < 25; y += 5) A[y + x] ^= D; }
    const B = new Array(25);
    for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) B[y + 5 * ((2 * x + 3 * y) % 5)] = rotl(A[x + 5 * y], ROT[x + 5 * y]);
    for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) A[x + 5 * y] = B[x + 5 * y] ^ ((~B[((x + 1) % 5) + 5 * y] & MASK64) & B[((x + 2) % 5) + 5 * y]);
    A[0] ^= RC[r];
  }
}

const toBytes = (v) => (v instanceof Uint8Array ? v : typeof v === "string" ? new TextEncoder().encode(v) : new Uint8Array(v));

/** keccak-256 (Ethereum, pre-NIST padding) of bytes or a UTF-8 string. Returns Uint8Array(32). */
export function keccak256(data) {
  const msg = toBytes(data);
  const rate = 136;
  const padLen = rate - (msg.length % rate);
  const buf = new Uint8Array(msg.length + padLen);
  buf.set(msg); buf[msg.length] ^= 0x01; buf[buf.length - 1] ^= 0x80;
  const A = new Array(25).fill(0n);
  for (let off = 0; off < buf.length; off += rate) {
    for (let i = 0; i < rate / 8; i++) {
      let lane = 0n;
      for (let b = 7; b >= 0; b--) lane = (lane << 8n) | BigInt(buf[off + i * 8 + b]);
      A[i] ^= lane;
    }
    keccakF(A);
  }
  const out = new Uint8Array(32);
  for (let i = 0; i < 4; i++) { let lane = A[i]; for (let b = 0; b < 8; b++) { out[i * 8 + b] = Number(lane & 0xffn); lane >>= 8n; } }
  return out;
}
export const keccak256Hex = (data) => [...keccak256(data)].map((x) => x.toString(16).padStart(2, "0")).join("");

// secp256k1
const P = 0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2fn;
const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
const G = [0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798n, 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8n];
const mod = (a, m = P) => { const r = a % m; return r >= 0n ? r : r + m; };
function powmod(b, e, m) { let r = 1n; b = mod(b, m); while (e > 0n) { if (e & 1n) r = (r * b) % m; b = (b * b) % m; e >>= 1n; } return r; }
const inv = (a, m = P) => powmod(a, m - 2n, m);
// Jacobian point ops
function dbl([X, Y, Z]) {
  if (Y === 0n) return [0n, 1n, 0n];
  const S = mod(4n * X * Y * Y), M = mod(3n * X * X);
  const X3 = mod(M * M - 2n * S), Y3 = mod(M * (S - X3) - 8n * Y * Y * Y * Y), Z3 = mod(2n * Y * Z);
  return [X3, Y3, Z3];
}
function add(p, q) {
  if (p[2] === 0n) return q; if (q[2] === 0n) return p;
  const [X1, Y1, Z1] = p, [X2, Y2, Z2] = q;
  const U1 = mod(X1 * Z2 * Z2), U2 = mod(X2 * Z1 * Z1), S1 = mod(Y1 * Z2 * Z2 * Z2), S2 = mod(Y2 * Z1 * Z1 * Z1);
  if (U1 === U2) return S1 === S2 ? dbl(p) : [0n, 1n, 0n];
  const H = mod(U2 - U1), R = mod(S2 - S1);
  const X3 = mod(R * R - H * H * H - 2n * U1 * H * H), Y3 = mod(R * (U1 * H * H - X3) - S1 * H * H * H), Z3 = mod(H * Z1 * Z2);
  return [X3, Y3, Z3];
}
function mul(pt, k) { let r = [0n, 1n, 0n], a = [pt[0], pt[1], 1n]; while (k > 0n) { if (k & 1n) r = add(r, a); a = dbl(a); k >>= 1n; } return r; }
function affine([X, Y, Z]) { if (Z === 0n) return null; const zi = inv(Z), z2 = mod(zi * zi); return [mod(X * z2), mod(Y * z2 * zi)]; }
const bytesToBig = (b) => { let n = 0n; for (const x of b) n = (n << 8n) | BigInt(x); return n; };
const bigTo32 = (n) => { const o = new Uint8Array(32); for (let i = 31; i >= 0; i--) { o[i] = Number(n & 0xffn); n >>= 8n; } return o; };

/** Recover the uncompressed public key (x, y) from a 32-byte hash and r, s, recid. Returns null when invalid. */
export function secp256k1Recover(hash, r, s, recid) {
  if (r <= 0n || r >= N || s <= 0n || s >= N || recid < 0 || recid > 3) return null;
  const x = r + (recid >= 2 ? N : 0n);
  if (x >= P) return null;
  const y2 = mod(x * x * x + 7n);
  let y = powmod(y2, (P + 1n) / 4n, P);
  if (mod(y * y) !== y2) return null;
  if ((y & 1n) !== BigInt(recid & 1)) y = P - y;
  const e = mod(bytesToBig(hash), N);
  const ri = inv(r, N);
  const sR = mul([x, y], s), eG = mul(G, mod(-e, N));
  const Q = affine(mul(affine(add(sR, eG)) || [0n, 0n], ri));
  return Q;
}

/** Ethereum address (0x + 40 lowercase hex) of an uncompressed public key point. */
export function addressOfPoint([x, y]) {
  const pub = new Uint8Array(64); pub.set(bigTo32(x), 0); pub.set(bigTo32(y), 32);
  return "0x" + keccak256Hex(pub).slice(-40);
}

/** EIP-191 personal_sign digest: keccak256("\x19Ethereum Signed Message:\n" + len + message). */
export function eip191Hash(message) {
  const m = toBytes(message);
  const pre = new TextEncoder().encode(`\x19Ethereum Signed Message:\n${m.length}`);
  const all = new Uint8Array(pre.length + m.length); all.set(pre); all.set(m, pre.length);
  return keccak256(all);
}

const B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function sigBytes(sig) {
  if (sig instanceof Uint8Array) return sig;
  const s = String(sig || "").trim();
  if (/^(0x)?[0-9a-fA-F]{130}$/.test(s)) { const h = s.replace(/^0x/, ""); return Uint8Array.from(h.match(/../g).map((x) => parseInt(x, 16))); }
  if (/^[1-9A-HJ-NP-Za-km-z]+$/.test(s)) {
    let n = 0n; for (const c of s) n = n * 58n + BigInt(B58.indexOf(c));
    const out = []; while (n > 0n) { out.unshift(Number(n % 256n)); n /= 256n; }
    for (const c of s) { if (c === "1") out.unshift(0); else break; }
    return new Uint8Array(out);
  }
  return null;
}

/** Recover the signer address of an EIP-191 signature (65 bytes r||s||v, hex with or without 0x, or base58). v may be 0/1 or 27/28. */
export function eip191Recover(message, signature) {
  const b = sigBytes(signature);
  if (!b || b.length !== 65) return null;
  const r = bytesToBig(b.slice(0, 32)), s = bytesToBig(b.slice(32, 64));
  let v = b[64]; if (v >= 27) v -= 27;
  if (v > 1) return null;
  if (s > N / 2n) return null;   // low-s only (EIP-2)
  const Q = secp256k1Recover(eip191Hash(message), r, s, v);
  return Q ? addressOfPoint(Q) : null;
}

export const EVM_ADDR = /^0x[0-9a-fA-F]{40}$/;
/** True when signature is a valid EIP-191 signature over message by address (case-insensitive compare). */
export function verifyEip191(message, signature, address) {
  if (!EVM_ADDR.test(String(address || ""))) return false;
  const got = eip191Recover(message, signature);
  return !!got && got.toLowerCase() === String(address).toLowerCase();
}

/** Chains whose receipts are EIP-191 and whose pay-to is a 0x address. */
export const EVM_CHAINS = Object.freeze(["ethereum", "base"]);
export const isEvmChain = (chain) => EVM_CHAINS.includes(String(chain || "").toLowerCase());

/**
 * Check that an EVM native payment landed: reads the tx and its receipt through a caller-supplied JSON-RPC call(method, params).
 * Returns { landed, reason, to, valueWei, blockNumber }. landed is true only when the tx succeeded (status 0x1), went to payTo and carried
 * at least amountWei. Read only.
 */
export async function evmPaymentLanded(rpc, { txHash, payTo, amountWei } = {}) {
  if (typeof rpc !== "function") throw new TypeError("rpc(method, params) is required");
  if (!/^0x[0-9a-fA-F]{64}$/.test(String(txHash || ""))) return { landed: false, reason: "txHash must be 0x + 64 hex" };
  if (!EVM_ADDR.test(String(payTo || ""))) return { landed: false, reason: "payTo must be a 0x address" };
  let tx, rc;
  try { tx = await rpc("eth_getTransactionByHash", [txHash]); rc = await rpc("eth_getTransactionReceipt", [txHash]); }
  catch (e) { return { landed: false, reason: `rpc_error: ${String(e?.message || e).slice(0, 120)}` }; }
  if (!tx) return { landed: false, reason: "tx_not_found" };
  if (!rc) return { landed: false, reason: "tx_pending" };
  const value = BigInt(tx.value ?? "0x0"), want = BigInt(amountWei ?? 0);
  const to = String(tx.to || "").toLowerCase();
  const base = { to, valueWei: value.toString(), blockNumber: rc.blockNumber != null ? Number(BigInt(rc.blockNumber)) : null };
  if (String(rc.status) !== "0x1" && rc.status !== 1) return { ...base, landed: false, reason: "tx_failed" };
  if (to !== String(payTo).toLowerCase()) return { ...base, landed: false, reason: "wrong_pay_to" };
  if (value < want) return { ...base, landed: false, reason: "amount_short" };
  return { ...base, landed: true, reason: null };
}

/** Convert a decimal ETH amount string/number to wei (BigInt), exact for up to 18 decimals. */
export function ethToWei(amount) {
  const s = String(amount).trim();
  if (!/^\d+(\.\d{1,18})?$/.test(s)) throw new TypeError("amount must be a decimal with up to 18 places");
  const [i, f = ""] = s.split(".");
  return BigInt(i) * 10n ** 18n + BigInt((f + "0".repeat(18)).slice(0, 18));
}
