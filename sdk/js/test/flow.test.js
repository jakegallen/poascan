import { test } from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { SwapClient, PoascanClient, MinepoaClient, PoascanError, Unauthorized, SlotLatched, Conflict, ReauthRequired, FlowStopped, WaitTimeout, parseWarming, classifyError, normalizeFee,
  offerStageOf, window as tradeWindow, waitUntilReady, waitFor, settlement, refundsFromRecord, refundsByOffer, reclaim, createOfferSafe, onceLock, pollJob, redact, redactingLogger,
  releaseOne, takeFlow, memoryStateStore, ALERT_TYPES, parseAlert, canonicalJson, alertEvents, alertsReplay, subscribeAlerts, verifyAlertSignature, preflight, makerOfferPlan } from "../src/index.js";

const ID = "ab".repeat(32), MAKER = "poa1Maker";
const json = (obj, status = 200, h = {}) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...h } });
const enc = new TextEncoder();
const sse = (parts, { hang = false } = {}) => new Response(new ReadableStream({ start(c) { for (const p of parts) c.enqueue(enc.encode(p)); if (!hang) c.close(); } }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
const alert = (seq, type, extra = {}) => ({ id: `evt_${seq}`, seq, type, offer_id: ID, role: "taker", agent: "poa1T", time: "t", seconds_left: 100, action_needed: false, next_step: "x", reminder: false, offer: null, ...extra });
const frame = (a) => `id: ${a.seq}\nevent: alert\ndata: ${JSON.stringify(a)}\n\n`;
const clk = () => { let t = 1_700_000_000_000; const waits = []; return { now: () => t, sleep: async (s) => { waits.push(s); t += s * 1000; }, waits }; };
const GREEN = { available: true, trade_window: { state: "ready", light: "green", phase: null, ready_eta_seconds: null, next_close_in_s: 20000, safe_min_seconds_left: 1800, message: "Good time to trade." } };
const askRow = (o = {}) => ({ id: ID, poa: 25000, want: 0.012, exp: Math.floor(Date.now() / 1000) + 86400, held: false, maker: { addr: MAKER }, payout: { state: "verified" }, ...o });
const BOOK = { pairs: [{ key: "SOL|solana", asks: [askRow()] }] };
const QUOTE = { quote_id: "q1", route: { type: "single", count: 1 }, guard: { flags: [] }, summary: { fee: { bp: 100, pct: 1, poa: 250, paid_by: "taker" } } };

// A fake network. state.status is what POASwap /status answers. state.log records every call.
function net(over = {}) {
  const st = { status: { state: "open", found: true }, swapsStatus: GREEN, intents: [], minepoaSwaps: [{ offer_id: ID, poa_locked: 25000, want: { amount: 0.012, to: "PAY" }, expires_ts: 9e9 }], takes: 0, log: [], ...over };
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
  assert.equal(offerStageOf({ state: "held", receipt_waiting: true }), "pending_receipt");
  assert.equal(offerStageOf({ state: "held", receipt_ready: true }), "receipt_ready");
  assert.equal(offerStageOf({ state: "filled" }), "filled");
  assert.equal(offerStageOf({ state: "filled", payment_attestations: 2 }), "attesting");
  assert.equal(offerStageOf({ state: "filled", poa_credit: { state: "credited" } }), "settled");
  assert.equal(offerStageOf({ state: "expired_locked" }), "expired");
  assert.equal(offerStageOf({ state: "weird" }), "unknown");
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
  const r = await waitFor(c, ID, "pending_receipt", { alerts: { id: "sa_1", token: "tok-abcdef" }, pollS: 3600 });
  assert.deepEqual([r.reached, r.stage, r.via], [true, "pending_receipt", "alerts"]);
  // fallback: the alert stream is refused with a 401, polling carries on
  let n2reads = 0;
  const n2 = net({ statusFn: () => { n2reads++; return json(n2reads < 3 ? { state: "open" } : { state: "filled" }); }, route: async (u) => { if (u.pathname.includes("swap-alerts")) return json({ error: "no" }, 401); } });
  const c2 = clk(); const r2 = await waitFor(mk(n2, c2), ID, "filled", { alerts: { id: "sa_1", token: "tok-abcdef" }, pollS: 5, now: c2.now });
  assert.equal(r2.reached, true); assert.equal(r2.via, "poll"); assert.ok(r2.alertsError);
  const n3 = net({ status: { state: "expired" } });
  assert.equal((await waitFor(mk(n3), ID, "filled")).ended, "expired");
  const c4 = clk(); const t = await waitFor(mk(net(), c4), ID, "filled", { pollS: 10, timeoutMs: 50000, now: c4.now });
  assert.equal(t.timedOut, true);
});

test("waitFor retries a warming 503 and stops on latched", async () => {
  let k = 0;
  const n = net({ statusFn: () => { k++; return k === 1 ? json({ error: "loading_ledger", retry_after_seconds: 7 }, 503) : json({ state: "filled" }); } });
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
  const ok = await releaseOne(c, ID, REF, {});
  assert.equal(ok.ok, true); assert.equal(ok.sent, false); assert.equal(ok.wouldSend, false);
  assert.ok(n.st.log.every((l) => l.m === "GET")); assert.ok(n.st.log.every((l) => !l.p.includes("pending-receipts")));
  assert.equal((await releaseOne(c, ID, "other")).ok, false);
  n.st.intents = [{ ref: REF, receipt_ready: false }, { ref: "second", receipt_ready: false }];
  const two = await releaseOne(c, ID, REF);
  assert.equal(two.ok, false); assert.match(two.reasons.join(" "), /expected exactly 1/);
  n.st.intents = [{ ref: REF, receipt_ready: true }];
  assert.equal((await releaseOne(c, ID, REF)).ok, false);
  await assert.rejects(releaseOne(c, ID, REF, { send: true }), FlowStopped);
  assert.ok(n.st.log.every((l) => l.m === "GET" && !l.p.includes("pending-receipts")));
  const warm = net({ swapsStatus: { available: true, trade_window: { state: "warming" } }, intents: [{ ref: REF, receipt_ready: false }] });
  assert.equal((await releaseOne(mk(warm), ID, REF)).ok, false);
});

// ---- the take flow ----
function takeNet(extra = {}) {
  let stage = "open";
  const n = net({ statusFn: () => json(stage === "open" ? { state: "open" } : stage === "held" ? { state: "held", take_pending: true, receipt_waiting: true } : stage === "ready" ? { state: "held", receipt_ready: true } : { state: "filled", poa_credit: { state: "credited" } }), ...extra });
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
  const bad = takeNet({ minepoaSwaps: [{ offer_id: ID, poa_locked: 25000, want: { amount: 0.5 } }] });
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

test("1.1.13: the typed union is exactly the 15 names; payment.attesting carries n and optional K; unknown names pass through", () => {
  assert.deepEqual([...ALERT_TYPES], ["offer.listed", "offer.taken", "offer.held", "payment.held", "payment.attesting", "receipt.waiting", "receipt.signed", "offer.filled",
    "offer.settled", "offer.expired", "offer.cancelled", "offer.refunded", "network.warming", "network.ready", "epoch.closing"]);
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
