// Verify POAScan webhook deliveries: X-POAScan-Signature is sha256=<hex HMAC-SHA256(secret, timestamp + "." + raw body)>.
export const TOLERANCE_S = 300;
export class SignatureError extends Error { constructor(m) { super(m); this.name = "SignatureError"; } }

const enc = new TextEncoder();
const toBytes = (b) => (typeof b === "string" ? enc.encode(b) : b instanceof Uint8Array ? b : new Uint8Array(b));
const hex = (buf) => Array.from(new Uint8Array(buf), (x) => x.toString(16).padStart(2, "0")).join("");

export async function sign(secret, timestamp, body) {
  const key = await globalThis.crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const head = enc.encode(String(timestamp) + ".");
  const b = toBytes(body);
  const msg = new Uint8Array(head.length + b.length);
  msg.set(head); msg.set(b, head.length);
  return "sha256=" + hex(await globalThis.crypto.subtle.sign("HMAC", key, msg));
}

function same(a, b) {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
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
