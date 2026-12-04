// 0.6.8: multi-intent helpers for one offer (b85acc2c: two takers registered intents on one offer).
// Read only. Nothing here signs, holds a key or sends payment. Browser safe: no node: imports.
import { parseWarming, cleanText } from "./errors.js";

const HEX64 = /^[0-9a-f]{64}$/i;
const REFUND_PATH = "The refund is a request to the maker or the minepoa operator, citing the offer id, your payment ref and the fill txid. The SDK never moves funds, and minepoa documents no refund route for a taker's external payment.";

/** The refund path text shared by the orphan helper and the README. */
export const ORPHAN_REFUND_PATH = REFUND_PATH;

/** Scoped single-intent receipt signing: what minepoa would need to expose. Shared by signReceipt and receiptGuard. */
export const SCOPED_RECEIPT_ROUTE = Object.freeze({
  detected: false,
  route: null,
  checked: Object.freeze(["minepoa openapi.yaml", "go.md", "skill.md"]),
  description: "minepoa has no route that signs the receipt of one named intent on one named offer. The only hosted signer, GET /api/hosted/swap-pending-receipts, takes no offer or ref parameter and signs every pending receipt on every offer the maker owns. GET /api/hosted/swap-receipt?offer&ref is scoped to one intent but only reads its receipt state. A scoped signer would take offer and ref (intent id), sign only that intent, and refuse when the ref is not an intent on that offer, when the caller is not the maker, or when an earlier intent on the same offer is already signed.",
});

const listOf = (r) => (Array.isArray(r) ? r : r && typeof r === "object" && Array.isArray(r.intents) ? r.intents : []);
const str = (v) => (typeof v === "string" && v ? v : null);
const addrOf = (v) => (typeof v === "string" && v ? v : v && typeof v === "object" ? str(v.addr ?? v.address) : null);

/** Seconds since epoch from unix seconds, unix ms or an ISO string; null when absent or unreadable. */
export function tsSeconds(v) {
  if (v == null || v === "" || typeof v === "boolean") return null;
  const n = typeof v === "number" ? v : typeof v === "string" && /^\d+(\.\d+)?$/.test(v.trim()) ? Number(v) : NaN;
  if (Number.isFinite(n) && n > 0) return n >= 1e11 ? n / 1000 : n;
  if (typeof v === "string") { const p = Date.parse(v); return Number.isFinite(p) ? p / 1000 : null; }
  return null;
}
const isoOf = (s) => (s == null ? null : new Date(s * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"));

/** One minepoa intent row, normalized. `position` is its index in the minepoa list (the tie-break when no create time is known). */
export function normalizeIntent(it, position = 0) {
  const o = it && typeof it === "object" ? it : {};
  const created = tsSeconds(o.created ?? o.created_ts ?? o.created_at ?? o.createdTs ?? o.createdAt ?? o.intent_ts ?? o.ts);
  const receiptReady = o.receipt_ready === true || o.receiptReady === true || o.receipt_seen === true;
  const broadcast = o.broadcast === true || o.broadcasted === true;
  return { ref: String(o.ref ?? o.payment_ref ?? o.paymentRef ?? ""), taker: addrOf(o.taker ?? o.taker_addr ?? o.takerAddr), created, createdAt: isoOf(created),
    receiptReady, broadcast, signed: receiptReady, position };
}

/**
 * Order the intents on one offer by first taker: earliest intent create time (`created`, unix seconds on minepoa /api/swap-intents/<offer>),
 * then list position. Intents without a create time go after those with one, in list order. Returns new candidate objects with rank (1 = first).
 */
export function orderIntents(intents) {
  const list = (Array.isArray(intents) ? intents : []).filter((x) => x && typeof x === "object").map((x, i) => (x.position != null && "receiptReady" in x ? x : normalizeIntent(x, i)));
  const sorted = list.map((x, i) => ({ x, i })).sort((a, b) => {
    const ca = a.x.created, cb = b.x.created;
    if (ca != null && cb != null && ca !== cb) return ca - cb;
    if (ca != null && cb == null) return -1;
    if (ca == null && cb != null) return 1;
    return a.x.position - b.x.position || a.i - b.i;
  }).map(({ x }) => x);
  return sorted.map((x, i) => ({ rank: i + 1, ref: x.ref, taker: x.taker, created: x.created, createdAt: x.createdAt, receiptReady: x.receiptReady, broadcast: x.broadcast, position: x.position }));
}

function readState(body, error) {
  const w = parseWarming(error) || parseWarming(body);
  const warming = !!(w.warming || (body && typeof body === "object" && body.warming === true) || error?.status === 503);
  const retry = w.retryAfterSeconds ?? w.readyEtaSeconds ?? (body && typeof body === "object" && typeof body.retry_after_seconds === "number" ? body.retry_after_seconds : null);
  return { warming, retryAfterSeconds: retry ?? null };
}

async function readJson(client, path, signal) {
  if (!client || typeof client.read !== "function") return { ok: false, body: null, warming: false, retryAfterSeconds: null, status: null, reason: "no client" };
  try {
    const body = await client.read(path, { signal, maxRetries: 0, failover: false, timeoutMs: 8000 });
    const st = readState(body);
    return { ok: !st.warming, body, warming: st.warming, retryAfterSeconds: st.retryAfterSeconds, status: 200, reason: st.warming ? "warming" : null };
  } catch (e) {
    const st = readState(e?.body, e);
    const notFound = e?.status === 404;
    return { ok: notFound, body: notFound ? [] : e?.body ?? null, notFound, warming: st.warming || e?.status === 503, retryAfterSeconds: st.retryAfterSeconds, status: e?.status ?? null,
      reason: notFound ? "not_found" : st.warming || e?.status === 503 ? "warming" : cleanText(String(e?.message || e), 100) };
  }
}

/** Read minepoa GET /api/swap-intents/<offer> once (no retries, no failover). Never throws. { read, intents, warming, retryAfterSeconds, reason }. */
export async function readOfferIntents(minepoa, offer, signal) {
  const r = await readJson(minepoa, `/api/swap-intents/${offer}`, signal);
  const raw = r.body && !r.warming ? listOf(r.body) : [];
  return { read: r.ok, intents: raw.filter((x) => x && typeof x === "object").map((x, i) => normalizeIntent(x, i)), warming: r.warming, retryAfterSeconds: r.retryAfterSeconds, reason: r.reason, notFound: !!r.notFound };
}

/**
 * The multi-intent view of one offer. candidates are ordered by first taker (earliest create time). multiIntent is true when 2 or more intents
 * are on the offer, false for 0 or 1, and null when the intents read failed or was warming (unknown, never a guess).
 * recommend: "sign_first_only" (the first candidate) when there is at least one intent.
 */
export function multiIntentView(read) {
  const candidates = orderIntents(read?.intents || []);
  const multi = read?.read ? candidates.length >= 2 : null;
  const first = candidates[0] || null;
  const signed = candidates.filter((c) => c.receiptReady);
  const recommend = first ? { action: "sign_first_only", ref: first.ref, taker: first.taker, created: first.created, createdAt: first.createdAt,
    reason: multi ? "several intents are on this offer: sign only the first taker's intent (earliest create time)" : "one intent: it is the first taker" } : null;
  return { multiIntent: multi, intentCount: read?.read ? candidates.length : null, candidates, firstTaker: first, signedCount: signed.length,
    recommend, orderBasis: candidates.some((c) => c.created != null) ? "created" : candidates.length ? "list_order" : null };
}

// ---------- taker side: another taker's signed or broadcast intent ----------
/**
 * Pure check. intents: normalized intents on the offer. ours: { ref, taker } identify this taker's own intent (either is enough).
 * Blocks (hint other_taker_intent) when another taker's intent is signed (receipt_ready) or broadcast. When ours is unknown, a single intent is
 * taken as ours; with 2 or more intents and no identity the check fails closed.
 */
export function otherTakerIntentCheck(intents, { ref = null, taker = null, read = true, warming = false, offerState = null } = {}) {
  if (!read) return { ok: false, checked: false, hint: warming ? "intents_warming" : "intents_unreadable", others: [], contested: null, intentCount: null,
    detail: warming ? "minepoa intents read is warming; retry later, do not broadcast" : "could not read minepoa intents; do not broadcast until they are read" };
  const list = (Array.isArray(intents) ? intents : []).map((x, i) => (x && "receiptReady" in x ? x : normalizeIntent(x, i)));
  const isOurs = (it) => (ref && it.ref === ref) || (taker && it.taker && it.taker === taker);
  const known = !!(ref || taker);
  const hot = list.filter((it) => it.receiptReady || it.broadcast);
  let others;
  if (known) others = hot.filter((it) => !isOurs(it));
  else if (list.length <= 1) others = [];
  else others = hot;
  const slim = (it) => ({ ref: it.ref, taker: it.taker, receiptReady: it.receiptReady, broadcast: it.broadcast, created: it.created });
  // 0.6.8 (round 2 d): the same check also requires the offer to still be open (or unknown) and that no other intent has broadcast.
  const st = offerState == null ? null : String(offerState).toLowerCase();
  const offerClosed = offerOpenOf(st) === false;
  const contested = list.length >= 2;
  const base = { contested, intentCount: list.length, offerState: st, identityKnown: known,
    contestedWarning: contested ? `contested: ${list.length} intents are registered on this offer; only one can fill it` : null };
  if (others.length || offerClosed) {
    const parts = [];
    if (others.length) parts.push(known ? "another taker's intent on this offer is signed or broadcast" : "the offer has several intents and one is signed or broadcast, and your own intent is not identified (pass paymentRef or taker)");
    if (offerClosed) parts.push(`the offer is ${st}, not open`);
    return { ...base, ok: false, checked: true, hint: "other_taker_intent", others: others.map(slim),
      detail: `other_taker_intent: ${parts.join("; ")}; do not broadcast your payment` };
  }
  return { ...base, ok: true, checked: true, hint: null, others: [],
    detail: list.length === 0 ? "no intents on this offer" : `no other taker's intent is signed or broadcast (${list.length} intent${list.length === 1 ? "" : "s"})` };
}

// ---------- orphan payment ----------
function fillRefsFrom(row) {
  const out = [];
  const push = (ref, source, fillTxid) => { if (typeof ref === "string" && ref) out.push({ ref, source, fillTxid: typeof fillTxid === "string" && fillTxid ? fillTxid : null }); };
  const o = row && typeof row === "object" ? (row.offer && typeof row.offer === "object" ? { ...row, ...row.offer } : row) : null;
  if (!o) return out;
  const fills = Array.isArray(o.fills) ? o.fills : [];
  for (const f of fills) if (f && typeof f === "object") push(f.proof?.ref ?? f.ref ?? f.ext_ref ?? f.payment_ref, "minepoa_fills", f.fill_txid ?? f.txid ?? f.id);
  push(o.proof?.ref, "minepoa_proof", null);
  return out;
}
const fillIdsOf = (o) => {
  const ids = [];
  for (const k of ["fill_txids", "fillTxids", "fills"]) if (Array.isArray(o?.[k])) for (const f of o[k]) { const v = typeof f === "string" ? f : f?.fill_txid ?? f?.txid ?? f?.id; if (typeof v === "string" && HEX64.test(v) && !ids.includes(v)) ids.push(v); }
  for (const k of ["fill_txid", "fillTxid"]) if (typeof o?.[k] === "string" && HEX64.test(o[k]) && !ids.includes(o[k])) ids.push(o[k]);
  return ids;
};

/**
 * Orphan-payment detection (read only). An orphan payment is a taker's payment that was broadcast against an offer whose fill went to another
 * intent (another ref). Evidence: minepoa /api/swap-intents/<offer> (your intent's broadcast flag), minepoa /api/swaps/<offer> (fill ids, and a
 * fill's proof.ref when listed), the minepoa fill tx GET /api/explorer/tx/<fill> (body.proof.ref), and POAScan's swaps row (ext_ref) when a scan client is passed.
 * orphan is true / false, or null when the answer is unknown (no fill yet, your broadcast unknown, or the fill's ref not readable).
 * The refund path is a request to the maker or operator; the SDK never moves funds.
 */
export async function orphanPayment(swap, opts = {}) {
  const offer = opts.offer ?? opts.offerId;
  if (!HEX64.test(String(offer))) throw new TypeError("offer (offerId) must be a 64-hex offer id");
  const minepoa = opts.minepoa ?? swap?.minepoa ?? swap;
  const scan = opts.scan ?? swap?.scanClient ?? swap?.scan ?? null;
  const signal = opts.signal;
  const rec = opts.record && typeof opts.record === "object" ? opts.record : null;
  let ref = str(opts.paymentRef) || str(opts.ref) || str(opts.intentId) || (opts.intent && typeof opts.intent === "object" ? str(opts.intent.ref) : str(opts.intent)) || str(rec?.paymentRef) || str(rec?.payment_ref) || null;
  const taker = str(opts.taker) || str(rec?.taker) || null;
  const evidence = [];
  const ir = await readOfferIntents(minepoa, offer, signal);
  const intents = ir.intents;
  let mine = null;
  if (ref) mine = intents.find((x) => x.ref === ref) || null;
  else if (taker) { const hits = intents.filter((x) => x.taker === taker); if (hits.length === 1) { mine = hits[0]; ref = mine.ref; } }
  let myBroadcast = opts.broadcast === true ? true : opts.broadcast === false ? false : mine ? mine.broadcast : null;
  if (myBroadcast == null && (rec?.broadcast === true || rec?.broadcast === false)) myBroadcast = rec.broadcast;
  evidence.push({ source: "minepoa_intents", read: ir.read, warming: ir.warming, retryAfterSeconds: ir.retryAfterSeconds, intents: intents.map((x) => ({ ref: x.ref, taker: x.taker, receiptReady: x.receiptReady, broadcast: x.broadcast, created: x.created })) });

  const fillRefs = []; const fillIds = [];
  const sr = await readJson(minepoa, `/api/swaps/${offer}`, signal);
  const srow = sr.body && typeof sr.body === "object" && !Array.isArray(sr.body) ? sr.body : Array.isArray(sr.body) ? sr.body.find((x) => (x?.offer_id ?? x?.id) === offer) : null;
  if (srow) { for (const id of fillIdsOf(srow)) if (!fillIds.includes(id)) fillIds.push(id); for (const fr of fillRefsFrom(srow)) fillRefs.push(fr); }
  evidence.push({ source: "minepoa_swaps", read: sr.ok, warming: sr.warming, state: srow?.state ?? null, fillTxids: [...fillIds] });

  for (const id of fillIds.slice(0, 3)) {
    if (fillRefs.some((f) => f.fillTxid === id)) continue;
    const tx = await readJson(minepoa, `/api/explorer/tx/${id}`, signal);
    const b = tx.body && typeof tx.body === "object" ? (tx.body.body && typeof tx.body.body === "object" ? tx.body.body : tx.body) : null;
    const pref = str(b?.proof?.ref);
    if (pref) fillRefs.push({ ref: pref, source: "minepoa_fill_tx", fillTxid: id });
    evidence.push({ source: "minepoa_fill_tx", fillTxid: id, read: tx.ok, proofRef: pref });
  }
  if (scan && typeof scan.request === "function" && (!fillRefs.length)) {
    try {
      const row = await scan.request("GET", `/api/v1/swaps/${offer}`, { signal });
      const o = row && typeof row === "object" ? (row.offer && typeof row.offer === "object" ? row.offer : row) : null;
      const ext = str(o?.ext_ref);
      for (const id of fillIdsOf(o)) if (!fillIds.includes(id)) fillIds.push(id);
      if (ext) fillRefs.push({ ref: ext, source: "poascan_swaps_row", fillTxid: str(o?.fill_txid) });
      evidence.push({ source: "poascan_swaps_row", read: true, extRef: ext, taker: addrOf(o?.taker) });
    } catch (e) { evidence.push({ source: "poascan_swaps_row", read: false, reason: cleanText(String(e?.message || e), 80) }); }
  }
  const uniqFillRefs = [...new Set(fillRefs.map((f) => f.ref))];
  let orphan = null; const reasons = [];
  if (!ref) reasons.push("your payment ref is not known: pass paymentRef (or a store record that saved it)");
  else if (!fillIds.length && !uniqFillRefs.length) reasons.push(sr.warming ? "minepoa is warming: no fill evidence yet" : "no fill on this offer yet: not an orphan (yet)");
  else if (!uniqFillRefs.length) reasons.push("the offer has a fill but the fill's payment ref is not readable from minepoa or POAScan");
  else if (myBroadcast !== true) {
    if (uniqFillRefs.includes(ref)) { orphan = false; reasons.push("the fill cites your ref"); }
    else if (myBroadcast === false) { orphan = false; reasons.push("your payment is not broadcast: nothing was paid, so it is not an orphan"); }
    else reasons.push("your payment's broadcast state is unknown");
  } else if (uniqFillRefs.includes(ref)) { orphan = false; reasons.push("the fill cites your payment ref: your payment is the one that filled the offer"); }
  else { orphan = true; reasons.push("your payment was broadcast, but the fill cites another intent's ref"); }
  return {
    offer, paymentRef: ref, taker, myBroadcast, orphan,
    fillTxids: fillIds, fillRefs, fillRef: uniqFillRefs.length === 1 ? uniqFillRefs[0] : null,
    intents: intents.map((x) => ({ ref: x.ref, taker: x.taker, receiptReady: x.receiptReady, broadcast: x.broadcast, created: x.created })),
    evidence, reasons,
    refundPath: { kind: "request", to: ["maker", "minepoa operator"], sdkMovesFunds: false, text: REFUND_PATH,
      cite: { offer, paymentRef: ref, fillTxids: fillIds, fillRef: uniqFillRefs.length === 1 ? uniqFillRefs[0] : null } },
  };
}

/** Read minepoa GET /api/swaps/<offer> once and return its state string (open, held, filled, ...) or null. Never throws. */
export async function readOfferState(minepoa, offer, signal) {
  const r = await readJson(minepoa, `/api/swaps/${offer}`, signal);
  return offerStateOfRow(r.body, offer);
}

/** Offer state from a minepoa /api/swaps/<offer> row (pure). A held row that lists fills is reported as filled. */
export function offerStateOfRow(b, offer = null) {
  const row = Array.isArray(b) ? b.find((x) => (x?.offer_id ?? x?.id) === offer) ?? b[0] : b;
  const o = row && typeof row === "object" ? (row.offer && typeof row.offer === "object" ? { ...row, ...row.offer } : row) : null;
  if (!o) return null;
  const st = o.state ?? o.status ?? null;
  // "held" is a take in progress, but a held row that lists fills (b85acc2c after 5c446d2e) is settled by a fill: report it as filled.
  if (fillIdsOf(o).length && (typeof st !== "string" || !/filled|settled|attested/i.test(st))) return "filled";
  return typeof st === "string" && st ? st : null;
}

/** States in which a minepoa offer still accepts a payment. "held" means a take is in progress; whether it is yours is decided by the intent check. */
export const OFFER_OPEN_STATES = new Set(["open", "live", "held", "taken", "pending_receipt", "receipt_ready", "payment_held", "payment_held_awaiting_receipt"]);
export const offerOpenOf = (st) => (st == null || st === "" ? null : OFFER_OPEN_STATES.has(String(st).toLowerCase()));

// ---------- receipt signed reconciliation (W18) ----------
const signedFlag = (x) => {
  if (!x || typeof x !== "object") return null;
  for (const k of ["signed", "receipt_ready", "receiptReady", "receipt_signed", "receiptSigned"]) if (typeof x[k] === "boolean") return x[k];
  return null;
};
function checkinList(checkin) {
  if (checkin == null) return null;
  const b = checkin.response && typeof checkin.response === "object" ? checkin.response : checkin;
  if (Array.isArray(b)) return b;
  for (const k of ["receipts_signed", "receiptsSigned", "signed", "receipts", "pending"]) if (Array.isArray(b?.[k])) return b[k];
  return null;
}
/**
 * W18: reconcile the signed state of each intent on one offer from two sources: minepoa GET /api/swap-intents/<offer> (receipt_ready) and a
 * check-in reply the caller already has ({receipts_signed: [{offer, ref, signed}]}). This function never calls any route, and the SDK never
 * calls the unscoped signer swap-pending-receipts.
 * signed = true when either source says signed. receiptLagSeconds is set when the sources disagree (one signed, the other not): the absolute
 * gap between the two read times when both are given (unix s/ms or ISO), else the observed W18 figure (25 s) as an estimate.
 */
export function reconcileReceiptSigned({ offer = null, intents = [], checkin = null, intentsReadAt = null, checkinReadAt = null } = {}) {
  const byRef = new Map();
  (Array.isArray(intents) ? intents : []).forEach((x, i) => {
    const it = normalizeIntent(x, i);
    if (it.ref) byRef.set(it.ref, { ref: it.ref, intentsSigned: signedFlag(x), checkinSigned: null });
  });
  const cl = checkinList(checkin);
  for (const x of cl || []) {
    if (!x || typeof x !== "object") continue;
    if (offer && x.offer && x.offer !== offer) continue;
    const ref = x.ref ?? x.payment_ref ?? x.intent_id ?? null;
    if (typeof ref !== "string" || !ref) continue;
    const e = byRef.get(ref) || { ref, intentsSigned: null, checkinSigned: null };
    e.checkinSigned = signedFlag(x);
    byRef.set(ref, e);
  }
  const a = tsSeconds(intentsReadAt), b = tsSeconds(checkinReadAt);
  const measured = a != null && b != null ? Math.round(Math.abs(a - b)) : null;
  const rows = [...byRef.values()].map((e) => {
    const signed = e.intentsSigned === true || e.checkinSigned === true ? true : (e.intentsSigned === false || e.checkinSigned === false) ? false : null;
    const both = e.intentsSigned != null && e.checkinSigned != null;
    const lag = both && e.intentsSigned !== e.checkinSigned;
    const ahead = lag ? (e.checkinSigned ? "checkin" : "swap_intents") : null;
    return { ...e, signed, lag, ahead,
      receiptLagSeconds: lag ? (measured ?? W18_OBSERVED_LAG_S) : both ? 0 : null,
      lagEstimated: lag ? measured == null : false,
      note: lag ? `${ahead === "checkin" ? "the check-in reply" : "swap-intents"} shows signed while ${ahead === "checkin" ? "swap-intents" : "the check-in reply"} does not yet (W18 lag${measured == null ? ", about 25 s observed" : ""}); treated as signed` : null };
  });
  const anyLag = rows.some((r) => r.lag);
  return { offer, intents: rows, signed: rows.some((r) => r.signed === true) ? true : rows.length && rows.every((r) => r.signed === false) ? false : null,
    lag: anyLag, receiptLagSeconds: anyLag ? (measured ?? W18_OBSERVED_LAG_S) : cl ? 0 : null, checkinSupplied: cl != null,
    note: anyLag ? "the two sources disagree on signed for at least one intent; signed from either source counts as signed" : cl ? "the sources agree" : "no check-in reply supplied: signed comes from swap-intents only" };
}
export const W18_OBSERVED_LAG_S = 25;

// ---------- check-in timeout (Plus1 finding, b85acc2c) ----------
const FILL_STAGE_RE = /^(filled|attesting|settled|fill_pending)$/i;
function idsFrom(o, keys) {
  const ids = [];
  if (!o || typeof o !== "object") return ids;
  for (const k of keys) {
    const v = o[k];
    if (typeof v === "string" && HEX64.test(v) && !ids.includes(v)) ids.push(v);
    if (Array.isArray(v)) for (const f of v) { const x = typeof f === "string" ? f : f?.fill_txid ?? f?.txid ?? f?.id; if (typeof x === "string" && HEX64.test(x) && !ids.includes(x)) ids.push(x); }
  }
  return ids;
}
/**
 * Fill evidence from every source the caller has (Plus1 finding, b85acc2c: minepoa /api/swaps/<id> fill_txids stayed null while settlement, and later the row's fills
 * array, carried 5c446d2e). Sources (any subset): minepoaSwaps (minepoa GET /api/swaps/<offer>), settlement (the SDK settlement result),
 * poaswapStatus (POASwap /status/<offer>), scanRow (POAScan /api/v1/swaps/<offer>), store (the saved take record).
 * filled is true when ANY source carries a fill. firstSource is the source with the earliest seenAt among those that carry a fill when seenAt is given,
 * else the first in the order above. Pure; no route is called.
 */
export function fillEvidence(sources = {}) {
  const defs = [
    ["minepoa_swaps", sources.minepoaSwaps ?? sources.minepoa_swaps],
    ["settlement", sources.settlement],
    ["poaswap_status", sources.poaswapStatus ?? sources.poaswap_status],
    ["poascan_swaps_row", sources.scanRow ?? sources.scan_row],
    ["store", sources.store],
  ];
  const rows = [];
  for (const [name, src] of defs) {
    if (src == null) continue;
    const seenAt = src && typeof src === "object" && !Array.isArray(src) ? tsSeconds(src.seenAt ?? src.seen_at ?? null) : null;
    const body = src && typeof src === "object" && !Array.isArray(src) && "body" in src ? src.body : src;
    const o = body && typeof body === "object" ? (body.offer && typeof body.offer === "object" ? { ...body, ...body.offer } : body) : body;
    let ids = idsFrom(o, ["fill_txids", "fillTxids", "fills", "fill_txid", "fillTxid", "fill_id"]);
    let via = ids.length ? "fill_fields" : null;
    if (!ids.length && o && typeof o === "object" && FILL_STAGE_RE.test(String(o.stage ?? ""))) { via = "stage"; }
    rows.push({ source: name, filled: ids.length > 0 || via === "stage", fillTxids: ids, via, seenAt });
  }
  const withFill = rows.filter((r) => r.filled);
  const timed = withFill.filter((r) => r.seenAt != null).sort((a, b) => a.seenAt - b.seenAt);
  const first = timed[0] ?? withFill[0] ?? null;
  const allIds = [...new Set(withFill.flatMap((r) => r.fillTxids))];
  return { filled: withFill.length > 0, fillTxid: allIds[0] ?? null, fillTxids: allIds,
    sources: rows, sourcesWithFill: withFill.map((r) => r.source),
    firstSource: first ? first.source : null, firstSourceBasis: first ? (timed.length ? "seen_at" : "source_order") : null,
    note: withFill.length ? `fill evidence from ${withFill.map((r) => r.source).join(", ")}; fill evidence from any source wins` : "no source carries a fill" };
}

/**
 * Maker-side result of a check-in (the unscoped GET /api/hosted/swap-pending-receipts) that the caller already sent. Pure; never sends or resends.
 * Plus1 finding, b85acc2c: the check-in timed out at 90 s with no body, yet the server applied both signatures about 1.5 min later.
 * A timeout, an abort, or a missing body is status "unknown, poll" (never "failed"): poll receipt state (minepoa swap-intents) instead of resending.
 * Pass `intents` (minepoa /api/swap-intents/<offer> rows, already read) to reconcile: signed from the reply or from swap-intents counts as signed.
 */
export function checkinOutcome({ offer = null, reply = null, error = null, timedOut = null, intents = null } = {}) {
  const body = reply && typeof reply === "object" ? (reply.response && typeof reply.response === "object" ? reply.response : reply) : null;
  const status = reply && typeof reply === "object" && typeof reply.status === "number" ? reply.status : (typeof reply === "number" ? reply : error?.status ?? null);
  const text = String(error?.name || "") + " " + String(error?.message || error || "");
  const isTimeout = timedOut === true || (status == null && /timeout|timed out|abort/i.test(text));
  const hasBody = body != null && typeof body === "object" && Object.keys(body).length > 0 && !(typeof reply === "object" && reply && "response" in reply && reply.response == null);
  const signedList = checkinList(body) || [];
  const signedRefs = signedList.filter((x) => x && typeof x === "object" && (!offer || !x.offer || x.offer === offer) && signedFlag(x) === true).map((x) => x.ref ?? x.payment_ref).filter(Boolean);
  const reconcile = intents != null || signedList.length ? reconcileReceiptSigned({ offer, intents: intents ?? [], checkin: body }) : null;
  const intentSigned = reconcile ? reconcile.intents.some((r) => r.intentsSigned === true) : false;
  let outcome, reason;
  if (signedRefs.length || intentSigned) { outcome = "signed"; reason = signedRefs.length ? "the check-in reply lists signed receipts" : "swap-intents shows receipt_ready true (the server applied the signature)"; }
  else if (isTimeout || !hasBody) { outcome = "unknown, poll"; reason = isTimeout ? "the check-in timed out with no usable reply; the server may still apply the signatures: poll receipt state, do not resend" : "the check-in returned no body; the result is unknown: poll receipt state, do not resend"; }
  else if (status != null && status >= 400) { outcome = "unknown, poll"; reason = `the check-in answered HTTP ${status}; whether it signed is unknown: poll receipt state, do not resend`; }
  else { outcome = "not_signed_yet"; reason = "the reply lists no signed receipt for this offer; poll receipt state"; }
  return { offer, outcome, status: outcome, httpStatus: status, timedOut: isTimeout, signedRefs, signedReconcile: reconcile,
    resend: false, poll: outcome !== "signed", next: outcome === "signed" ? null : "poll receipt state: read minepoa GET /api/swap-intents/<offer> (receipt_ready) or the scoped GET /api/hosted/swap-receipt?offer&ref; never resend the check-in",
    reason, sent: false };
}

/**
 * After a check-in, read minepoa GET /api/swap-intents/<offer> ONCE (read only) and classify the check-in with checkinOutcome.
 * Never sends or resends the check-in. When the outcome is "unknown, poll", the caller polls this read later; the SDK does not loop.
 */
export async function pollCheckinOutcome(minepoa, { offer, reply = null, error = null, timedOut = null, signal } = {}) {
  const ir = await readOfferIntents(minepoa, offer, signal);
  const out = checkinOutcome({ offer, reply, error, timedOut, intents: ir.read ? ir.intents : null });
  return { ...out, intentsRead: { read: ir.read, warming: ir.warming, retryAfterSeconds: ir.retryAfterSeconds },
    intents: ir.intents.map((x) => ({ ref: x.ref, taker: x.taker, receiptReady: x.receiptReady, broadcast: x.broadcast, created: x.created })) };
}

/**
 * Split a fill on a multi-intent offer by who it belongs to (pure). mine: our intent (by ref or taker) is broadcast, so the fill is ours.
 * other: the offer has a fill, our intent is not broadcast, and another intent is broadcast (b85acc2c: 2MnWP1WY broadcast and filled, WPUxLXqZ not).
 * null: cannot tell (single intent, identity unknown, broadcast flags unknown).
 */
export function fillOwnerOf(intents, { ref = null, taker = null } = {}) {
  const list = (Array.isArray(intents) ? intents : []).map((x, i) => (x && "receiptReady" in x ? x : normalizeIntent(x, i)));
  const ours = list.find((it) => (ref && it.ref === ref) || (taker && it.taker && it.taker === taker)) || null;
  if (!ours || list.length < 2) return null;
  if (ours.broadcast === true) return "mine";
  if (ours.broadcast === false && list.some((it) => it !== ours && it.broadcast === true)) return "other";
  return null;
}
