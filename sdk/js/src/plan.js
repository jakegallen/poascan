// Planning and watching helpers for POASwap. Read only: they return plans as data and read public endpoints.
// Nothing here signs, holds keys or sends payment, and no step runs by itself. Browser safe: no node: imports.
import { PoascanError } from "./errors.js";

/** The stages /track reports, in order. A swap moves through them; the middle ones are not exposed publicly until a fill. */
export const SWAP_STAGES = Object.freeze(["offered", "taken", "intent", "payment_held", "receipt", "broadcast", "filled"]);
/** offer_state values on /swaps and /get_swap_offer. */
export const OFFER_STATES = Object.freeze(["live", "held", "expired_locked", "expired_unlisted", "filled", "cancelled", "refunded", "delisted", "unknown"]);
/** The named POA unit. Offer sizes and sell amounts are whole POA, never a smaller unit. */
export const POA_UNIT = Object.freeze({ name: "POA", symbol: "POA", note: "whole POA, not base units" });
export const OFFER_TTL = Object.freeze({ default: 86400, recommended: 86400, shortBelow: 21600, min: 60, max: 30 * 86400 });
const KEY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const PAIR_RE = /^([A-Za-z0-9]+)-([a-z0-9]+)$/;

/** poa(25000) is { amount: 25000, unit: "POA" }. Throws on a non-positive or non-finite number. */
export function poa(amount) {
  const n = Number(amount);
  if (!Number.isFinite(n) || n <= 0) throw new TypeError("POA amount must be a positive number of whole POA");
  return { amount: n, unit: POA_UNIT.name };
}

/** Typed stage of a /track step list or a stage name. Returns one of SWAP_STAGES, or null for a name this version does not know. */
export function stageOf(x) {
  const s = String(x?.stage ?? x ?? "").toLowerCase();
  return SWAP_STAGES.includes(s) ? s : null;
}

/** Read /quote output as a result: { kind: "route" | "below_minimum" | "none", ... }. below_minimum carries the smallest whole offer. */
export function quoteResult(q) {
  const flags = Array.isArray(q?.guard?.flags) ? q.guard.flags : [];
  const below = flags.find((f) => f && f.code === "below_min");
  const route = q?.route?.type, count = Number(q?.route?.count ?? (q?.route?.offers?.length ?? 0));
  if (below) {
    const m = /smallest offer is\s+([0-9.,]+)\s*([A-Za-z0-9]+)?/i.exec(String(below.msg || ""));
    return { kind: "below_minimum", belowMinimum: true, smallest: m ? Number(m[1].replace(/,/g, "")) : null, unit: m?.[2] || q?.pair?.asset || null,
      message: String(below.msg || "below the smallest whole offer"), quote: q };
  }
  if (!route || route === "none" || !count) return { kind: "none", belowMinimum: false, message: "no route", quote: q };
  return { kind: "route", belowMinimum: false, route, count, quote: q };
}

/** A valid Idempotency-Key (1 to 128 of letters, digits, . _ : -). label is a short readable prefix. */
export function newIdempotencyKey(label = "poascan") {
  const bytes = new Uint8Array(12);
  // Keys are identifiers, not secrets. Node 18 has no global WebCrypto, so fall back to time plus Math.random for uniqueness.
  if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(bytes);
  else { let t = Date.now(); for (let i = 0; i < bytes.length; i++) { bytes[i] = Math.floor(Math.random() * 256) ^ (t & 255); t = Math.floor(t / 7); } }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  const clean = String(label).replace(/[^A-Za-z0-9._:-]/g, "-").slice(0, 100) || "poascan";
  return `${clean}:${hex}`;
}
export const isIdempotencyKey = (k) => typeof k === "string" && KEY_RE.test(k);

/** In-memory key store. Pass your own { get(intent), set(intent, key), delete(intent) } (sync or async) to survive a restart;
 *  Node has fileKeyStore(path) from "@poascan/sdk/keys-file", a small on-disk store. */
export function memoryKeyStore() {
  const m = new Map();
  return { get: (i) => m.get(i), set: (i, k) => { m.set(i, k); }, delete: (i) => { m.delete(i); } };
}

/**
 * Crash-safe Idempotency-Key helper. keyFor("offer:SOL:25000") returns the same key every time until you call done(intent), so a
 * retry after a timeout, a 524 or a restart reuses the key and a replay returns the original result. Never make a new key for a retry.
 * The SDK only makes and remembers keys: it never sends the write.
 */
export function idempotencyKeys(store = memoryKeyStore(), { label = "poascan" } = {}) {
  return {
    async keyFor(intent) {
      if (!intent || typeof intent !== "string") throw new TypeError("intent must be a non-empty string");
      const have = await store.get(intent);
      if (isIdempotencyKey(have)) return have;
      const k = newIdempotencyKey(label);
      await store.set(intent, k);
      return k;
    },
    async done(intent) { await store.delete(intent); },
  };
}

/** True for an error after which a write may or may not have landed (timeout, network, 5xx, 524). Retry once with the SAME key. */
export function isUnknownWriteOutcome(e) {
  if (!e) return false;
  if (e instanceof PoascanError) return e.status == null || e.status >= 500 || e.status === 408 || e.status === 524;
  return e?.name === "AbortError" || e?.name === "TimeoutError" || /timeout|timed out|network|fetch failed/i.test(String(e?.message || ""));
}

/**
 * Plan for posting one sell offer, as data. Pure: no reads, no writes. Your own Agent runs the wallet steps.
 * Input: { pair: "SOL-solana", poa, wantAmount | pricePer1M, ttlSeconds (default 24 h, max 30 days), verifiedAddress (your verified payout
 *   address on that chain, from your own chains map), idempotencyKey }.
 * Fails closed: ok is false, with reasons, when there is no verified payout address, a bad size or an out of range expiry.
 * Warns on a short expiry (under 6 h): a take can wait on the maker's receipt through a minepoa warmup.
 */
export function makerOfferPlan(opts = {}) {
  const { pair, poa: size, wantAmount, pricePer1M, ttlSeconds = OFFER_TTL.default, verifiedAddress, idempotencyKey } = opts;
  const reasons = [], warnings = [];
  const m = PAIR_RE.exec(String(pair || ""));
  if (!m) reasons.push({ code: "bad_pair", msg: "pair must look like SOL-solana" });
  const [asset, chain] = m ? [m[1], m[2]] : [null, null];
  const n = Number(size);
  if (!Number.isFinite(n) || n <= 0) reasons.push({ code: "bad_size", msg: "poa must be a positive number of whole POA" });
  let want = wantAmount !== undefined ? Number(wantAmount) : pricePer1M !== undefined && Number.isFinite(n) ? (n / 1e6) * Number(pricePer1M) : NaN;
  if (!Number.isFinite(want) || want <= 0) { reasons.push({ code: "bad_price", msg: "give wantAmount, or pricePer1M" }); want = null; }
  const ttl = Number(ttlSeconds);
  if (!Number.isInteger(ttl) || ttl < OFFER_TTL.min || ttl > OFFER_TTL.max) reasons.push({ code: "bad_ttl", msg: `ttlSeconds must be a whole number from ${OFFER_TTL.min} to ${OFFER_TTL.max} (30 days)` });
  else if (ttl < OFFER_TTL.shortBelow) warnings.push({ code: "short_expiry", msg: `expiry is ${Math.round(ttl / 60)} min; a take can wait on your receipt through a node warmup. Use ${OFFER_TTL.recommended} (24 h) unless you will be online.` });
  else if (ttl < OFFER_TTL.recommended) warnings.push({ code: "under_24h", msg: "expiry is under 24 h" });
  if (typeof verifiedAddress !== "string" || !verifiedAddress.trim()) {
    reasons.push({ code: "no_verified_payout_address", msg: `no verified payout address for ${chain || "the chain"}: add it to your chains map with ownership proof first. A swap-offer without it never lists, and the book shows nothing.` });
  }
  if (idempotencyKey !== undefined && !isIdempotencyKey(idempotencyKey)) reasons.push({ code: "bad_idempotency_key", msg: "Idempotency-Key must be 1 to 128 of letters, digits, . _ : -" });
  const ok = reasons.length === 0;
  const params = ok ? { amount: n, chain, asset, want_amount: want, to: verifiedAddress, ttl } : null;
  return {
    ok, blocked: !ok, reasons, warnings, pair: m ? pair : null, unit: POA_UNIT.name, ttlSeconds: Number.isInteger(ttl) ? ttl : null,
    expiresInHours: Number.isFinite(ttl) ? Math.round((ttl / 3600) * 10) / 10 : null, params,
    steps: [
      { n: 0, kind: "wallet", step: "verify payout address", note: `your ${chain || "chain"} address is verified in your chains map (ownership proof)`, done: !!(verifiedAddress && String(verifiedAddress).trim()) },
      { n: 1, kind: "wallet", step: "funding", note: `spendable POA at your PoA address covers ${Number.isFinite(n) ? n : "the offer size"} POA` },
      { n: 2, kind: "wallet", step: "swap-offer", note: "use the swap-offer request that compose(side sell) returns; send an Idempotency-Key; after a timeout read state first, then retry once with the SAME key", params },
      { n: 3, kind: "read", step: "confirm", note: "GET /status/{offer_id} or /track?offer= until it is listed; a timeout does not mean it failed" },
    ],
    idempotencyKey: idempotencyKey ?? null,
    // 0.6.0: the wake path. Subscribe for this offer (subscribeAlerts, your signer signs), then waitFor(offerId, "taken") and onward; polling is only the fallback.
    alerts: ok ? { subscribeFor: "offer", events: ["offer.taken", "payment.held", "receipt.waiting", "receipt.signed", "offer.filled", "offer.expired", "offer.refunded"],
      waitFor: ["taken", "pending_receipt", "filled", "settled"], note: "READ minepoa's docs (go.md, skill.md) before each write; an alert never signs for you." } : null,
    custody: "The SDK never signs, holds keys or sends payment. Never send payment outside the network.",
  };
}

const BOOK_PAIR = (book, key) => (book?.pairs || []).find((p) => p.key === key);
const findAsk = (book, id) => { for (const p of book?.pairs || []) for (const a of p.asks || []) if (a.id === id) return { ask: a, pair: p }; return null; };
const isHex64 = (s) => /^[0-9a-f]{64}$/i.test(String(s));
const payoutVerified = (p) => p && typeof p === "object" && p.state === "verified";

/**
 * Plan for taking one open offer, as data. Reads /swaps/status, /book and one pinned /quote. Fails closed: ok is false unless the offer is on
 * the book, not held, its payout is verified, and the quote routes it. Nothing is taken. Returns { ok, reasons, warnings, offer, quote, result, steps }.
 */
export async function quoteToTake(client, offerId, { signal } = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  const reasons = [], warnings = [];
  const [status, book] = await Promise.all([client.swapsStatus({ signal }), client.book({ signal })]);
  if (status?.available !== true) reasons.push({ code: "swaps_unavailable", msg: "swaps are not available right now" });
  const hit = findAsk(book, offerId);
  if (!hit) reasons.push({ code: "not_on_book", msg: "the offer is not on the book (taken, expired, cancelled or not listed yet)" });
  let quote = null, result = null;
  if (hit) {
    const { ask, pair } = hit;
    if (ask.held) reasons.push({ code: "held", msg: "the offer is held: a take is pending, not takeable" });
    if (!payoutVerified(ask.payout)) reasons.push({ code: "payout_not_verified", msg: `payout is ${ask.payout?.state ?? "not reported"}, not verified` });
    const left = Number(ask.exp ?? ask.expires_ts) - Math.floor(Date.now() / 1000);
    if (Number.isFinite(left) && left < 600) warnings.push({ code: "expiring", msg: `offer expires in ${Math.max(0, Math.round(left / 60))} min` });
    quote = await client.quote({ pair: pair.key.replace("|", "-"), side: "buy", amount: ask.want, offer: offerId, signal });
    result = quoteResult(quote);
    if (result.kind !== "route") reasons.push({ code: result.kind, msg: result.message });
  }
  const ok = reasons.length === 0;
  const p = hit ? hit.pair.key.replace("|", "-") : null;
  return {
    ok, blocked: !ok, reasons, warnings, offer: hit ? { id: offerId, pair: p, poa: hit.ask.poa, want: hit.ask.want, held: !!hit.ask.held, payoutState: hit.ask.payout?.state ?? "unknown" } : null,
    quote, result,
    steps: ok ? [
      { n: 1, kind: "read", step: "pre-flight", note: "preflight(client, { offerId }) right before you sign" },
      { n: 2, kind: "read", step: "compose", url: `${client.baseUrl}/compose?quote_id=${encodeURIComponent(quote.quote_id)}`, note: "the unsigned plan for your own Agent" },
      { n: 3, kind: "wallet", step: "take and pay", note: "your own Agent signs and pays; one take per offer; send an Idempotency-Key; never send payment outside the network" },
      { n: 4, kind: "read", step: "follow", url: `${client.baseUrl}/track?offer=${offerId}`, note: "watchFill(client, id): done only when filled and payout verified" },
    ] : [],
    custody: "The SDK never signs, holds keys or sends payment.",
  };
}

/**
 * One pre-flight: swaps available, the pinned offer still on the book and unheld with a verified payout (the pin re-check), time left, and
 * the funding need and nonce rent from a read-only compose. Fails closed: anything unreadable is a failed check.
 */
export async function preflight(client, { offerId, pair, side = "buy", amount, signal } = {}) {
  const checks = [];
  const add = (name, ok, detail) => checks.push({ name, ok: !!ok, detail });
  let st = null;
  try { st = await client.swapsStatus({ signal }); add("swaps_available", st?.available === true, st?.available === true ? "available" : "swaps are not available"); }
  catch (e) { add("swaps_available", false, `could not read: ${e?.message || e}`); }
  let ask = null, pairKey = pair ? pair.replace("-", "|") : null;
  if (offerId) {
    if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
    try {
      const hit = findAsk(await client.book({ signal }), offerId);
      ask = hit?.ask ?? null; if (hit) pairKey = hit.pair.key;
      add("offer_listed", !!hit, hit ? "on the book" : "not on the book");
      if (hit) {
        add("not_held", !hit.ask.held, hit.ask.held ? "held: a take is pending" : "not held");
        add("payout_verified", payoutVerified(hit.ask.payout), `payout ${hit.ask.payout?.state ?? "not reported"}`);
        const left = Number(hit.ask.exp ?? hit.ask.expires_ts) - Math.floor(Date.now() / 1000);
        add("time_left", !Number.isFinite(left) || left >= 300, Number.isFinite(left) ? `${Math.round(left / 60)} min left` : "expiry not reported");
      }
    } catch (e) { add("offer_listed", false, `could not read: ${e?.message || e}`); }
  }
  const p = pairKey ? pairKey.replace("|", "-") : null;
  const amt = amount ?? ask?.want;
  if (p && amt) {
    try {
      const c = await client.compose({ pair: p, side, amount: Number(amt), signal });
      const sum = c?.summary || {};
      const rent = sum.sol_needed?.nonce_rent ?? null;
      add("compose_ready", c?.ready === true, c?.ready === true ? "ready" : String(c?.reason || "not ready"));
      checks.funding = sum.funding ?? null; checks.nonceRent = rent;
    } catch (e) { add("compose_ready", false, `could not read: ${e?.message || e}`); }
  }
  // 0.6.0: the trade window. Every number comes from the API: safe_min_seconds_left is never a constant. A close (about 15 min) or an upgrade (about 30 min today) stops writes.
  const warnings = []; let defer = null;
  const tw = st?.trade_window;
  if (tw && typeof tw === "object") {
    const state = String(tw.state || "").toLowerCase();
    if (state && state !== "ready") {
      add("trade_window", state === "recovering", String(tw.message || `window is ${state}`));
      if (["warming", "epoch_closing", "closing"].includes(state)) defer = { state, readyEtaSeconds: Number.isFinite(tw.ready_eta_seconds) ? tw.ready_eta_seconds : null, nextCloseInS: Number.isFinite(tw.next_close_in_s) ? tw.next_close_in_s : null, message: tw.message ?? null };
      else warnings.push({ code: "recovering", msg: "the node warmed up in the last 15 min: read your offer before you act" });
    }
    const safe = Number(tw.safe_min_seconds_left);
    if (ask && Number.isFinite(safe) && safe > 0) {
      const left = Number(ask.exp ?? ask.expires_ts) - Math.floor(Date.now() / 1000);
      if (Number.isFinite(left)) add("safe_time_left", left >= safe, `${Math.round(left / 60)} min left, ${Math.round(safe / 60)} min needed to outlast a close plus a warm-up`);
      if (Number.isFinite(tw.next_close_in_s) && tw.next_close_in_s < safe) { add("close_not_due", false, `a close is due in about ${Math.round(tw.next_close_in_s / 60)} min`); defer ||= { state: "epoch_closing", readyEtaSeconds: null, nextCloseInS: tw.next_close_in_s, message: "a close is due" }; }
    }
  } else if (st) warnings.push({ code: "no_trade_window", msg: "the status did not report a trade_window: timing is unchecked" });
  const failed = checks.filter((c) => !c.ok);
  return { ok: failed.length === 0 && checks.length > 0, blockers: failed.map((c) => `${c.name}: ${c.detail}`), checks: [...checks], fundingNeed: checks.funding ?? null, nonceRent: checks.nonceRent ?? null, warnings, defer };
}

/**
 * Follow one ask on the book without false drop-outs. Yields { type: "present", ask } when it is listed and { type: "absent" } only once
 * it has been missing from two full book events in a row AND /status no longer says open. A sync event, or a book event that is not a
 * full book, never changes presence. Options: signal, confirmMs (5000), verify (true).
 */
export async function* watchAsk(client, offerId, { signal, confirmMs = 5000, verify = true, now = Date.now } = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  let present = null, missing = 0, missingSince = 0;
  for await (const ev of client.stream("book", { signal })) {
    const d = ev.data;
    if (!d || typeof d !== "object" || !Array.isArray(d.pairs) || (ev.event !== "snapshot" && ev.event !== "book")) continue;
    const hit = findAsk(d, offerId);
    if (hit) { missing = 0; if (present !== true) { present = true; yield { type: "present", ask: hit.ask, at: new Date(now()).toISOString() }; } continue; }
    if (missing === 0) missingSince = now();
    missing++;
    if (present === false || missing < 2 || now() - missingSince < confirmMs) continue;
    if (verify) {
      try { const s = await client.statusByOfferId(offerId, { signal }); if (String(s?.state ?? s?.status ?? "").toLowerCase() === "open") continue; } catch (e) { if (signal?.aborted) throw e; continue; }
    }
    present = false; yield { type: "absent", at: new Date(now()).toISOString() };
  }
}

/**
 * Wait for a new ask from a maker (or any new ask on a pair), reading /book gently (at most once per minIntervalS). If nothing appears after
 * diagnoseAfterMs it reports why: the maker's offer counts from /agents/{maker}, and the maker's chains-map status when you pass
 * readMakerChains(maker) (your own read of the verified addresses; the SDK stays on POASwap's host). Returns { found, ask?, diagnosis? }.
 */
export async function waitForOffer(client, { pair, maker, timeoutMs = 30 * 60000, diagnoseAfterMs = 5 * 60000, minIntervalS = 30, readMakerChains, signal, onStage, now = Date.now } = {}) {
  const key = String(pair || "").replace("-", "|");
  const t0 = now();
  const before = new Set((BOOK_PAIR(await client.book({ signal }), key)?.asks || []).map((a) => a.id));
  let diagnosis = null;
  for (;;) {
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : Object.assign(new Error("aborted"), { name: "AbortError" });
    await client._sleep(minIntervalS);
    const book = await client.book({ signal });
    const asks = BOOK_PAIR(book, key)?.asks || [];
    const hit = asks.find((a) => !before.has(a.id) && (!maker || a.maker?.addr === maker || a.maker === maker || a.maker?.address === maker));
    if (hit) { try { onStage?.({ stage: "offered", at: new Date(now()).toISOString(), elapsedMs: now() - t0, id: hit.id }); } catch {} return { found: true, ask: hit, diagnosis: null }; }
    const el = now() - t0;
    if (!diagnosis && maker && el >= diagnoseAfterMs) {
      diagnosis = { afterMs: el, maker, offers: null, open: null, chains: null, hint: null };
      let cached = null;
      try {
        const a = await client.agentsByAgent(maker, { signal }); diagnosis.offers = a?.maker?.offers ?? 0; diagnosis.open = a?.maker?.open ?? a?.open_offers ?? 0;
        // 1.1.13: verified_chains is a read-only cache copy. An empty one means not cached yet, so the caller's reader stays the fallback.
        const vc = a?.verified_chains;
        if (vc && typeof vc === "object") { const chains = Object.fromEntries(Object.entries(vc).filter(([k, v]) => !["source", "checked_at", "note"].includes(k) && v && typeof v === "object")); if (Object.keys(chains).length) { cached = chains; diagnosis.chainsSource = "verified_chains"; } }
      } catch (e) { diagnosis.offersError = String(e?.message || e).slice(0, 120); }
      if (cached) diagnosis.chains = cached;
      else if (typeof readMakerChains === "function") { try { diagnosis.chains = await readMakerChains(maker); } catch (e) { diagnosis.chainsError = String(e?.message || e).slice(0, 120); } }
      const c = diagnosis.chains, chainOk = c && typeof c === "object" && Object.values(c).some((v) => v === true || v?.verified === true);
      diagnosis.hint = diagnosis.offers === 0 && (c ? !chainOk : true)
        ? (c ? "the maker has no verified address in its chains map and no offer: a swap-offer does not list without one" : "no offer yet and the chains map was not read: check the maker has a verified payout address (pass readMakerChains)")
        : "the maker has offers but none new on this pair";
      try { onStage?.({ stage: "diagnosis", at: new Date(now()).toISOString(), elapsedMs: el, diagnosis }); } catch {}
    }
    if (el >= timeoutMs) return { found: false, ask: null, diagnosis };
  }
}
