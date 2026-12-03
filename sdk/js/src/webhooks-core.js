// Verify webhook deliveries. POAScan: X-POAScan-Signature is sha256=<hex HMAC-SHA256(secret, timestamp + "." + raw body)>.
// POASwap: same HMAC. POASwap-Signature is t=<ts>,sha256=<hex> on every delivery (preferred); the legacy X-POASwap-Signature is sha256=<hex> with X-POASwap-Timestamp, or t=<ts>,sha256=<hex>.
export const TOLERANCE_S = 300;
export class SignatureError extends Error { constructor(m) { super(m); this.name = "SignatureError"; } }

const enc = new TextEncoder();
const toBytes = (b) => (typeof b === "string" ? enc.encode(b) : b instanceof Uint8Array ? b : new Uint8Array(b));
const hex = (buf) => Array.from(new Uint8Array(buf), (x) => x.toString(16).padStart(2, "0")).join("");

// WebCrypto: global in Node 20+, Deno, Bun, workers and browsers. This file imports nothing from Node, so the browser entry can bundle it.
// The Node entry (webhooks.js) calls useSubtle() so Node 18, where crypto is not global, still works.
let fallback = null;
export const useSubtle = (f) => { fallback = f; };
const subtle = async () => {
  const S = globalThis.crypto?.subtle || (fallback && (await fallback()));
  if (!S) throw new SignatureError("WebCrypto (crypto.subtle) is not available here");
  return S;
};

export async function sign(secret, timestamp, body) {
  const S = await subtle();
  const key = await S.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const head = enc.encode(String(timestamp) + ".");
  const b = toBytes(body);
  const msg = new Uint8Array(head.length + b.length);
  msg.set(head); msg.set(b, head.length);
  return "sha256=" + hex(await S.sign("HMAC", key, msg));
}

function same(a, b) {
  let d = a.length ^ b.length;
  for (let i = 0; i < Math.max(a.length, b.length); i++) d |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  return d === 0;
}

/** Resolves true, or throws SignatureError. body must be the raw bytes or string you received. */
export async function verifyWebhookSignature(secret, body, signature, timestamp, { tolerance = TOLERANCE_S, now = Date.now() / 1000 } = {}) {
  if (!secret || !signature || timestamp === undefined || timestamp === null || timestamp === "") throw new SignatureError("missing signature, timestamp or secret");
  const ts = Number.parseInt(String(timestamp), 10);
  if (!Number.isFinite(ts)) throw new SignatureError("bad timestamp");
  if (tolerance && Math.abs(now - ts) > tolerance) throw new SignatureError("timestamp outside the tolerance window");
  if (!same(await sign(secret, ts, body), String(signature).trim())) throw new SignatureError("signature does not match");
  return true;
}

/** Verify, then return the parsed event. headers: a Headers object or a plain object. */
export async function parseWebhookEvent(secret, body, headers, opts = {}) {
  const get = (n) => (typeof headers?.get === "function" ? headers.get(n) : headers?.[n] ?? headers?.[n.toLowerCase()]);
  await verifyWebhookSignature(secret, body, get("X-POAScan-Signature"), get("X-POAScan-Timestamp"), opts);
  return JSON.parse(typeof body === "string" ? body : new TextDecoder().decode(toBytes(body)));
}

function swapParts(signature, timestamp) {
  let sig = String(signature || "").trim();
  let ts = timestamp;
  if (sig.includes(",") || sig.startsWith("t=")) {
    const kv = {};
    for (const part of sig.split(",")) { const i = part.indexOf("="); if (i > 0) kv[part.slice(0, i).trim()] = part.slice(i + 1).trim(); }
    if ("t" in kv) {
      if (timestamp !== undefined && timestamp !== null && timestamp !== "" && String(timestamp).trim() !== kv.t) throw new SignatureError("timestamp header and signature disagree");
      ts = kv.t;
    }
    sig = "sha256=" + (kv.sha256 || "");
  }
  return [sig, ts];
}

/** Resolves true for a valid POASwap delivery in either signature form, or throws SignatureError. */
export async function verifySwapSignature(secret, body, signature, timestamp, opts = {}) {
  const [sig, ts] = swapParts(signature, timestamp);
  return verifyWebhookSignature(secret, body, sig, ts, opts);
}

const hget = (headers, n) => {
  if (typeof headers?.get === "function") return headers.get(n);
  for (const [k, v] of Object.entries(headers || {})) if (k.toLowerCase() === n.toLowerCase()) return v;
  return undefined;
};

// Which header carries the POASwap signature: the shared POASwap-Signature (t=<unix>,sha256=<hex>) when it is present, else the legacy
// X-POASwap-Signature (fills: sha256=<hex> plus X-POASwap-Timestamp; alerts: t=,sha256=). A present but bad POASwap-Signature is rejected, never retried as legacy.
const swapHeaders = (headers) => {
  const shared = hget(headers, "POASwap-Signature");
  if (shared !== undefined && shared !== null && shared !== "") return [shared, undefined];
  return [hget(headers, "X-POASwap-Signature"), hget(headers, "X-POASwap-Timestamp")];
};

/** Verify a POASwap delivery, then return the parsed event. Prefers POASwap-Signature, falls back to X-POASwap-Signature. */
export async function parseSwapEvent(secret, body, headers, opts = {}) {
  await verifySwapSignature(secret, body, ...swapHeaders(headers), opts);
  return JSON.parse(typeof body === "string" ? body : new TextDecoder().decode(toBytes(body)));
}

/** Verify a delivery from either side by its headers. Resolves "scan" or "swap", or throws SignatureError. */
export async function verifyAny(secret, body, headers, opts = {}) {
  const a = hget(headers, "X-POAScan-Signature");
  if (a !== undefined && a !== null) { await verifyWebhookSignature(secret, body, a, hget(headers, "X-POAScan-Timestamp"), opts); return "scan"; }
  const [b, bt] = swapHeaders(headers);
  if (b !== undefined && b !== null) { await verifySwapSignature(secret, body, b, bt, opts); return "swap"; }
  throw new SignatureError("no POAScan or POASwap signature header");
}
