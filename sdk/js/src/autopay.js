// 0.7.4: taker auto-pay. Parallel to maker auto-sign (autosign.js). ON and live when a payer hook is supplied (Jake, 1:18 PM PT Dec 4 2026:
// "the whole process is for efficiency"). Opt out with autoPay: false or enabled: false. An explicit dryRun: true still wins.
// Pays only when the taker's intent is receipt_ready AND the maker receipt verifies (verifyOfferReceipt) AND the offer terms match the expected
// terms exactly (want amount, pay-to, memo) for that ref. One payment per ref: a process-wide record plus an optional lock store and journal.
// The SDK never holds keys: it only calls the caller-supplied payer hook, and refuses a payer that carries key material.
// Browser safe: no node: imports.
import { parseWarming, cleanText } from "./errors.js";
import { normalizeIntent, offerStateOfRow, offerOpenOf, otherTakerIntentCheck, fillBeatsBook } from "./intents.js";
import { POA_CHAIN_ID, verifyOfferReceipt } from "./selfcustody.js";
import { offerTermsOf, compareOfferTerms } from "./autosign.js";
import { isSwapV2Offer } from "./swapguard.js";
import { V1_RECEIPT_CUTOFF_S, receiptPayGate } from "./swappayv1.js";
import { riskLimits } from "./risk.js";

const HEX64 = /^[0-9a-f]{64}$/i;
const POA_ADDR = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
const SECRET_KEYS = ["privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk", "keypair", "key"];

export const AUTO_PAY_POLL_MS = 5000;
export const AUTO_PAY_MIN_POLL_MS = 3000;
export const AUTO_PAY_MAX_BACKOFF_MS = 60000;
export const AUTO_PAY_READ_TIMEOUT_MS = 60000;

export const AUTO_PAY_SKIP_REASONS = Object.freeze(["opted_out", "no_payer", "no_intent", "ref_not_on_offer", "not_ready", "receipt_missing",
  "receipt_not_verified", "receipt_unreadable", "terms_mismatch", "memo_mismatch", "other_taker_intent", "already_broadcast", "offer_not_open", "expired", "offer_expiring",
  "do_not_pay", "hold_passed", "warming", "intents_unreadable", "offer_unreadable", "duplicate_ref", "risk_limit", "kill_switch", "payer_declined", "pay_failed", "pay_unknown"]);

// Process-wide: one payment per (offer, ref). attempted is set BEFORE the payer is called, so a crash mid-pay never pays twice.
const PAID_REFS = new Map();   // `${offer}:${ref}` -> { at, state: "attempted" | "paid" | "unknown" | "failed" }
const keyOf = (offer, ref) => `${offer}:${ref}`;
/** Test helper: clear the process-wide per-ref payment record. */
export function resetAutoPayDedupe() { PAID_REFS.clear(); }

/** A payer hook is a function pay(payload) or { pay(payload) }. Key material is refused. */
export function checkPayerHook(payer) {
  if (!payer) throw new TypeError("payer is required: a function pay(payload) or { pay(payload) } supplied by the caller; the SDK never holds keys");
  if (typeof payer === "function") return payer;
  if (typeof payer !== "object") throw new TypeError("payer must be a function or an object with pay(payload)");
  const leak = SECRET_KEYS.filter((k) => k in payer);
  if (leak.length) throw new TypeError(`payer must not carry key material (${leak.join(", ")}); pass only { pay }`);
  if (typeof payer.pay !== "function") throw new TypeError("payer.pay(payload) is required");
  return payer;
}
const payerFn = (payer) => (typeof payer === "function" ? payer : payer.pay.bind(payer));

async function readJson(client, path, signal) {
  if (!client || typeof client.read !== "function") return { ok: false, body: null, warming: false, retryAfterSeconds: null, reason: "no client" };
  try {
    const body = await client.read(path, { signal, maxRetries: 0, failover: false, timeoutMs: AUTO_PAY_READ_TIMEOUT_MS });
    const w = parseWarming(body);
    const warming = !!(w.warming || (body && typeof body === "object" && body.warming === true));
    return { ok: !warming, body, warming, retryAfterSeconds: w.retryAfterSeconds ?? w.readyEtaSeconds ?? null, reason: warming ? "warming" : null };
  } catch (e) {
    const w = parseWarming(e?.body ?? e);
    const warming = !!(w.warming || e?.status === 503);
    return { ok: false, body: e?.body ?? null, warming, retryAfterSeconds: w.retryAfterSeconds ?? w.readyEtaSeconds ?? e?.retryAfter ?? null,
      reason: warming ? "warming" : cleanText(String(e?.message || e), 100) };
  }
}
const listOf = (b) => (Array.isArray(b) ? b : b && typeof b === "object" && Array.isArray(b.intents) ? b.intents : []);
function pickOffer(body, id) {
  if (!body || typeof body !== "object") return null;
  if (Array.isArray(body)) return body.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  for (const k of ["offer", "swap", "row"]) if (body[k] && typeof body[k] === "object" && !Array.isArray(body[k])) return { ...body, ...body[k] };
  if (Array.isArray(body.offers)) return body.offers.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  if (Array.isArray(body.swaps)) return body.swaps.find((x) => (x?.offer_id ?? x?.id) === id) || null;
  return body;
}
const bodyOf = (o) => (o && typeof o === "object" && o.body && typeof o.body === "object" ? o.body : o);
/** The offer memo as a string ("" when the offer has none). */
export function memoOf(row) {
  const o = bodyOf(row);
  const m = o && typeof o === "object" ? (o.memo ?? o.note ?? null) : null;
  return m == null ? "" : String(m);
}
const RECEIPT_KEYS = ["recv_sig", "recvSig", "receipt_sig", "receiptSig"];
function sigIn(o) {
  if (typeof o === "string" && o) return o;
  if (!o || typeof o !== "object") return null;
  for (const k of RECEIPT_KEYS) if (typeof o[k] === "string" && o[k]) return o[k];
  if (o.receipt && typeof o.receipt === "object") return sigIn(o.receipt);
  return null;
}

function sleepDefault(ms, signal) {
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms);
    if (signal) signal.addEventListener("abort", () => { clearTimeout(t); resolve(); }, { once: true });
  });
}

/**
 * 0.7.4 taker auto-pay watcher for ONE offer and ONE intent (ref). ON and live when a payer is supplied.
 * Options: offer (id or row), terms (expected offer terms incl. memo), ref (the taker's intent ref, required), taker (poa1),
 * receipt (the maker receipt the taker holds: recv_sig string or { recv_sig }) or readReceipt({ offer, ref }) returning it,
 * payer, autoPay / enabled (opt out with false), dryRun, live, risk (a riskLimits() gate; default one with the default caps),
 * usd (value of the payment in USD for the caps, or usdOf(payment)), lock (once-lock store { create, has }), journal ({ append }),
 * pollMs, fastPollMs, fastPollWindowMs, maxBackoffMs, maxPolls, stopWhenPaid, onPaid, onSkip, onDryRun, onPoll, onStop, sleep, now, signal.
 * 0.7.6: book (a POASwap /book body, or a function returning one) is read only when the payer returns fillResponse; fillBeatsBook then reports
 * the fill on the paid event and the summary (fill), so a 200 fill wins over a stale book.
 */
export function autoPayReceipts(minepoa, options = {}) {
  const { offer, offerId, terms = null, ref = null, taker = null, receipt = null, readReceipt = null, payer = null, autoPay, enabled, dryRun, live,
    risk = undefined, usd = null, usdOf = null, lock = null, journal = null, pollMs = AUTO_PAY_POLL_MS, fastPollMs = null, fastPollWindowMs = 30000,
    maxBackoffMs = AUTO_PAY_MAX_BACKOFF_MS, maxPolls = null, stopWhenPaid = true, onPaid, onSkip, onDryRun, onPoll, onStop, sleep = sleepDefault,
    now = Date.now, chainId = null, signal = null, book = null } = options;
  const id = offerId ?? (typeof offer === "string" ? offer : offer?.offer_id ?? offer?.id);
  if (!HEX64.test(String(id || ""))) throw new TypeError("offer must be a 64-hex offer id or an offer row with offer_id");
  if (typeof ref !== "string" || !ref) throw new TypeError("ref (the taker's intent payment ref) is required: auto-pay pays for exactly one intent");
  if (payer) checkPayerHook(payer);
  const optedOut = autoPay === false || enabled === false;
  const explicitDry = dryRun === true || (live === false && dryRun !== false);
  const paying = !optedOut && !explicitDry && !!payer;
  const gate = risk === undefined || risk === null ? riskLimits() : risk === false ? riskLimits({ limits: false }) : risk;   // risk: false drops the caps; the kill switch stays armed
  const interval = Math.max(AUTO_PAY_MIN_POLL_MS, Number(pollMs) || AUTO_PAY_POLL_MS);
  const backoffCap = Math.max(interval, Number(maxBackoffMs) || AUTO_PAY_MAX_BACKOFF_MS);
  const fast = fastPollMs != null && Number(fastPollMs) > 0 ? Math.max(1000, Number(fastPollMs)) : null;
  let expected = null, expectedMemo = null, expectedHasMemo = false;
  const termsSrc = terms && typeof terms === "object" ? terms : offer && typeof offer === "object" ? offer : null;
  if (termsSrc) {
    expected = offerTermsOf(termsSrc, termsSrc.offer ?? termsSrc.offerId ?? id, termsSrc.chainId ?? termsSrc.chain_id ?? chainId ?? POA_CHAIN_ID);
    const b = bodyOf(termsSrc);
    expectedHasMemo = !!(b && typeof b === "object" && ("memo" in b || "note" in b));
    expectedMemo = memoOf(termsSrc);
  }

  const events = [];
  const paid = [];
  let stopped = false, stopReason = null, polls = 0, warmStreak = 0, nextDelay = interval, lastSkip = null, wake = null;
  let intentSeenAt = null, pushCount = 0, pendingWake = false, fill = null;
  const dryReported = new Set();
  const abort = new AbortController();

  const emit = (kind, ev) => {
    const e = { kind, at: new Date(now()).toISOString(), offer: id, ref, dryRun: !paying, ...ev };
    events.push(e);
    const cb = kind === "paid" ? onPaid : kind === "skip" ? onSkip : kind === "dry_run" ? onDryRun : kind === "poll" ? onPoll : null;
    if (typeof cb === "function") { try { cb(e); } catch { /* a logging hook must not break the watcher */ } }
    return e;
  };
  const skip = (reason, detail, extra = {}) => {
    const k = `${reason}:${extra.ref ?? ref}`;
    if (lastSkip === k && extra.always !== true) return null;
    lastSkip = k;
    const { always, ...rest } = extra;
    return emit("skip", { reason, detail, ...rest });
  };
  const jlog = async (entry) => { if (journal && typeof journal.append === "function") { try { await journal.append({ at: new Date(now()).toISOString(), offer: id, ref, ...entry }); } catch { /* journal failure must not pay twice: the in-memory record still holds */ } } };

  async function journalHasPay() {
    if (!journal || typeof journal.entries !== "function") return false;
    try {
      const rows = await journal.entries();
      let open = false;
      for (const r of rows || []) {
        if (!r || r.offer !== id || r.ref !== ref) continue;
        if (/^pay_(attempt|done|unknown)$/.test(String(r.kind))) open = true;
        else if (r.kind === "pay_attempt_released" || r.kind === "pay_declined") open = false;
      }
      return open;
    } catch { return true; }   // unreadable journal: fail closed, never risk a double pay
  }

  async function readBoth() {
    const ir = await readJson(minepoa, `/api/swap-intents/${id}`, abort.signal);
    const or = await readJson(minepoa, `/api/swaps/${id}`, abort.signal);
    return { ir, or };
  }

  // WS32: a node do_not_pay signal (JSON boolean true) on any source blocks the payer, and so does a passed hold_until (receiptPayGate).
  // Checked on the receipt option, the taker intent row, the offer row and the readReceipt result. The readReceipt result is read whenever
  // the hook is supplied (not only when no sig was found): a known receipt sig must never hide a do_not_pay or a passed hold_until from the node.
  // WS32 r2: if readReceipt is supplied and THROWS, the receipt is treated as unreadable (unreadable: true) and the payer is never called,
  // even when a sig was already found on another source: a thrown read hook must fail closed, not pay blind.
  const dnpOf = (o) => { const b = bodyOf(o); return !!(o && typeof o === "object" && o.do_not_pay === true) || !!(b && typeof b === "object" && b.do_not_pay === true); };
  // A passed hold_until on any source (gate reason hold_passed): nowTs > hold_until means the pay window closed; never pay. The 900 s cutoff is
  // handled separately above, so the gate runs with nowTs only (hold_until can pass while more than 900 s still remain before expiry).
  const holdPassedOf = (o) => {
    const nowS = Math.floor(now() / 1000);
    for (const src of [o, bodyOf(o)]) {
      if (src && typeof src === "object") { const g = receiptPayGate(src, { nowTs: nowS }); if (!g.payOk && g.reason === "hold_passed") return g; }
    }
    return null;
  };
  async function receiptInfo(mine, row) {
    let doNotPay = dnpOf(receipt) || dnpOf(mine?.raw) || dnpOf(row);
    let hold = holdPassedOf(receipt) || holdPassedOf(mine?.raw) || holdPassedOf(row);
    let sig = sigIn(receipt) || sigIn(mine?.raw) || sigIn(row);
    let unreadable = false;
    if (typeof readReceipt === "function") {
      try { const rr = await readReceipt({ offer: id, ref }); if (!sig) sig = sigIn(rr); if (dnpOf(rr)) doNotPay = true; if (!hold) hold = holdPassedOf(rr); }
      catch { unreadable = true; }   // WS32 r2: readReceipt threw -> the receipt is unreadable; fail closed and never pay, even when a sig is already known
    }
    return { sig, doNotPay, hold, unreadable };
  }

  /** Decide from one poll. */
  async function decide(ir, or, { ignoreOwnLock = false } = {}) {
    const retry = Math.max(ir.retryAfterSeconds ?? 0, or.retryAfterSeconds ?? 0) || null;
    if (ir.warming || or.warming) return { action: "skip", reason: "warming", detail: "minepoa is warming (503); backing off", retryAfterSeconds: retry };
    if (!ir.ok) return { action: "skip", reason: "intents_unreadable", detail: `could not read swap-intents: ${ir.reason ?? "unknown"}`, retryAfterSeconds: retry };
    if (!or.ok) return { action: "skip", reason: "offer_unreadable", detail: `could not read the offer: ${or.reason ?? "unknown"}`, retryAfterSeconds: retry };
    const row = pickOffer(or.body, id) || {};
    const liveTerms = offerTermsOf(row, id, row?.cid ?? row?.chain_id ?? chainId ?? POA_CHAIN_ID);
    const state = offerStateOfRow(or.body, id);
    if (liveTerms.expiresTs != null && liveTerms.expiresTs <= now() / 1000) return { action: "skip", reason: "expired", detail: "the offer has expired", stop: true };
    // WS32: a v1 offer inside the 900 s receipt cutoff can no longer have its payment broadcast; stop before paying. v2 keeps its own cutoff.
    if (liveTerms.expiresTs != null && !isSwapV2Offer(row) && (liveTerms.expiresTs - now() / 1000) <= V1_RECEIPT_CUTOFF_S) return { action: "skip", reason: "offer_expiring", detail: `the offer is inside the ${V1_RECEIPT_CUTOFF_S} s receipt cutoff: do not pay`, stop: true };
    if (offerOpenOf(state) === false) return { action: "skip", reason: "offer_not_open", detail: `offer state ${state}`, stop: true };
    const rawList = listOf(ir.body).filter((x) => x && typeof x === "object");
    const intents = rawList.map((x, i) => ({ ...normalizeIntent(x, i), raw: x })).filter((x) => x.ref);
    if (!intents.length) return { action: "skip", reason: "no_intent", detail: "no intent on the offer yet" };
    if (intentSeenAt == null) intentSeenAt = now();
    const mine = intents.find((x) => x.ref === ref) || null;
    if (!mine) return { action: "skip", reason: "ref_not_on_offer", detail: "your ref is not an intent on this offer" };
    if (!expected) expected = { ...liveTerms };
    const cmp = compareOfferTerms(liveTerms, expected);
    if (!cmp.match) return { action: "skip", reason: "terms_mismatch", detail: `offer terms differ from the expected terms (${[...cmp.mismatches, ...cmp.missing.map((m) => m + " missing")].join(", ")})`,
      mismatches: cmp.mismatches, missing: cmp.missing };
    if (expectedHasMemo && memoOf(row) !== expectedMemo) return { action: "skip", reason: "memo_mismatch", detail: "the offer memo differs from the expected memo" };
    if (mine.broadcast === true) return { action: "skip", reason: "already_broadcast", detail: "your payment is already broadcast", stop: stopWhenPaid };
    const otc = otherTakerIntentCheck(intents, { ref, taker: taker ?? mine.taker, read: true, warming: false, offerState: state });
    if (!otc.ok) return { action: "skip", reason: "other_taker_intent", detail: otc.detail };
    if (mine.receiptReady !== true) return { action: "skip", reason: "not_ready", detail: "your intent is not receipt_ready yet" };
    const prev = PAID_REFS.get(keyOf(id, ref));
    if (prev) return { action: "skip", reason: "duplicate_ref", detail: `this process already attempted a payment for this ref (${prev.state}); never pays twice`, stop: stopWhenPaid };
    if (!ignoreOwnLock && lock && typeof lock.has === "function" && (await lock.has(`autopay:${id}:${ref}`))) return { action: "skip", reason: "duplicate_ref", detail: "the lock store already holds a payment attempt for this ref", stop: stopWhenPaid };
    if (!ignoreOwnLock && await journalHasPay()) return { action: "skip", reason: "duplicate_ref", detail: "the journal already records a payment attempt for this ref", stop: stopWhenPaid };
    const info = await receiptInfo(mine, row);
    if (info.unreadable) return { action: "skip", reason: "receipt_unreadable", detail: "readReceipt threw: the receipt could not be read; fail closed and do not pay (retry next cycle)" };
    if (info.doNotPay) return { action: "skip", reason: "do_not_pay", detail: "the node says do not pay (do_not_pay): do not broadcast this payment", stop: stopWhenPaid };
    if (info.hold) return { action: "skip", reason: "hold_passed", detail: `the hold_until deadline has passed: do not pay. ${info.hold.next}`, stop: true };
    const sig = info.sig;
    if (!sig) return { action: "skip", reason: "receipt_missing", detail: "receipt_ready is true but the taker does not hold the receipt (recv_sig): pass receipt or readReceipt; never pay without a verifying receipt" };
    const tk = taker ?? mine.taker;
    const v = verifyOfferReceipt({ offer: row, offerId: id, ref, taker: tk, recvSig: sig, chainId: chainId ?? expected?.chainId ?? POA_CHAIN_ID });
    if (v.verified !== true) return { action: "skip", reason: "receipt_not_verified", detail: `the receipt does not verify: ${v.reason || "unknown"}; never pay without a verifying receipt` };
    return { action: "pay", row, taker: tk, sig, liveTerms, memo: memoOf(row) };
  }

  function paymentOf(d) {
    return { chain: d.liveTerms.wantChain, asset: d.liveTerms.wantAsset, amount: d.liveTerms.wantAmount, payTo: d.liveTerms.wantTo, memo: d.memo, ref, offer: id };
  }

  async function act(d) {
    const payment = paymentOf(d);
    const base = { taker: d.taker, payment, receiptVerified: true, recvSig: d.sig };
    if (!paying) {
      if (!dryReported.has(ref)) {
        dryReported.add(ref);
        emit("dry_run", { ...base, wouldPay: true, paid: false, detail: "dry run: would call the payer for this payment; nothing paid. Supply a payer (or omit dryRun: true) to pay." });
      }
      return { done: false };
    }
    if (gate) {
      const u = typeof usdOf === "function" ? await usdOf(payment).catch(() => null) : usd;
      const rc = await gate.check({ kind: "payment", usd: u, asset: payment.asset, amount: Number(payment.amount) });
      if (!rc.ok) {
        const ks = rc.reasons.some((r) => r.code === "kill_switch");
        skip(ks ? "kill_switch" : "risk_limit", rc.reasons.map((r) => r.msg).join("; "), { reasons: rc.reasons });
        return { done: false };
      }
    }
    // Lock and record BEFORE calling the payer.
    if (lock && typeof lock.create === "function" && !(await lock.create(`autopay:${id}:${ref}`))) {
      skip("duplicate_ref", "another run holds the payment lock for this ref; never pays twice", { stop: true });
      return { done: stopWhenPaid };
    }
    PAID_REFS.set(keyOf(id, ref), { at: now(), state: "attempted" });
    await jlog({ kind: "pay_attempt", payment });
    // Re-read right before paying: still receipt_ready, not broadcast, same terms.
    const pre = await readBoth();
    const held = PAID_REFS.get(keyOf(id, ref));
    PAID_REFS.delete(keyOf(id, ref));   // our own attempt marker must not read as a duplicate on the re-check
    const again = await decide(pre.ir, pre.or, { ignoreOwnLock: true });
    PAID_REFS.set(keyOf(id, ref), held ?? { at: now(), state: "attempted" });
    if (again.action !== "pay") {
      // Nothing paid: release our markers so a later poll can pay if the state comes back (for example after warming).
      PAID_REFS.delete(keyOf(id, ref));
      if (lock && typeof lock.clear === "function") { try { await lock.clear(`autopay:${id}:${ref}`); } catch { /* keep */ } }
      await jlog({ kind: "pay_attempt_released", reason: again.reason ?? null });
      if (again.action === "skip") skip(again.reason, `changed before paying: ${again.detail}`);
      return { done: false };
    }
    let result = null, error = null;
    try { result = await payerFn(payer)({ kind: "taker-auto-pay", ...payment, taker: d.taker, recv_sig: d.sig, receiptVerified: true }); }
    catch (e) { error = e; }
    const declined = result === false || (result && typeof result === "object" && (result.ok === false || result.declined === true));
    let state;
    if (error) state = "unknown";
    else if (declined) state = "failed";
    else state = "paid";
    PAID_REFS.set(keyOf(id, ref), { at: now(), state });
    if (state === "paid") {
      paid.push(ref);
      if (gate) gate.record({ kind: "payment", usd: typeof usdOf === "function" ? await usdOf(payment).catch(() => null) : usd, asset: payment.asset, amount: Number(payment.amount), offer: id, ref });
      await jlog({ kind: "pay_done", payment, result: result && typeof result === "object" ? { txid: result.txid ?? result.signature ?? null } : null });
      // 0.7.6 (W15): when the payer hands back the fill call result (fillResponse, for example a hosted complete reply), a 200 fill beats a
      // book that still lists the offer open. A plain payment result is never read as a fill.
      const fr = result && typeof result === "object" ? (result.fillResponse ?? result.fill_response ?? null) : null;
      if (fr) {
        let bk = null;
        try { bk = typeof book === "function" ? await book({ offer: id }) : book; } catch { bk = null; }
        fill = fillBeatsBook({ offer: id, fillResponse: fr, book: bk });
        if (fill.filled) await jlog({ kind: "fill_hint", source: "fill_response", bookStale: fill.bookStale });
      }
      emit("paid", { ...base, paid: true, result: result ?? null, fill });
      return { done: stopWhenPaid, reason: "paid" };
    }
    await jlog({ kind: state === "unknown" ? "pay_unknown" : "pay_declined" });
    if (state === "unknown") skip("pay_unknown", `the payer threw (${cleanText(String(error?.message || error), 100)}): outcome unknown; never pays this ref again`, { always: true });
    else skip("payer_declined", "the payer declined or returned ok: false; this ref is not paid again automatically", { always: true });
    return { done: false };
  }

  function backoff(retryAfterSeconds) {
    warmStreak += 1;
    const ra = Number.isFinite(Number(retryAfterSeconds)) && retryAfterSeconds != null ? Number(retryAfterSeconds) * 1000 : 0;
    nextDelay = Math.min(backoffCap, Math.max(interval, ra, interval * 2 ** Math.min(warmStreak, 6)));
  }
  function delay() {
    if (fast && intentSeenAt != null && now() - intentSeenAt <= fastPollWindowMs && warmStreak === 0) return fast;
    return nextDelay;
  }

  async function loop() {
    if (optedOut) { skip("opted_out", "taker auto-pay was opted out (autoPay: false)"); return summary("disabled"); }
    if (!explicitDry && !payer) { skip("no_payer", "no payer hook supplied: auto-pay cannot pay. Pass payer, or autoPay: false to opt out."); return summary("no_payer"); }
    while (!stopped) {
      polls += 1;
      const t0 = now();
      const { ir, or } = await readBoth();
      if (stopped) break;
      const d = await decide(ir, or);
      emit("poll", { poll: polls, action: d.action, reason: d.reason ?? null, readMs: now() - t0 });
      if (d.action === "skip") {
        skip(d.reason, d.detail, { retryAfterSeconds: d.retryAfterSeconds ?? null, ...(d.mismatches ? { mismatches: d.mismatches, missing: d.missing } : {}) });
        if (["warming", "intents_unreadable", "offer_unreadable"].includes(d.reason)) backoff(d.retryAfterSeconds);
        else { warmStreak = 0; nextDelay = interval; }
        if (d.stop) { stopReason = d.reason; break; }
      } else {
        warmStreak = 0; nextDelay = interval; lastSkip = null;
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
    const s = { offer: id, ref, stopped: true, reason, polls, dryRun: !paying, paidRefs: [...paid], events: events.length, pushes: pushCount, fill };
    if (typeof onStop === "function") { try { onStop(s); } catch { /* ignore */ } }
    return s;
  }
  const done = Promise.resolve().then(loop);
  const handle = {
    stop(reason = "stopped") { stopped = true; stopReason = stopReason ?? reason; try { abort.abort(); } catch { /* ignore */ } if (wake) wake(); return done; },
    /** Push / webhook entry point: wake the watcher now (for example when POAScan or minepoa pushes receipt_ready). A speed hint only: the next poll re-reads minepoa and re-verifies. */
    notify(event = null) { pushCount += 1; emit("push", { push: event && typeof event === "object" ? { type: event.type ?? event.kind ?? null } : null }); if (wake) { const w = wake; wake = null; w(); } else pendingWake = true; return true; },
    done,
    status: () => ({ offer: id, ref, running: !stopped, polls, dryRun: !paying, nextDelayMs: delay(), paidRefs: [...paid], fill }),
    events,
  };
  if (signal) { if (signal.aborted) handle.stop("signal"); else signal.addEventListener("abort", () => handle.stop("signal"), { once: true }); }
  return handle;
}
