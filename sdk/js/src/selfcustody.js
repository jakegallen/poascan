// 0.7.0: additive self-custody option for the coordinated swap flow (minepoa self-custody path, Dec 4 2026).
// The SDK builds canonical UNSIGNED payloads (PoA ledger txs and the maker release receipt message), hands the exact bytes to a
// CALLER-SUPPLIED signer hook, attaches the returned signature and submits only when the caller says so and approve() allows it.
// The SDK never receives, stores or logs a private key: a signer object that carries key material is refused.
// The hosted bearer path (flow.js) is untouched. Browser safe: WebCrypto only, no node: imports.
import { cleanText } from "./errors.js";
import { readOfferIntents, multiIntentView, otherTakerIntentCheck, readOfferState, checkinOutcome } from "./intents.js";

export const POA_CHAIN_ID = "poa-mainnet-1";
const B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const HEX64 = /^[0-9a-f]{64}$/i;
const POA_ADDR = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
const SECRET_KEYS = ["privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk"];

// ---------- canonical JSON, base58, sha256 (same bytes as the minepoa self-custody CLI) ----------
/** Canonical JSON: keys sorted at every level, no spaces, JSON string escaping. Identical to poa-cli.mjs canonical(). */
export function poaCanonical(v) {
  if (Array.isArray(v)) return "[" + v.map(poaCanonical).join(",") + "]";
  if (v && typeof v === "object") return "{" + Object.keys(v).sort().map((k) => JSON.stringify(k) + ":" + poaCanonical(v[k])).join(",") + "}";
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

// ---------- reads: nonce and chain id ----------
// F51 (Dec 4 2026): a minepoa nonce read took 21.5 s. Self-custody reads use a generous 60 s timeout.
export const SELF_CUSTODY_READ_TIMEOUT_MS = 60000;

async function readJson(client, path) {
  try { return { ok: true, body: await client.read(path, { maxRetries: 0, failover: false, timeoutMs: SELF_CUSTODY_READ_TIMEOUT_MS }) }; }
  catch (e) { return { ok: false, status: e?.status ?? null, reason: cleanText(String(e?.message || e), 120) }; }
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
  const f = fieldsFor(type, fields);
  // F50: a self-custody swap-offer is refused by the node unless want.to is the maker's verified chains-map address.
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
  const unsigned = { ...f, from: addr, nonce: nextNonce, parents: [], ts: Number.isInteger(ts) ? ts : Math.floor(now() / 1000), cid: chainId };
  const signingText = poaCanonical(unsigned);
  return { ok: true, unsigned, signingText, signingBytes: utf8(signingText), from: addr, nonce: nextNonce, cid: chainId,
    note: "unsigned: pass to signTx(built, signer). One tx at a time per key; wait for its receipt before the next." };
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
 * approve({ kind: "self-custody-submit", txid, body }) returns true. Returns the receipt poll path. On a timeout the outcome is
 * "unknown, poll": read GET /api/receipt/<txid>; never resubmit blind (an identical body is deduped by the node, but a rebuilt body with a new ts is a new tx).
 */
export async function submitSignedTx(minepoa, signed, { approve, dryRun = true, send, signal } = {}) {
  if (!signed || typeof signed !== "object" || !signed.sig) throw new TypeError("signed must be a signed PoA tx body (with sig)");
  const txid = await poaTxid(signed);
  const request = { method: "POST", path: "/api/submit", body: { kind: "tx", body: signed } };
  const poll = `/api/receipt/${txid}`;
  if (dryRun !== false) return { status: "dry_run", txid, request, poll, sent: false };
  if (typeof approve !== "function") throw new TypeError("approve is required to submit: nothing is sent without it");
  const a = await approve({ kind: "self-custody-submit", txid, body: signed });
  if (!(a === true || a?.ok === true)) return { status: "declined", txid, request, poll, sent: false, reason: cleanText(a?.reason || "not approved", 200) };
  try {
    const data = send ? await send(request) : await minepoa.request("POST", "/api/submit", { body: request.body, signal, maxRetries: 0 });
    const queued = data && typeof data === "object" && data.queued === true;
    return { status: data?.duplicate === true ? "duplicate" : queued ? "queued" : "accepted", txid, request, poll, sent: true, reply: data ?? null, resend: false };
  } catch (e) {
    const st = e?.status ?? null;
    return { status: st != null && st >= 400 && st < 500 && st !== 408 && st !== 429 ? "rejected" : "unknown, poll", txid, request, poll, sent: true,
      httpStatus: st, nextNonce: e?.body?.next_nonce ?? null, reason: cleanText(String(e?.body?.error || e?.message || e), 200), resend: false,
      next: `read GET ${poll} before any retry` };
  }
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
export async function signOfferReceipt(minepoa, { offer, offerId, ref, taker, receiptSigner, chainId, allowLater = false, intentsRead, signal } = {}) {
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
  const message = receiptMessage({ offer: offerRow, offerId: id, taker: takerAddr, ref, chainId: chainId ?? POA_CHAIN_ID });
  const sig = await callHook(receiptSigner, { kind: "swap-receipt", offer: id, ref, taker: takerAddr, algorithm: receiptSigner.algorithm ?? "ed25519",
    scheme: "poa-swapfill-v1", encoding: "utf8", message, bytes: utf8(message) });
  if (!sig) return { ...view, status: "declined", signed: false, receipt: null, request: null, reasons: ["the receipt signer declined"] };
  const receipt = { offer: id, ref, recv_sig: sig };
  return { ...view, status: "signed", signed: true, receipt, message,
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

/**
 * Taker side, self-custody broadcast gate (0.6.8 other_taker_intent guard). Reads minepoa /api/swap-intents/<offer> and the offer state (read only).
 * go is true only when THIS taker's intent (by ref) shows receipt_ready true, is not broadcast, and no other taker's intent is signed or broadcast.
 * Returns the broadcast request described, never sent: for self-custody the taker broadcasts its own signed external payment on its chain.
 */
export async function selfCustodyBroadcastGate(minepoa, { offer, ref, taker, signal } = {}) {
  if (!HEX64.test(String(offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
  if (typeof ref !== "string" || !ref) throw new TypeError("ref is required");
  const ir = await readOfferIntents(minepoa, offer, signal);
  const offerState = await readOfferState(minepoa, offer, signal);
  const otc = otherTakerIntentCheck(ir.intents, { ref, taker, read: ir.read, warming: ir.warming, offerState });
  const mine = ir.intents.find((x) => x.ref === ref) || null;
  const reasons = [];
  if (!otc.ok) reasons.push(otc.detail);
  if (ir.read && !mine) reasons.push("your intent (ref) is not registered on this offer");
  if (mine && mine.receiptReady !== true) reasons.push("the maker receipt is not ready for your intent: do not broadcast");
  if (mine && mine.broadcast === true) reasons.push("your payment is already broadcast: go to the fill, do not broadcast again");
  const go = reasons.length === 0;
  return { go, offer, ref, intent: mine, otherTakerIntent: otc, offerState, intentsRead: { read: ir.read, warming: ir.warming },
    broadcastRequest: { method: "GET", path: "/api/hosted/swap-broadcast", query: { offer, ref }, note: "hosted route; for self-custody, broadcast your own signed external payment only when go is true" },
    reasons, sent: false };
}

