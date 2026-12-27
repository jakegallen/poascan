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

// ---------- 0.6.9: receipt age (W19) ----------
const RAW_SIGNED_AT_KEYS = ["receipt_signed_at", "receiptSignedAt", "signed_at", "signedAt", "receipt_ready_at", "receiptReadyAt", "receipt_at", "receiptAt"];
const RAW_SIGNED_KEYS = ["receipt_signed", "receiptSigned", "signed"];

/** Raw minepoa intent rows from a list or {intents: [...]} body. */
export const rawIntentList = (r) => listOf(r);

/**
 * W19: a receipt that was signed but never broadcast keeps the offer spoken for, and minepoa publishes no receipt expires_at on the intent row.
 * Pure. intents: minepoa GET /api/swap-intents/<offer> rows (raw or normalized). ref / taker pick one intent; without them the first signed,
 * unbroadcast intent is used. signedAt: when the receipt was signed, if the caller knows it (minepoa rows carry only `created`).
 * receiptAgeSeconds is now minus the signed time; when no signed time is known it is now minus the intent `created` (the take), which is an
 * upper bound (ageBasis "intent_created_upper_bound"). warning is set when a signed receipt is not broadcast.
 */
export function receiptAge(intents, { ref = null, taker = null, signedAt = null, now = Date.now, offer = null } = {}) {
  const raw = (Array.isArray(intents) ? intents : []).filter((x) => x && typeof x === "object");
  const list = raw.map((x, i) => {
    const n = x.position != null && "receiptReady" in x ? x : normalizeIntent(x, i);
    const rawSigned = RAW_SIGNED_KEYS.map((k) => x[k]).find((v) => typeof v === "boolean");
    const signed = n.receiptReady === true || rawSigned === true;
    const rowSignedAt = tsSeconds(pickKey(x, RAW_SIGNED_AT_KEYS));
    return { ref: n.ref, taker: n.taker, created: n.created, receiptReady: signed, broadcast: n.broadcast === true, rowSignedAt };
  });
  const isPick = (it) => (ref && it.ref === ref) || (taker && it.taker && it.taker === taker);
  const picked = (ref || taker) ? list.find(isPick) || null : list.find((it) => it.receiptReady && !it.broadcast) || list[0] || null;
  const nowS = nowSeconds(now);
  const callerSignedAt = tsSeconds(signedAt);
  const rows = list.filter((it) => it.receiptReady && !it.broadcast).map((it) => ({ ref: it.ref, taker: it.taker }));
  const base = { offer, ref: picked?.ref ?? ref ?? null, taker: picked?.taker ?? taker ?? null, signedNotBroadcastIntents: rows,
    receiptExpiresAt: null, expiresNote: "minepoa publishes no receipt expires_at on the intent row; a signed receipt that is never broadcast keeps the offer spoken for until a fill lands or the offer closes" };
  if (!picked) return { ...base, signed: null, broadcast: null, signedNotBroadcast: null, receiptAgeSeconds: null, ageBasis: null, signedAt: null, signedAtIso: null, warning: null };
  const signed = picked.receiptReady === true;
  const bc = picked.broadcast === true;
  const sAt = callerSignedAt ?? picked.rowSignedAt ?? null;
  const start = sAt ?? (signed ? picked.created : null);
  const age = start != null ? Math.max(0, Math.round(nowS - start)) : null;
  const basis = sAt != null ? (callerSignedAt != null ? "signed_at" : "row_signed_at") : start != null ? "intent_created_upper_bound" : null;
  const stale = signed && !bc;
  return { ...base, signed, broadcast: bc, signedNotBroadcast: stale, receiptAgeSeconds: signed ? age : null, ageBasis: signed ? basis : null,
    signedAt: sAt, signedAtIso: isoOf(sAt), intentCreated: picked.created, intentCreatedIso: isoOf(picked.created),
    warning: stale ? { code: "receipt_signed_not_broadcast", msg: `receipt_signed_not_broadcast: the receipt is signed but the payment is not broadcast${age != null ? ` (receipt age ${fmtDur(age)}${basis === "intent_created_upper_bound" ? ", upper bound from the intent create time" : ""})` : ""}; the offer stays spoken for and no receipt expiry is published` } : null };
}
/** now as unix seconds: a function, unix ms or unix seconds. */
const nowSeconds = (now) => tsSeconds(typeof now === "function" ? now() : now) ?? Date.now() / 1000;
const pickKey = (o, keys) => { for (const k of keys) if (o && o[k] !== undefined && o[k] !== null && o[k] !== "") return o[k]; return null; };
function fmtDur(s) {
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h} h ${String(m).padStart(2, "0")} min` : m ? `${m} min ${String(sec).padStart(2, "0")} s` : `${sec} s`;
}

// ---------- 0.6.9: POASwap 1.1.21 spoken_for / reason_code ----------
/**
 * POASwap 1.1.21 (additive) shows spoken_for and reason_code on /api/v1/status/<offer> and on /book asks (2cea5ed3: spoken_for true,
 * reason_code receipt_held_by_other). Pure. present is false when the fields are absent (older POASwap): spokenFor is then null, never a guess.
 */
export function spokenForOf(row) {
  const r = row && typeof row === "object" ? row : null;
  const o = r && r.offer && typeof r.offer === "object" ? { ...r, ...r.offer } : r;
  if (!o) return { present: false, spokenFor: null, reasonCode: null, reason: null };
  const sf = typeof o.spoken_for === "boolean" ? o.spoken_for : typeof o.spokenFor === "boolean" ? o.spokenFor : null;
  const rc = str(o.reason_code ?? o.reasonCode);
  const present = sf !== null || rc !== null;
  return { present, spokenFor: sf, reasonCode: rc, reason: present ? str(o.reason) : null };
}

// ---------- 0.6.9: dedupe the unscoped pending-receipts reply (W24) ----------
/**
 * W24: the unscoped GET /api/hosted/swap-pending-receipts reply can re-list intents that were already signed (6b8ca645's reply listed the
 * already receipt_ready 2cea5ed3 / 4Wun1gtp). Pure: pass the reply the caller already has, plus minepoa swap-intents rows per offer if read.
 * Returns entries deduped by offer + ref, split into toSign (not signed anywhere) and alreadySigned (signed in the reply or in swap-intents),
 * and duplicates (listed more than once). Nothing is called, signed or sent.
 */
export function dedupePendingReceipts({ checkin = null, intents = null, intentsByOffer = null } = {}) {
  const cl = checkinList(checkin) || [];
  const known = new Map();
  const addKnown = (offer, rows) => {
    for (const [i, x] of (Array.isArray(rows) ? rows : []).entries()) {
      if (!x || typeof x !== "object") continue;
      const it = normalizeIntent(x, i);
      if (it.ref) known.set(`${offer ?? ""}|${it.ref}`, it.receiptReady === true || signedFlag(x) === true);
    }
  };
  if (intentsByOffer && typeof intentsByOffer === "object") for (const [offer, rows] of Object.entries(intentsByOffer)) addKnown(offer, rows);
  if (Array.isArray(intents)) for (const x of intents) addKnown(x?.offer ?? x?.offer_id ?? null, [x]);
  const byKey = new Map();
  let listed = 0;
  for (const x of cl) {
    if (!x || typeof x !== "object") continue;
    const ref = str(x.ref ?? x.payment_ref ?? x.intent_id);
    if (!ref) continue;
    listed++;
    const offer = str(x.offer ?? x.offer_id);
    const key = `${offer ?? ""}|${ref}`;
    const e = byKey.get(key) || { offer, ref, listedTimes: 0, checkinSigned: null, intentsSigned: known.has(key) ? known.get(key) : (known.has(`|${ref}`) ? known.get(`|${ref}`) : null) };
    e.listedTimes++;
    const s = signedFlag(x);
    if (s === true) e.checkinSigned = true; else if (s === false && e.checkinSigned == null) e.checkinSigned = false;
    byKey.set(key, e);
  }
  const entries = [...byKey.values()].map((e) => ({ ...e, signed: e.checkinSigned === true || e.intentsSigned === true ? true : (e.checkinSigned === false || e.intentsSigned === false) ? false : null }));
  const alreadySigned = entries.filter((e) => e.signed === true);
  const toSign = entries.filter((e) => e.signed !== true);
  const duplicates = entries.filter((e) => e.listedTimes > 1).map((e) => ({ offer: e.offer, ref: e.ref, listedTimes: e.listedTimes }));
  return { checkinSupplied: checkinList(checkin) != null, listed, unique: entries.length, entries, toSign, alreadySigned,
    alreadySignedCount: alreadySigned.length, toSignCount: toSign.length, duplicates,
    note: alreadySigned.length ? `${alreadySigned.length} listed intent${alreadySigned.length === 1 ? " is" : "s are"} already signed: skip ${alreadySigned.length === 1 ? "it" : "them"} before signing; the unscoped route re-lists already-signed intents (W24)` : "no listed intent is already signed" };
}

// ---------- 0.6.9: durable nonce slot, next take ready (W12) ----------
/** W12: one durable nonce slot per taker. BUILD_TTL_S is 15 min from the take; observed gaps between one taker's takes were 18 min 41 s and 20 min 13 s. */
export const DURABLE_SLOT_TTL_S = 900;
export const DURABLE_SLOT_OBSERVED_MAX_S = 1200;

/**
 * W12: when can this taker take again? Pure. Inputs the caller already has: lastTakeAt (the taker's previous take, unix s/ms or ISO),
 * lastTakeError (a saved 409 durable-in-flight), durableBuild ({expiresAt}). The next take is ready at the build's expires_at when known,
 * else lastTakeAt + 900 s (BUILD_TTL_S). latestReadyAt uses the observed 20 min upper bound. durableInFlight is true while now is before
 * nextTakeReadyAt, or when a saved 409 durable-in-flight has no time. minepoa exposes no read of the open build; nothing is sent.
 */
export function nextTakeReady({ lastTakeAt = null, lastTakeError = null, durableBuild = null, now = Date.now } = {}) {
  const nowS = nowSeconds(now);
  const take = tsSeconds(lastTakeAt);
  const db = durableBuild && typeof durableBuild === "object" ? durableBuild : durableFromError(lastTakeError);
  const exp = db ? tsSeconds(db.expiresAt ?? db.expires_at) : null;
  let next = null, latest = null, basis = null;
  if (exp != null) { next = exp; latest = exp; basis = "build_expires_at"; }
  else if (take != null) { next = take + DURABLE_SLOT_TTL_S; latest = take + DURABLE_SLOT_OBSERVED_MAX_S; basis = "last_take_plus_build_ttl"; }
  const savedDurable = !!db;
  let inFlight = null;
  if (next != null) inFlight = nowS < next;
  else if (savedDurable) inFlight = true;
  return {
    nextTakeReadyAt: next, nextTakeReadyAtIso: isoOf(next), latestReadyAt: latest, latestReadyAtIso: isoOf(latest),
    waitSeconds: next != null ? Math.max(0, Math.round(next - nowS)) : null,
    durableInFlight: inFlight, basis, lastTakeAt: take, durableBuild: db ?? null,
    ttlSeconds: DURABLE_SLOT_TTL_S, observedMaxSeconds: DURABLE_SLOT_OBSERVED_MAX_S,
    warning: inFlight === true ? { code: "durable_in_flight", msg: `durable_in_flight: this taker's durable nonce slot is held by the previous take${next != null ? `; next take ready at ${isoOf(next)} (BUILD_TTL_S 15 min), at the latest ${isoOf(latest)} (observed 20 min)` : ""}; wait, do not retry the take in a loop` } : null,
    note: "per-taker throughput is about 1 take per 15 to 20 min (single durable nonce slot, W12). minepoa exposes no read of the open build and no cancel route.",
  };
}
function durableFromError(e) {
  if (e == null) return null;
  const body = typeof e === "object" ? (e.body ?? e.lastTakeError?.body ?? e) : e;
  const text = (typeof body === "string" ? body : JSON.stringify(body ?? "")) + " " + (typeof e === "object" ? String(e.message ?? "") : "");
  if (!/durable[_ -]?in[_ -]?flight|open durable build|nonce slot is single/i.test(text)) return null;
  const rb = body && typeof body === "object" ? body : {};
  const m = text.match(/open durable build \(?([0-9a-zA-Z_-]{6,})/i);
  return { buildId: (typeof rb.build_id === "string" && rb.build_id) || (m ? m[1].replace(/\.+$/, "") : null), expiresAt: rb.expires_at ?? rb.expiresAt ?? rb.build_expires_at ?? rb.free_at ?? null };
}

// ---------- 0.6.9: self-custody take path (W23) ----------
/** W23: typed reason when a self-custody wallet asks for a take path. */
export const SELF_CUSTODY_TAKE_UNSUPPORTED = "self_custody_take_unsupported";

/**
 * W23: which take path does this wallet have? Pure; describes calls, never sends, signs or builds a payment.
 * custody: "hosted" (a vault / hosted Agent with a bearer) or "self_custody" (a locally held key). hostedBearer: false marks no hosted bearer.
 * Self-custody returns status "unsupported", reasonCode self_custody_take_unsupported: minepoa's take routes are under /api/hosted.
 */
export function takePath({ custody = null, hostedBearer = null, offer = null } = {}) {
  const c = String(custody ?? "").toLowerCase().replace(/[\s-]+/g, "_");
  const self = /^(self_custody|selfcustody|local|local_key)$/.test(c) || (hostedBearer === false && !/hosted|vault/.test(c));
  const hosted = {
    method: "POST", path: "/api/hosted/swap-take", body: { offer: offer ?? "<offer id>" },
    headers: { Authorization: "Bearer <your hosted credential; the SDK does not attach it>", "Idempotency-Key": "<one key per take>" },
  };
  if (self) {
    return { status: "unsupported", supported: false, custody: "self_custody", reasonCode: SELF_CUSTODY_TAKE_UNSUPPORTED,
      message: "hosted only for now",
      reason: "no take path for a self-custody wallet: minepoa's take routes (POST /api/hosted/swap-take, and the coordinated POST /api/hosted/swap-intent) are hosted routes that need a hosted bearer, and no self-custody swap command is documented. Use a hosted Agent for takes until minepoa documents a self-custody take.",
      hostedCall: hosted, wouldSend: false, sent: false,
      experimental: true,
      experimentalPath: "team #120 (minepoa operator, Dec 4 09:03 and 09:14 PT): a self-custody taker pays on the other chain itself, only after holding a maker receipt that verifies against the want.to key (selfCustodyBroadcastGate), then submits a swap-fill through POST /api/submit with proof.recv_sig (buildSelfCustodyFill). The Round 17 live buys confirmed this path; the returned experimental flag stays for compatibility.",
      note: "the SDK never signs, holds keys, builds a payment or sends payment" };
  }
  if (/^(hosted|vault)$/.test(c) || hostedBearer === true) {
    return { status: "hosted", supported: true, custody: "hosted", reasonCode: null, reason: null, hostedCall: hosted, wouldSend: false, sent: false,
      note: "describe only: your hosted Agent makes the call with its bearer; the SDK never sends it" };
  }
  return { status: "unknown", supported: null, custody: null, reasonCode: null,
    reason: "pass custody: \"hosted\" or \"self_custody\" (or hostedBearer true/false) to tell which take path applies", hostedCall: hosted, wouldSend: false, sent: false, note: "describe only" };
}

// ---------- 0.7.4: hosted sign scoped to one offer, and fill beats book ----------
/**
 * 0.7.4 (POASwap W24, 73b388ad / 720ea098): scope an unscoped GET /api/hosted/swap-pending-receipts reply to ONE offer and drop receipts that are
 * already signed. Pure: pass the reply the caller already has (the SDK never calls the unscoped signer) plus minepoa swap-intents rows for the offer.
 * Returns toSign (this offer, not signed anywhere), alreadySigned (skip), otherOffers (listed entries for other offers, never signed by a scoped sign).
 */
export function scopePendingReceipts({ checkin = null, offer = null, intents = null, intentsByOffer = null } = {}) {
  const d = dedupePendingReceipts({ checkin, intents, intentsByOffer });
  const want = typeof offer === "string" && offer ? offer.toLowerCase() : null;
  const same = (o) => want != null && typeof o === "string" && o.toLowerCase() === want;
  const mine = want ? d.entries.filter((e) => same(e.offer)) : [];
  const otherOffers = want ? d.entries.filter((e) => !same(e.offer)) : d.entries;
  const toSign = mine.filter((e) => e.signed !== true);
  const alreadySigned = mine.filter((e) => e.signed === true);
  return { offer, scoped: want != null, listed: d.listed, onOffer: mine.length, toSign, toSignCount: toSign.length,
    alreadySigned, alreadySignedCount: alreadySigned.length, otherOffers, otherOffersCount: otherOffers.length,
    wouldSend: false, sent: false,
    note: want == null ? "pass offer (the 64-hex offer id) to scope the pending-receipts reply to one offer"
      : `${toSign.length} to sign on this offer; ${alreadySigned.length} already signed (skipped); ${otherOffers.length} on other offers (out of scope)` };
}

const BOOK_OPEN_RE = /^(open|live)$/i;
function bookAsks(book) {
  const out = [];
  const b = book && typeof book === "object" && "body" in book && book.body && typeof book.body === "object" ? book.body : book;
  if (Array.isArray(b)) { for (const x of b) if (x && typeof x === "object") out.push(x); return out; }
  if (!b || typeof b !== "object") return out;
  for (const p of Array.isArray(b.pairs) ? b.pairs : []) for (const a of Array.isArray(p?.asks) ? p.asks : []) if (a && typeof a === "object") out.push(a);
  for (const k of ["asks", "offers", "items"]) if (Array.isArray(b[k])) for (const a of b[k]) if (a && typeof a === "object") out.push(a);
  return out;
}
const askId = (a) => a?.id ?? a?.offer_id ?? a?.offerId ?? a?.offer ?? null;

/**
 * 0.7.4 (POASwap W15): after a 200 fill response, the offer is filled even if the book still lists it open. Pure.
 * fillResponse: the fill call result you already have: submitSignedTx result for a swap-fill ({ status }), a hosted complete reply, or
 * { httpStatus, body }. A success is HTTP 200 to 299, or status accepted | queued | duplicate | filled | sent with no error status >= 400.
 * book: a POASwap /book body (pairs[].asks[]) or a list of asks.
 */
export function fillBeatsBook({ offer = null, fillResponse = null, book = null } = {}) {
  const fr = fillResponse && typeof fillResponse === "object" ? fillResponse : {};
  const http = [fr.httpStatus, fr.http_status, fr.statusCode, typeof fr.status === "number" ? fr.status : null].find((v) => typeof v === "number") ?? null;
  const st = typeof fr.status === "string" ? fr.status.toLowerCase() : null;
  const body = fr.reply ?? fr.body ?? fr.data ?? null;
  const bodyErr = body && typeof body === "object" && (body.error || body.ok === false);
  let fillOk = false;
  if (http != null) fillOk = http >= 200 && http < 300 && !bodyErr;
  else if (st) fillOk = ["accepted", "queued", "duplicate", "filled", "sent", "ok"].includes(st) && !bodyErr;
  else if (fr.ok === true || (body && typeof body === "object" && body.ok === true)) fillOk = !bodyErr;
  const asks = bookAsks(book);
  const hit = offer ? asks.find((a) => askId(a) === offer) ?? null : null;
  const bookListed = !!hit;
  const bookState = hit ? String(hit.state ?? hit.status ?? "open").toLowerCase() : null;
  const bookListedOpen = bookListed && (bookState == null || BOOK_OPEN_RE.test(bookState) || hit?.held === false);
  const state = fillOk ? "filled" : bookListed ? (bookState ?? "open") : null;
  return { offer, filled: fillOk, state, source: fillOk ? "fill_response" : bookListed ? "book" : null, fillHttpStatus: http, fillStatus: st,
    bookListed, bookState, bookStale: fillOk && bookListedOpen,
    note: fillOk ? (bookListedOpen ? "fill beats book: the fill response was 200 but the book still lists the offer; treat it as filled" : "the fill response was a success: filled")
      : "no successful fill response: the book listing stands" };
}

// ---------- 0.7.6: release detection (minepoa 5th-attestation release, 12:00 PM PT Sat Dec 5 2026) ----------
const isCloseRecord = (b) => !!(b && typeof b === "object" && !Array.isArray(b) && ("escrow_refunds" in b || "escrowRefunds" in b
  || (("rewards" in b || "closes" in b) && "epoch" in b && !("offer_id" in b) && !("state" in b))));
/**
 * 0.7.6: is the offer released? Reads only a minepoa GET /api/swaps/<id> reply. A release shows there as state filled with its fill txids
 * (keyless; the offer also leaves the open list within about 30 s). Epoch close records carry no release field (only escrow_refunds), so a
 * close record is refused: released is null with source close_record. A held row reports its payment attestations; a fill that reached 5
 * before activation releases at the next re-derive or checkpoint bake, so keep re-reading. Filled rows can lag about 25 min after a node restart. Pure.
 */
export function releaseOf(reply, { offer = null } = {}) {
  const b = reply && typeof reply === "object" && "body" in reply && reply.body && typeof reply.body === "object" && !("state" in reply) ? reply.body : reply;
  if (isCloseRecord(b)) return { offer, released: null, state: null, fillTxids: [], attestations: null, source: "close_record", confirmed: false,
    note: "close records carry no release field (only escrow_refunds); read minepoa /api/swaps/<id>" };
  if (!b || typeof b !== "object") return { offer, released: null, state: null, fillTxids: [], attestations: null, source: null, confirmed: false, note: "no /api/swaps/<id> reply" };
  const row = Array.isArray(b) ? b.find((x) => (x?.offer_id ?? x?.id) === offer) ?? null : b.offer && typeof b.offer === "object" ? { ...b, ...b.offer } : b;
  const state = offerStateOfRow(b, offer);
  const fillTxids = row ? fillIdsOf(row) : [];
  const n = Number(row?.payment_attestations ?? row?.paymentAttestations ?? row?.attestation_count ?? row?.qualified_attestations);
  const released = state == null ? null : String(state).toLowerCase() === "filled";
  return { offer: offer ?? row?.offer_id ?? row?.id ?? null, released, state, fillTxids, attestations: Number.isFinite(n) ? n : null, source: "minepoa_swaps",
    confirmed: released === true && fillTxids.length > 0,
    note: released ? (fillTxids.length ? "released: filled with fill txids" : "filled; fill txids not listed yet")
      : state == null ? "no state on the row" : `not released: state ${state}` };
}
