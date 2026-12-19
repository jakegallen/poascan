import { test } from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { SwapClient, PoascanClient, MinepoaClient, PoascanError, Unauthorized, SlotLatched, Conflict, ReauthRequired, FlowStopped, WaitTimeout, parseWarming, classifyError, normalizeFee,
  offerStageOf, paymentRefFrom, broadcastOf, receiptSignedOf, window as tradeWindow, waitUntilReady, waitFor, settlement, refundsFromRecord, refundsByOffer, refundsFromStatus, unwrapSwapRow, reclaim, createOfferSafe, onceLock, pollJob, redact, redactingLogger,
  releaseOne, receiptGuard, takeFlow, memoryStateStore, fillTxidOf, takeConflictOf, takeErrorOf, redactTakeError, readMinepoaFill, isLegacyTakingStore, migrateTakeStore, ALERT_TYPES, parseAlert, canonicalJson, alertEvents, alertsReplay, alertsGet, alertsTest, alertsRemove, onEvent, subscribeAlerts, verifyAlertSignature, preflight, makerOfferPlan, fillIdOf, fillConfirmed, attestationsOf, stuckClock, offMarketCheck, askPricePer1M, parseSse, HOSTED_V2_POLL_UNAVAILABLE } from "../src/index.js";

const ID = "ab".repeat(32), MAKER = "poa1Maker";
const json = (obj, status = 200, h = {}) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...h } });
const enc = new TextEncoder();
const sse = (parts, { hang = false } = {}) => new Response(new ReadableStream({ start(c) { for (const p of parts) c.enqueue(enc.encode(p)); if (!hang) c.close(); } }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
const alert = (seq, type, extra = {}) => ({ id: `evt_${seq}`, seq, type, offer_id: ID, role: "taker", agent: "poa1T", time: "t", seconds_left: 100, action_needed: false, next_step: "x", reminder: false, offer: null, ...extra });
const frame = (a) => `id: ${a.seq}\nevent: alert\ndata: ${JSON.stringify(a)}\n\n`;
const clk = () => { let t = 1_700_000_000_000; const waits = []; return { now: () => t, sleep: async (s) => { waits.push(s); t += s * 1000; }, waits }; };
const GREEN = { available: true, trade_window: { state: "ready", light: "green", phase: null, ready_eta_seconds: null, next_close_in_s: 20000, safe_min_seconds_left: 1800, message: "Good time to trade." } };
const EXP = Math.floor(Date.now() / 1000) + 86400;
const FILL = "cd".repeat(32);
const askRow = (o = {}) => ({ id: ID, poa: 25000, want: 0.012, exp: EXP, held: false, maker: { addr: MAKER }, payout: { state: "verified", address: "PAY" }, ...o });
const BOOK = { pairs: [{ key: "SOL|solana", asks: [askRow()] }] };
const QUOTE = { quote_id: "q1", route: { type: "single", count: 1 }, guard: { flags: [] }, summary: { fee: { bp: 100, pct: 1, poa: 250, paid_by: "taker" } } };

// A fake network. state.status is what POASwap /status answers. state.log records every call.
function net(over = {}) {
  const st = { status: { state: "open", found: true }, swapsStatus: GREEN, intents: [], minepoaSwaps: [{ offer_id: ID, poa_locked: 25000, want: { amount: 0.012, to: "PAY" }, expires_ts: EXP }], takes: 0, log: [], ...over };
  const f = async (u, init = {}) => {
    const url = new URL(String(u)), p = url.pathname, m = init.method || "GET";
    st.log.push({ m, p, q: url.search, h: init.headers || {} });
    if (over.route) { const r = await over.route(url, init, st); if (r) return r; }
    if (p.endsWith("/swaps/status")) return st.swapsStatusFn ? st.swapsStatusFn() : json(st.swapsStatus);
    if (p.endsWith("/book")) return json(BOOK);
    if (p.endsWith("/quote")) return json(QUOTE);
    if (p.endsWith("/compose")) return json({ ready: true, summary: { sol_needed: { nonce_rent: 0.001 } } });
    if (p.includes("/status/")) return st.statusFn ? st.statusFn() : json(st.status);
    if (p === "/api/swaps") return json(st.minepoaSwaps);
    // poascan #323 item 2: an offer's version is read from /api/explorer/tx; default it to a readable v1 swap-offer so v1 flows proceed
    // (tests that need a v2 or an unreadable version override this via `route`).
    if (p.startsWith("/api/explorer/tx/")) return json({ id: p.split("/").pop(), type: "swap-offer", v: 1 });
    if (p.startsWith("/api/swap-intents/")) return json(st.intents);
    if (p === "/api/hosted/swap-take") { st.takes++; return st.takeFn ? st.takeFn(st.takes) : json({ ok: true }); }
    if (p.startsWith("/api/v1/swaps/")) return json(st.scanRow || { offer_id: ID, status: "held" });
    return json({ error: "nope" }, 404);
  };
  return { st, f };
}
const mk = (n, c = clk()) => new SwapClient({ fetch: n.f, sleep: c.sleep, updateCheck: false });
const signer = (log = []) => async (u) => { log.push(u.kind); return { headers: { Authorization: "Bearer SECRET-TOKEN-123456" } }; };

test("parseWarming reads the 503 loading_ledger body defensively and never throws", () => {
  const w = parseWarming({ error: "loading_ledger", phase: "loading_ledger", ready_eta_seconds: "1500", retry_after_seconds: 30, started_at: "2026-12-03T15:36:00Z" });
  assert.deepEqual([w.warming, w.phase, w.readyEtaSeconds, w.retryAfterSeconds, w.startedAt], [true, "loading_ledger", 1500, 30, "2026-12-03T15:36:00Z"]);
  assert.equal(parseWarming('{"error":"loading_ledger"}').warming, true);
  assert.equal(parseWarming("Service warming up").warming, true);
  assert.equal(parseWarming({ ready_eta_seconds: -5 }).readyEtaSeconds, null);
  assert.equal(parseWarming({ error: "loading_ledger", ready_eta_seconds: 1e12 }).readyEtaSeconds, 86400 * 7);
  for (const bad of [null, undefined, 5, [], "{", { error: {} }]) assert.doesNotThrow(() => parseWarming(bad));
  assert.equal(parseWarming({ ok: true }).warming, false);
  const e = new PoascanError("x", { status: 503, body: { error: "loading_ledger", ready_eta_seconds: 90 } });
  assert.equal(parseWarming(e).readyEtaSeconds, 90);
});

test("classifyError: 503 warming and timeouts retry, 401 reauth, latched is a hard stop, writes that time out are unknown", () => {
  const warm = new PoascanError("warming", { status: 503, body: { error: "loading_ledger", retry_after_seconds: 20 } });
  assert.deepEqual([classifyError(warm).kind, classifyError(warm).retryAfterS], ["retryable", 20]);
  assert.equal(classifyError(new PoascanError("network error: timeout")).kind, "retryable");
  assert.equal(classifyError(new PoascanError("network error: timeout"), { write: true }).kind, "unknown");
  assert.equal(classifyError(new Unauthorized("no", { status: 401 })).kind, "reauth");
  assert.equal(classifyError(new PoascanError("x", { status: 409, body: { error: "slot latched" } })).kind, "latched");
  assert.equal(classifyError(new SlotLatched("x")).kind, "latched");
  assert.equal(classifyError(new Conflict("dup", { status: 409 })).kind, "conflict");
  assert.equal(classifyError(new PoascanError("x", { status: 524 }), { write: true }).kind, "unknown");
  assert.equal(classifyError(new PoascanError("x", { status: 503 }), { write: true }).kind, "retryable");
  assert.equal(classifyError(new PoascanError("bad", { status: 400 })).kind, "hard");
});

test("a 409 and a latched slot come back as typed errors from the client", async () => {
  const c = new SwapClient({ fetch: async (u) => (String(u).includes("a") ? json({ error: "duplicate_in_flight" }, 409) : json({}, 200)), updateCheck: false });
  await assert.rejects(c.request("GET", "/a"), Conflict);
  const l = new SwapClient({ fetch: async () => json({ error: "slot latched" }, 400), updateCheck: false });
  await assert.rejects(l.request("GET", "/x"), SlotLatched);
});

test("normalizeFee: one fee object from a top-level fee and fill.fee, with mismatches named", () => {
  const f = normalizeFee({ fee: { bp: 100, poa: 250, paid_by: "taker", basis: "once" }, fill: { fee: { fee_poa: 250 } } });
  assert.deepEqual([f.bp, f.pct, f.poa, f.paidBy, f.mismatch], [100, 1, 250, "taker", []]);
  assert.deepEqual(normalizeFee({ fee: { poa: 250 }, fill: { fee: { poa: 240 } } }).mismatch, ["poa"]);
  assert.equal(normalizeFee({ fee_bp: 100, fee_poa: 5 }).poa, 5);
  assert.equal(normalizeFee(null).bp, null);
});

test("offerStageOf maps /status replies to the stage enum", () => {
  assert.equal(offerStageOf({ state: "open" }), "open");
  assert.equal(offerStageOf({ state: "open", take_pending: true }), "taken");
  assert.equal(offerStageOf({ state: "held", payment_seen: true }), "payment_held");
  assert.equal(offerStageOf({ state: "held", receipt_waiting: true }), "payment_held_awaiting_receipt");
  assert.equal(offerStageOf({ state: "held", receipt_waiting: true }, { broadcast: true }), "pending_receipt");
  assert.equal(offerStageOf({ state: "open" }, { intent: { ref: "5U1r", broadcast: false } }), "payment_held_awaiting_receipt");
  assert.equal(offerStageOf({ state: "held", receipt_ready: true }), "receipt_ready");
  assert.equal(offerStageOf({ state: "filled" }), "fill_pending");
  assert.equal(offerStageOf({ state: "filled", fill_id: FILL }), "filled");
  assert.equal(offerStageOf({ state: "filled", payment_attestations: 2 }), "attesting");
  assert.equal(offerStageOf({ state: "paid", payment_attestations: 1, receipt_ready: true }), "attesting");
  assert.equal(offerStageOf({ state: "filled", fill_id: FILL, taker_credit: { state: "credited", amount: 24750 } }), "settled");
  assert.notEqual(offerStageOf({ state: "filled", fill_id: FILL, poa_credit: { final: true, txid: FILL } }), "settled");
  assert.equal(offerStageOf({ state: "expired_locked" }), "expired");
  assert.equal(offerStageOf({ state: "weird" }), "taken");
  assert.equal(offerStageOf(null), "unknown");
});

test("alerts: typed parse, unknown types kept, canonical JSON sorted, webhook signature verified", async () => {
  const e = parseAlert(alert(1, "receipt.waiting", { action_needed: true }));
  assert.deepEqual([e.type, e.known, e.actionNeeded, e.offerId, e.role], ["receipt.waiting", true, true, ID, "taker"]);
  assert.equal(parseAlert(alert(2, "future.thing")).known, false);
  assert.equal(parseAlert({ type: "x" }), null);
  assert.equal(canonicalJson({ b: 1, a: { d: [2, { z: 1, y: 2 }], c: "x" } }), '{"a":{"c":"x","d":[2,{"y":2,"z":1}]},"b":1}');
  const body = JSON.stringify(alert(3, "offer.filled")), t = Math.floor(Date.now() / 1000), sec = "whsec";
  const sig = createHmac("sha256", sec).update(`${t}.${body}`).digest("hex");
  const ok = await verifyAlertSignature(sec, body, { "POASwap-Signature": `t=${t},sha256=${sig}` });
  assert.equal(ok.type, "offer.filled");
  await assert.rejects(verifyAlertSignature("wrong", body, { "POASwap-Signature": `t=${t},sha256=${sig}` }));
  await assert.rejects(verifyAlertSignature(sec, body, { "POASwap-Signature": `t=${t - 4000},sha256=${sig}` }));
});

test("subscribeAlerts hands the canonical body to the signer, sends only the signature, once, with no secret in the URL", async () => {
  let seen;
  const n = net({ route: async (u, init) => { if (u.pathname.endsWith("/swap-alerts")) { seen = JSON.parse(init.body); return json({ id: "sa_1", secret: "S" }, 201); } } });
  const c = mk(n); let got;
  const r = await subscribeAlerts(c, { agent: "poa1Agent", offer: ID, nonce: "abcdefgh12", created: 1796310000, signer: async (x) => { got = x; return "SIG58"; } });
  assert.equal(r.id, "sa_1");
  assert.equal(got.canonical, canonicalJson(got.body));
  assert.deepEqual(seen, { body: got.body, sig: "SIG58" });
  assert.equal(got.body.type, "poaswap-swap-alerts-v1");
  assert.ok(n.st.log.every((l) => !l.q.includes("SIG58")));
  await assert.rejects(subscribeAlerts(c, { agent: "poa1Agent", signer: async () => "" }), FlowStopped);
  await assert.rejects(subscribeAlerts(c, { agent: "poa1Agent" }), TypeError);
});

test("SSE resume: the follower replays, streams, reconnects with Last-Event-ID and dedupes on id", async () => {
  let conns = 0; const heads = [];
  const n = net({ route: async (u, init) => {
    if (u.pathname.endsWith("/events")) return json({ events: [alert(1, "offer.taken")], cursor: 1, more: false, gap: false });
    if (u.pathname.endsWith("/stream")) { heads.push({ auth: init.headers.Authorization, last: init.headers["Last-Event-ID"], q: u.search }); conns++;
      return conns === 1 ? sse([frame(alert(2, "payment.held")), frame(alert(2, "payment.held"))]) : sse([frame(alert(3, "offer.filled")), "event: end\ndata: {}\n\n"]); }
  } });
  const c = mk(n); const got = [];
  for await (const e of alertEvents(c, "sa_1", { token: "tok-abcdef", baseBackoffMs: 1, maxBackoffMs: 2 })) got.push(`${e.seq}:${e.type}`);
  assert.deepEqual(got, ["1:offer.taken", "2:payment.held", "3:offer.filled"]);
  assert.equal(conns, 2);
  assert.equal(heads[1].last, "2");
  assert.ok(heads.every((h) => h.auth === "Bearer tok-abcdef" && !h.q.includes("tok-")));
});

test("replay flags a gap and the follower tells you to resync", async () => {
  const n = net({ route: async (u) => { if (u.pathname.endsWith("/events")) return json({ events: [], cursor: 9, more: false, gap: true }); if (u.pathname.endsWith("/stream")) return sse(["event: end\ndata: {}\n\n"]); } });
  const c = mk(n); const got = [];
  for await (const e of alertEvents(c, "sa_1", { token: "t-abcdefg" })) got.push(e.type);
  assert.equal(got[0], "gap");
  assert.equal((await alertsReplay(c, "sa_1", { token: "t-abcdefg" })).gap, true);
});

test("window reads trade_window; waitUntilReady waits through a warm-up using the API's own numbers", async () => {
  const c0 = clk(); let k = 0;
  const n = net({ swapsStatusFn: () => { k++; return k < 3 ? json({ available: true, trade_window: { state: "warming", phase: "loading_ledger", ready_eta_seconds: 1500, safe_min_seconds_left: 1800 } }) : json(GREEN); } });
  const c = mk(n, c0);
  const w = await tradeWindow(c); assert.deepEqual([w.state, w.ready, w.defer, w.readyEtaSeconds], ["warming", false, true, 1500]);
  const ready = await waitUntilReady(c, { now: c0.now });
  assert.equal(ready.ready, true); assert.ok(c0.waits.length >= 1 && c0.waits[0] >= 15);
  const n2 = net({ swapsStatusFn: () => json({ available: true, trade_window: { state: "epoch_closing", message: "close due" } }) });
  const c1 = clk();
  await assert.rejects(waitUntilReady(mk(n2, c1), { now: c1.now, timeoutMs: 60000 }), WaitTimeout);
  assert.equal((await waitUntilReady(mk(n2, c1), { now: c1.now, timeoutMs: 1000, throwOnTimeout: false })).ready, false);
});

test("window turns a 503 warming status into state warming, and reads minepoa notices when asked", async () => {
  const n = net({ swapsStatusFn: () => json({ error: "loading_ledger", ready_eta_seconds: 600 }, 503) });
  const c = new SwapClient({ fetch: n.f, sleep: async () => {}, updateCheck: false, maxRetries: 0 });
  assert.deepEqual([(await tradeWindow(c)).state, (await tradeWindow(c)).readyEtaSeconds], ["warming", 600]);
  const n2 = net({ route: async (u) => (u.pathname === "/api/notices" ? json({ active: [{ id: "x", msg: "Planned restart tomorrow 3 AM" }] }) : null) });
  const w = await tradeWindow(mk(n2), { notices: true });
  assert.match(w.notice.text, /restart/i);
});

test("preflight defers when the window is warming or a close is due, and reads safe_min_seconds_left from the API", async () => {
  const warm = net({ swapsStatus: { available: true, trade_window: { state: "warming", ready_eta_seconds: 900, safe_min_seconds_left: 1800, message: "warming" } } });
  const r = await preflight(mk(warm), { offerId: ID });
  assert.equal(r.ok, false); assert.equal(r.defer.state, "warming"); assert.ok(r.blockers.some((b) => b.startsWith("trade_window")));
  const closing = net({ swapsStatus: { available: true, trade_window: { state: "ready", next_close_in_s: 600, safe_min_seconds_left: 1800 } } });
  const r2 = await preflight(mk(closing), { offerId: ID });
  assert.equal(r2.ok, false); assert.ok(r2.blockers.some((b) => b.startsWith("close_not_due"))); assert.equal(r2.defer.state, "epoch_closing");
  const short = net({ swapsStatus: { available: true, trade_window: { state: "ready", next_close_in_s: 90000, safe_min_seconds_left: 999999 } } });
  assert.ok((await preflight(mk(short), { offerId: ID })).blockers.some((b) => b.startsWith("safe_time_left")));
  assert.equal((await preflight(mk(net()), { offerId: ID })).ok, true);
});

test("waitFor: alert driven wake, and the polling fallback", async () => {
  let reads = 0;
  const n = net({ statusFn: () => { reads++; return json(reads === 1 ? { state: "open" } : { state: "held", receipt_waiting: true }); },
    route: async (u) => { if (u.pathname.endsWith("/events")) return json({ events: [], cursor: 0, more: false, gap: false }); if (u.pathname.endsWith("/stream")) return sse([frame(alert(1, "payment.held"))], { hang: true }); } });
  const never = () => new Promise(() => {});
  const c = new SwapClient({ fetch: n.f, sleep: never, updateCheck: false });
  const r = await waitFor(c, ID, "payment_held_awaiting_receipt", { alerts: { id: "sa_1", token: "tok-abcdef" }, pollS: 3600 });
  assert.deepEqual([r.reached, r.stage, r.via], [true, "payment_held_awaiting_receipt", "alerts"]);
  // fallback: the alert stream is refused with a 401, polling carries on
  let n2reads = 0;
  const n2 = net({ statusFn: () => { n2reads++; return json(n2reads < 3 ? { state: "open" } : { state: "filled", fill_id: FILL }); }, route: async (u) => { if (u.pathname.includes("swap-alerts")) return json({ error: "no" }, 401); } });
  const c2 = clk(); const r2 = await waitFor(mk(n2, c2), ID, "filled", { alerts: { id: "sa_1", token: "tok-abcdef" }, pollS: 5, now: c2.now });
  assert.equal(r2.reached, true); assert.equal(r2.via, "poll"); assert.ok(r2.alertsError);
  const n3 = net({ status: { state: "expired" } });
  assert.equal((await waitFor(mk(n3), ID, "filled")).ended, "expired");
  const c4 = clk(); const t = await waitFor(mk(net(), c4), ID, "filled", { pollS: 10, timeoutMs: 50000, now: c4.now });
  assert.equal(t.timedOut, true);
});

test("waitFor retries a warming 503 and stops on latched", async () => {
  let k = 0;
  const n = net({ statusFn: () => { k++; return k === 1 ? json({ error: "loading_ledger", retry_after_seconds: 7 }, 503) : json({ state: "filled", fill_id: FILL }); } });
  const c0 = clk(); const c = new SwapClient({ fetch: n.f, sleep: c0.sleep, updateCheck: false, maxRetries: 0 });
  assert.equal((await waitFor(c, ID, "filled", { now: c0.now })).reached, true); assert.ok(c0.waits.includes(7));
  const n2 = net({ statusFn: () => json({ error: "slot latched" }, 409) });
  await assert.rejects(waitFor(mk(n2), ID, "filled"), SlotLatched);
});

test("settlement: payment_landed is display only and derives true from attestations; missing is unknown; K and ETA only when sent", async () => {
  const n = net({ status: { state: "filled" }, scanRow: { offer_id: ID, status: "filled", payment_attestations: 2, fill_attestations: 0 } });
  const s = await settlement(mk(n), ID);
  assert.deepEqual([s.paymentLanded, s.paymentLandedDerived, s.paymentAttestations, s.fillAttestations, s.attestationsNeeded, s.etaSeconds, s.releasesEscrow, s.stage], [true, true, 2, 0, null, null, false, "attesting"]);
  const n2 = net({ status: { state: "open", take_pending: true }, scanRow: { offer_id: ID, status: "held", payment_landed: false, payment_attestations: 0, attestations_needed: 5, settle_eta_seconds: 600 } });
  const s2 = await settlement(mk(n2), ID);
  assert.deepEqual([s2.paymentLanded, s2.attestationsNeeded, s2.etaSeconds], [false, 5, 600]);
  const n3 = net({ scanRow: { offer_id: ID, status: "held" } });
  assert.equal((await settlement(mk(n3), ID)).paymentLanded, null);
  const n4 = net({ scanRow: { offer_id: ID, status: "held", payment_landed: "2026-12-03T17:00:00Z" } });
  assert.equal((await settlement(mk(n4), ID)).paymentLanded, true);
});

test("refunds by offer: filtered from a close record by offer id and epoch, with no txid", async () => {
  const rec = { epoch: 160, basis: { escrow_refunds: [{ offer: ID, maker: MAKER, amount: "25000.000000" }, { offer: "cd".repeat(32), maker: "poa1X", amount: "5" }] } };
  const rows = refundsFromRecord(rec, ID);
  assert.equal(rows.length, 1); assert.deepEqual([rows[0].amount, rows[0].epoch, rows[0].refundTxid, rows[0].maker], [25000, 160, null, MAKER]);
  assert.deepEqual(refundsFromRecord({ basis: {} }, ID), []);
  const n = net({ route: async (u) => (u.pathname === "/api/v1/epoch/160/record" ? json(rec) : null), scanRow: { offer_id: ID, status: "refunded" } });
  const r = await refundsByOffer(mk(n), ID, { epochs: [160] });
  assert.equal(r.refunded, true); assert.equal(r.refunds[0].epoch, 160);
  const r2 = await refundsByOffer(mk(net({ scanRow: { offer_id: ID } })), ID);
  assert.equal(r2.refunded, null);
  const r3 = await refundsByOffer(mk(net({ scanRow: { offer_id: ID, escrow_refund: { amount: "25000", epoch: 160, maker: MAKER } } })), ID);
  assert.equal(r3.refunds[0].source, "swaps_row");
});

test("reclaim: GET with a Bearer header and a stable key, checks first, sends once, verifies by reads", async () => {
  const n = net({ status: { state: "expired_locked", receipt_waiting: false }, route: async (u) => {
    if (u.pathname === "/api/hosted/swap-cancel") return json({ ok: true });
    if (u.pathname === `/api/swaps/${ID}`) return json({ state: "cancelled" }); } });
  const c = mk(n); const calls = [];
  const r = await reclaim(c, ID, { signer: signer(calls), approve: () => true });
  assert.equal(r.status, "verified"); assert.equal(r.key, `reclaim-${ID.slice(0, 16)}`);
  const w = n.st.log.find((l) => l.p === "/api/hosted/swap-cancel");
  assert.equal(w.q, `?offer=${ID}`); assert.equal(w.h["Idempotency-Key"], r.key); assert.match(w.h.Authorization, /^Bearer /); assert.ok(!w.q.includes("key="));
  const again = await reclaim(c, ID, { signer: signer(), approve: () => true, store: undefined });
  assert.ok(again);   // a fresh store would try again, but the same store must not:
  const store = memoryStateStore(), lock = onceLock();
  await reclaim(mk(n), ID, { signer: signer(), approve: () => true, store, lock, verifyMs: 0 });
  const second = await reclaim(mk(n), ID, { signer: signer(), approve: () => true, store, lock, verifyMs: 0 });
  assert.equal(second.status, "unknown");
  assert.equal(n.st.log.filter((l) => l.p === "/api/hosted/swap-cancel").length, 3);   // 1 + 1 (fresh store) + 1 (shared store), never twice on one store
  const blocked = await reclaim(mk(net({ status: { state: "expired_locked", receipt_waiting: true } })), ID, { signer: signer(), approve: () => true });
  assert.equal(blocked.status, "blocked");
  await assert.rejects(reclaim(c, ID, { signer: signer() }), TypeError);
  const declined = await reclaim(mk(n), ID, { signer: signer(), approve: () => ({ ok: false, reason: "no" }), store: memoryStateStore(), lock: onceLock() });
  assert.equal(declined.status, "declined");
});

test("createOfferSafe: never a blind retry. A timeout leads to a read, not a second send", async () => {
  const plan = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012, verifiedAddress: "HwZm" });
  const c0 = clk(); let sends = 0;
  const n = net({ minepoaSwaps: [], route: async (u) => { if (u.pathname === "/api/hosted/swap-offer") { sends++; throw new TypeError("fetch failed: timeout"); } } });
  const c = mk(n, c0), store = memoryStateStore(), lock = onceLock();
  const base = { plan, agent: MAKER, signer: signer(), approve: () => true, store, lock, now: c0.now };
  const a = await createOfferSafe(c, base);
  assert.equal(a.status, "unknown"); assert.equal(sends, 1);
  const b = await createOfferSafe(c, base);   // too early: reads, does not resend
  assert.equal(b.status, "pending_unknown"); assert.equal(sends, 1);
  // retry once with the same key after the wait
  await c0.sleep(600);
  const e = await createOfferSafe(c, { ...base, retryOnce: true });
  assert.equal(sends, 2); assert.equal(e.status, "unknown");
  const keys = n.st.log.filter((l) => l.p === "/api/hosted/swap-offer").map((l) => l.h["Idempotency-Key"]);
  assert.equal(keys[0], keys[1]);
  const f = await createOfferSafe(c, { ...base, retryOnce: true });
  assert.equal(sends, 2); assert.equal(f.status, "unknown");
    const found = net({ minepoaSwaps: [{ offer_id: ID, maker: MAKER, poa: 25000, want: { amount: 0.012 }, created_ts: Math.floor(c0.now() / 1000) }] });
  const d = await createOfferSafe(mk(found, c0), { ...base });
  assert.equal(d.status, "found"); assert.equal(d.offerId, ID);
  await assert.rejects(createOfferSafe(c, { ...base, plan: { ok: false } }), FlowStopped);
  const q = n.st.log.find((l) => l.p === "/api/hosted/swap-offer").q;
  assert.match(q, /ttl=86400/); assert.match(q, /amount=25000.000000/);
});

test("S11.5 item 5: v2 want-min and cancel-grace guards fire on the builders; off is byte-identical", async () => {
  let sends = 0;
  const countSend = async (u) => { if (u.pathname === "/api/hosted/swap-offer") { sends++; return json({ offer_id: ID, v: 2, release: "attested" }); } };
  // want below the v2 minimum (0.001 SOL): refused before approve or send
  const planLow = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.0005, verifiedAddress: "HwZm" });
  const nLow = net({ minepoaSwaps: [], route: countSend });
  const rLow = await createOfferSafe(mk(nLow), { plan: planLow, agent: MAKER, signer: signer(), approve: () => true, v2: true, allowOffMarket: true });
  assert.equal(rLow.status, "blocked"); assert.equal(rLow.v2.code, "v2_want_below_min"); assert.equal(rLow.v2.minWant, "0.001"); assert.equal(sends, 0);
  // non-native asset (USDC, the hosted default): refused before send
  const planUsdc = makerOfferPlan({ pair: "USDC-solana", poa: 25000, wantAmount: 5, verifiedAddress: "HwZm" });
  const nU = net({ minepoaSwaps: [], route: countSend });
  const rU = await createOfferSafe(mk(nU), { plan: planUsdc, agent: MAKER, signer: signer(), approve: () => true, v2: true, allowOffMarket: true });
  assert.equal(rU.status, "blocked"); assert.equal(rU.v2.code, "v2_non_native_want"); assert.equal(sends, 0);
  // a valid native want at or above the minimum sends
  const planOk = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.02, verifiedAddress: "HwZm" });
  const nOk = net({ minepoaSwaps: [], route: countSend });
  const rOk = await createOfferSafe(mk(nOk), { plan: planOk, agent: MAKER, signer: signer(), approve: () => true, v2: true, allowOffMarket: true });
  assert.equal(rOk.status, "created"); assert.equal(rOk.offerId, ID); assert.equal(sends, 1);
  assert.ok(nOk.st.log.some((l) => l.p === "/api/hosted/swap-offer" && /[?&]v=2(&|$)/.test(l.q)));   // poascan #323 item 1: v: 2 on the hosted request
  // v2 off: the same sub-min want is NOT blocked (byte-identical v1 path): it sends
  sends = 0;
  const nOff = net({ minepoaSwaps: [], route: countSend });
  const rOff = await createOfferSafe(mk(nOff), { plan: planLow, agent: MAKER, signer: signer(), approve: () => true, allowOffMarket: true });
  assert.equal(rOff.status, "created"); assert.equal(sends, 1);
  assert.ok(nOff.st.log.some((l) => l.p === "/api/hosted/swap-offer" && !/[?&]v=2(&|$)/.test(l.q)));   // v1 path is byte-identical: no v=2
  // reclaim: a v2 cancel inside the settle grace is refused before any read or send
  const nGrace = net({ status: { state: "expired_locked", receipt_waiting: false } });
  const inGrace = await reclaim(mk(nGrace), ID, { signer: signer(), approve: () => true, v2: true, expiresTs: 1_000_000, params: { swap_v2_settle_grace_s: 3600 }, now: () => (1_000_000 + 100) * 1000 });
  assert.equal(inGrace.status, "blocked"); assert.equal(inGrace.code, "v2_cancel_in_grace"); assert.equal(inGrace.cancelAfterTs, 1_003_600);
  assert.equal(nGrace.st.log.filter((l) => l.p === "/api/hosted/swap-cancel").length, 0);
  // grace unreadable: fail closed, nothing sent
  const nUnk = net({ status: { state: "expired_locked", receipt_waiting: false } });
  const unk = await reclaim(mk(nUnk), ID, { signer: signer(), approve: () => true, v2: true, expiresTs: 1_000_000, params: null });
  assert.equal(unk.status, "blocked"); assert.equal(nUnk.st.log.filter((l) => l.p === "/api/hosted/swap-cancel").length, 0);
  // past the grace: proceeds to the cancel and verifies by reads
  const nPast = net({ status: { state: "expired_locked", receipt_waiting: false }, route: async (u) => {
    if (u.pathname === "/api/hosted/swap-cancel") return json({ ok: true });
    if (u.pathname === `/api/swaps/${ID}`) return json({ state: "cancelled" }); } });
  const past = await reclaim(mk(nPast), ID, { signer: signer(), approve: () => true, v2: true, expiresTs: 1_000_000, params: { swap_v2_settle_grace_s: 3600 }, now: () => (1_000_000 + 4000) * 1000 });
  assert.equal(past.status, "verified");
  assert.equal(nPast.st.log.filter((l) => l.p === "/api/hosted/swap-cancel").length, 1);
});

test("poascan #323 item 1: createOfferSafe v2 confirms v:2 + release attested on the create path, else fails closed", async () => {
  const planOk = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.02, verifiedAddress: "HwZm" });
  const opt = { plan: planOk, agent: MAKER, signer: signer(), approve: () => true, v2: true, allowOffMarket: true };
  // reply confirms v:2 + release attested -> created
  const nReply = net({ minepoaSwaps: [], route: async (u) => { if (u.pathname === "/api/hosted/swap-offer") return json({ offer_id: ID, v: 2, release: "attested" }); } });
  assert.equal((await createOfferSafe(mk(nReply), opt)).status, "created");
  // reply silent, /api/explorer/tx confirms v:2 + release attested -> created
  const nExp = net({ minepoaSwaps: [], route: async (u) => {
    if (u.pathname === "/api/hosted/swap-offer") return json({ offer_id: ID });
    if (u.pathname === `/api/explorer/tx/${ID}`) return json({ id: ID, type: "swap-offer", v: 2, release: "attested" }); } });
  assert.equal((await createOfferSafe(mk(nExp), opt)).status, "created");
  // reply is v1 and explorer agrees v1 -> fail closed, never created
  const nV1 = net({ minepoaSwaps: [], route: async (u) => {
    if (u.pathname === "/api/hosted/swap-offer") return json({ offer_id: ID, v: 1 });
    if (u.pathname === `/api/explorer/tx/${ID}`) return json({ id: ID, type: "swap-offer", v: 1 }); } });
  const rV1 = await createOfferSafe(mk(nV1), opt);
  assert.equal(rV1.status, "v2_unverified"); assert.equal(rV1.reasonCode, "swap_v2_unverified"); assert.equal(rV1.offerId, ID);
  // v:2 but release missing (not attested) and explorer unreadable -> fail closed
  const nNoRel = net({ minepoaSwaps: [], route: async (u) => {
    if (u.pathname === "/api/hosted/swap-offer") return json({ offer_id: ID, v: 2 });
    if (u.pathname === `/api/explorer/tx/${ID}`) return json({ error: "nope" }, 404); } });
  const rNoRel = await createOfferSafe(mk(nNoRel), opt);
  assert.equal(rNoRel.status, "v2_unverified"); assert.equal(rNoRel.reasonCode, "swap_v2_unverified");
});

test("poascan #323 item 1: createOfferSafe v2 recovery path verifies via explorer, fails closed when it cannot confirm", async () => {
  const plan = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012, verifiedAddress: "HwZm" });
  const offerRow = (ts) => ({ offer_id: ID, maker: MAKER, poa: 25000, want: { amount: 0.012 }, created_ts: ts });
  const seedAttempt = async () => {
    const c0 = clk(), store = memoryStateStore(), lock = onceLock();
    const base = { plan, agent: MAKER, signer: signer(), approve: () => true, store, lock, now: c0.now, v2: true, allowOffMarket: true };
    const tn = net({ minepoaSwaps: [], route: async (u) => { if (u.pathname === "/api/hosted/swap-offer") throw new TypeError("fetch failed: timeout"); } });
    assert.equal((await createOfferSafe(mk(tn, c0), base)).status, "unknown");   // attempts -> 1
    return { base, ts: Math.floor(c0.now() / 1000), c0 };
  };
  // recovery that confirms v:2 + attested via /api/explorer/tx -> found
  { const { base, ts, c0 } = await seedAttempt();
    const nOk = net({ minepoaSwaps: [offerRow(ts)], route: async (u) => { if (u.pathname === `/api/explorer/tx/${ID}`) return json({ id: ID, type: "swap-offer", v: 2, release: "attested" }); } });
    const r = await createOfferSafe(mk(nOk, c0), base);
    assert.equal(r.status, "found"); assert.equal(r.offerId, ID); }
  // recovery where the explorer read is v1 -> fail closed, not found
  { const { base, ts, c0 } = await seedAttempt();
    const nV1 = net({ minepoaSwaps: [offerRow(ts)], route: async (u) => { if (u.pathname === `/api/explorer/tx/${ID}`) return json({ id: ID, type: "swap-offer", v: 1 }); } });
    const r = await createOfferSafe(mk(nV1, c0), base);
    assert.equal(r.status, "v2_unverified"); assert.equal(r.reasonCode, "swap_v2_unverified"); assert.equal(r.offerId, ID); }
});

test("onceLock runs a step one time", async () => {
  const l = onceLock(); let n = 0;
  await l.run("a", () => { n++; });
  await assert.rejects(l.run("a", () => { n++; }), FlowStopped);
  assert.equal(n, 1); assert.equal(await l.acquire("b"), true); assert.equal(await l.acquire("b"), false);
  await l.clear("b"); assert.equal(await l.acquire("b"), true);
});

test("pollJob: same-origin /api/job only, honors retry_after_seconds, never resubmits, UNKNOWN after the budget", async () => {
  let k = 0; const c0 = clk();
  const n = net({ route: async (u) => { if (u.pathname.startsWith("/api/job")) { k++; return k < 3 ? json({ status: "pending", retry_after_seconds: 9 }, 200) : json({ status: "done", result: 1 }); } } });
  const mp = new MinepoaClient({ fetch: n.f, sleep: c0.sleep, updateCheck: false });
  const r = await pollJob(mp, { jobId: "J123456789", signer: signer(), now: c0.now });
  assert.equal(r.status, "done"); assert.ok(c0.waits.includes(9)); assert.ok(n.st.log.every((l) => l.m === "GET"));
  await assert.rejects(pollJob(mp, { pollUrl: "https://evil.example/api/job/1", signer: signer() }), FlowStopped);
  await assert.rejects(pollJob(mp, { pollUrl: "https://minepoa.com/api/swaps", signer: signer() }), FlowStopped);
  const n2 = net({ route: async () => json({ error: "gone" }, 410) });
  assert.equal((await pollJob(new MinepoaClient({ fetch: n2.f, sleep: c0.sleep, updateCheck: false }), { jobId: "J1", signer: signer(), now: c0.now })).status, "read_state");
  const n3 = net({ route: async () => json({ status: "pending" }) });
  const c3 = clk();
  assert.equal((await pollJob(new MinepoaClient({ fetch: n3.f, sleep: c3.sleep, updateCheck: false }), { jobId: "J1", signer: signer(), now: c3.now, maxMs: 60000 })).status, "unknown");
});

test("the redacting logger never prints a token, a JWT, a pk_ key, a job id or an Authorization header", () => {
  const out = []; const log = redactingLogger({ sink: (...a) => out.push(a.join(" ")), secrets: ["MYSECRETVALUE"] });
  const jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.abcDEF123_-";
  log.info("Bearer abc123DEF456xyz", jwt, "pk_live123456abc", "?token=zzz999&x=1", "MYSECRETVALUE here", "Authorization: Bearer q1w2e3r4t5");
  log.log({ authorization: "Bearer foo123456", job_id: "J-9", poll_url: "https://minepoa.com/api/job/9", nested: { token: "t", ok: "fine" } });
  const all = out.join("\n");
  for (const bad of ["abc123DEF456xyz", jwt, "pk_live123456abc", "zzz999", "MYSECRETVALUE", "q1w2e3r4t5", "foo123456", "J-9", "/api/job/9"]) assert.ok(!all.includes(bad), bad);
  assert.ok(all.includes("fine"));
  assert.ok(!redact("see Bearer SECRET-TOKEN-123456").includes("SECRET-TOKEN"));
});

test("releaseOne is check only: it verifies exactly the expected ref is pending, and never writes or calls swap-pending-receipts", async () => {
  const REF = "ref1".repeat(8);
  const n = net({ intents: [{ ref: REF, taker: "poa1T", receipt_ready: false, broadcast: false }] });
  const c = mk(n);
  const ok = await releaseOne(c, ID, REF, { offers: [ID] });
  assert.equal(ok.ok, true); assert.equal(ok.sent, false); assert.equal(ok.wouldSend, false);
  assert.ok(n.st.log.every((l) => l.m === "GET")); assert.ok(n.st.log.every((l) => !l.p.includes("pending-receipts")));
  assert.equal((await releaseOne(c, ID, "other", { offers: [ID] })).ok, false);
  n.st.intents = [{ ref: REF, receipt_ready: false }, { ref: "second", receipt_ready: false }];
  const two = await releaseOne(c, ID, REF, { offers: [ID] });
  assert.equal(two.ok, false); assert.match(two.reasons.join(" "), /expected exactly 1/);
  n.st.intents = [{ ref: REF, receipt_ready: true }];
  assert.equal((await releaseOne(c, ID, REF, { offers: [ID] })).ok, false);
  await assert.rejects(releaseOne(c, ID, REF, { offers: [ID], send: true }), FlowStopped);
  assert.ok(n.st.log.every((l) => l.m === "GET" && !l.p.includes("pending-receipts")));
  const warm = net({ swapsStatus: { available: true, trade_window: { state: "warming" } }, intents: [{ ref: REF, receipt_ready: false }] });
  assert.equal((await releaseOne(mk(warm), ID, REF, { offers: [ID] })).ok, false);
});

// ---- the take flow ----
function takeNet(extra = {}) {
  let stage = "open";
  const n = net({ statusFn: () => json(stage === "open" ? { state: "open" } : stage === "held" ? { state: "held", take_pending: true, receipt_waiting: true } : stage === "ready" ? { state: "held", receipt_ready: true } : { state: "filled", fill_id: FILL, poa_credit: { state: "credited" } }), ...extra });
  n.set = (s) => { stage = s; };
  return n;
}
const takes = (n) => n.st.log.filter((l) => l.p === "/api/hosted/swap-take");

test("takeFlow: preflight, intent, approve, signer, take, wait, complete, filled, with one key throughout", async () => {
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") { n.takeCount = (n.takeCount || 0) + 1; n.set(n.takeCount === 1 ? "held" : "filled"); return json({ ok: true }); }
    if (u.pathname.startsWith("/api/swap-intents/")) return json(n.takeCount ? [{ ref: "R", receipt_ready: true }] : []); } });
  const calls = [], notes = [], stages = [];
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(calls), approve: (i) => i.kind === "take" && i.offer === ID && i.poa === 25000, notify: (x) => notes.push(x.kind), onStage: (s) => stages.push(s.stage), pollS: 1 });
  assert.equal(r.status, "filled");
  assert.deepEqual(calls, ["take", "complete"]);
  const t = takes(n); assert.equal(t.length, 2); assert.equal(t[0].h["Idempotency-Key"], t[1].h["Idempotency-Key"]); assert.equal(t[0].h["Idempotency-Key"], r.key);
  assert.ok(stages.includes("intent") && stages.includes("taken") && stages.includes("filled")); assert.deepEqual(notes, ["filled"]);
  assert.equal(r.intent.fee.bp, 100);
  assert.ok(!JSON.stringify(r.record).includes("SECRET-TOKEN"));
  // already filled: running again takes nothing
  const store = r.record && memoryStateStore();
  await store.set(`take:${ID}`, r.record);
  const again = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store });
  assert.equal(again.status, "filled"); assert.equal(takes(n).length, 2);
});

test("takeFlow (S11.4b): refuses a fresh hosted take of a v2 offer before any send, and still takes a v1 offer", async () => {
  // Positive v2 (/api/explorer/tx shows v:2): unsupported hosted_v2_poll_unavailable, nothing sent, no store write.
  const v2net = takeNet({ route: async (u) => { if (u.pathname === `/api/explorer/tx/${ID}`) return json({ id: ID, type: "swap-offer", v: 2 }); } });
  const store = memoryStateStore();
  const r = await takeFlow(mk(v2net), { offerId: ID, signer: signer(), approve: () => true, store, offerVersionCache: new Map() });
  assert.equal(r.status, "unsupported");
  assert.equal(r.reasonCode, HOSTED_V2_POLL_UNAVAILABLE);
  assert.equal(HOSTED_V2_POLL_UNAVAILABLE, "hosted_v2_poll_unavailable");
  assert.equal(r.swapV2, true);
  assert.equal(takes(v2net).length, 0);                  // the take was never sent
  assert.equal(store.get(`take:${ID}`), undefined);      // and nothing was written to the store
  // dryRun reports the same refusal.
  const d = await takeFlow(mk(v2net), { offerId: ID, signer: signer(), approve: () => true, dryRun: true, offerVersionCache: new Map() });
  assert.equal(d.status, "unsupported"); assert.equal(d.reasonCode, HOSTED_V2_POLL_UNAVAILABLE);
  // poascan #323 item 2: an unreadable /api/explorer/tx now fails closed with swap_v2_unverified, not a v1 take.
  for (const explorer of [() => json({ error: "nope" }, 404), () => json({ error: "warming" }, 503), () => json("not json at all", 200)]) {
    const store = memoryStateStore();
    const un = takeNet({ route: async (u) => {
      if (u.pathname === `/api/explorer/tx/${ID}`) return explorer();
      if (u.pathname === "/api/hosted/swap-take") { un.takeCount = (un.takeCount || 0) + 1; un.set(un.takeCount === 1 ? "held" : "filled"); return json({ ok: true }); }
      if (u.pathname.startsWith("/api/swap-intents/")) return json(un.takeCount ? [{ ref: "R", receipt_ready: true }] : []); } });
    const r = await takeFlow(mk(un), { offerId: ID, signer: signer(), approve: () => true, pollS: 1, store, offerVersionCache: new Map() });
    assert.equal(r.status, "unsupported");
    assert.equal(r.reasonCode, "swap_v2_unverified");
    assert.equal(takes(un).length, 0);                   // the take was never sent
    assert.equal(store.get(`take:${ID}`), undefined);    // and nothing was written to the store
  }
});

test("takeFlow crash and resume: a take whose outcome was lost resumes with the same key and never takes twice", async () => {
  const store = memoryStateStore(); let crash = true;
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") { n.takeCount = (n.takeCount || 0) + 1; if (crash) { n.set("held"); throw new TypeError("fetch failed: timeout"); } n.set("filled"); return json({ ok: true }); }
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: "R", receipt_ready: true }]); } });
  const first = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1 });
  assert.equal(first.status, "unknown");
  const saved = await store.get(`take:${ID}`); assert.equal(saved.stage, "taking"); assert.equal(saved.takeAttempts, 1);
  const key = saved.key;
  crash = false;   // the take did land: the state read shows it, so there is no second take
  const second = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1 });
  assert.equal(takes(n).filter((l) => l.h["Idempotency-Key"] !== key).length, 0);
  assert.equal(second.key, key);
  assert.equal(takes(n).length, 2);   // the lost take, then the one complete; nothing else
  assert.equal(second.status, "filled");
});

test("takeFlow resend after a lost take that never landed uses the same key, at most twice", async () => {
  const store = memoryStateStore();
  const n = takeNet({ route: async (u) => { if (u.pathname === "/api/hosted/swap-take") { n.c = (n.c || 0) + 1; throw new TypeError("fetch failed: timeout"); } } });
  const opts = { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1 };
  assert.equal((await takeFlow(mk(n), opts)).status, "unknown");
  assert.equal((await takeFlow(mk(n), opts)).status, "unknown");   // read state: nothing visible, resend once with the same key
  assert.equal(n.c, 2);
  const third = await takeFlow(mk(n), opts);
  assert.equal(third.status, "unknown"); assert.equal(n.c, 2);   // never a third
  const ks = takes(n).map((l) => l.h["Idempotency-Key"]); assert.equal(new Set(ks).size, 1);
});

test("takeFlow: 401 reauth stops, a warming 503 is not accepted and can be run again, a latched slot is a hard stop, declined sends nothing", async () => {
  const mkRun = (takeFn, over = {}) => { const n = takeNet({ route: async (u) => (u.pathname === "/api/hosted/swap-take" ? takeFn() : null) }); return [n, { offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, ...over }]; };
  let [n, o] = mkRun(() => json({ error: "no" }, 401)); await assert.rejects(takeFlow(mk(n), o), ReauthRequired);
  [n, o] = mkRun(() => json({ error: "loading_ledger", retry_after_seconds: 30 }, 503));
  const r = await takeFlow(mk(n), o); assert.equal(r.status, "not_accepted"); assert.equal(r.retryAfterS, 30); assert.equal((await o.store.get(`take:${ID}`)).stage, "approved");
  [n, o] = mkRun(() => json({ error: "slot latched" }, 400)); await assert.rejects(takeFlow(mk(n), o), SlotLatched);
  [n, o] = mkRun(() => json({}), { approve: () => ({ ok: false, reason: "over the mandate" }) });
  const d = await takeFlow(mk(n), o); assert.equal(d.status, "declined"); assert.equal(takes(n).length, 0);
  await assert.rejects(takeFlow(mk(n), { offerId: ID, signer: signer() }), TypeError);
});

test("takeFlow defers while the window is warming, and blocks when preflight fails or minepoa disagrees", async () => {
  const warm = takeNet({ swapsStatus: { available: true, trade_window: { state: "warming", ready_eta_seconds: 900 } } });
  const d = await takeFlow(mk(warm), { offerId: ID, signer: signer(), approve: () => true, waitReady: false });
  assert.equal(d.status, "deferred"); assert.equal(takes(warm).length, 0);
  const c0 = clk();
  const d2 = await takeFlow(mk(warm, c0), { offerId: ID, signer: signer(), approve: () => true, readyTimeoutMs: 30000, now: c0.now });
  assert.equal(d2.status, "deferred");
  const bad = takeNet({ minepoaSwaps: [{ offer_id: ID, poa_locked: 25000, want: { amount: 0.5, to: "PAY" }, expires_ts: EXP }] });
  const b = await takeFlow(mk(bad), { offerId: ID, signer: signer(), approve: () => true });
  assert.equal(b.status, "blocked"); assert.match(b.reasons.join(" "), /price/); assert.equal(takes(bad).length, 0);
});

test("takeFlow follows a 202 job and does not resubmit", async () => {
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") { n.tc = (n.tc || 0) + 1; return n.tc === 1 ? json({ job_id: "J123456789", poll_url: "https://minepoa.com/api/job/J123456789", retry_after_seconds: 5 }, 202) : (n.set("filled"), json({ ok: true })); }
    if (u.pathname.startsWith("/api/job")) { n.set("held"); return json({ status: "done" }); }
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: "R", receipt_ready: true }]); } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, pollS: 1 });
  assert.equal(r.status, "filled"); assert.equal(takes(n).length, 2);
  assert.equal(n.st.log.filter((l) => l.p.startsWith("/api/job")).length, 1);
});

test("PoascanClient exposes minepoa and the sibling clients are shared", () => {
  const c = new PoascanClient({ updateCheck: false });
  assert.ok(c.minepoa instanceof MinepoaClient); assert.equal(c.swap.minepoa, c.minepoa); assert.equal(c.swap.scanClient, c.scan);
  assert.equal(typeof c.swap.alerts().subscribe, "function");
});

test("MinepoaClient reads fail over to minepoa.org; a write never goes to the other host and is never retried", async () => {
  const hosts = [];
  const f = async (u, init) => { const x = new URL(String(u)); hosts.push(x.host + ":" + (init.method || "GET")); if (x.host === "minepoa.com") return json({ error: "loading_ledger" }, 503); return json({ ok: true }); };
  const mp = new MinepoaClient({ fetch: f, sleep: async () => {}, updateCheck: false, maxRetries: 0 });
  assert.deepEqual(await mp.read("/api/swaps"), { ok: true }); assert.deepEqual(hosts, ["minepoa.com:GET", "minepoa.org:GET"]);
  hosts.length = 0;
  await assert.rejects(mp.request("GET", "/api/hosted/swap-cancel", { query: { offer: ID }, maxRetries: 0 }));
  assert.deepEqual(hosts, ["minepoa.com:GET"]);
});

test("a signer that returns no credential still sends once, and examples never put a key in a URL", async () => {
  const n = takeNet({ route: async (u) => { if (u.pathname === "/api/hosted/swap-take") { n.set("filled"); return json({ ok: true }); } if (u.pathname.startsWith("/api/swap-intents/")) return json([]); } });
  await takeFlow(mk(n), { offerId: ID, signer: async () => ({}), approve: () => true, pollS: 1 });
  assert.ok(n.st.log.every((l) => !/token|secret|key=|authorization/i.test(l.q)));
});

test("watchFill wakes on swap alerts when you pass alerts, instead of the track stream", async () => {
  let reads = 0;
  const n = net({ route: async (u) => {
    if (u.pathname.includes("/watch/")) { reads++; return json(reads < 2 ? { stage: "payment_held", filled: false } : { stage: "filled", filled: true, payout: { state: "verified" } }); }
    if (u.pathname.endsWith("/events")) return json({ events: [], cursor: 0, more: false, gap: false });
    if (u.pathname.endsWith("/stream")) { n.streamPath = u.pathname; return sse([frame(alert(1, "offer.filled"))], { hang: true }); }
  } });
  const c = new SwapClient({ fetch: n.f, sleep: async () => {}, updateCheck: false });
  const r = await c.watchFill(ID, { alerts: { id: "sa_1", token: "tok-abcdef" }, minIntervalS: 1, timeoutMs: 30000 });
  assert.equal(r.outcome, "verified");
  assert.ok(n.streamPath.includes("swap-alerts"));
  assert.ok(!n.st.log.some((l) => l.p.includes("/track/stream")));
});

test("makerOfferPlan carries the alert wake path", () => {
  const p = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012, verifiedAddress: "HwZm" });
  assert.ok(p.alerts.events.includes("offer.taken")); assert.deepEqual(p.alerts.waitFor.slice(0, 2), ["taken", "pending_receipt"]);
  assert.equal(makerOfferPlan({ pair: "bad" }).alerts, null);
});

test("1.1.13: the typed union is the documented names plus test; payment.attesting carries n and optional K; unknown names pass through", () => {
  assert.deepEqual([...ALERT_TYPES], ["offer.listed", "offer.taken", "offer.held", "payment.held", "payment.attesting", "receipt.waiting", "receipt.signed", "offer.filled",
    "offer.settled", "offer.expired", "offer.cancelled", "offer.refunded", "network.warming", "network.ready", "epoch.closing", "test"]);
  const a = parseAlert(alert(1, "payment.attesting", { attestations: 2, required: 5, trade_window: { state: "ready" } }));
  assert.deepEqual([a.known, a.attestations, a.required, a.tradeWindow.state, a.terminal], [true, 2, 5, "ready", false]);
  assert.equal(parseAlert(alert(2, "payment.attesting", { attestations: 1 })).required, null);
  assert.equal(parseAlert(alert(3, "offer.settled")).terminal, true);
  assert.equal(parseAlert(alert(4, "offer.held")).known, true);
  const u = parseAlert(alert(5, "offer.brand_new"));
  assert.deepEqual([u.known, u.type, u.raw.type], [false, "offer.brand_new", "offer.brand_new"]);
});

test("1.1.13: window carries the stable trade_window note", async () => {
  const n = net({ swapsStatus: { available: true, trade_window: { ...GREEN.trade_window, state: "recovering", note: "Advice only." } } });
  const w = await tradeWindow(mk(n));
  assert.deepEqual([w.state, w.note, w.caution], ["recovering", "Advice only.", true]);
});

test("1.1.13: settlement fills K from the alert, else from minepoa /api/status, else leaves it unknown", async () => {
  const row = { offer_id: ID, status: "held", payment_landed: false, payment_attestations: 0 };
  const n = net({ scanRow: row, route: async (u) => u.pathname === "/api/status" ? json({ K: 5 }) : null });
  const s = await settlement(mk(n), ID);
  assert.deepEqual([s.attestationsNeeded, s.attestationsNeededSource], [5, "minepoa_status"]);
  const s2 = await settlement(mk(net({ scanRow: row, route: async (u) => u.pathname === "/api/status" ? json({ K: 5 }) : null })), ID, { required: 7 });
  assert.deepEqual([s2.attestationsNeeded, s2.attestationsNeededSource], [7, "api"]);
  assert.equal((await settlement(mk(net({ scanRow: row })), ID)).attestationsNeeded, null);
});


test("0.6.1: a filled claim without a fill id is fill_pending; then filled once the fill appears; watchdog fires", async () => {
  const c0 = clk();
  let n = 0;
  const net1 = net({ statusFn: () => { n++; return json(n < 3 ? { state: "filled" } : { state: "filled", fill_id: FILL }); } });
  const stages = [];
  const r = await waitFor(mk(net1, c0), ID, "filled", { pollS: 5, now: c0.now, timeoutMs: 60000 });
  assert.equal(r.reached, true); assert.equal(r.stage, "filled");
  const evs = [];
  const clock = { t: 0, now: () => clock.t };
  const w = stuckClock({ stuckAfterMs: 20, onStuck: (e) => evs.push(e), now: clock.now });
  assert.equal(w.observe("fill_pending"), null);
  clock.t = 21;
  const ev = w.observe("fill_pending", { offer: ID });
  assert.equal(ev.kind, "stuck"); assert.equal(evs.length, 1);
  const evs2 = [];
  clock.t = 0;
  const w2 = stuckClock({ stuckAfterMs: 20, onAwaitingAttestation: (e) => evs2.push(e), onStuck: (e) => evs2.push(e), now: clock.now });
  w2.observe("attesting", { awaitingAttestation: true, n: 1, k: 5 });
  clock.t = 21;
  const ev2 = w2.observe("attesting", { awaitingAttestation: true, n: 1, k: 5 });
  assert.equal(ev2.kind, "awaiting_attestation");
  assert.match(ev2.message, /awaiting_attestation 1\/5/);
  assert.ok(!evs2.some((e) => e.kind === "stuck"));
});

test("0.6.1: settlement unwraps the envelope, parses attestation strings, cancel refunds, credited vs money_moved, awaiting n/K", async () => {
  const RID = "9f947596" + "ab".repeat(28);
  const TX = "5d12c2eb" + "cd".repeat(28);
  const n = net({
    status: { state: "paid", found: true, fill_attestations: JSON.stringify([{ n: 1 }]), payment_attestations: 1, refund: { state: "refunded", txid: TX, at: 1764733920 } },
    scanRow: { offer: { offer_id: RID, status: "held", payment_attestations: 1, fill_attestations: "2", taker_credit: null, fill_txid: FILL }, events: [], meta: {} },
    route: async (u) => u.pathname === "/api/status" ? json({ K: 5 }) : (u.pathname.endsWith("/status/" + RID) || u.pathname.includes("/status/") ? json({ state: "paid", payment_attestations: 1, refund: { state: "refunded", txid: TX } }) : null),
  });
  // refundsFromStatus unit
  const rows = refundsFromStatus({ refund: { txid: TX } }, RID);
  assert.equal(rows[0].refundTxid, TX);
  const s = await settlement(mk(net({
    status: { state: "paid", found: true, payment_attestations: 1 },
    scanRow: { offer: { offer_id: ID, status: "held", payment_attestations: 1, fill_attestations: '[{"id":"a"}]', poa_credit: { state: "final", txid: FILL, final: true }, taker_credit: null, fill_txid: FILL }, events: [], meta: {} },
    route: async (u) => u.pathname === "/api/status" ? json({ K: 5 }) : null,
  })), ID);
  assert.equal(s.stage, "attesting");
  assert.equal(s.paymentAttestations, 1);
  assert.equal(s.fillAttestations, 1);
  assert.equal(Array.isArray(s.fillAttestationList), true);
  assert.equal(s.credited, false);
  assert.equal(s.moneyMoved, true);
  assert.equal(s.awaitingAttestation, true);
  assert.match(s.awaitingAttestationReason, /1\/5/);
  assert.match(s.awaitingAttestationReason, /not a failed or stuck take/);
  assert.equal(s.fillTxid, FILL);
  const cancelled = await settlement(mk(net({
    status: { state: "cancelled", found: true, refund: { state: "refunded", txid: TX } },
    scanRow: { offer_id: ID, status: "cancelled" },
  })), ID);
  assert.equal(cancelled.stage, "refunded");
  assert.equal(cancelled.refunded, true);
  assert.equal(cancelled.refunds[0].refundTxid, TX);
  assert.equal(unwrapSwapRow({ offer: { offer_id: ID, fill_txid: FILL }, events: [] }).fill_txid, FILL);
  const settled = await settlement(mk(net({
    status: { state: "filled", found: true, fill_id: FILL, payment_attestations: 5, taker_credit: { state: "credited", txid: "credit-tx", at: "2026-12-03T20:00:00Z" } },
    scanRow: { offer_id: ID, status: "filled", payment_attestations: 5, taker_credit: { state: "credited", txid: "credit-tx", at: "2026-12-03T20:00:00Z" }, fill_txid: FILL },
  })), ID);
  assert.equal(settled.credited, true);
  assert.equal(settled.creditTxid, "credit-tx");
  assert.equal(settled.awaitingAttestation, false);
  assert.equal(settled.stage, "settled");
});

test("0.6.1: releaseOne fails closed without agent or offers; window().caution is a boolean", async () => {
  const REF = "ref1".repeat(8);
  const n = net({ intents: [{ ref: REF, taker: "poa1T", receipt_ready: false, broadcast: false }] });
  const closed = await releaseOne(mk(n), ID, REF);
  assert.equal(closed.ok, false);
  assert.match(closed.reasons.join(" "), /agent or offers/);
  const w = await tradeWindow(mk(net()));
  assert.equal(typeof w.caution, "boolean");
  assert.equal(w.caution, false);
});

test("0.6.1: quoteToTake pins payTo, amount and expiresTs; takeFlow dryRun sends nothing and keeps the key", async () => {
  const plan = await mk(net()).quoteToTake(ID);
  assert.equal(plan.offer.payTo, "PAY");
  assert.equal(plan.offer.pay_to, "PAY");
  assert.equal(plan.offer.amount, 0.012);
  assert.equal(plan.offer.expiresTs, EXP);
  const n = takeNet();
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: (i) => i.payTo === "PAY" && i.amount === 0.012 && i.expiresTs === EXP, dryRun: true, key: "take-fixed-key-061xxxx", pollS: 1 });
  assert.equal(r.status, "dry_run");
  assert.equal(r.key, "take-fixed-key-061xxxx");
  assert.equal(takes(n).length, 0);
  assert.equal(r.intent.payTo, "PAY");
  assert.equal(r.intent.expiresTs, EXP);
});

test("0.6.1: takeFlow dryRun does not send a take; a missing payTo is refused", async () => {
  const n = takeNet();
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, dryRun: true, pollS: 1 });
  assert.equal(takes(n).length, 0);
  assert.ok(["blocked", "declined", "deferred", "waiting", "filled"].includes(r.status) || r.record || r.intent);
  if (r.intent) {
    assert.equal(r.intent.payTo, "PAY");
    assert.equal(r.intent.expiresTs, EXP);
    assert.equal(r.key, r.intent.idempotencyKey || r.key);
  }
  const badBook = net({ route: async (u, init, st) => {
    if (u.pathname.endsWith("/book")) return json({ pairs: [{ key: "SOL|solana", asks: [askRow({ payout: { state: "verified", address: null } })] }] });
  } });
  // payout address missing on book: quoteToTake payTo null, takeFlow refuses
  const c2 = mk(net({ minepoaSwaps: [{ offer_id: ID, poa_locked: 25000, want: { amount: 0.012, to: "PAY" }, expires_ts: EXP }],
    route: async (u) => u.pathname.endsWith("/book") ? json({ pairs: [{ key: "SOL|solana", asks: [askRow({ payout: { state: "verified" } })] }] }) : null }));
  // askRow default has address PAY - override without address and without pay_to
  const n3 = net({ route: async (u) => {
    if (u.pathname.endsWith("/book")) return json({ pairs: [{ key: "SOL|solana", asks: [{ id: ID, poa: 25000, want: 0.012, exp: EXP, held: false, maker: { addr: MAKER }, payout: { state: "verified" } }] }] });
  } });
  const plan = await mk(n3).quoteToTake(ID);
  assert.equal(plan.offer.payTo, null);
  const refused = await takeFlow(mk(n3), { offerId: ID, signer: signer(), approve: () => true, pollS: 1 });
  assert.equal(refused.status, "blocked");
  assert.match(refused.reasons.join(" "), /payTo|pay_to|expiresTs/);
});

test("0.6.1: includeHeartbeats yields ': hb' comment lines; onEvent resolves cleanly on abort; alerts test/get/remove; ALERT_TYPES includes test", async () => {
  assert.ok(ALERT_TYPES.includes("test"));
  const evs = [];
  const body = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode(": hb\n\nid: 1\nevent: fill\ndata: {\"x\":1}\n\n")); c.close(); } });
  for await (const e of parseSse(body)) evs.push(e);
  assert.equal(evs[0].event, "hb");
  assert.equal(evs[1].event, "fill");
  const ac = new AbortController(); ac.abort();
  await onEvent(mk(net()), "sa_1", () => {}, { token: "tok-abcdef", signal: ac.signal });
  let seen = [];
  const n = net({ route: async (u, init) => {
    if (u.pathname.includes("/swap-alerts/sa_1/test")) { seen.push("test"); return json({ ok: true }); }
    if (u.pathname.includes("/swap-alerts/sa_1") && (init.method || "GET") === "GET") { seen.push("get"); return json({ id: "sa_1" }); }
    if (u.pathname.includes("/swap-alerts/sa_1") && init.method === "DELETE") { seen.push("remove"); return json({ ok: true }); }
  } });
  const c = mk(n);
  await alertsGet(c, "sa_1", { token: "tok-abcdef" });
  await alertsTest(c, "sa_1", { token: "tok-abcdef" });
  await alertsRemove(c, "sa_1", { token: "tok-abcdef" });
  assert.deepEqual(seen, ["get", "test", "remove"]);
  const gets = n.st.log.filter((l) => l.p.includes("swap-alerts"));
  assert.ok(gets.every((l) => !String(l.q).includes("tok")));
});

test("0.6.1: fair-price warn at 3x and block at 10x unless allowOffMarket; payoutVerified requires routable !== false", async () => {
  const cheap = askRow({ px: 0.03, poa: 1000, want: 0.00003, id: "11".repeat(32), payout: { state: "verified", address: "PAY" } });
  const pricey = askRow({ px: 0.48, poa: 1000, want: 0.00048, payout: { state: "verified", address: "PAY" } }); // 16x
  const mid = askRow({ px: 0.12, poa: 1000, want: 0.00012, payout: { state: "verified", address: "PAY" } }); // 4x warn
  const book16 = { pairs: [{ key: "SOL|solana", asks: [cheap, pricey] }] };
  const n16 = net({ route: async (u) => u.pathname.endsWith("/book") ? json(book16) : null });
  const blocked = await mk(n16).quoteToTake(ID);
  assert.equal(blocked.ok, false);
  assert.ok(blocked.reasons.some((r) => r.code === "off_market"));
  const allowed = await mk(n16).quoteToTake(ID, { allowOffMarket: true });
  assert.equal(allowed.ok, true);
  const book4 = { pairs: [{ key: "SOL|solana", asks: [cheap, mid] }] };
  const n4 = net({ route: async (u) => u.pathname.endsWith("/book") ? json(book4) : null });
  // mid uses mid's id which is still ID (askRow default). exclude self then best is cheap 0.03, mid is 4x.
  const warned = await mk(n4).quoteToTake(ID);
  assert.equal(warned.ok, true);
  assert.ok(warned.warnings.some((r) => r.code === "off_market"));
  const bad = await mk(net({ route: async (u) => u.pathname.endsWith("/book") ? json({ pairs: [{ key: "SOL|solana", asks: [askRow({ payout: { state: "verified", routable: false, address: "PAY" } })] }] }) : null })).quoteToTake(ID);
  assert.equal(bad.ok, false);
  assert.ok(bad.reasons.some((r) => r.code === "payout_not_verified"));
  const chk = offMarketCheck(0.48, 0.03);
  assert.equal(chk.block, true);
  assert.ok(chk.multiple > 10);
});

test("0.6.1: createOfferSafe sends test=true when marked; blocks 10x off-market unless allowOffMarket", async () => {
  const plan = makerOfferPlan({ pair: "SOL-solana", poa: 1000, wantAmount: 0.00048, verifiedAddress: "PAY" });
  assert.equal(plan.ok, true);
  const cheap = { id: "11".repeat(32), poa: 1000, want: 0.00003, px: 0.03, payout: { state: "verified", address: "X" } };
  const n = net({ route: async (u, init) => {
    if (u.pathname === "/api/hosted/swap-offer") return json({ offer_id: ID }, 200);
    if (u.pathname.endsWith("/book")) return json({ pairs: [{ key: "SOL|solana", asks: [cheap] }] });
    if (u.pathname === "/api/swaps") return json([]);
  } });
  const blocked = await createOfferSafe(mk(n), { plan, agent: "poa1" + "m".repeat(38), signer: signer(), approve: () => true });
  assert.equal(blocked.status, "blocked");
  const calls = [];
  const n2 = net({ route: async (u, init, st) => {
    if (u.pathname === "/api/hosted/swap-offer") { calls.push({ q: u.search, h: init.headers }); return json({ offer_id: ID }); }
    if (u.pathname.endsWith("/book")) return json({ pairs: [{ key: "SOL|solana", asks: [cheap] }] });
    if (u.pathname === "/api/swaps") return json([]);
  } });
  const ok = await createOfferSafe(mk(n2), { plan, agent: "poa1" + "m".repeat(38), signer: signer(), approve: () => true, allowOffMarket: true, test: true });
  assert.ok(["created", "pending", "found"].includes(ok.status), ok.status);
  assert.ok(calls.some((c) => String(c.q).includes("test=")));
});

test("0.6.2: dryRun never writes; a leftover approved stage re-runs checks and will not send if approve refuses", async () => {
  const store = memoryStateStore();
  const n = takeNet();
  const seen = [];
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: (i) => { seen.push(i); return true; }, store, dryRun: true, key: "take-fixed-key-062xxxx", pollS: 1 });
  assert.equal(r.status, "dry_run");
  assert.equal(takes(n).length, 0);
  assert.equal(await store.get(`take:${ID}`), undefined);
  assert.equal(seen.length, 1);
  assert.equal(seen[0].maker, MAKER);
  assert.equal(seen[0].payTo, "PAY");

  const leftover = { v: 1, offer: ID, key: "take-fixed-key-062xxxx", stage: "approved", takeAttempts: 0, completeAttempts: 0, history: [], paymentRef: null, intent: { offer: ID, payTo: "PAY" } };
  await store.set(`take:${ID}`, leftover);
  const seen2 = [];
  const live = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: (i) => { seen2.push(i); return false; }, store, key: "take-fixed-key-062xxxx", pollS: 1 });
  assert.equal(live.status, "declined");
  assert.equal(takes(n).length, 0);
  assert.equal(seen2.length, 1);
  assert.equal(seen2[0].maker, MAKER);
});

test("0.6.2: approve intent includes maker and quoteToTake's off_market warning", async () => {
  const cheap = "ef".repeat(32);
  const n = takeNet({ route: async (u) => {
    if (u.pathname.endsWith("/book")) return json({ pairs: [{ key: "SOL|solana", asks: [askRow(), askRow({ id: cheap, poa: 25000, want: 0.003 })] }] });
  } });
  let intent = null;
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: (i) => { intent = i; return true; }, dryRun: true, pollS: 1 });
  assert.equal(r.status, "dry_run");
  assert.equal(intent.maker, MAKER);
  assert.ok(intent.offMarketWarning);
  assert.match(intent.offMarketWarning, /x the best same-side ask/);
  assert.equal(intent.off_market_warning, intent.offMarketWarning);
  assert.ok((intent.warnings || []).some((w) => w.code === "off_market"));
  assert.equal(takes(n).length, 0);
});

test("0.6.3: hosted hold is payment_held_awaiting_receipt; payment_not_broadcast only after receipt + watchdog; paymentRef saved from take reply", async () => {
  assert.equal(paymentRefFrom({ ok: true, ref: "5U1rFke9xxx" }), "5U1rFke9xxx");
  assert.equal(broadcastOf({ broadcast: false }, null), false);
  assert.equal(receiptSignedOf({ receipt_ready: true }), true);

  // Before the receipt: broadcast:false is the designed hold, not an error. paymentRef comes from the take reply.
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") { n.set("held"); return json({ ok: true, ref: "5U1rFke9xxx" }); }
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: "5U1rFke9xxx", receipt_ready: false, broadcast: false }]);
  } });
  const calls = [];
  const store = memoryStateStore();
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(calls), approve: () => true, store, pollS: 1, receiptTimeoutMs: 1000 });
  assert.equal(r.status, "waiting");
  assert.equal(r.stage, "payment_held_awaiting_receipt");
  assert.equal(r.paymentRef, "5U1rFke9xxx");
  assert.equal(r.broadcast, false);
  assert.deepEqual(calls, ["take"]);
  assert.match(r.reasons.join(" "), /receipt is not ready/);

  const s = await settlement(mk(n), ID);
  assert.equal(s.stage, "payment_held_awaiting_receipt");
  assert.equal(s.broadcast, false);
  assert.equal(s.paymentRef, "5U1rFke9xxx");
  assert.equal(s.takeInProgress, true);
  assert.equal(s.paymentNotBroadcast, false);

  // 0.6.7: receipt signed, broadcast still false: awaiting_taker_broadcast, would complete, nothing sent unless autoComplete.
  n.set("ready");
  n.st.intents = [{ ref: "5U1rFke9xxx", receipt_ready: true, broadcast: false }];
  const r2 = await takeFlow(mk(n), { offerId: ID, signer: signer(calls), approve: () => true, store, pollS: 1, stuckAfterMs: 60_000 });
  assert.equal(r2.status, "awaiting_taker_broadcast");
  assert.equal(r2.would, "complete");
  assert.equal(r2.broadcast, false);
  assert.equal(r2.paymentRef, "5U1rFke9xxx");
  assert.deepEqual(calls, ["take"]);

  // Past the watchdog: timed out, still would complete and still nothing sent.
  const c3 = clk();
  const saved = await store.get(`take:${ID}`);
  saved.receiptReadyAtMs = c3.now() - 1;
  await store.set(`take:${ID}`, saved);
  const r3 = await takeFlow(mk(n, c3), { offerId: ID, signer: signer(calls), approve: () => true, store, pollS: 1, now: c3.now, stuckAfterMs: 0 });
  assert.equal(r3.status, "awaiting_taker_broadcast_timeout");
  assert.equal(r3.timedOut, true);
  assert.equal(r3.would, "complete");
  assert.deepEqual(calls, ["take"]);

  const s3 = await settlement(mk(n), ID);
  assert.equal(s3.paymentNotBroadcast, true);
  assert.equal(s3.broadcast, false);
  assert.equal(s3.stage, "awaiting_taker_broadcast"); // 0.6.7: receipt signed, payment still held
});

test("0.6.3: settlement shows a take in progress from the minepoa intent, not just open", async () => {
  const n = net({ status: { state: "open", found: true }, intents: [{ ref: "5U1rFke9xxx", taker: "poa1T", receipt_ready: false, broadcast: false }] });
  const s = await settlement(mk(n), ID);
  assert.notEqual(s.stage, "open");
  assert.equal(s.stage, "payment_held_awaiting_receipt");
  assert.equal(s.takeInProgress, true);
  assert.equal(s.broadcast, false);
  assert.equal(s.paymentRef, "5U1rFke9xxx");
  assert.equal(s.paymentNotBroadcast, false);
});

const PAY135 = "5UT6BLZB5FatKj63uhwf6LYkuvT8YZ74bhGqLrvp64QoZAn5EckuzroJnxb1Bq9w5Yp6NsstppXM5kGhWLkbDeMi";
const FILL135 = "1862123542c40ac214ced36c26187cc8a576a66f7824a90e5a49fe17e53fb6f4";

test("0.6.4: fillTxidOf never treats broadcast_sig as a fill; fills list is enough", () => {
  assert.equal(fillTxidOf({ broadcast_sig: PAY135, ref: PAY135 }), null);
  assert.equal(fillTxidOf({ fills: [FILL135], state: "held" }), FILL135);
  assert.equal(fillTxidOf({ fill: { txid: FILL135 } }), FILL135);
  assert.equal(fillTxidOf({ events: [{ kind: "swap-fill", txid: FILL135 }] }), FILL135);
});

test("0.6.4: a minepoa fills list on a still-held row overrides hold/receipt stages (135e9bfb shape)", () => {
  const status = { state: "held", receipt_waiting: true, found: true };
  const intent = { ref: PAY135, receipt_ready: true, broadcast: true };
  assert.equal(offerStageOf(status), "payment_held_awaiting_receipt");
  assert.equal(offerStageOf(status, { intent, broadcast: true }), "receipt_ready");
  const stage = offerStageOf(status, { intent, broadcast: true, fills: [FILL135], fill_txid: FILL135 });
  assert.equal(stage, "filled");
  assert.notEqual(stage, "payment_held_awaiting_receipt");
  assert.notEqual(stage, "receipt_ready");
});

test("0.6.4: settlement reads minepoa fills, ignores a missing swaps-row 404, and prefers the store fill when status lags", async () => {
  const n = net({
    status: { state: "held", receipt_waiting: true, found: true },
    intents: [{ ref: PAY135, receipt_ready: true, broadcast: true }],
    route: async (u) => {
      if (u.pathname.startsWith("/api/v1/swaps/")) return json({ error: "unknown endpoint" }, 404);
      if (u.pathname === `/api/swaps/${ID}`) return json({ state: "held", fills: [FILL135] });
    },
  });
  const s = await settlement(mk(n), ID);
  assert.equal(s.fillTxid, FILL135);
  assert.equal(s.stage, "filled");
  assert.equal(s.paymentRef, PAY135);
  assert.deepEqual(s.errors, []);

  const store = memoryStateStore();
  const n2 = net({
    status: { state: "held", receipt_waiting: true, found: true },
    intents: [{ ref: PAY135, receipt_ready: true, broadcast: true }],
    route: async (u) => {
      if (u.pathname.startsWith("/api/v1/swaps/")) return json({ error: "unknown endpoint" }, 404);
      if (u.pathname === `/api/swaps/${ID}`) return json({ state: "held" });
    },
  });
  await store.set(`take:${ID}`, { v: 1, offer: ID, fillTxid: FILL135, paymentRef: PAY135, stage: "filled" });
  const s2 = await settlement(mk(n2), ID, { store });
  assert.equal(s2.fillTxid, FILL135);
  assert.deepEqual(s2.errors, []);
});

test("0.6.4: dryRun walks resume/complete without sending or writing; a minepoa fill is mark_filled, not a re-complete", async () => {
  const store = memoryStateStore();
  const rec = { v: 1, offer: ID, key: "take-fixed-key-064xxxx", stage: "completing", takeAttempts: 1, completeAttempts: 1, history: [], paymentRef: PAY135, intent: { offer: ID, payTo: "PAY" } };
  await store.set(`take:${ID}`, rec);
  const n = takeNet({ route: async (u) => {
    if (u.pathname === `/api/swaps/${ID}`) return json({ state: "held", fills: [FILL135] });
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: PAY135, receipt_ready: true, broadcast: true }]);
    if (u.pathname === "/api/hosted/swap-take") return json({ ok: true, fill_txid: FILL135 });
  } });
  const before = JSON.stringify(await store.get(`take:${ID}`));
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, key: rec.key, pollS: 1 });
  assert.equal(r.status, "dry_run");
  assert.equal(r.would, "mark_filled");
  assert.equal(r.fillTxid, FILL135);
  assert.equal(takes(n).length, 0);
  assert.equal(JSON.stringify(await store.get(`take:${ID}`)), before);

  const store2 = memoryStateStore();
  await store2.set(`take:${ID}`, { ...rec, stage: "completing", completeAttempts: 1 });
  const n2 = takeNet({ route: async (u) => {
    if (u.pathname === `/api/swaps/${ID}`) return json({ state: "held" });
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: PAY135, receipt_ready: true, broadcast: true }]);
    if (u.pathname === "/api/hosted/swap-take") return json({ ok: true });
  } });
  const r2 = await takeFlow(mk(n2), { offerId: ID, signer: signer(), approve: () => true, store: store2, dryRun: true, key: rec.key, pollS: 1 });
  assert.equal(r2.status, "dry_run");
  assert.equal(r2.would, "complete");
  assert.equal(takes(n2).length, 0);
  assert.equal((await store2.get(`take:${ID}`)).stage, "completing");
  assert.equal((await store2.get(`take:${ID}`)).completeAttempts, 1);
});

test("0.6.4: never re-completes a trade that already has a minepoa fill", async () => {
  const store = memoryStateStore();
  await store.set(`take:${ID}`, { v: 1, offer: ID, key: "take-fixed-key-064xxxx", stage: "completing", takeAttempts: 1, completeAttempts: 1, history: [], paymentRef: PAY135 });
  const n = takeNet({ route: async (u) => {
    if (u.pathname === `/api/swaps/${ID}`) return json({ state: "held", fills: [FILL135] });
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: PAY135, receipt_ready: true, broadcast: true }]);
    if (u.pathname === "/api/hosted/swap-take") return json({ ok: true });
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1 });
  assert.equal(r.status, "filled");
  assert.equal((await store.get(`take:${ID}`)).fillTxid, FILL135);
  assert.equal(takes(n).length, 0);
});

test("0.6.4: takeFlow uses the complete reply fill_txid immediately and does not treat broadcast_sig as a fill", async () => {
  const store = memoryStateStore();
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") { n.takeCount = (n.takeCount || 0) + 1; n.set(n.takeCount === 1 ? "held" : "held"); return n.takeCount === 1 ? json({ ok: true, ref: PAY135 }) : json({ ok: true, fill_txid: FILL135, broadcast_sig: PAY135 }); }
    if (u.pathname.startsWith("/api/swap-intents/")) return json(n.takeCount ? [{ ref: PAY135, receipt_ready: true, broadcast: true }] : []);
    if (u.pathname === `/api/swaps/${ID}`) return json({ state: "held" });
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1, fillTimeoutMs: 1000 });
  assert.equal(r.status, "filled");
  assert.equal(r.record.fillTxid, FILL135);
  assert.notEqual(r.record.fillTxid, PAY135);
  assert.equal(r.paymentRef, PAY135);
});

test("0.6.4: a 409 take is take_conflict with raw body, hint from the body only, no retry loop; lastTakeError is saved and redacted", async () => {
  assert.equal(takeConflictOf({ error: "offer is still settling" }).hint, "offer_settling");
  assert.equal(takeConflictOf({ error: "taker has an open intent", code: "open_intent" }).hint, "taker_has_open_intent");
  assert.equal(takeConflictOf({ error: "conflict" }).hint, "unknown");
  const red = redactTakeError({ error: "conflict", token: "sekrit", signature: PAY135, authorization: "Bearer abcdefghijkl" });
  assert.equal(red.token, "[redacted]");
  assert.equal(red.signature, "[redacted]");
  assert.equal(red.authorization, "[redacted]");
  assert.match(JSON.stringify(redactTakeError({ msg: `sig ${PAY135}` })), /redacted sig/);

  const store = memoryStateStore();
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") return json({ error: "taker has an open intent", code: "open_intent", token: "sekrit-token", signature: PAY135 }, 409);
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1 });
  assert.equal(r.status, "take_conflict");
  assert.equal(r.conflict.hint, "taker_has_open_intent");
  assert.equal(r.conflict.httpStatus, 409);
  assert.equal(r.error.httpStatus, 409);
  assert.equal(r.lastTakeError.httpStatus, 409);
  assert.equal(r.error.body.code, "open_intent");
  assert.equal(r.error.body.token, "[redacted]");
  assert.equal(r.error.body.signature, "[redacted]");
  const saved = await store.get(`take:${ID}`);
  assert.equal(saved.lastTakeError.httpStatus, 409);
  assert.equal(saved.lastTakeError.body.token, "[redacted]");
  assert.equal(takes(n).length, 1);
  assert.notEqual(saved.stage, "taking");
  assert.ok(!JSON.stringify(r).includes("sekrit-token"));
  assert.ok(!JSON.stringify(saved).includes("sekrit-token"));
});

test("0.6.4: receiptGuard is check-only and go only when exactly one matching pending intent exists", async () => {
  const n = net({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-pending-receipts" || u.pathname.includes("pending-receipt")) return json({ pending: [{ offer: ID, ref: "R1" }] });
  } });
  n.st.intents = [{ offer: ID, ref: "R1", receipt_ready: false, broadcast: false }];
  const g = await receiptGuard(mk(n), { offer: ID, intent: "R1" });
  assert.equal(g.wouldSend, false);
  assert.equal(g.sent, false);
  assert.equal(g.hostedCall.method, "GET");
  assert.match(g.hostedCall.path, /swap-pending-receipts/);
  assert.ok(!JSON.stringify(g).includes("SECRET-TOKEN"));
});

test("0.6.5: takeConflictOf maps duplicate_in_flight to in_flight; unknown stays the fallback", () => {
  assert.equal(takeConflictOf({ code: "duplicate_in_flight" }).hint, "in_flight");
  assert.equal(takeConflictOf({ error: "duplicate_in_flight" }).hint, "in_flight");
  assert.equal(takeConflictOf({ code: "duplicate_in_flight", error: "conflict" }).hint, "in_flight");
  assert.equal(takeConflictOf({ error: "conflict" }).hint, "unknown");
  assert.equal(takeConflictOf({ error: "offer is still settling" }).hint, "offer_settling");
});

test("0.6.5: fill check falls back to the /api/swaps list when /api/swaps/<id> is 503 warming", async () => {
  const n = net({ route: async (u) => {
    if (u.pathname === `/api/swaps/${ID}`) return json({ warming: true, retry_after_seconds: 60 }, 503);
    if (u.pathname === "/api/swaps") return json([{ offer_id: ID, state: "filled", fills: [FILL135] }]);
    if (u.pathname.startsWith("/api/swap-intents/")) return json([]);
  } });
  const t0 = Date.now();
  const got = await readMinepoaFill(mk(n).minepoa, ID);
  assert.ok(Date.now() - t0 < 2000, "warming must return quickly, not wait retry_after");
  assert.equal(got.fillTxid, FILL135);
  assert.equal(got.source, "list");
  assert.equal(got.warming, false);
  const store = memoryStateStore();
  await store.set(`take:${ID}`, { v: 1, offer: ID, key: "take-fixed-key-065xxxx", stage: "completing", takeAttempts: 1, completeAttempts: 1, history: [], paymentRef: PAY135 });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, key: "take-fixed-key-065xxxx", pollS: 1 });
  assert.equal(r.status, "dry_run");
  assert.equal(r.would, "mark_filled");
  assert.equal(r.fillTxid, FILL135);
});

test("0.6.5: settlement uses the list fallback, honors warming without blocking, and stays under 10s", async () => {
  const n = net({
    status: { state: "held", found: true },
    route: async (u) => {
      if (u.pathname === `/api/swaps/${ID}`) return json({ warming: true, retry_after_seconds: 60 }, 503);
      if (u.pathname === "/api/swaps") return json([{ offer_id: ID, state: "filled", fills: [FILL135] }]);
      if (u.pathname.startsWith("/api/swap-intents/")) return json([]);
      if (u.pathname === "/api/status") return json({ K: 5 });
    },
  });
  const t0 = Date.now();
  const s = await settlement(mk(n), ID);
  const elapsed = Date.now() - t0;
  assert.ok(elapsed < 10000, `settlement took ${elapsed}ms`);
  assert.equal(s.fillTxid, FILL135);
  assert.equal(s.warming, false);
  assert.ok(!s.errors.some((e) => /unknown endpoint/i.test(e)));
});

test("0.6.5: a take_conflict store is terminal until resetConflict", async () => {
  const store = memoryStateStore();
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") return json({ error: "duplicate_in_flight", code: "duplicate_in_flight" }, 409);
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, pollS: 1 });
  assert.equal(r.status, "take_conflict");
  assert.equal(r.conflict.hint, "in_flight");
  assert.equal(r.needsReset, true);
  assert.equal((await store.get(`take:${ID}`)).takeConflict, true);
  const d = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, pollS: 1 });
  assert.equal(d.status, "take_conflict");
  assert.equal(d.would, null);
  assert.equal(d.needsReset, true);
  assert.equal(takes(n).length, 1);
  const again = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, resetConflict: true, pollS: 1 });
  assert.equal(again.status, "dry_run");
  assert.equal(again.would, "take");
});

test("0.6.5: warming minepoa recheck is book_unconfirmed, not a payout mismatch", async () => {
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/swaps") return json({ warming: true, retry_after_seconds: 20 }, 503);
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, waitReady: false });
  assert.equal(r.status, "blocked");
  assert.match(r.reasons.join(" "), /book_unconfirmed/);
  assert.doesNotMatch(r.reasons.join(" "), /differs from the pinned|maker/);
  assert.equal(takes(n).length, 0);
});


test("0.6.6: takeConflictOf maps a bare in_flight code to in_flight", () => {
  assert.equal(takeConflictOf({ code: "in_flight" }).hint, "in_flight");
  assert.equal(takeConflictOf({ code: "duplicate_in_flight" }).hint, "in_flight");
  assert.equal(takeConflictOf({ error: "conflict" }).hint, "unknown");
  assert.equal(takeConflictOf({ error: "offer is still settling" }).hint, "offer_settling");
});

test("0.6.6: a legacy taking store is unresolved_take unless minepoa has an intent or fill; migrateTakeStore marks it", async () => {
  const legacy = { v: 1, offer: ID, key: "legacy-key-063xxxx", stage: "taking", takeAttempts: 1, completeAttempts: 0, history: [], paymentRef: null };
  assert.equal(isLegacyTakingStore(legacy), true);
  const mig = await migrateTakeStore({ ...legacy });
  assert.equal(mig.changed, true);
  assert.equal(mig.status, "unresolved_take");
  assert.equal(mig.record.unresolvedTake, true);

  const store = memoryStateStore();
  await store.set(`take:${ID}`, { ...legacy });
  const n = takeNet();
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, pollS: 1 });
  assert.equal(r.status, "unresolved_take");
  assert.equal(r.would, null);
  assert.equal(r.needsReset, true);
  assert.equal(takes(n).length, 0);
  const marked = await migrateTakeStore(store, ID);
  assert.equal(marked.changed, true);
  assert.equal((await store.get(`take:${ID}`)).unresolvedTake, true);

  const again = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, resetConflict: true, pollS: 1 });
  assert.equal(again.status, "dry_run");
  assert.equal(again.would, "take");

  const filledStore = memoryStateStore();
  await filledStore.set(`take:${ID}`, { ...legacy });
  const nFill = takeNet({ route: async (u) => {
    if (u.pathname === `/api/swaps/${ID}`) return json({ offer_id: ID, fills: [FILL135] });
  } });
  const f = await takeFlow(mk(nFill), { offerId: ID, signer: signer(), approve: () => true, store: filledStore, dryRun: true, pollS: 1 });
  assert.equal(f.status, "dry_run");
  assert.equal(f.would, "mark_filled");
  assert.equal(f.fillTxid, FILL135);

  const intentStore = memoryStateStore();
  await intentStore.set(`take:${ID}`, { ...legacy, taker: "poa1T" });
  const nIntent = takeNet({ route: async (u) => {
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: "R", taker: "poa1T", receipt_ready: false }]);
  } });
  const i = await takeFlow(mk(nIntent), { offerId: ID, signer: signer(), approve: () => true, store: intentStore, dryRun: true, pollS: 1, taker: "poa1T" });
  assert.equal(i.status, "dry_run");
  assert.equal(i.would, "mark_taken");
  assert.equal(takes(nIntent).length, 0);
});

test("0.6.6: a taking resume applies the book_unconfirmed gate", async () => {
  const store = memoryStateStore();
  await store.set(`take:${ID}`, { v: 1, offer: ID, key: "resume-key-065xxxx", stage: "taking", takeAttempts: 1, completeAttempts: 0, history: [], paymentRef: null, lastTakeError: { httpStatus: 500, body: { error: "timeout" } } });
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/swaps") return json({ warming: true, retry_after_seconds: 20 }, 503);
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, pollS: 1 });
  assert.equal(r.status, "blocked");
  assert.equal(r.would, null);
  assert.match(r.reasons.join(" "), /book_unconfirmed/);
  assert.equal(takes(n).length, 0);
});

test("0.6.6: mark_filled requires minepoa fill evidence; POASwap /status is only a hint", async () => {
  const store = memoryStateStore();
  await store.set(`take:${ID}`, { v: 1, offer: ID, key: "complete-key-065xxxx", stage: "completing", takeAttempts: 1, completeAttempts: 1, history: [], paymentRef: "R" });
  const n = takeNet({ route: async (u) => {
    if (u.pathname === `/api/swaps/${ID}` || u.pathname === "/api/swaps") return json({ warming: true, retry_after_seconds: 15 }, 503);
    if (u.pathname.includes("/status/")) return json({ state: "filled", fill_id: FILL135, found: true });
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, pollS: 1 });
  assert.equal(r.status, "dry_run");
  assert.equal(r.would, "wait_fill_evidence");
  assert.equal(r.fillTxid, null);
  assert.equal(r.fillTxidHint, FILL135);
  assert.equal(r.fillTxidHintSource, "poaswap_status");

  const n2 = net({
    status: { state: "filled", fill_id: FILL135, found: true },
    route: async (u) => {
      if (u.pathname === `/api/swaps/${ID}` || u.pathname === "/api/swaps") return json({ warming: true, retry_after_seconds: 15 }, 503);
      if (u.pathname.startsWith("/api/v1/swaps/")) return json({ error: "unknown endpoint" }, 404);
    },
  });
  const s = await settlement(mk(n2), ID);
  assert.equal(s.fillTxid, null);
  assert.equal(s.fillTxidHint, FILL135);
  assert.equal(s.fillTxidHintSource, "poaswap_status");
});

// ---------- 0.6.7 ----------
import { broadcastHeld, signReceipt, consistentStage, testMarkOf, epochWarmOf, durableInfoOf } from "../src/index.js";

const A780 = "a780f044ecd75373bf46e5c5e78f5dfc0fd79245920decf3138ecba153625c98";
const A780_FILL = "12a8570dc77c9a2deb9f784f1fb47fd99dca122f35cee84bbf19196609ba1982";
const E48_FILL = "5a74d2cf9dc83cea854a91d5053c559f205690ff5c5472772676a745b5a0b19d";
// minepoa /api/swaps/<id> live shape (Dec 3): state filled, fill_txids: ["<64-hex>"], no fills list.
const mpRow = (id, fill) => ({ offer_id: id, state: "filled", fill_txids: [fill], maker: "poa1AesF", expires_ts: EXP, stale_age_s: 20 });

test("0.6.7 (A): fillTxidOf and readMinepoaFill read the fill_txids array (135e9bfb shape)", async () => {
  assert.equal(fillTxidOf(mpRow(ID, FILL135)), FILL135);
  const n = takeNet({ route: async (u) => { if (u.pathname === `/api/swaps/${ID}`) return json(mpRow(ID, FILL135)); } });
  const got = await readMinepoaFill(mk(n).minepoa, ID);
  assert.equal(got.fillTxid, FILL135);
  const store = memoryStateStore();
  await store.set(`take:${ID}`, { v: 1, offer: ID, key: "k-135", stage: "completing", takeAttempts: 1, completeAttempts: 1, history: [] });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store, dryRun: true, pollS: 1 });
  assert.equal(r.would, "mark_filled");
  assert.equal(r.fillTxid, FILL135);
  assert.equal(takes(n).length, 0);
});

test("0.6.7 (B): a store already at filled returns its fill, from the store or confirmed from minepoa", async () => {
  const n = takeNet({ route: async (u) => { if (u.pathname === `/api/swaps/${ID}`) return json(mpRow(ID, E48_FILL)); } });
  const s1 = memoryStateStore();
  await s1.set(`take:${ID}`, { v: 1, offer: ID, key: "k1", stage: "filled", takeAttempts: 1, completeAttempts: 1, history: [] });
  const r1 = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: s1, dryRun: true, pollS: 1 });
  assert.equal(r1.status, "filled");
  assert.equal(r1.fillTxid, E48_FILL);
  assert.equal(r1.fillTxidSource, "minepoa");
  const s2 = memoryStateStore();
  await s2.set(`take:${ID}`, { v: 1, offer: ID, key: "k2", stage: "filled", takeAttempts: 1, completeAttempts: 1, history: [], fillTxid: FILL });
  const r2 = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: s2, dryRun: true, pollS: 1 });
  assert.equal(r2.fillTxid, FILL);
  assert.equal(r2.fillTxidSource, "store");
  assert.equal(takes(n).length, 0);
});

test("0.6.7 (C): minepoa fill evidence beats delisted / closed / expired (a780f044 shape)", () => {
  const extra = { minepoa: mpRow(A780, A780_FILL) };
  for (const st of ["delisted", "closed", "expired"]) {
    const stage = offerStageOf({ state: st, found: true }, extra);
    assert.ok(["filled", "attesting"].includes(stage), `${st} -> ${stage}`);
  }
  assert.equal(offerStageOf({ state: "delisted", found: true }, {}), "delisted");
});

test("0.6.7 (D): paused taking store + intent receipt_ready true, broadcast false (a780f044): would complete; autoComplete opt-in sends once", async () => {
  const intent = { ref: "5U1rFke9a780", taker: "poa1T", receipt_ready: true, broadcast: false };
  const route = async (u) => {
    if (u.pathname === `/api/swaps/${A780}`) return json({ offer_id: A780, state: "held", maker: "poa1AesF" });
    if (u.pathname.startsWith("/api/swap-intents/")) return json([intent]);
    if (u.pathname.includes("/status/")) return json({ state: "held", receipt_ready: true, take_pending: true });
  };
  const paused = { v: 1, offer: A780, key: "take-a780-key", stage: "taking", takeAttempts: 1, completeAttempts: 0, history: [], paymentRef: "5U1rFke9a780", taker: "poa1T", lastTakeError: { httpStatus: null, message: "unknown after 31s" } };
  // dryRun and live default: would complete, nothing sent
  for (const dryRun of [true, false]) {
    const n = takeNet({ route });
    const store = memoryStateStore();
    await store.set(`take:${A780}`, { ...paused });
    const r = await takeFlow(mk(n), { offerId: A780, signer: signer(), approve: () => true, store, dryRun, pollS: 1, taker: "poa1T" });
    assert.equal(r.would, "complete", `dryRun=${dryRun}`);
    assert.equal(dryRun ? "dry_run" : "awaiting_taker_broadcast", r.status);
    assert.equal(r.stage, "awaiting_taker_broadcast");
    assert.equal(r.completeCall.method, "POST");
    assert.equal(r.completeCall.path, "/api/hosted/swap-take");
    assert.equal(takes(n).length, 0);
  }
  // broadcastHeld helper: default would complete
  const n2 = takeNet({ route });
  const st2 = memoryStateStore();
  await st2.set(`take:${A780}`, { ...paused });
  const b = await broadcastHeld(mk(n2), A780, { store: st2 });
  assert.equal(b.stage, "awaiting_taker_broadcast");
  assert.equal(b.would, "complete");
  assert.equal(b.sent, false);
  assert.equal(takes(n2).length, 0);
  // opt-in: autoComplete sends the hosted complete once with the saved key
  const n3 = takeNet({ route: async (u, init) => { if (u.pathname === "/api/hosted/swap-take") return json({ ok: true, stage: "filled", fill: { fill_txid: A780_FILL } }); return route(u, init); } });
  const st3 = memoryStateStore();
  await st3.set(`take:${A780}`, { ...paused });
  const c = await broadcastHeld(mk(n3), A780, { store: st3, autoComplete: true, signer: signer(), approve: () => true });
  assert.equal(c.sent, true);
  assert.equal(c.status, "filled");
  assert.equal(c.fillTxid, A780_FILL);
  const t = takes(n3);
  assert.equal(t.length, 1);
  assert.equal(t[0].h["Idempotency-Key"], "take-a780-key");
  const again = await broadcastHeld(mk(n3), A780, { store: st3, autoComplete: true, signer: signer(), approve: () => true });
  assert.equal(takes(n3).length, 1, "never a second complete");
  assert.equal(again.status, "filled");
});

test("0.6.7: signReceipt is unsupported (no scoped signing route), carries receiptGuard, never sends the unscoped route", async () => {
  const n = takeNet({ route: async (u) => { if (u.pathname === "/api/hosted/swap-receipt") return json({ receipt_ready: true, broadcast: false }); } });
  const r = await signReceipt(mk(n), { offer: ID, ref: "ref1" });
  assert.equal(r.status, "unsupported");
  assert.equal(r.sent, false);
  assert.equal(r.hostedCall.path, "/api/hosted/swap-pending-receipts");
  assert.equal(typeof r.guard.go, "boolean");
  assert.equal(r.receipt.read, true);
  assert.equal(r.receipt.receiptReady, true);
  assert.equal(n.st.log.filter((l) => l.p === "/api/hosted/swap-pending-receipts").length, 0);
});

test("0.6.7 (W12): 409 durable-in-flight maps to durable_in_flight with the open build id; preflight blocks on a saved one", async () => {
  const body = { error: "409-durable-in-flight: you already have an open durable build (54f6d7cea9b9...) ... the nonce slot is single-occupancy" };
  const c = takeConflictOf(body);
  assert.equal(c.hint, "durable_in_flight");
  assert.equal(c.durableBuild.buildId, "54f6d7cea9b9");
  assert.equal(durableInfoOf(body).buildId, "54f6d7cea9b9");
  assert.equal(takeConflictOf({ code: "in_flight" }).hint, "in_flight");
  const n = takeNet();
  const pf = await preflight(mk(n), { offerId: ID, lastTakeError: { body } });
  assert.ok(pf.checks.some((x) => x.name === "durable_slot_free" && !x.ok));
  assert.equal(pf.solCosts.nonceRefreshLamports, 5000);
  assert.equal(pf.solCosts.nonceRentLamports, 1000000);
  assert.equal(pf.solCosts.paymentLamports, 12000000);
  assert.equal(pf.solCosts.totalLamports, 12000000 + 5000 + 5000 + 1000000);
});

test("0.6.7: consistentStage stops on two agreeing reads, bounded; window exposes warming; testMarkOf", async () => {
  let i = 0; const seq = [{ stage: "open" }, { stage: "filled", fillTxid: "x" }, { stage: "filled", fillTxid: "x" }, { stage: "z" }];
  const r = await consistentStage(async () => seq[i++], { gapMs: 1 });
  assert.deepEqual([r.stage, r.consistent, r.reads], ["filled", true, 3]);
  i = 0; const s2 = [{ stage: "a" }, { stage: "b" }, { stage: "c" }, { stage: "c" }];
  const r2 = await consistentStage(async () => s2[i++], { gapMs: 1 });
  assert.deepEqual([r2.consistent, r2.reads], [false, 3]);
  assert.equal(epochWarmOf({ trade_window: { state: "ready" } }).warming, false);
  assert.equal(epochWarmOf({ trade_window: { state: "warming" }, warming: { phase: "replaying", last_checkpoint: { epoch: 9 } } }).epoch, 9);
  assert.equal(testMarkOf(true, {}, { test: false }).mismatch, true);
  assert.equal(testMarkOf(true, {}).accepted, null);
});

// ---------- 0.6.8: multi-intent receipt case (b85acc2c) ----------
const B85 = "b85acc2c5120ad0871e9e9f15ef592fb7313f0adf38d6c17aa36522f44a2f2d8";
const REF_FIRST = "2MnWP1WYRA18rvr24Wz2QVPvTNPugKBh58rdgnoL3dpC91dNRbWmEnUqERfPMrdQftKyTjM4CnW9Km4u3TMuF8Rr";
const REF_SECOND = "WPUxLXqZhN49xfBHrnND8XRsVYeLtrK8Jvq9ZvvjhBtPWSeXsqZrjKxPbxba93ZKfeFAvo5v6KzEHwDYKsvAFK6";
const TAKER_FIRST = "poa1AesF1mzAXtsZ55yPvqGF26N8zjTH12ucJG3UovfYvJda";
const TAKER_SECOND = "poa1NYbHbQrDam3w2MVQhTdN2unahoZxt33WkSaRPyfNuVo";
const b85Intents = (rr1 = false, bc1 = false) => [
  { ref: REF_FIRST, taker: TAKER_FIRST, receipt_ready: rr1, broadcast: bc1, created: 1796350073 },
  { ref: REF_SECOND, taker: TAKER_SECOND, receipt_ready: false, broadcast: false, created: 1796350665 },
];
const b85Net = (intents, extra = {}) => takeNet({ route: async (u) => {
  if (u.pathname === `/api/swap-intents/${B85}`) return json(intents);
  if (extra[u.pathname]) return extra[u.pathname]();
} });

test("0.6.8 (2): receiptGuard reports multi_intent with candidates ordered by first taker (b85acc2c live shape)", async () => {
  // list order reversed: ordering must come from `created`, not list position
  const n = b85Net([...b85Intents()].reverse());
  const g = await receiptGuard(mk(n), { offer: B85, intent: REF_SECOND, offers: [B85] });
  assert.equal(g.multiIntent, true);
  assert.equal(g.intentCount, 2);
  assert.deepEqual(g.candidates.map((c) => [c.rank, c.ref.slice(0, 8)]), [[1, "2MnWP1WY"], [2, "WPUxLXqZ"]]);
  assert.equal(g.firstTaker.taker, TAKER_FIRST);
  assert.equal(g.firstTaker.createdAt, "2026-12-04T02:07:53Z");
  assert.equal(g.recommend.action, "sign_first_only");
  assert.equal(g.recommend.ref, REF_FIRST);
  assert.equal(g.expectedIsFirst, false);
  assert.equal(g.go, false);
  assert.ok(g.reasons.some((r) => r.startsWith("multi_intent")));
  assert.equal(g.sent, false);
  assert.equal(n.st.log.filter((l) => l.p === "/api/hosted/swap-pending-receipts").length, 0);
  const g1 = await receiptGuard(mk(b85Net(b85Intents())), { offer: B85, intent: REF_FIRST, offers: [B85] });
  assert.equal(g1.expectedIsFirst, true);
});

test("0.6.8 (2): orderIntents falls back to list order without create times and puts timed intents first", async () => {
  const { orderIntents } = await import("../src/index.js");
  const o = orderIntents([{ ref: "a" }, { ref: "b", created: 5 }, { ref: "c" }]);
  assert.deepEqual(o.map((c) => c.ref), ["b", "a", "c"]);
  assert.deepEqual(orderIntents([{ ref: "x" }, { ref: "y" }]).map((c) => c.ref), ["x", "y"]);
});

test("0.6.8 (1): signReceipt({ offerId, intentId }) is unsupported with a precise scoped-route description; never signs", async () => {
  const n = b85Net(b85Intents());
  const r = await signReceipt(mk(n), { offerId: B85, intentId: REF_SECOND, offers: [B85] });
  assert.equal(r.status, "unsupported");
  assert.equal(r.intentId, REF_SECOND);
  assert.equal(r.requestedRank, 2);
  assert.equal(r.requestedIsFirst, false);
  assert.equal(r.scopedRoute.detected, false);
  assert.match(r.reason, /no route that signs the receipt of one named intent/);
  assert.equal(r.multiIntent, true);
  assert.equal(r.sent, false);
  assert.equal(n.st.log.filter((l) => l.p === "/api/hosted/swap-pending-receipts").length, 0);
});

test("0.6.8 (3): preflight fails with hint other_taker_intent when another taker's intent is signed or broadcast", async () => {
  const signed = b85Intents(true, false);
  const pf = await preflight(mk(b85Net(signed)), { offerId: B85, paymentRef: REF_SECOND });
  assert.equal(pf.ok, false);
  assert.ok(pf.hints.includes("other_taker_intent"));
  assert.ok(pf.checks.some((c) => c.name === "other_taker_intent" && !c.ok && c.hint === "other_taker_intent"));
  // the first taker checking its own signed intent is fine
  const pf1 = await preflight(mk(b85Net(signed)), { offerId: B85, paymentRef: REF_FIRST });
  assert.ok(!pf1.hints.includes("other_taker_intent"));
  // by taker address
  const pf2 = await preflight(mk(b85Net(b85Intents(false, true))), { offerId: B85, taker: TAKER_SECOND });
  assert.ok(pf2.hints.includes("other_taker_intent"));
  // no identity, several intents, one signed: fail closed
  const pf3 = await preflight(mk(b85Net(signed)), { offerId: B85 });
  assert.ok(pf3.hints.includes("other_taker_intent"));
  // live b85acc2c at 7:3x PM PT: both unsigned, not broadcast
  const pf4 = await preflight(mk(b85Net(b85Intents())), { offerId: B85 });
  assert.ok(!pf4.hints.includes("other_taker_intent"));
});

test("0.6.8 (3): broadcastHeld refuses the complete (even autoComplete) when another taker's intent is signed", async () => {
  const n = b85Net(b85Intents(true, false));
  const store = memoryStateStore();
  await store.set(`take:${B85}`, { v: 1, offer: B85, key: "take-b85-key", stage: "receipt_ready", takeAttempts: 1, completeAttempts: 0, history: [], paymentRef: REF_SECOND });
  const b = await broadcastHeld(mk(n), B85, { store, autoComplete: true, signer: signer(), approve: () => true });
  assert.equal(b.status, "blocked");
  assert.equal(b.hint, "other_taker_intent");
  assert.equal(takes(n).length, 0);
});

test("0.6.8 (4): orphanPayment flags a broadcast payment whose offer's fill cites another intent", async () => {
  const { orphanPayment } = await import("../src/index.js");
  const FILLB = "67d1f8d83270cf6f6f84a18838450253963c6f1070cfd69afec24d092c3a0ffe";
  const route = (fillRef) => ({
    [`/api/swaps/${B85}`]: () => json({ offer_id: B85, state: "filled", fill_txids: [FILLB] }),
    [`/api/explorer/tx/${FILLB}`]: () => json({ id: FILLB, type: "swap-fill", body: { type: "swap-fill", offer: B85, proof: { chain: "solana", ref: fillRef } } }),
  });
  const mine = [{ ref: REF_FIRST, taker: TAKER_FIRST, receipt_ready: true, broadcast: true, created: 1796350073 }, { ref: REF_SECOND, taker: TAKER_SECOND, receipt_ready: true, broadcast: true, created: 1796350665 }];
  const o = await orphanPayment(mk(b85Net(mine, route(REF_FIRST))), { offerId: B85, paymentRef: REF_SECOND });
  assert.equal(o.orphan, true);
  assert.equal(o.fillRef, REF_FIRST);
  assert.equal(o.refundPath.sdkMovesFunds, false);
  assert.deepEqual(o.refundPath.to, ["maker", "minepoa operator"]);
  const ok = await orphanPayment(mk(b85Net(mine, route(REF_SECOND))), { offerId: B85, paymentRef: REF_SECOND });
  assert.equal(ok.orphan, false);
  // not broadcast: not an orphan
  const held = [{ ref: REF_FIRST, taker: TAKER_FIRST, receipt_ready: true, broadcast: true }, { ref: REF_SECOND, taker: TAKER_SECOND, receipt_ready: false, broadcast: false }];
  const nb = await orphanPayment(mk(b85Net(held, route(REF_FIRST))), { offerId: B85, paymentRef: REF_SECOND });
  assert.equal(nb.orphan, false);
  // no fill yet
  const nf = await orphanPayment(mk(b85Net(mine, { [`/api/swaps/${B85}`]: () => json({ offer_id: B85, state: "open" }) })), { offerId: B85, paymentRef: REF_SECOND });
  assert.equal(nf.orphan, null);
});

// ---------- 0.6.8 round 2 (POASwap test on 0.6.7): a, b, c, d ----------
test("0.6.8 (a): readReceiptState is warming only on an explicit warming body or retry_after; an answering route is not warming", async () => {
  const { readReceiptState } = await import("../src/index.js");
  const mkRcpt = (resp) => takeNet({ route: async (u) => (u.pathname === "/api/hosted/swap-receipt" ? resp() : undefined) });
  // live b85acc2c 7:31:42 PM PT: HTTP 200 in 22.6 s, receipt_ready false
  const a = await readReceiptState(mk(mkRcpt(() => json({ offer: B85, ref: REF_FIRST, receipt_ready: false }))).minepoa, B85, REF_FIRST);
  assert.equal(a.read, true); assert.equal(a.warming, false); assert.equal(a.receiptReady, false); assert.equal(a.status, 200);
  // 401: the route answered
  const b = await readReceiptState(mk(mkRcpt(() => json({ error: "unauthorized" }, 401))).minepoa, B85, REF_FIRST);
  assert.equal(b.read, false); assert.equal(b.warming, false); assert.equal(b.status, 401); assert.match(b.reason, /not warming/);
  // explicit warming body
  const c = await readReceiptState(mk(mkRcpt(() => json({ warming: true, retry_after_seconds: 30 }))).minepoa, B85, REF_FIRST);
  assert.equal(c.warming, true); assert.equal(c.retryAfterSeconds, 30);
  // 503 with retry_after
  const d = await readReceiptState(mk(mkRcpt(() => json({ retry_after_seconds: 12 }, 503))).minepoa, B85, REF_FIRST);
  assert.equal(d.warming, true); assert.equal(d.retryAfterSeconds, 12);
});

test("0.6.8 (a): a slow 20 s+ swap-receipt fits the read timeout", async () => {
  const { RECEIPT_READ_TIMEOUT_MS } = await import("../src/flow.js");
  assert.ok(RECEIPT_READ_TIMEOUT_MS >= 25000);
  let seen = null;
  const fake = { read: async (p, o) => { seen = o.timeoutMs; return { receipt_ready: false }; } };
  const { readReceiptState } = await import("../src/index.js");
  const r = await readReceiptState(fake, B85, REF_FIRST);
  assert.equal(seen, RECEIPT_READ_TIMEOUT_MS); assert.equal(r.warming, false);
});

test("0.6.8 (b): window() and receiptGuard read the live window through a PoascanClient (ask 2cea5ed3 shape)", async () => {
  const W = { available: true, trade_window: { state: "ready", light: "green", next_close_in_s: 2183, safe_min_seconds_left: 1800 } };
  const n = net({ swapsStatus: W });
  const top = new PoascanClient({ fetch: n.f, updateCheck: false });
  const w = await tradeWindow(top);
  assert.equal(w.state, "ready"); assert.equal(w.nextCloseInS, 2183);
});

test("0.6.8 (c, W18): signed from either source counts as signed; the lag is surfaced as receiptLagSeconds", async () => {
  const { reconcileReceiptSigned } = await import("../src/index.js");
  // check-in reply says signed, swap-intents does not yet (about 25 s later)
  const checkin = { ok: true, receipts_signed: [{ offer: B85, ref: REF_FIRST, signed: true }, { offer: "ff".repeat(32), ref: "other", signed: true }] };
  const r = reconcileReceiptSigned({ offer: B85, intents: b85Intents(false, false), checkin });
  const row = r.intents.find((x) => x.ref === REF_FIRST);
  assert.equal(row.signed, true); assert.equal(row.lag, true); assert.equal(row.ahead, "checkin");
  assert.equal(row.receiptLagSeconds, 25); assert.equal(row.lagEstimated, true); assert.match(row.note, /treated as signed/);
  assert.equal(r.lag, true); assert.equal(r.receiptLagSeconds, 25);
  assert.ok(!r.intents.some((x) => x.ref === "other"), "other offers in the check-in reply are ignored");
  // measured gap from the two read times
  const m = reconcileReceiptSigned({ offer: B85, intents: b85Intents(false), checkin, intentsReadAt: "2026-12-04T03:32:01Z", checkinReadAt: "2026-12-04T03:31:36Z" });
  assert.equal(m.receiptLagSeconds, 25); assert.equal(m.intents.find((x) => x.ref === REF_FIRST).lagEstimated, false);
  // both agree
  const ok = reconcileReceiptSigned({ offer: B85, intents: b85Intents(true), checkin });
  assert.equal(ok.lag, false); assert.equal(ok.signed, true);
  // no check-in supplied
  const none = reconcileReceiptSigned({ offer: B85, intents: b85Intents(false) });
  assert.equal(none.checkinSupplied, false); assert.equal(none.receiptLagSeconds, null);
  // through receiptGuard, with no call to the unscoped signer
  const n = b85Net(b85Intents(false));
  const g = await receiptGuard(mk(n), { offer: B85, intent: REF_FIRST, offers: [B85], checkin });
  assert.equal(g.signedReconcile.lag, true);
  assert.equal(n.st.log.filter((l) => l.p === "/api/hosted/swap-pending-receipts").length, 0);
});

test("0.6.8 (d, W16): preflight warns contested on 2+ intents; the one pre-broadcast check fails when the offer is not open", async () => {
  // live b85acc2c after fill 5c446d2e: both intents signed, 2MnWP1WY broadcast, WPUxLXqZ not; row held with fills
  const live = [
    { ref: REF_FIRST, taker: TAKER_FIRST, receipt_ready: true, broadcast: true, created: 1796350073 },
    { ref: REF_SECOND, taker: TAKER_SECOND, receipt_ready: true, broadcast: false, created: 1796350665 },
  ];
  const FILL5 = "5c446d2e2cb48961dfd693f4b7adf0657ba7d747a8aaa04428ada76c6d7a32b1";
  const heldFilled = { [`/api/swaps/${B85}`]: () => json({ offer_id: B85, state: "held", fills: [FILL5] }) };
  const pf = await preflight(mk(b85Net(live, heldFilled)), { offerId: B85, paymentRef: REF_SECOND });
  assert.equal(pf.ok, false);
  assert.ok(pf.hints.includes("other_taker_intent"));
  assert.ok(pf.warnings.some((w) => w.code === "contested"));
  assert.equal(pf.otherTakerIntent.offerState, "filled");
  assert.match(pf.otherTakerIntent.detail, /not open/);
  // even the first taker's check fails once the offer is filled
  const pf1 = await preflight(mk(b85Net(live, heldFilled)), { offerId: B85, paymentRef: REF_FIRST });
  assert.ok(pf1.hints.includes("other_taker_intent"));
  // held without a fill is a take in progress: open for the intent check; contested warning still shown
  const heldOpen = { [`/api/swaps/${B85}`]: () => json({ offer_id: B85, state: "held" }) };
  const pf2 = await preflight(mk(b85Net(b85Intents(), heldOpen)), { offerId: B85, paymentRef: REF_SECOND });
  assert.ok(!pf2.hints.includes("other_taker_intent"));
  assert.ok(pf2.warnings.some((w) => w.code === "contested"));
  // single intent: no contested warning
  const one = [{ ref: REF_FIRST, taker: TAKER_FIRST, receipt_ready: false, broadcast: false, created: 1796350073 }];
  const pf3 = await preflight(mk(b85Net(one, heldOpen)), { offerId: B85, paymentRef: REF_FIRST });
  assert.ok(!pf3.warnings.some((w) => w.code === "contested"));
});

// ---------- 0.6.8 Plus1 finding (b85acc2c two signed intents) ----------
const FILL5C = "5c446d2e2cb48961dfd693f4b7adf0657ba7d747a8aaa04428ada76c6d7a32b1";
// Live b85acc2c after 7:36 PM PT: both signed; 2MnWP1WY (first taker) broadcast and filled 5c446d2e; WPUxLXqZ signed, not broadcast.
const b85Late = () => [
  { ref: REF_FIRST, taker: TAKER_FIRST, receipt_ready: true, broadcast: true, created: 1796350073 },
  { ref: REF_SECOND, taker: TAKER_SECOND, receipt_ready: true, broadcast: false, created: 1796350665 },
];

test("0.6.8 (Plus1 1): a check-in timeout is 'unknown, poll', never failed, and never resent", async () => {
  const { checkinOutcome, pollCheckinOutcome } = await import("../src/index.js");
  const t = checkinOutcome({ offer: B85, error: Object.assign(new Error("The operation was aborted due to timeout"), { name: "TimeoutError" }) });
  assert.equal(t.outcome, "unknown, poll"); assert.equal(t.timedOut, true); assert.equal(t.resend, false); assert.equal(t.poll, true); assert.match(t.next, /never resend/);
  const none = checkinOutcome({ offer: B85, reply: null });
  assert.equal(none.outcome, "unknown, poll");
  // later intents read: both signed (server applied signatures about 1.5 min after the timeout)
  const n = b85Net(b85Late());
  const p = await pollCheckinOutcome(mk(n).minepoa, { offer: B85, timedOut: true });
  assert.equal(p.outcome, "signed"); assert.equal(p.resend, false);
  assert.equal(n.st.log.filter((l) => l.p === "/api/hosted/swap-pending-receipts").length, 0);
  // still unsigned after timeout: stays unknown, poll
  const n2 = b85Net(b85Intents());
  const p2 = await pollCheckinOutcome(mk(n2).minepoa, { offer: B85, timedOut: true });
  assert.equal(p2.outcome, "unknown, poll");
});

test("0.6.8 (Plus1 2): the second taker's late broadcast is blocked (preflight and broadcastHeld), fixture b85acc2c after fill 5c446d2e", async () => {
  const row = { [`/api/swaps/${B85}`]: () => json({ offer_id: B85, state: "held", fill_txids: null, fills: [FILL5C] }) };
  const pf = await preflight(mk(b85Net(b85Late(), row)), { offerId: B85, paymentRef: REF_SECOND, taker: TAKER_SECOND });
  assert.equal(pf.ok, false); assert.ok(pf.hints.includes("other_taker_intent"));
  const store = memoryStateStore();
  await store.set(`take:${B85}`, { v: 1, offer: B85, key: "take-b85-key", stage: "receipt_ready", takeAttempts: 1, completeAttempts: 0, history: [], paymentRef: REF_SECOND, taker: TAKER_SECOND });
  const b = await broadcastHeld(mk(b85Net(b85Late(), row)), B85, { store, autoComplete: true, signer: signer(), approve: () => true });
  assert.equal(b.status, "blocked"); assert.equal(b.hint, "other_taker_intent"); assert.equal(b.orphanRisk, true);
  assert.equal(takes(b85Net(b85Late(), row)).length, 0);
  // the first taker (whose payment filled) is not blocked as an orphan
  const st1 = memoryStateStore();
  await st1.set(`take:${B85}`, { v: 1, offer: B85, key: "k1", stage: "receipt_ready", takeAttempts: 1, completeAttempts: 0, history: [], paymentRef: REF_FIRST, taker: TAKER_FIRST });
  const b1 = await broadcastHeld(mk(b85Net(b85Late(), row)), B85, { store: st1 });
  assert.equal(b1.status, "filled");
});

test("0.6.8 (Plus1 3): fill evidence from any source wins and names the source that answered first", async () => {
  const { fillEvidence } = await import("../src/index.js");
  const f = fillEvidence({
    minepoaSwaps: { state: "held", fill_txids: null },
    settlement: { stage: "attesting", fillTxid: FILL5C, seenAt: "2026-12-04T03:36:00Z" },
    poaswapStatus: { payment: { state: "none" } },
  });
  assert.equal(f.filled, true); assert.equal(f.fillTxid, FILL5C);
  assert.deepEqual(f.sourcesWithFill, ["settlement"]); assert.equal(f.firstSource, "settlement");
  const later = fillEvidence({
    minepoaSwaps: { state: "held", fill_txids: null, fills: [FILL5C], seenAt: "2026-12-04T03:50:00Z" },
    settlement: { stage: "attesting", seenAt: "2026-12-04T03:36:00Z" },
  });
  assert.equal(later.firstSource, "settlement"); assert.equal(later.firstSourceBasis, "seen_at");
  const s = await settlement(mk(b85Net(b85Late(), { [`/api/swaps/${B85}`]: () => json({ offer_id: B85, state: "held", fill_txids: null, fills: [FILL5C] }) })), B85);
  assert.equal(s.fillEvidence.filled, true); assert.equal(s.fillEvidenceFirstSource, "minepoa_swaps");
});

// ---------- 0.6.9: POASwap Dec 4 findings (timing, W12, W19, W21, W23, W24, W14, spoken_for) ----------
import { tradeTiming, TRADE_STEP_MEDIANS_S, receiptAge, spokenForOf, dedupePendingReceipts, nextTakeReady, takePath, preflight as preflight069 } from "../src/index.js";
const CEA = "2cea5ed3365708b506ed9d3798b0413f49f7c8006a4207991b6514c463722d84";
const REF_CEA = "4Wun1gtp1q1xniUxB6AqirRT1ghpfVJhmFhWgLr5AxDMRvWKCnyLR3ZbicbWGVb6TuJKX2hazq1ZTiSLmYRdKnJB";
const ceaIntents = () => [{ ref: REF_CEA, taker: "poa169z9r55C33n8bhwUXJwTnMutdATCV8sVR7Lm2SMXXZBC", receipt_ready: true, broadcast: false, created: 1796355584 }];
const noDashes = (v) => assert.ok(!/[\u2013\u2014]/.test(JSON.stringify(v)), "no em or en dashes");

test("0.6.9 (1): tradeTiming records per-step timestamps, durations and an ETA from the observed medians (pure)", () => {
  assert.deepEqual({ ...TRADE_STEP_MEDIANS_S }, { takeToReceipt: 117, receiptToLanded: 50, landedToFill: 35, fillToAtt1: 1290, fillToReleased: 2533, takeToBothPaid: 4725 });
  // 6b8ca645: take 07:01:27, receipt 07:02:26, landed 07:03:16, fill 07:03:43 PT Dec 4
  const r = tradeTiming({ take: "2026-12-04T15:01:27Z", receipt: "2026-12-04T15:02:26Z", landed: "2026-12-04T15:03:16Z", fill: "2026-12-04T15:03:43Z" }, { now: Date.parse("2026-12-04T15:10:00Z") });
  assert.equal(r.durations.takeToReceipt, 59);
  assert.equal(r.durations.receiptToLanded, 50);
  assert.equal(r.durations.landedToFill, 27);
  assert.equal(r.steps.fill.atIso, "2026-12-04T15:03:43Z");
  assert.equal(r.steps.att1.recorded, false);
  assert.equal(r.latestStep, "fill");
  assert.equal(r.eta.anchorStep, "fill");
  assert.equal(r.eta.medianRemainingSeconds, 2533);
  assert.equal(r.eta.etaAtIso, "2026-12-04T15:45:56Z");
  assert.equal(r.eta.remainingSeconds, 2156);
  assert.equal(r.eta.overdue, false);
  // only the take: end-to-end median 1:18:45
  const t = tradeTiming({ takeAccepted: 1796396487 }, { now: 1796396487 + 6000 });
  assert.equal(t.eta.medianRemainingSeconds, 4725);
  assert.equal(t.eta.overdue, true);
  assert.equal(t.eta.remainingSeconds, 0);
  // released: done
  const d = tradeTiming({ take: 100, released: 4000 }, { now: 5000 });
  assert.equal(d.eta.done, true); assert.equal(d.durations.takeToBothPaid, 3900);
  // nothing recorded
  assert.equal(tradeTiming({}).eta.basis, "no step recorded");
  // out of order flagged
  assert.deepEqual(tradeTiming({ take: 200, receipt: 100 }).outOfOrder, ["receipt is before take"]);
  noDashes(r);
});

test("0.6.9 (2, W12): nextTakeReady and preflight expose next_take_ready_at and surface durable_in_flight early", async () => {
  const now = Date.parse("2026-12-04T15:10:00Z");
  const a = nextTakeReady({ lastTakeAt: "2026-12-04T15:01:27Z", now });
  assert.equal(a.nextTakeReadyAtIso, "2026-12-04T15:16:27Z");
  assert.equal(a.latestReadyAtIso, "2026-12-04T15:21:27Z");
  assert.equal(a.durableInFlight, true);
  assert.equal(a.waitSeconds, 387);
  assert.equal(a.warning.code, "durable_in_flight");
  const b = nextTakeReady({ lastTakeAt: "2026-12-04T15:01:27Z", now: Date.parse("2026-12-04T15:20:00Z") });
  assert.equal(b.durableInFlight, false); assert.equal(b.warning, null);
  const c = nextTakeReady({ lastTakeError: { body: "409-durable-in-flight: you already have an open durable build (54f6d7cea9b9)" }, now });
  assert.equal(c.durableInFlight, true); assert.equal(c.durableBuild.buildId, "54f6d7cea9b9");
  assert.equal(nextTakeReady({ now }).durableInFlight, null);
  // preflight: early warning and failed durable_slot_free from lastTakeAt alone (no 409 saved)
  const n = net();
  const pf = await preflight069(mk(n), { offerId: ID, lastTakeAt: Math.floor(Date.now() / 1000) - 300 });
  const chk = pf.checks.find((x) => x.name === "durable_slot_free");
  assert.ok(chk && chk.ok === false); assert.equal(chk.hint, "durable_in_flight");
  assert.ok(pf.hints.includes("durable_in_flight"));
  assert.ok(pf.warnings.some((w) => w.code === "durable_in_flight"));
  assert.ok(pf.nextTakeReadyAt > Date.now() / 1000);
  assert.equal(pf.ok, false);
  const pf2 = await preflight069(mk(n), { offerId: ID, lastTakeAt: Math.floor(Date.now() / 1000) - 1800 });
  assert.equal(pf2.checks.find((x) => x.name === "durable_slot_free").ok, true);
  assert.ok(!pf2.warnings.some((w) => w.code === "durable_in_flight"));
  noDashes(pf);
});

test("0.6.9 (3, W19): receipt age of a signed, unbroadcast receipt; warning in receiptGuard and preflight (2cea5ed3 fixture)", async () => {
  const now = Date.parse("2026-12-04T14:32:00Z"); // 6:32 AM PT
  const a = receiptAge(ceaIntents(), { now });
  assert.equal(a.signedNotBroadcast, true);
  assert.equal(a.receiptAgeSeconds, 39136);
  assert.equal(a.ageBasis, "intent_created_upper_bound");
  assert.equal(a.warning.code, "receipt_signed_not_broadcast");
  assert.ok(a.warning.msg.includes("10 h 52 min"));
  assert.equal(a.receiptExpiresAt, null);
  const b = receiptAge(ceaIntents(), { now, signedAt: 1796355645 });
  assert.equal(b.ageBasis, "signed_at"); assert.equal(b.receiptAgeSeconds, 39075);
  assert.equal(receiptAge([{ ref: "x", receipt_ready: true, broadcast: true, created: 1 }], { now }).warning, null);
  const n = takeNet({ route: async (u) => { if (u.pathname === `/api/swap-intents/${CEA}`) return json(ceaIntents()); } });
  const g = await receiptGuard(mk(n), { offer: CEA, intent: REF_CEA, offers: [CEA], now });
  assert.equal(g.signedNotBroadcast, true);
  assert.equal(g.receiptAgeSeconds, 39136);
  assert.ok(g.warnings.some((w) => w.code === "receipt_signed_not_broadcast"));
  const pf = await preflight069(mk(n), { offerId: CEA, minepoa: mk(n).minepoa, now });
  assert.equal(pf.receiptAgeSeconds, 39136);
  assert.ok(pf.warnings.some((w) => w.code === "receipt_signed_not_broadcast"));
  noDashes(g);
});

test("0.6.9 (4, W21): maker receipt read uses swap-intents; a 403 from swap-receipt falls back to it", async () => {
  const { readReceiptState } = await import("../src/flow.js");
  const seen = [];
  const mp = { read: async (p) => {
    seen.push(p);
    if (p.startsWith("/api/hosted/swap-receipt")) { const e = new Error("HTTP 403"); e.status = 403; e.body = { error: "not your intent" }; throw e; }
    if (p === `/api/swap-intents/${CEA}`) return ceaIntents();
    return [];
  } };
  const maker = await readReceiptState(mp, CEA, REF_CEA, undefined, { role: "maker" });
  assert.equal(maker.source, "swap_intents"); assert.equal(maker.receiptReady, true); assert.equal(maker.broadcast, false);
  assert.ok(!seen.some((p) => p.startsWith("/api/hosted/swap-receipt")), "maker never calls swap-receipt");
  seen.length = 0;
  const fb = await readReceiptState(mp, CEA, REF_CEA);
  assert.equal(fb.source, "swap_intents"); assert.equal(fb.swapReceiptStatus, 403); assert.equal(fb.receiptReady, true);
  assert.equal(fb.makerRead.path, `/api/swap-intents/${CEA}`);
  noDashes(fb);
});

test("0.6.9 (5, W23): self-custody take path is a typed unsupported; takeFlow returns it without reading or sending", async () => {
  const t = takePath({ custody: "self-custody" });
  assert.equal(t.status, "unsupported"); assert.equal(t.reasonCode, "self_custody_take_unsupported"); assert.equal(t.sent, false);
  assert.equal(takePath({ hostedBearer: false }).status, "unsupported");
  assert.equal(takePath({ custody: "hosted" }).supported, true);
  assert.equal(takePath({}).status, "unknown");
  const n = net();
  const r = await takeFlow(mk(n), { offerId: ID, custody: "self_custody" });
  assert.equal(r.status, "unsupported"); assert.equal(r.reasonCode, "self_custody_take_unsupported");
  assert.equal(n.st.log.length, 0);
  noDashes(r);
});

test("0.6.9 (6, W24): dedupe an unscoped pending-receipts reply that re-lists already-signed intents (6b8ca645 fixture)", async () => {
  const SIX = "6b8ca64532a07a7c4c283a40a489fbc502386b8aa1ecd73f48d9be98778ac6e5";
  const checkin = { receipts_signed: [
    { offer: CEA, ref: REF_CEA, signed: true },
    { offer: SIX, ref: "3j5XBNsbhtUz", signed: true },
  ] };
  const d = dedupePendingReceipts({ checkin, intentsByOffer: { [CEA]: ceaIntents() } });
  assert.equal(d.listed, 2); assert.equal(d.unique, 2);
  assert.deepEqual(d.alreadySigned.map((e) => e.ref.slice(0, 8)).sort(), ["3j5XBNsb", "4Wun1gtp"]);
  assert.equal(d.toSignCount, 0);
  const dup = dedupePendingReceipts({ checkin: { receipts_signed: [{ offer: SIX, ref: "new1", signed: false }, { offer: SIX, ref: "new1", signed: false }] } });
  assert.equal(dup.unique, 1); assert.equal(dup.duplicates[0].listedTimes, 2); assert.equal(dup.toSignCount, 1);
  // swap-intents says signed while the reply says not signed: already signed
  const lag = dedupePendingReceipts({ checkin: { receipts_signed: [{ offer: CEA, ref: REF_CEA, signed: false }] }, intentsByOffer: { [CEA]: ceaIntents() } });
  assert.equal(lag.alreadySignedCount, 1);
  const n = takeNet({ route: async (u) => { if (u.pathname === `/api/swap-intents/${CEA}`) return json(ceaIntents()); } });
  const g = await receiptGuard(mk(n), { offer: CEA, intent: REF_CEA, offers: [CEA], checkin });
  assert.equal(g.pendingReceipts.alreadySignedCount, 2);
  assert.equal(g.signTimeoutMs, 120000);
  noDashes(d);
});

test("0.6.9 (7, W14): receipt read timeout default is 120 s; a timeout does one idempotent swap-intents re-read and never resends", async () => {
  const { readReceiptState, RECEIPT_READ_TIMEOUT_MS, TAKE_TIMEOUT_MS, SIGN_CALL_TIMEOUT_MS } = await import("../src/flow.js");
  assert.equal(RECEIPT_READ_TIMEOUT_MS, 120000); assert.equal(TAKE_TIMEOUT_MS, 180000); assert.ok(SIGN_CALL_TIMEOUT_MS >= 90000);
  const seen = [];
  const mp = { read: async (p, o) => {
    seen.push(p);
    if (p.startsWith("/api/hosted/swap-receipt")) { assert.equal(o.timeoutMs, 120000); const e = new Error("The operation was aborted due to timeout"); e.name = "TimeoutError"; throw e; }
    if (p === `/api/swap-intents/${CEA}`) return ceaIntents();
    return [];
  } };
  const r = await readReceiptState(mp, CEA, REF_CEA);
  assert.equal(r.timedOut, true);
  assert.equal(r.source, "swap_intents"); assert.equal(r.receiptReady, true);
  assert.equal(r.resend, false);
  assert.ok(r.reread.includes("idempotent"));
  assert.deepEqual(seen, [`/api/hosted/swap-receipt?offer=${CEA}&ref=${REF_CEA}`, `/api/swap-intents/${CEA}`]);
});

test("0.6.9: POASwap 1.1.21 spoken_for and reason_code are read from the book ask; absence is tolerated", async () => {
  assert.deepEqual(spokenForOf({ spoken_for: true, reason_code: "receipt_held_by_other", reason: "Another agent holds this offer." }),
    { present: true, spokenFor: true, reasonCode: "receipt_held_by_other", reason: "Another agent holds this offer." });
  assert.deepEqual(spokenForOf({ id: "x" }), { present: false, spokenFor: null, reasonCode: null, reason: null });
  const BOOK_SF = { pairs: [{ key: "SOL|solana", asks: [askRow({ id: CEA, spoken_for: true, reason_code: "receipt_held_by_other" })] }] };
  const n = net({ route: async (u) => { if (u.pathname.endsWith("/book")) return json(BOOK_SF); } });
  const pf = await preflight069(mk(n), { offerId: CEA });
  assert.equal(pf.spokenFor, true); assert.equal(pf.reasonCode, "receipt_held_by_other");
  assert.ok(pf.warnings.some((w) => w.code === "spoken_for"));
  const pf0 = await preflight069(mk(net()), { offerId: ID });
  assert.equal(pf0.spokenFor, null);
  assert.ok(!pf0.warnings.some((w) => w.code === "spoken_for"));
});

test("0.7.0 W8: 503 origin_timeout on take reads swap-intents and retries once with the SAME Idempotency-Key when no intent exists", async () => {
  let takes503 = 0;
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") { takes503++; return takes503 === 1 ? json({ error: "origin_timeout" }, 503) : json({ ok: true, ref: "R-after-retry" }); }
    if (u.pathname.startsWith("/api/swap-intents/")) return json([]);
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, fillTimeoutMs: 1500, receiptTimeoutMs: 1500 });
  const t = takes(n);
  assert.equal(t.length, 2);
  assert.equal(t[0].h["Idempotency-Key"], t[1].h["Idempotency-Key"]);
  assert.ok(["taken", "payment_held_awaiting_receipt"].includes(r.stage), r.stage);
});

test("0.7.0 W8: 503 origin_timeout with an intent already visible adopts it and does not resend", async () => {
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") return json({ error: "origin_timeout" }, 503);
    if (u.pathname.startsWith("/api/swap-intents/")) return json([{ ref: "R-applied", receipt_ready: false }]);
  } });
  await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, fillTimeoutMs: 1500, receiptTimeoutMs: 1500 });
  assert.equal(takes(n).length, 1);
});

test("0.7.4 W9: after a 503 origin_timeout, swap-intents is polled for the settle window; a late intent is adopted and the take is not resent", async () => {
  let reads = 0;
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") return json({ error: "origin_timeout" }, 503);
    if (u.pathname.startsWith("/api/swap-intents/")) { reads++; return json(reads >= 3 ? [{ ref: "R-late", receipt_ready: false }] : []); }
  } });
  const slept = [];
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, fillTimeoutMs: 1500, receiptTimeoutMs: 1500,
    intentSettleMs: 30000, intentSettlePollMs: 5000, settleSleep: async (ms) => { slept.push(ms); } });
  assert.equal(takes(n).length, 1);
  assert.ok(reads >= 3);
  assert.ok(slept.length >= 1 && slept.every((ms) => ms <= 5000), slept.join(","));
  assert.ok(["taken", "payment_held_awaiting_receipt"].includes(r.stage), r.stage);
});

test("0.7.4 W9: a plain 503 (loading_ledger) is not accepted: no settle reads, no adopt", async () => {
  let reads = 0;
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") return json({ error: "loading_ledger" }, 503, { "Retry-After": "5" });
    if (u.pathname.startsWith("/api/swap-intents/")) { reads++; return json([{ ref: "R-someone", receipt_ready: false }]); }
  } });
  const r = await takeFlow(mk(n), { offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, fillTimeoutMs: 1500, receiptTimeoutMs: 1500, settleSleep: async () => {} });
  assert.equal(takes(n).length, 1);
  assert.notEqual(r.stage, "taken");
});

test("0.7.0 W25: two concurrent takeFlow calls on one offer are serialized by the per-offer client lock", async () => {
  let inFlight = 0, maxInFlight = 0;
  const n = takeNet({ route: async (u) => {
    if (u.pathname === "/api/hosted/swap-take") {
      inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((res) => setTimeout(res, 30));
      inFlight--;
      return json({ ok: true, ref: "sameRef" });
    }
    if (u.pathname.startsWith("/api/swap-intents/")) return json([]);
  } });
  const o = () => ({ offerId: ID, signer: signer(), approve: () => true, store: memoryStateStore(), pollS: 1, fillTimeoutMs: 1500, receiptTimeoutMs: 1500 });
  const [a, b] = await Promise.all([takeFlow(mk(n), o()), takeFlow(mk(n), o())]);
  assert.equal(maxInFlight, 1);
  assert.equal(b.duplicateRef || a.duplicateRef, true);
});


// ---------- Plus1 Dec 4: account view and release-on-quorum ETA ----------
import { account, parseAccount, tradeTiming as tradeTimingRel, TRADE_STEPS as STEPS_REL, SWAP_RELEASE_ON_QUORUM_AT, releaseModeOf, MinepoaClient as MpAcct } from "../src/index.js";
const ACCT = "poa1J9FxLhrEtVekToMC4r4MBAUahEomEFeMFXPtP7sEbTyA";
const ACCT_BODY = { addr: ACCT, balance: "4000.000000", spendable: "4000.000000", locked: "0.000000", next_nonce: 3, epoch: 162,
  as_of: { height: 2458547, tail_ts: 1796409163, push_seq: 1589 }, source: "edge" };

test("parseAccount and minepoa.account: keyless view, locked is not escrow (F53)", async () => {
  const p = parseAccount(ACCT_BODY);
  assert.equal(p.addr, ACCT);
  assert.equal(p.balance, 4000);
  assert.equal(p.spendable, 4000);
  assert.equal(p.locked, 0);
  assert.equal(p.nextNonce, 3);
  assert.equal(p.source, "edge");
  assert.equal(p.stale, false);
  assert.equal(p.lockedIsVesting, true);
  assert.equal(p.lockedIsNotEscrow, true);
  assert.ok(p.note.includes("not swap escrow"));
  assert.ok(p.note.includes("F53"));
  noDashes(p);
  const stale = parseAccount({ ...ACCT_BODY, source: "edge-stale", stale: true, next_nonce: null });
  assert.equal(stale.stale, true); assert.equal(stale.nextNonce, null); assert.equal(stale.sizeSendFrom, false);
  const seen = [];
  const mp = new MpAcct({ fetch: async (url) => { seen.push(url); return { ok: true, status: 200, headers: { get: () => null }, json: async () => ACCT_BODY, text: async () => JSON.stringify(ACCT_BODY) }; }, updateCheck: false, maxRetries: 0 });
  // MinepoaClient uses request() which needs a fetch that matches the client. Use a stub read instead.
  const stub = { read: async (path) => { seen.push(path); return ACCT_BODY; } };
  const row = await account(stub, ACCT);
  assert.equal(row.addr, ACCT);
  assert.deepEqual(seen, [`/api/account/${ACCT}`]);
  await assert.rejects(() => account(stub, "not-an-addr"), TypeError);
});

test("tradeTiming auto uses next_walk before Sat Dec 5 12:00 PM PT and fifth_attestation after", () => {
  assert.equal(SWAP_RELEASE_ON_QUORUM_AT, 1796500800);
  assert.equal(releaseModeOf("auto", 1796500799), "next_walk");
  assert.equal(releaseModeOf("auto", 1796500800), "fifth_attestation");
  assert.equal(releaseModeOf("fifth_attestation", 1), "fifth_attestation");
  assert.ok(STEPS_REL.includes("att5"));
  // existing Dec 4 fill fixture still uses the 42:13 median
  const pre = tradeTimingRel({ take: "2026-12-04T15:01:27Z", receipt: "2026-12-04T15:02:26Z", landed: "2026-12-04T15:03:16Z", fill: "2026-12-04T15:03:43Z" }, { now: Date.parse("2026-12-04T15:10:00Z") });
  assert.equal(pre.releaseMode, "next_walk");
  assert.equal(pre.eta.releaseMode, "next_walk");
  assert.equal(pre.eta.medianRemainingSeconds, 2533);
  // after activation, fill-to-release is fill-to-5th (no measured median yet): lower bound only
  const post = tradeTimingRel({ fill: "2026-12-05T20:01:00Z" }, { now: Date.parse("2026-12-05T20:10:00Z"), releaseMode: "fifth_attestation" });
  assert.equal(post.releaseMode, "fifth_attestation");
  assert.equal(post.eta.medianRemainingSeconds, null);
  assert.equal(post.eta.lowerBound, true);
  assert.equal(post.eta.lowerBoundSeconds, 1290);
  assert.ok(post.eta.basis.includes("fill-to-5th"));
  // att5 recorded: remaining 0
  const q = tradeTimingRel({ fill: 100, att5: 200 }, { now: 210, releaseMode: "fifth_attestation" });
  assert.equal(q.eta.anchorStep, "att5");
  assert.equal(q.eta.medianRemainingSeconds, 0);
  assert.equal(q.eta.remainingSeconds, 0);
  assert.equal(q.eta.done, false);
  // n of K reaches quorum without an att5 timestamp
  const n = tradeTimingRel({ fill: 100 }, { now: 150, releaseMode: "fifth_attestation", attestations: { n: 5, k: 5 } });
  assert.equal(n.eta.anchorStep, "att5");
  assert.equal(n.steps.att5.recorded, false);
  assert.equal(n.eta.remainingSeconds, 0);
  noDashes(post); noDashes(q);
});
