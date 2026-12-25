// 0.7.2: maker auto-sign of the release receipt when exactly one intent is on the offer. On by default when a signer is supplied.
// 0.7.1 approval: Jake, 10:56 AM PT Dec 4 2026. Default-on: Jake, 11:48 to 11:49 AM PT Dec 4 ("Shouldn't we have it on by default"; "Nobody is using it right now besides us").
// Opt out with autoSign: false or enabled: false. An explicit dryRun: true still wins (signs and posts nothing). The signer hook is supplied
// by the caller (the key behind offer.want.to); the SDK never holds keys.
// It never pays, cancels or submits a tx. The only write is POST /api/swap-receipt { offer, ref, recv_sig }, at most once per ref.
// Browser safe: no node: imports.
import { parseWarming, cleanText } from "./errors.js";
import { normalizeIntent, orderIntents, offerStateOfRow, offerOpenOf, tsSeconds, scopePendingReceipts } from "./intents.js";
import { POA_CHAIN_ID, receiptMessage, verifyOfferReceipt, checkSignerHook, base58Encode, base58Decode } from "./selfcustody.js";
import { readSwapRefusal, V1_RECEIPT_CUTOFF_S } from "./swappayv1.js";
import { isSwapV2Offer } from "./swapguard.js";

// WS32: a receipt post rejected with one of these refusals is terminal for the offer: stop the watcher and never re-post.
const TERMINAL_POST_REFUSALS = new Set(["offer_expired", "offer_closed", "offer_already_filled"]);

const HEX64 = /^[0-9a-f]{64}$/i;
const POA_ADDR = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;

/** Default poll interval while the offer is open: 5 s (aim: receipt posted within about 15 s of the intent becoming visible). */
export const AUTO_SIGN_POLL_MS = 5000;
/** Light-load cap: the poll interval never goes below 3 s. */
export const AUTO_SIGN_MIN_POLL_MS = 3000;
/** Longest wait after warming or read errors: 60 s. */
export const AUTO_SIGN_MAX_BACKOFF_MS = 60000;
/** 0.7.4 fast poll: lowest allowed fast interval 1 s, and the fast window is bounded to 30 s after the first intent is seen. */
export const AUTO_SIGN_FAST_MIN_POLL_MS = 1000;
export const AUTO_SIGN_FAST_WINDOW_MS = 30000;
/** Reads (intents, offer) use a 60 s timeout (F51: minepoa reads have taken 21 s). */
export const AUTO_SIGN_READ_TIMEOUT_MS = 60000;

/** Skip reason codes reported to onSkip. */
export const AUTO_SIGN_SKIP_REASONS = Object.freeze(["no_intent", "multiple_intents", "terms_mismatch", "already_ready", "offer_not_open", "expired",
  "receipt_cutoff", "warming", "intents_unreadable", "offer_unreadable", "no_taker", "duplicate_ref", "signer_mismatch", "signer_declined", "bad_signature", "post_declined",
  "post_rejected", "post_unknown", "opt_in_required", "opted_out", "no_signer"]);

// Process-wide dedupe: one ref on one offer is signed and posted at most once per process, across watcher instances.
const SIGNED_REFS = new Map();   // `${offer}:${ref}` -> { signedAt, posted, outcome }
const keyOf = (offer, ref) => `${offer}:${ref}`;

const utf8 = (s) => new TextEncoder().encode(s);
const isBytes = (r) => r && typeof r === "object" && typeof r.byteLength === "number";

async function readJson(client, path, signal) {
  if (!client || typeof client.read !== "function") return { ok: false, body: null, warming: false, retryAfterSeconds: null, status: null, reason: "no client" };
  try {
    const body = await client.read(path, { signal, maxRetries: 0, failover: false, timeoutMs: AUTO_SIGN_READ_TIMEOUT_MS });
    const w = parseWarming(body);
    const warming = !!(w.warming || (body && typeof body === "object" && body.warming === true));
    return { ok: !warming, body, warming, retryAfterSeconds: w.retryAfterSeconds ?? w.readyEtaSeconds ?? null, status: 200, reason: warming ? "warming" : null };
  } catch (e) {
    const w = parseWarming(e?.body ?? e);
    const warming = !!(w.warming || e?.status === 503);
    const notFound = e?.status === 404;
    return { ok: false, body: e?.body ?? null, notFound, warming, retryAfterSeconds: w.retryAfterSeconds ?? w.readyEtaSeconds ?? e?.retryAfter ?? null,
      status: e?.status ?? null, reason: warming ? "warming" : notFound ? "not_found" : cleanText(String(e?.message || e), 100) };
  }
}

function listOf(b) {
  if (Array.isArray(b)) return b;
  if (b && typeof b === "object" && Array.isArray(b.intents)) return b.intents;
  return [];
}

function pickOffer(body, id) {
  if (!body || typeof body !== "object") return null;
  if (Array.isArray(body)) return body.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  for (const k of ["offer", "swap", "row"]) if (body[k] && typeof body[k] === "object" && !Array.isArray(body[k])) return { ...body, ...body[k] };
  if (Array.isArray(body.offers)) return body.offers.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  if (Array.isArray(body.swaps)) return body.swaps.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  return body;
}

const str = (v) => (v == null ? null : typeof v === "string" ? v : typeof v === "number" ? String(v) : null);
const makerOf = (o) => (typeof o?.maker === "string" ? o.maker : o?.maker?.addr ?? o?.maker?.address ?? o?.from ?? null);

function amountMicros(o) {
  const raw = o?.amount ?? o?.poa_locked ?? o?.poa_amount ?? o?.poa;
  if (raw == null) return null;
  const s = String(raw).trim();
  if (/^\d+(\.\d{1,6})?$/.test(s)) { const [w, f = ""] = s.split("."); return (BigInt(w) * 1000000n + BigInt((f + "000000").slice(0, 6))).toString(); }
  return null;
}

/** The offer terms the receipt message binds, normalized for comparison (pure). Missing fields are null. */
export function offerTermsOf(row, offerId = null, chainId = null) {
  const o = row && typeof row === "object" ? (row.body && typeof row.body === "object" ? row.body : row) : {};
  const w = o.want && typeof o.want === "object" ? o.want : {};
  const exp = o.expires_ts ?? o.expiresTs;
  return {
    offer: offerId ?? o.offer_id ?? o.id ?? null,
    maker: makerOf(o),
    poaMicros: amountMicros(o),
    wantChain: str(w.chain ?? o.want_chain)?.toLowerCase() ?? null,
    wantAsset: str(w.asset ?? o.want_asset) ?? null,
    wantAmount: str(w.amount ?? o.want_amount) ?? null,
    wantTo: str(w.to ?? o.pay_to ?? o.want_to) ?? null,
    expiresTs: Number.isInteger(exp) ? exp : (tsSeconds(exp) != null && Number.isInteger(Number(exp)) ? Number(exp) : null),
    chainId: chainId ?? o.cid ?? o.chain_id ?? null,
  };
}

const TERM_KEYS = ["offer", "maker", "poaMicros", "wantChain", "wantAsset", "wantAmount", "wantTo", "expiresTs", "chainId"];
const sameAddr = (chain, a, b) => (/^(ethereum|base)$/.test(String(chain)) && a.startsWith("0x") && b.startsWith("0x") ? a.toLowerCase() === b.toLowerCase() : a === b);
function sameAmount(a, b) {
  if (a === b) return true;
  const n = (x) => (/^\d+(\.\d+)?$/.test(x) ? x.replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "") : x);
  return n(a) === n(b);
}

/** Compare live offer terms with the expected terms (pure). { match, mismatches: [field], missing: [field] }. Fails closed on missing fields. */
export function compareOfferTerms(live, expected) {
  const mismatches = [], missing = [];
  for (const k of TERM_KEYS) {
    const a = live?.[k], b = expected?.[k];
    if (a == null || b == null) { missing.push(k); continue; }
    const eq = k === "wantTo" ? sameAddr(live.wantChain, String(a), String(b)) : k === "wantAmount" ? sameAmount(String(a), String(b)) : String(a) === String(b);
    if (!eq) mismatches.push(k);
  }
  return { match: mismatches.length === 0 && missing.length === 0, mismatches, missing };
}

function replyReady(reply, ref) {
  const b = reply && typeof reply === "object" ? reply : null;
  if (!b) return false;
  if (b.receipt_ready === true || b.receiptReady === true) return !b.ref || b.ref === ref;
  return false;
}

function sleepDefault(ms, signal) {
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms);
    if (signal) signal.addEventListener("abort", () => { clearTimeout(t); resolve(); }, { once: true });
  });
}

/**
 * 0.7.2 maker auto-sign watcher for ONE offer. On by default, live, when a signer is supplied.
 *
 * Options:
 * - offer: 64-hex offer id, or the offer row / tx body with terms.
 * - terms: expected offer terms { maker, amount | poa_locked, want: { chain, asset, amount, to }, expires_ts, chain_id? }. When omitted and
 *   offer is a row, that row is the expectation. When omitted and offer is an id, the terms of the first successful offer read are pinned.
 * - signer: caller-supplied receipt signer hook { address?, sign(payload) } for the key behind offer.want.to. Key material is refused.
 *   With no signer, the watcher skips with no_signer (it cannot post).
 * - autoSign / enabled: on by default. Pass autoSign: false or enabled: false to opt out.
 * - dryRun: false (default). dryRun: true reports what it would sign and signs and posts nothing. An explicit dryRun: true always wins.
 * - live: true (default). live: false is a dry run, unless dryRun is also false (dryRun: false forces live).
 * - approve(event): optional; when passed, called once per receipt before signing; true or { ok: true } allows it.
 * - pollMs 5000 (never below 3000), maxBackoffMs 60000, stopWhenSigned true, maxPolls null.
 * - onSigned(event), onSkip(event with reason), onDryRun(event), onPoll(event), onStop(summary).
 * - sleep(ms, signal), now() for tests. send(request) to replace the POST.
 *
 * Signs only when the intents read succeeded (not warming), exactly ONE intent is on the offer, that intent is not receipt_ready, the offer is
 * open and unexpired, and the live offer terms equal the expected terms. Otherwise it skips and reports why. Returns a handle:
 * { stop(), done, status(), signedRefs, events }. done resolves with the summary.
 */
export function autoSignReceipts(minepoa, options = {}) {
  const { offer, offerId, terms = null, signer = null, enabled, autoSign, dryRun, live, approve = null, pollMs = AUTO_SIGN_POLL_MS,
    fastPollMs = null, fastPollWindowMs = AUTO_SIGN_FAST_WINDOW_MS,
    maxBackoffMs = AUTO_SIGN_MAX_BACKOFF_MS, stopWhenSigned = true, maxPolls = null, onSigned, onSkip, onDryRun, onPoll, onStop,
    sleep = sleepDefault, now = Date.now, send = null, chainId = null, signal = null, pendingReceipts = null } = options;
  const id = offerId ?? (typeof offer === "string" ? offer : offer?.offer_id ?? offer?.id);
  if (!HEX64.test(String(id || ""))) throw new TypeError("offer must be a 64-hex offer id or an offer row with offer_id");
  const optedOut = autoSign === false || enabled === false;
  const explicitDry = dryRun === true || (live === false && dryRun !== false);
  const posting = !optedOut && !explicitDry;
  if (signer) checkSignerHook(signer, { needAddress: false });

  const interval = Math.max(AUTO_SIGN_MIN_POLL_MS, Number(pollMs) || AUTO_SIGN_POLL_MS);
  const backoffCap = Math.max(interval, Number(maxBackoffMs) || AUTO_SIGN_MAX_BACKOFF_MS);
  let expected = null;
  if (terms && typeof terms === "object") expected = offerTermsOf(terms, terms.offer ?? terms.offerId ?? id, terms.chainId ?? terms.chain_id ?? chainId ?? POA_CHAIN_ID);
  else if (offer && typeof offer === "object") expected = offerTermsOf(offer, id, chainId ?? offer.cid ?? offer.chain_id ?? POA_CHAIN_ID);

  const events = [];
  const signed = [];
  let stopped = false, stopReason = null, polls = 0, warmStreak = 0, nextDelay = interval;
  let lastSkip = null;
  const dryReported = new Set();
  let wake = null, pendingWake = false, intentSeenAt = null, pushCount = 0;
  const fast = fastPollMs != null && Number(fastPollMs) > 0 ? Math.max(AUTO_SIGN_FAST_MIN_POLL_MS, Number(fastPollMs)) : null;
  const abort = new AbortController();
  

  const emit = (kind, ev) => {
    const e = { kind, at: new Date(now()).toISOString(), offer: id, dryRun: !posting, ...ev };
    events.push(e);
    const cb = kind === "signed" ? onSigned : kind === "skip" ? onSkip : kind === "dry_run" ? onDryRun : kind === "poll" ? onPoll : null;
    if (typeof cb === "function") { try { cb(e); } catch { /* a logging hook must not break the watcher */ } }
    return e;
  };
  // Repeated identical skips (same reason and ref) are reported once, so a quiet offer does not flood the log every 5 s.
  const skip = (reason, detail, extra = {}) => {
    const k = `${reason}:${extra.ref ?? ""}`;
    if (lastSkip === k && extra.always !== true) return null;
    lastSkip = k;
    const { always, ...rest } = extra;
    return emit("skip", { reason, detail, ...rest });
  };

  // 0.7.6: pendingReceipts is an unscoped hosted GET /api/hosted/swap-pending-receipts reply the caller already has (or a function returning it).
  // The watcher scopes it to THIS offer with scopePendingReceipts and never signs a ref it lists as already signed. The SDK never calls the
  // unscoped hosted signer itself.
  let lastScope = null;
  async function readPending() {
    if (pendingReceipts == null) return null;
    try { return typeof pendingReceipts === "function" ? await pendingReceipts({ offer: id }) : pendingReceipts; } catch { return null; }
  }
  async function readBoth() {
    const ir = await readJson(minepoa, `/api/swap-intents/${id}`, abort.signal);
    const or = await readJson(minepoa, `/api/swaps/${id}`, abort.signal);
    const pending = await readPending();
    return { ir, or, pending };
  }

  /** Pure decision for one poll. */
  function decide(ir, or, pending = null) {
    const retry = Math.max(ir.retryAfterSeconds ?? 0, or.retryAfterSeconds ?? 0) || null;
    if (ir.warming || or.warming) return { action: "skip", reason: "warming", detail: "minepoa is warming (503); backing off", retryAfterSeconds: retry };
    if (!ir.ok) return { action: "skip", reason: "intents_unreadable", detail: `could not read swap-intents: ${ir.reason ?? "unknown"}`, retryAfterSeconds: retry };
    if (!or.ok) return { action: "skip", reason: "offer_unreadable", detail: `could not read the offer: ${or.reason ?? "unknown"}`, retryAfterSeconds: retry };
    const row = pickOffer(or.body, id);
    const live = offerTermsOf(row, id, row?.cid ?? row?.chain_id ?? chainId ?? POA_CHAIN_ID);
    const state = offerStateOfRow(or.body, id);
    const nowS = now() / 1000;
    if (live.expiresTs != null && live.expiresTs <= nowS) return { action: "skip", reason: "expired", detail: "the offer has expired", state, stop: true };
    // WS32: a v1 offer inside the 900 s receipt cutoff cannot have its receipt broadcast anymore; stop before signing. v2 keeps its own cutoff.
    if (live.expiresTs != null && !isSwapV2Offer(row) && (live.expiresTs - nowS) <= V1_RECEIPT_CUTOFF_S) return { action: "skip", reason: "receipt_cutoff", detail: `the offer is inside the ${V1_RECEIPT_CUTOFF_S} s receipt cutoff: do not sign a release receipt`, state, stop: true };
    if (offerOpenOf(state) === false) return { action: "skip", reason: "offer_not_open", detail: `offer state ${state}`, state, stop: /filled|settled|cancelled|canceled|refunded|closed/i.test(String(state)) };
    if (state == null) return { action: "skip", reason: "offer_unreadable", detail: "the offer row has no state" };
    const intents = listOf(ir.body).filter((x) => x && typeof x === "object").map((x, i) => normalizeIntent(x, i)).filter((x) => x.ref);
    const ordered = orderIntents(intents);
    if (!expected && live.maker && live.wantTo) expected = { ...live };   // pin the terms of the first good offer read
    if (ordered.length === 0) return { action: "skip", reason: "no_intent", detail: "no intent on the offer yet", intentCount: 0 };
    if (ordered.length > 1) return { action: "skip", reason: "multiple_intents", detail: `${ordered.length} intents on the offer: auto-sign only when exactly one`, intentCount: ordered.length,
      refs: ordered.map((x) => x.ref) };
    const only = ordered[0];
    const cmp = compareOfferTerms(live, expected);
    if (!cmp.match) return { action: "skip", reason: "terms_mismatch", detail: `offer terms differ from the expected terms (${[...cmp.mismatches, ...cmp.missing.map((m) => m + " missing")].join(", ")})`,
      mismatches: cmp.mismatches, missing: cmp.missing, ref: only.ref };
    if (only.receiptReady) return { action: "skip", reason: "already_ready", detail: "the one intent is already receipt_ready", ref: only.ref, stop: stopWhenSigned };
    if (pending != null) {
      const sc = scopePendingReceipts({ checkin: pending, offer: id, intentsByOffer: { [id]: listOf(ir.body).filter((x) => x && typeof x === "object") } });
      lastScope = { toSign: sc.toSignCount, alreadySigned: sc.alreadySignedCount, otherOffers: sc.otherOffersCount };
      if (sc.alreadySigned.some((e) => e.ref === only.ref)) return { action: "skip", reason: "already_ready", detail: "the scoped pending-receipts reply lists this ref as already signed", ref: only.ref, stop: stopWhenSigned };
    }
    const prev = SIGNED_REFS.get(keyOf(id, only.ref));
    if (prev && (prev.posted || !prev.sig)) return { action: "skip", reason: "duplicate_ref", detail: "this process already posted (or attempted to post) a receipt for this ref; never signs or posts twice",
      ref: only.ref, stop: stopWhenSigned };
    if (!only.taker || !POA_ADDR.test(only.taker)) return { action: "skip", reason: "no_taker", detail: "the intent has no poa1 taker address", ref: only.ref };
    let message;
    try { message = receiptMessage({ offer: row, offerId: id, taker: only.taker, ref: only.ref, chainId: live.chainId ?? POA_CHAIN_ID }); }
    catch (e) { return { action: "skip", reason: "terms_mismatch", detail: `cannot build the receipt message: ${cleanText(String(e?.message || e), 120)}`, ref: only.ref }; }
    const signerAddr = signer && typeof signer === "object" ? signer.address : null;
    if (typeof signerAddr === "string" && signerAddr && live.wantTo && !sameAddr(live.wantChain, signerAddr, live.wantTo)) {
      return { action: "skip", reason: "signer_mismatch", detail: "signer.address is not the key behind offer.want.to; only that key signs the receipt", ref: only.ref };
    }
    return { action: "sign", ref: only.ref, taker: only.taker, message, row, state, intentCount: 1 };
  }

  async function postOnce(receipt) {
    const request = { method: "POST", path: "/api/swap-receipt", body: { offer: receipt.offer, ref: receipt.ref, recv_sig: receipt.recv_sig } };
    let reply = null, error = null;
    try { reply = send ? await send(request) : await minepoa.request("POST", "/api/swap-receipt", { body: request.body, maxRetries: 0, timeoutMs: AUTO_SIGN_READ_TIMEOUT_MS }); }
    catch (e) { error = e; reply = e?.body ?? null; }
    return { request, reply, error };
  }

  async function rereadReady(ref) {
    const r = await readJson(minepoa, `/api/swap-intents/${id}`, abort.signal);
    if (!r.ok) return { read: false, receiptReady: null, warming: r.warming };
    const it = listOf(r.body).filter((x) => x && typeof x === "object").map((x, i) => normalizeIntent(x, i)).find((x) => x.ref === ref);
    return { read: true, receiptReady: it ? it.receiptReady : null, warming: false };
  }

  async function act(d) {
    const base = { ref: d.ref, taker: d.taker, message: d.message };
    if (!posting) {
      if (!dryReported.has(d.ref)) {
        dryReported.add(d.ref);
        emit("dry_run", { ...base, wouldSign: true, signed: false, posted: false,
          request: { method: "POST", path: "/api/swap-receipt", body: { offer: id, ref: d.ref, recv_sig: "<signature from your signer>" } },
          detail: "dry run: would sign and post this receipt; nothing signed or posted. Omit dryRun (or pass live: true) to post." });
      }
      return { done: false };
    }
    if (!signer) { skip("signer_declined", "no signer hook supplied", base); return { done: false }; }
    if (typeof approve === "function") {
      let a;
      try { a = await approve({ kind: "maker-auto-sign-receipt", offer: id, ref: d.ref, taker: d.taker, message: d.message }); } catch { a = false; }
      if (!(a === true || a?.ok === true)) { skip("post_declined", "approve() did not allow this receipt", base); return { done: false }; }
    }
    // Re-read right before signing: still exactly one intent, same ref, not ready.
    const pre = await readBoth();
    const again = decide(pre.ir, pre.or, pre.pending);
    if (again.action !== "sign" || again.ref !== d.ref) {
      if (again.action === "skip") skip(again.reason, `changed before signing: ${again.detail}`, { ref: d.ref });
      return { done: false };
    }
    const prior = SIGNED_REFS.get(keyOf(id, d.ref));
    let sig = prior && !prior.posted ? prior.sig ?? null : null;   // signed earlier but not posted: reuse, never sign twice
    if (!sig) try {
      const r = await signer.sign({ kind: "swap-receipt", offer: id, ref: d.ref, taker: d.taker, algorithm: signer.algorithm ?? "ed25519", scheme: "poa-swapfill-v1",
        encoding: "utf8", message: d.message, bytes: utf8(d.message) });
      sig = typeof r === "string" ? r : isBytes(r) ? base58Encode(r) : r && typeof r === "object" && typeof r.signature === "string" ? r.signature : null;
      if (sig) base58Decode(sig);
    } catch (e) { sig = null; }
    if (!sig) { skip("signer_declined", "the receipt signer returned no signature", base); return { done: false }; }
    SIGNED_REFS.set(keyOf(id, d.ref), { signedAt: now(), posted: false, outcome: "signed", sig });
    const v = verifyOfferReceipt({ offer: d.row, offerId: id, ref: d.ref, taker: d.taker, recvSig: sig, chainId: chainId ?? expected?.chainId ?? POA_CHAIN_ID });
    if (v.verified === false) { SIGNED_REFS.set(keyOf(id, d.ref), { signedAt: now(), posted: true, outcome: "bad_signature" }); skip("bad_signature", "the signature does not verify against the want.to key for this offer, ref and terms", base); return { done: false }; }
    const receipt = { offer: id, ref: d.ref, recv_sig: sig };
    // Re-read intents right before posting (as in the Dec 4 maker test): still exactly one intent, same ref, not receipt_ready.
    const prePost = await readJson(minepoa, `/api/swap-intents/${id}`, abort.signal);
    const preList = prePost.ok ? listOf(prePost.body).filter((x) => x && typeof x === "object").map((x, i) => normalizeIntent(x, i)).filter((x) => x.ref) : null;
    if (!preList || preList.length !== 1 || preList[0].ref !== d.ref || preList[0].receiptReady) {
      // Nothing posted. The signature is kept: a later poll posts it only if the same single intent is still there, without signing again.
      const reason = !preList ? (prePost.warming ? "warming" : "intents_unreadable") : preList.length === 0 ? "no_intent" : preList.length > 1 ? "multiple_intents"
        : preList[0].ref !== d.ref ? "terms_mismatch" : "already_ready";
      skip(reason, "changed before posting: the signed receipt was not posted", { ref: d.ref });
      return { done: false };
    }
    // WS32: re-check the v1 900 s receipt cutoff on the pre-post re-read too. A receipt signed just outside the window must not be posted
    // inside it. The offer's expires_ts is immutable, so the pinned expected terms carry it; a v2 offer keeps its own cutoff.
    const preExp = expected?.expiresTs;
    if (preExp != null && !isSwapV2Offer(d.row) && (preExp - now() / 1000) <= V1_RECEIPT_CUTOFF_S) {
      skip("receipt_cutoff", `the offer entered the ${V1_RECEIPT_CUTOFF_S} s receipt cutoff before posting: the signed receipt was not posted`, { ref: d.ref });
      return { done: true, reason: "receipt_cutoff" };
    }
    const p = await postOnce(receipt);
    const entry = SIGNED_REFS.get(keyOf(id, d.ref));
    entry.posted = true;   // one post per ref, whatever the outcome: never re-post blind
    const st = p.error?.status ?? null;
    let outcome, reread = null;
    if (!p.error && replyReady(p.reply, d.ref)) outcome = "posted";
    else if (!p.error && p.reply && typeof p.reply === "object" && p.reply.ok === true) outcome = "posted";
    else if (st != null && st >= 400 && st < 500 && st !== 408 && st !== 429) outcome = "rejected";
    else outcome = "unknown";
    if (outcome !== "posted") {
      reread = await rereadReady(d.ref);
      if (reread.receiptReady === true) outcome = "posted";
    }
    entry.outcome = outcome;
    if (outcome === "posted") {
      signed.push(d.ref);
      emit("signed", { ...base, receipt, posted: true, signed: true, verified: v.verified, reply: p.reply ?? null, httpStatus: st,
        confirmedBy: reread ? "swap-intents reread" : "post reply" });
      return { done: stopWhenSigned, reason: "signed" };
    }
    if (outcome === "rejected") {
      // WS32: a 409 offer_expired (or offer_closed / offer_already_filled) is terminal: stop this watcher, never re-post.
      const sr = readSwapRefusal(p.reply ?? p.error?.body, { status: st });
      const terminal = sr.known && TERMINAL_POST_REFUSALS.has(sr.reason);
      skip("post_rejected", `POST /api/swap-receipt answered HTTP ${st}: ${sr.known ? "refused (" + sr.reason + ")" : cleanText(String(p.reply?.error ?? p.error?.message ?? ""), 120)}`,
        { ...base, httpStatus: st, reread, refusal: sr.known ? sr : null });
      return terminal ? { done: true, reason: "post_rejected" } : { done: false };
    }
    skip("post_unknown", "the receipt post outcome is unknown; re-read swap-intents for receipt_ready; never re-post", { ...base, httpStatus: st, reread });
    return { done: false };
  }

  function backoff(retryAfterSeconds) {
    warmStreak += 1;
    const ra = Number.isFinite(Number(retryAfterSeconds)) && retryAfterSeconds != null ? Number(retryAfterSeconds) * 1000 : 0;
    const expo = interval * 2 ** Math.min(warmStreak, 6);
    nextDelay = Math.min(backoffCap, Math.max(interval, ra, expo));
  }

  function delay() {
    if (fast && intentSeenAt != null && now() - intentSeenAt <= fastPollWindowMs && warmStreak === 0) return fast;
    return nextDelay;
  }

  async function loop() {
    if (optedOut) {
      skip("opted_out", "maker auto-sign was opted out; omit autoSign: false (or enabled: false) to run. It is on by default when a signer is supplied.");
      return summary("disabled");
    }
    if (posting && !signer) {
      skip("no_signer", "no receipt signer hook supplied; auto-sign cannot post. Pass signer for the key behind offer.want.to, or autoSign: false to opt out.");
      return summary("no_signer");
    }
    while (!stopped) {
      polls += 1;
      const t0 = now();
      const { ir, or, pending } = await readBoth();
      if (stopped) break;
      const d = decide(ir, or, pending);
      if (intentSeenAt == null && ir.ok && !ir.warming && listOf(ir.body).some((x) => x && typeof x === "object")) intentSeenAt = now();
      emit("poll", { poll: polls, action: d.action, reason: d.reason ?? null, intentCount: d.intentCount ?? null, readMs: now() - t0, nextDelayMs: delay() });
      if (d.action === "skip") {
        skip(d.reason, d.detail, { ref: d.ref ?? null, retryAfterSeconds: d.retryAfterSeconds ?? null,
          ...(d.mismatches ? { mismatches: d.mismatches, missing: d.missing } : {}), ...(d.state !== undefined ? { state: d.state } : {}) });
        if (d.reason === "warming" || d.reason === "intents_unreadable" || d.reason === "offer_unreadable") backoff(d.retryAfterSeconds);
        else { warmStreak = 0; nextDelay = interval; }
        if (d.stop) { stopReason = d.reason; break; }
      } else {
        warmStreak = 0; nextDelay = interval;
        lastSkip = null;
        const r = await act(d);
        if (r.done) { stopReason = r.reason; break; }
      }
      if (maxPolls != null && polls >= maxPolls) { stopReason = stopReason ?? "max_polls"; break; }
      if (stopped) break;
      await new Promise((resolve) => {
        if (pendingWake) { pendingWake = false; resolve(); return; }
        wake = resolve; sleep(delay(), abort.signal).then(resolve, resolve);
      });
      wake = null;
    }
    return summary(stopReason ?? "stopped");
  }

  function summary(reason) {
    const s = { offer: id, stopped: true, reason, polls, dryRun: !posting, signedRefs: [...signed], events: events.length };
    if (typeof onStop === "function") { try { onStop(s); } catch { /* ignore */ } }
    return s;
  }

  const done = Promise.resolve().then(loop);
  const handle = {
    stop(reason = "stopped") { stopped = true; stopReason = stopReason ?? reason; try { abort.abort(); } catch { /* ignore */ } if (wake) wake(); return done; },
    /** 0.7.4 push / webhook entry point: poll now instead of waiting out the interval (for example when a feed pushes an intent or receipt event).
     * A speed hint only: the next poll re-reads minepoa and applies every guard. */
    notify(event = null) {
      pushCount += 1;
      emit("push", { push: event && typeof event === "object" ? { type: event.type ?? event.kind ?? null } : null });
      if (wake) { const w = wake; wake = null; w(); } else pendingWake = true;
      return true;
    },
    done,
    status: () => ({ offer: id, running: !stopped, polls, dryRun: !posting, nextDelayMs: nextDelay, signedRefs: [...signed], scope: lastScope }),
    events,
  };
  if (signal) { if (signal.aborted) handle.stop("signal"); else signal.addEventListener("abort", () => handle.stop("signal"), { once: true }); }
  return handle;
}

/** Test helper: clear the process-wide per-ref dedupe. */
export function resetAutoSignDedupe() { SIGNED_REFS.clear(); }

/** One-line start when the offer-post path does not have the want.to signer. */
export const AUTO_SIGN_ONE_LINER = "autoSignReceipts(minepoa, { offer: txid, terms: signedOffer, signer: receiptSigner })";

/**
 * After a self-custody swap-offer is accepted, start the auto-sign watcher when a receipt signer (the key behind want.to) is supplied.
 * Opt out with autoSign: false. When no receipt signer is given, returns a one-line hint and does not start a watcher.
 */
export function maybeStartAutoSignAfterOffer(minepoa, { signed, txid, receiptSigner, autoSign, ...watchOpts } = {}) {
  const hint = AUTO_SIGN_ONE_LINER;
  if (!signed || signed.type !== "swap-offer") return { autoSign: null, autoSignHint: null, autoSignStarted: false };
  if (autoSign === false) return { autoSign: null, autoSignHint: hint, autoSignStarted: false };
  if (!receiptSigner) return { autoSign: null, autoSignHint: hint, autoSignStarted: false };
  const id = txid ?? signed.offer_id ?? signed.id;
  const handle = autoSignReceipts(minepoa, { offer: { ...signed, offer_id: id, id }, offerId: id, terms: signed, signer: receiptSigner, ...watchOpts });
  return { autoSign: handle, autoSignHint: null, autoSignStarted: true };
}
