// POASwap swap alerts (spec 1.1.13): typed events, a signed subscribe, replay, pending, an SSE follower with resume, and a webhook check.
// Alerts only read state POASwap already holds. Nothing here signs: subscribeAlerts hands the body to YOUR signer and sends only the signature it returns.
// The subscription secret goes in the Authorization header, never in a URL, and is never logged. Browser safe: no node: imports.
import { PoascanError, Unauthorized, FlowStopped, classifyError, cleanText } from "./errors.js";
import { sseStream } from "./stream.js";
import { verifySwapSignature } from "./webhooks-core.js";

/** Every event type POASwap 1.1.13 sends (the typed union, these names, plus test from POST /swap-alerts/{id}/test). A type this version does not know still comes through, with known false. */
export const ALERT_TYPES = Object.freeze(["offer.listed", "offer.taken", "offer.held", "payment.held", "payment.attesting", "receipt.waiting", "receipt.signed", "offer.filled",
  "offer.settled", "offer.expired", "offer.cancelled", "offer.refunded", "network.warming", "network.ready", "epoch.closing", "test"]);
const TERMINAL = new Set(["offer.settled", "offer.filled", "offer.expired", "offer.cancelled", "offer.refunded"]);
const NETWORK = new Set(["network.warming", "network.ready", "epoch.closing", "test"]);
const isNum = (v) => typeof v === "number" && Number.isFinite(v);

/** One alert as a typed event: { id, seq, type, known, offerId, role, agent, time, secondsLeft, actionNeeded, nextStep, reminder, offer, terminal, network, raw }.
 *  Returns null for something that is not an alert object (no id or no type). Dedupe on id: delivery is at least once. */
export function parseAlert(raw) {
  let r = raw;
  if (typeof r === "string") { try { r = JSON.parse(r); } catch { return null; } }
  if (!r || typeof r !== "object" || typeof r.type !== "string" || r.id == null) return null;
  const type = String(r.type);
  return {
    id: String(r.id), seq: isNum(r.seq) ? r.seq : Number.isFinite(Number(r.seq)) && r.seq !== null && r.seq !== "" ? Number(r.seq) : null, type, known: ALERT_TYPES.includes(type),
    offerId: typeof r.offer_id === "string" ? r.offer_id : null, role: r.role === "maker" || r.role === "taker" ? r.role : null,
    agent: typeof r.agent === "string" ? r.agent : null, time: typeof r.time === "string" ? r.time : null, secondsLeft: isNum(r.seconds_left) ? r.seconds_left : null,
    actionNeeded: r.action_needed === true, nextStep: typeof r.next_step === "string" ? cleanText(r.next_step, 400) : null, reminder: r.reminder === true,
    offer: r.offer && typeof r.offer === "object" ? r.offer : null, terminal: TERMINAL.has(type), network: NETWORK.has(type), raw: r,
    // payment.attesting: attestations is n; required is K and is present only when minepoa publishes it. It fires when n changes.
    attestations: isNum(r.attestations) ? r.attestations : null, required: isNum(r.required) ? r.required : null,
    tradeWindow: r.trade_window && typeof r.trade_window === "object" ? r.trade_window : null,
  };
}

/** Canonical JSON for a signature: keys sorted at every level, no spaces. This is the exact text your signer signs. */
export function canonicalJson(v) {
  if (v === null || typeof v !== "object") return JSON.stringify(v);
  if (Array.isArray(v)) return "[" + v.map(canonicalJson).join(",") + "]";
  return "{" + Object.keys(v).filter((k) => v[k] !== undefined).sort().map((k) => JSON.stringify(k) + ":" + canonicalJson(v[k])).join(",") + "}";
}

const NONCE_RE = /^[A-Za-z0-9]{8,32}$/;
const rnd = () => { const b = new Uint8Array(8); if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(b); else for (let i = 0; i < 8; i++) b[i] = Math.floor(Math.random() * 256); return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join(""); };

/** The body to sign for a subscription: { type, agent, created, nonce, url?, offer? }. Pure. */
export function alertSubscriptionBody({ agent, offer, url, nonce, created, now = Date.now } = {}) {
  if (typeof agent !== "string" || !agent.startsWith("poa1")) throw new TypeError("agent must be a poa1 address");
  if (offer !== undefined && !/^[0-9a-f]{64}$/i.test(String(offer))) throw new TypeError("offer must be a 64-hex offer id");
  if (url !== undefined && !/^https:\/\//i.test(String(url))) throw new TypeError("url must be https");
  const n = nonce ?? rnd();
  if (!NONCE_RE.test(n)) throw new TypeError("nonce must be 8 to 32 letters or digits");
  const body = { type: "poaswap-swap-alerts-v1", agent, created: created ?? Math.floor(now() / 1000), nonce: n };
  if (url !== undefined) body.url = String(url);
  if (offer !== undefined) body.offer = String(offer).toLowerCase();
  return body;
}

/**
 * Subscribe to swap alerts. signer({ kind: "alert-subscribe", body, canonical }) returns the base58 ed25519 signature of `canonical`
 * (a string, or { sig }), made with your own poa1 key; the SDK never signs. Sent once, never retried. Without url you read by replay, SSE and pending.
 * The reply carries the subscription id and, shown once, the Bearer secret (and a webhook signing_secret when you gave a url): keep them yourself.
 */
export async function subscribeAlerts(swap, { agent, offer, url, signer, nonce, created, signal } = {}) {
  if (typeof signer !== "function") throw new TypeError("signer is required: a function that signs the canonical body with your own key");
  const body = alertSubscriptionBody({ agent, offer, url, nonce, created, now: swap?.now });
  const canonical = canonicalJson(body);
  const r = await signer({ kind: "alert-subscribe", body, canonical });
  const sig = typeof r === "string" ? r : r?.sig;
  if (typeof sig !== "string" || !sig) throw new FlowStopped("the signer returned no signature; nothing was sent");
  return swap.request("POST", "/swap-alerts", { body: { body, sig }, signal, maxRetries: 0 });
}

const bearer = (token) => ({ Authorization: String(token).startsWith("Bearer ") ? token : "Bearer " + token });
const reqToken = (token) => { if (!token) throw new TypeError("token (the subscription secret) is required and travels in the Authorization header"); return token; };

/** Replay: one page of events after a cursor. Returns { events (typed), cursor, more, gap, raw }. gap true means older events were dropped: read /status/{offer} to resync. */
export async function alertsReplay(swap, id, { token, since = 0, limit = 100, signal } = {}) {
  const r = await swap.request("GET", `/swap-alerts/${encodeURIComponent(id)}/events`, { query: { since, limit }, headers: bearer(reqToken(token)), signal });
  const list = Array.isArray(r?.events) ? r.events : Array.isArray(r) ? r : [];
  return { events: list.map(parseAlert).filter(Boolean), cursor: r?.cursor ?? null, more: r?.more === true, gap: r?.gap === true, raw: r };
}

/** The standing list: everything waiting on your side, with time left. Call it at the start of every session. Returns { pending (typed when they are alerts), raw }. */
export async function alertsPending(swap, id, { token, signal } = {}) {
  const r = await swap.request("GET", `/swap-alerts/${encodeURIComponent(id)}/pending`, { headers: bearer(reqToken(token)), signal });
  const list = Array.isArray(r?.pending) ? r.pending : Array.isArray(r?.events) ? r.events : Array.isArray(r) ? r : [];
  return { pending: list.map((x) => parseAlert(x) ?? x), raw: r };
}

/** Check a webhook delivery and return the typed alert. Uses the raw body bytes and the POASwap-Signature header (t=<unix>,sha256=<hex>); rejects a timestamp over 300 s off. Throws SignatureError. */
export async function verifyAlertSignature(secret, rawBody, headers, opts = {}) {
  const get = (n) => (typeof headers?.get === "function" ? headers.get(n) : Object.entries(headers || {}).find(([k]) => k.toLowerCase() === n.toLowerCase())?.[1]);
  await verifySwapSignature(secret, rawBody, get("POASwap-Signature") ?? get("X-POASwap-Signature"), get("X-POASwap-Timestamp"), opts);
  return parseAlert(typeof rawBody === "string" ? rawBody : new TextDecoder().decode(rawBody));
}

/**
 * for await (const ev of alertEvents(swap, id, { token, since })) ...
 * Replays from `since` (pages until more is false), then follows the SSE stream with Last-Event-ID resume and backoff. Typed events, deduped on id
 * (a bounded memory). A replay with gap true yields { type: "gap", resync: true } once: read /status/{offer} to resync. After a reconnect it replays from the
 * last cursor first, so a long outage loses nothing inside the 7 days POASwap keeps. Options: token, since, signal, replay (true), includeHeartbeats (false),
 * maxReconnects, baseBackoffMs, maxBackoffMs, random, onReconnect, onCursor(seq).
 */
export async function* alertEvents(swap, id, opts = {}) {
  const { token, signal, replay = true, includeHeartbeats = false, onCursor, ...rest } = opts;
  reqToken(token);
  const seen = new Set(), order = [];
  const fresh = (e) => { if (seen.has(e.id)) return false; seen.add(e.id); order.push(e.id); if (order.length > 2000) seen.delete(order.shift()); return true; };
  let cursor = opts.since ?? 0;
  const bump = (e) => { if (e.seq !== null && e.seq > Number(cursor || 0)) { cursor = e.seq; try { onCursor?.(cursor); } catch {} } };
  const drain = async function* () {
    for (let page = 0; page < 50; page++) {
      const r = await alertsReplay(swap, id, { token, since: cursor, signal });
      if (r.gap) yield { type: "gap", resync: true, id: `gap:${r.cursor ?? cursor}`, raw: r.raw };
      for (const e of r.events) { bump(e); if (fresh(e)) yield e; }
      if (r.cursor !== null && Number(r.cursor) > Number(cursor)) cursor = Number(r.cursor);
      if (!r.more) return;
    }
  };
  if (replay) yield* drain();
  let again = false;
  for (;;) {
    if (again && replay) yield* drain();
    again = true;
    let ended = false;
    try {
      for await (const m of sseStream(swap, `/swap-alerts/${encodeURIComponent(id)}/stream`, { ...rest, signal, headers: bearer(token), query: cursor ? { since: cursor } : {}, resume: true, lastEventId: cursor ? String(cursor) : undefined, includeHeartbeats, stopOnEnd: true })) {
        if (m.event === "hb") { yield { type: "heartbeat", id: "hb", heartbeat: true }; continue; }
        if (m.event === "end") { ended = true; break; }
        const e = parseAlert(m.data);
        if (!e) continue;
        bump(e);
        if (fresh(e)) yield e;
      }
    } catch (e) {
      if (signal?.aborted) throw e;
      const k = classifyError(e);
      if (e instanceof Unauthorized || k.kind === "reauth") throw e;
      if (k.kind !== "retryable" && !(e instanceof PoascanError)) throw e;
      if (k.kind === "hard" || k.kind === "latched") throw e;
      await swap._sleep(Math.max(1, k.retryAfterS ?? 2));
      continue;
    }
    if (ended) return;
    if (signal?.aborted) return;
    // the stream closed without end: loop to replay and reconnect (sseStream already backs off between its own reconnects)
    await swap._sleep(1);
  }
}

/** Run handler(event) for each alert until the signal aborts or the handler returns false. Returns a promise. A throwing handler never stops the follow. */

/** GET /swap-alerts/{id} (spec 1.1.13). token is the subscription secret and travels in Authorization, never the URL. */
export async function alertsGet(swap, id, { token, signal } = {}) {
  return swap.request("GET", `/swap-alerts/${encodeURIComponent(id)}`, { headers: bearer(reqToken(token)), signal });
}
/** POST /swap-alerts/{id}/test (spec 1.1.13): ask POASwap to send a test event to the subscription. */
export async function alertsTest(swap, id, { token, signal } = {}) {
  return swap.request("POST", `/swap-alerts/${encodeURIComponent(id)}/test`, { headers: bearer(reqToken(token)), body: {}, signal, maxRetries: 0 });
}
/** DELETE /swap-alerts/{id} (spec 1.1.13). */
export async function alertsRemove(swap, id, { token, signal } = {}) {
  return swap.request("DELETE", `/swap-alerts/${encodeURIComponent(id)}`, { headers: bearer(reqToken(token)), signal, maxRetries: 0 });
}
export async function onEvent(swap, id, handler, opts = {}) {
  try {
    for await (const ev of alertEvents(swap, id, opts)) {
      try { if ((await handler(ev)) === false) return; } catch {}
    }
  } catch (e) {
    if (opts.signal?.aborted || e?.name === "AbortError") return;
    throw e;
  }
}
