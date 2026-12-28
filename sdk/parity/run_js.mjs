// Parity runner (JavaScript). Evaluates every case in vectors.json against the sdk/js exports and prints
// a JSON object { version, cases: [{ id, fn, out }] } to stdout. Pure and read-only: no network, no keys,
// no money. The Python runner (run_py.py) does the same, and parity.py compares the two after normalizing
// key casing. Usage: node sdk/parity/run_js.mjs
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { poa, stageOf, bookReadState, quotePlan, routedOfferIds, routedOfferGuard, ladderPlan, makerOfferPlan, fxRate, recentTrades, bestQuote, bookCost, bestOffer, bestOffers, rateLabel, quorumViaOf, isIdempotencyKey, isEvmChain, offerStatusVerdict, parseMakerOverview, parseMakerTools, freshHealth, fastIndex, priceFields, bookDeltas, validateSwapAsk, validateSwapTtl, validateSwapOffer, isSwapV2Offer, v2RefSpentGuard, v2PreSignGuard, v2Outcome, deltaStreamEvent, pendingSwaps, v2ErrorOf, checkSwapV2MinWant, checkSwapV2MinGive, checkSwapV2CancelGrace, hostedV2Decision, classifyHostedV2Reply, buildHostedV2SwapTake, readHostedV2SwapTake, paymentLandedMark, v2StatusGate, parseStartAgent, v2FeeUnlock, readV2Fee, readV2Take, v2SwapRowFields, readSwapTx, v2HungTakeRecovery, receiptPayGate, readSwapRefusal, readSelfCustodyIntentReply, sdkUserAgent, spendableFromRow, buildSelfCustodyFill, poaCanonical, v2FillOfferRowReason,
  buildV2PrepareTake, readV2PrepareTake, readV2BundledFee, planV2TakePayment, v2FeeNextStep, checkV2BundledFeeShape, buildSwapsQuote, serializeV2BundledTx,
  validateV2SignedFill, buildV2FillEnvelope, buildV2Take, buildV2SelfCustodyTake, planV2SelfCustodyTake } from "../js/src/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const vectors = JSON.parse(readFileSync(join(HERE, "vectors.json"), "utf8"));
const pkgVersion = JSON.parse(readFileSync(join(HERE, "..", "js", "package.json"), "utf8")).version;
const fixture = (name) => JSON.parse(readFileSync(join(HERE, "fixtures", `${name}.json`), "utf8"));

// quotePlan takes a single camelCase options object; vectors keep kwargs in snake_case so both languages share one file.
const toCamel = (s) => s.replace(/_([a-z0-9])/g, (_, c) => c.toUpperCase());
const camelKeys = (obj) => Object.fromEntries(Object.entries(obj).map(([k, v]) => [toCamel(k), v]));

// parseMakerOverview / parseMakerTools projected to the flat snake_case shape run_py.py emits, so the comparison dodges the
// camelCase vs snake_case edge. Every projected field is a string, integer, boolean or null (no raw float), so the two languages
// serialize the same bytes.
const makerOv = (o) => ({ address: o.address, found: o.found, offers: o.counts.offers, open: o.counts.open,
  filled: o.counts.filled, closed: o.counts.closed, fill_rate: o.fillRate, median_fill_s: o.medianFillS,
  thin: o.thin, basis: o.basis, first_ts: o.firstTs, last_ts: o.lastTs, thin_below: o.thinBelow });
const makerToolsProj = (o) => ({ agent: o.agent, fee_bp: o.feeBp, relist_next: o.relistNext,
  relist_poa: o.relist.map((r) => (r.poa ?? null)), relist_want: o.relist.map((r) => (r.want_amount ?? null)),
  relist_suggested: o.relist.map((r) => (r.suggested_price ?? null)), stats_fill_rate: o.stats.map((s) => (s.fill_rate ?? null)),
  stats_median_px: o.stats.map((s) => (s.median_fill_px ?? null)), composer_pairs: o.composer.map((c) => (c.pair ?? null)) });

const FNS = {
  poa: (c) => poa(...c.args),
  maker_overview: (c) => makerOv(parseMakerOverview(fixture(c.fixture))),
  maker_tools: (c) => makerToolsProj(parseMakerTools(fixture(c.fixture))),
  stage_of: (c) => stageOf(...c.args),
  book_read_state: (c) => bookReadState(...c.args),
  quote_plan: (c) => quotePlan(camelKeys(c.kwargs || {})),
  routed_offer_ids: (c) => routedOfferIds(fixture(c.fixture)),
  routed_offer_guard: (c) => routedOfferGuard(fixture(c.fixture)),
  // ladderPlan carries BigInt micros internally; project to the price and want strings (and reason codes) both languages must
  // agree on. Keys are snake_case in both runners so the normalizer compares them directly. The option names are mapped by hand
  // because the generic camelKeys lowercases the "m" in "per_1m".
  ladder_plan: (c) => {
    const k = c.kwargs || {};
    const p = ladderPlan({ pair: k.pair, poa: k.poa, steps: k.steps, curve: k.curve,
      lowPricePer1M: k.low_price_per_1m, highPricePer1M: k.high_price_per_1m,
      ttlSeconds: k.ttl_seconds, verifiedAddress: k.verified_address, idempotencyKey: k.idempotency_key });
    return { ok: p.ok, price_low: p.priceLow, price_high: p.priceHigh,
      prices: p.rungs.map((r) => r.pricePer1M), wants: p.rungs.map((r) => (r.params ? r.params.want_amount : null)),
      reason_codes: p.reasons.map((r) => r.code) };
  },
  // S11.5 ext item 9: makerOfferPlan({ v2 }). Projected to the v2 fields and the flattened request both runners must agree on
  // (money stays a string). Option names are mapped by hand because camelKeys would mangle per_1m and nowTs.
  maker_plan: (c) => {
    const k = c.kwargs || {};
    const p = makerOfferPlan({ pair: k.pair, poa: k.poa, wantAmount: k.want_amount, pricePer1M: k.price_per_1m,
      ttlSeconds: k.ttl_seconds, verifiedAddress: k.verified_address, idempotencyKey: k.idempotency_key,
      v2: k.v2, custody: k.custody, nowTs: k.now_ts, params: k.params });
    const req = p.request || {};
    const q = req.query || req.body || {};
    return { ok: p.ok, version: p.version ?? null, release: p.release ?? null, custody_mode: p.custodyMode ?? null,
      req_custody: req.custody ?? null, req_path: req.path ?? null, req_amount: q.amount ?? null, req_asset: q.asset ?? null,
      req_chain: q.chain ?? null, req_want: q.want_amount ?? null, req_ttl: q.ttl ?? null, req_expires: q.expires_ts ?? null,
      req_v: q.v ?? null, req_release: q.release ?? null, req_has_idem_slot: "headers" in req,
      min_give_amount: (p.minGive || {}).amount ?? null, min_want_amount: (p.minWant || {}).amount ?? null,
      reason_codes: p.reasons.map((r) => r.code), warning_codes: p.warnings.map((r) => r.code) };
  },
  // S1 (SDK 0.9.0) read-only market normalizers over the pinned POASwap 1.1.25 bodies. Pure: no socket, no key, no money.
  fx_rate: (c) => fxRate(c.fixture ? fixture(c.fixture) : c.args[0]),
  recent_trades: (c) => recentTrades(fixture(c.fixture)),
  best_quote: (c) => bestQuote(fixture(c.fixture)),
  book_cost: (c) => bookCost(fixture(c.fixture), { pair: (c.kwargs && c.kwargs.pair) || undefined }),
  best_offer: (c) => bestOffer(fixture(c.fixture)),
  best_offers: (c) => bestOffers(fixture(c.fixture)),
  fresh_health: (c) => freshHealth(fixture(c.fixture)),
  fast_index: (c) => fastIndex(fixture(c.fixture)),
  price_fields: (c) => priceFields(fixture(c.fixture)),
  book_deltas: (c) => bookDeltas(fixture(c.fixture)),
  delta_stream_event: (c) => deltaStreamEvent(c.args[0]),
  pending_swaps: (c) => pendingSwaps(fixture(c.fixture)),
  rate_label: (c) => rateLabel(...c.args),
  quorum_via_of: (c) => quorumViaOf(...c.args),
  is_idempotency_key: (c) => isIdempotencyKey(...c.args),
  is_evm_chain: (c) => isEvmChain(...c.args),
  offer_status_verdict: (c) => offerStatusVerdict(...c.args),
  // S9 part 1 swap guards. units is projected to a string so BigInt (JS) and int (Python) compare equal.
  swap_ask: (c) => { const k = c.kwargs || {}; const r = validateSwapAsk({ chain: k.chain, asset: k.asset, amount: k.amount, maxAsk: k.max_ask }); return { ok: r.ok, canonical: r.canonical, units: r.units == null ? null : String(r.units), decimals: r.decimals, issue_codes: r.issues.map((i) => i.code) }; },
  swap_ttl: (c) => { const r = validateSwapTtl(c.args[0]); return { ok: r.ok, seconds: r.seconds, issue_codes: r.issues.map((i) => i.code) }; },
  swap_offer: (c) => { const k = c.kwargs || {}; const r = validateSwapOffer({ amount: k.amount, want: k.want, expiresTs: k.expires_ts, ts: k.ts }); return { ok: r.ok, issue_codes: r.issues.map((i) => i.code), ask_ok: r.ask.ok }; },
  is_swap_v2: (c) => isSwapV2Offer(c.args[0]),
  // S11.5 item 5 v2 want minimum and cancel grace.
  swap_v2_min_want: (c) => { const k = c.kwargs || {}; const r = checkSwapV2MinWant({ asset: k.asset, chain: k.chain, want: k.want, minWant: k.min_want }); return { ok: r.ok, issue_codes: r.issues.map((i) => i.code), min_want: r.minWant }; },
  // WS33 item 1: the spendable precedence projected to the fields both runners agree on (numbers compare with tolerance).
  spendable_pick: (c) => { const r = spendableFromRow("poa1" + "1".repeat(30), (c.kwargs || {}).row); return { spendable: r.spendable, poa: r.poa, spendable_source: r.spendableSource, stale: r.stale }; },
  swap_v2_min_give: (c) => { const k = c.kwargs || {}; const r = checkSwapV2MinGive({ give: k.give, minGive: k.min_give, existing: k.existing }); return { ok: r.ok, issue_codes: r.issues.map((i) => i.code), min_give: r.minGive }; },
  swap_v2_cancel_grace: (c) => { const k = c.kwargs || {}; const r = checkSwapV2CancelGrace({ expiresTs: k.expires_ts, settleGraceS: k.settle_grace_s, now: k.now }); return { ok: r.ok, issue_codes: r.issues.map((i) => i.code), cancel_after_ts: r.cancelAfterTs }; },
  v2_error_of: (c) => v2ErrorOf(c.args[0]),
  // S11.5 item 6 R1: the single-use ref pre-sign check. Project to the snake_case fields both languages agree on.
  v2_ref_spent_guard: (c) => { const k = c.kwargs || {}; const r = v2RefSpentGuard({ list: k.list, ref: k.ref }); return { ok: r.ok, code: r.code, spent: r.spent, new_ref: r.newRef, match_count: r.matchCount }; },
  v2_pre_sign_guard: (c) => { const k = c.kwargs || {}; const r = v2PreSignGuard({ list: k.list, taker: k.taker, ref: k.ref }); return { ok: r.ok, code: r.code, spoken_for: r.spokenFor, by_you: r.byYou, active_count: r.activeCount, held_refs: r.heldRefs }; },
  // S11.5 item 3 + extension item 8: the hosted v2 take split and the swap-take builder/reader. Project to the shared snake_case fields.
  hosted_v2_decision: (c) => { const k = c.kwargs || {}; const r = hostedV2Decision({ offer: k.offer, account: k.account }); return { ok: r.ok, route: r.route, path: r.path, reason_code: r.reasonCode, needs_signed_tx: r.needsSignedTx }; },
  classify_hosted_v2_reply: (c) => { const r = classifyHostedV2Reply((c.kwargs || {}).reply); return { idempotent_replay: r.idempotentReplay, code: r.code, stage: r.stage, nothing_paid: r.nothingPaid, dead: r.dead, resign: r.resign }; },
  build_hosted_v2_swap_take: (c) => { const k = c.kwargs || {}; const r = buildHostedV2SwapTake({ offer: k.offer, account: k.account }); return { ok: r.ok, path: r.path, offer: r.body ? r.body.offer : null, auth: r.auth, reason_code: r.reasonCode ?? null }; },
  read_hosted_v2_swap_take: (c) => { const k = c.kwargs || {}; const r = readHostedV2SwapTake(k.reply, { status: k.status }); return { ok: r.ok, version: r.version, stage: r.stage, state: r.state, paid: r.paid, idempotent_replay: r.idempotentReplay, refusal_code: r.refusal ? r.refusal.code : null, refusal_kind: r.refusal ? r.refusal.kind : null, why: r.why, guidance: r.guidance }; },
  // S11.5 extension item 10: dead-fill outcome reader. Project to the stable fields both languages agree on (the free-text reason
  // names the per-language helper, so it is left out of the parity comparison; source is identical across languages).
  v2_outcome: (c) => { const k = c.kwargs || {}; const r = v2Outcome({ offer: k.offer, intent: k.intent, refunds: k.refunds, balances: k.balances, params: k.params, nowTs: k.now_ts }); return { outcome: r.outcome, released: r.released, refunded: r.refunded, settling: r.settling, deadline_ts: r.deadlineTs, source: r.source }; },
  // WS30 (SDK Swap v2 Round 11): the new pure helpers. Projected to the stable fields both runners agree on; free-text reasons are left
  // out of the comparison (they are identical across languages but not load-bearing for parity).
  payment_landed_mark: (c) => paymentLandedMark(...c.args),
  v2_status_gate: (c) => { const k = c.kwargs || {}; const r = v2StatusGate(k.status, { health: k.health }); return { list_ok: r.listOk, take_ok: r.takeOk, basis: r.basis }; },
  parse_start_agent: (c) => { const r = parseStartAgent((c.kwargs || {}).json); return { supported: r.supported, lot_min_poa: r.lotMinPoa, fee_memo: r.fee.memoPrefix, separate_tx: r.fee.separateTx, fee_endpoint: r.endpoints.fee, link_auto: r.endpoints.linkAuto }; },
  // v2FeeUnlock reads camelCase evidence keys in JS; the shared vectors keep them snake_case, so map them here (like maker_plan).
  v2_fee_unlock: (c) => { const e = (c.kwargs || {}).evidence || {}; const tr = e.take_ref ? { readable: e.take_ref.readable, successful: e.take_ref.successful, paidTo: e.take_ref.paid_to, paidAmount: e.take_ref.paid_amount, isFeeTx: e.take_ref.is_fee_tx } : e.take_ref; const r = v2FeeUnlock({ offerState: e.offer_state, paymentLanded: e.payment_landed, intentState: e.intent_state, paymentSent: e.payment_sent, takeRef: tr, want: e.want }); return { unlock: r.unlock, basis: r.basis }; },
  read_v2_fee: (c) => { const k = c.kwargs || {}; const r = readV2Fee(k.reply, { status: k.status }); return { fee_due: r.feeDue, paid: r.paid, recovered: r.recovered, gated: r.gated, warming: r.warming, chain: r.chain, lamports: r.lamports == null ? null : String(r.lamports), vault: r.vault }; },
  read_v2_take: (c) => { const k = c.kwargs || {}; const r = readV2Take(k.reply, { status: k.status }); return { ok: r.ok, state: r.state, paid: r.paid, idempotent_replay: r.idempotentReplay, gated: r.gated, sent: r.sent, self_custody_required: r.selfCustodyRequired, retry_after: r.retryAfter }; },
  v2_swap_row_fields: (c) => { const r = v2SwapRowFields((c.kwargs || {}).row); return { fee_bp_basis: r.feeBpBasis, fee_bp_basis_known: r.feeBpBasisKnown, state_label: r.stateLabel, cancelled: r.cancelled, expired: r.expired }; },
  read_swap_tx: (c) => { const r = readSwapTx((c.kwargs || {}).body); return { kind: r.kind, state: r.state, offer: r.offer, placeholder: r.placeholder, final: r.final }; },
  v2_hung_take_recovery: (c) => { const k = c.kwargs || {}; const r = v2HungTakeRecovery({ intentList: k.intent_list, stored: k.stored, taker: k.taker }); return { adopt: r.adopt, resign: r.resign, by_you: r.byYou, state: r.state }; },
  // WS32 (SDK alignment to minepoa v0.167.0-wal): the pure v1 pay gate, swap refusal table and self-custody intent reply reader. Free-text
  // next/meaning/action strings are left out of the comparison (identical across languages, not load-bearing for parity).
  receipt_pay_gate: (c) => { const k = c.kwargs || {}; const r = receiptPayGate(k.reply, { expiresTs: k.expires_ts, nowTs: k.now_ts, offerVersion: k.offer_version }); return { pay_ok: r.payOk, do_not_pay: r.doNotPay, reason: r.reason, receipt_ready: r.receiptReady, hold_until: r.holdUntil, cutoff_ts: r.cutoffTs, remaining_s: r.remainingS, already_paid_hint: r.alreadyPaidHint }; },
  read_swap_refusal: (c) => { const k = c.kwargs || {}; const r = readSwapRefusal(k.reply, { status: k.status }); return { known: r.known, reason: r.reason, status: r.status }; },
  read_self_custody_intent_reply: (c) => { const k = c.kwargs || {}; const r = readSelfCustodyIntentReply(k.reply, { status: k.status }); return { registered: r.registered, pay_ok: r.payOk, reason: r.reason, do_not_pay: r.doNotPay, status: r.status }; },
  // WS31 item 3b: the poascan-sdk/<version> User-Agent rule (pure, identical across languages for a caller-supplied UA).
  sdk_user_agent: (c) => sdkUserAgent(...c.args),
  // WS33 item 6: buildSelfCustodyFill refuses any v other than 2 with v2_unknown_version, in lockstep with Python. The
  // builder is refused before any network read (minepoa null), so this stays offline; project to { refused, reason }.
  self_custody_fill_guard: async (c) => {
    const k = c.kwargs || {};
    try {
      await buildSelfCustodyFill(null, { from: "poa1" + "1".repeat(30), offer: "a".repeat(64), nonce: 1, cid: "poa-mainnet-1",
        v: k.v, chain: k.chain, ref: k.ref, recvSig: k.recv_sig, raw: k.raw });
      return { refused: false, reason: null };
    } catch (e) {
      return { refused: true, reason: e && e.reason ? e.reason : null };
    }
  },
  // WS34 item 12: canonical number/undefined parity. The number comes straight from vectors.json (JSON.parse), so both
  // runners format the same value; the string result compares directly.
  poa_canonical: (c) => poaCanonical(c.args[0]),
  // WS34 item 11: the pure v2 fill offer-row safety classifier. now is seconds in the vector; JS takes ms, so * 1000.
  v2_fill_offer_row_reason: (c) => { const k = c.kwargs || {}; const r = v2FillOfferRowReason(k.offer_row, { proofChain: k.proof_chain, now: (k.now ?? 0) * 1000 }); return r === undefined ? null : r; },
  // WS35 item 3 + Addendum 2: the bundled-fee and quote helpers, projected to the stable fields both runners agree on.
  r15_prepare_take_build: (c) => { const k = c.kwargs || {}; const b = buildV2PrepareTake(k); return { method: b.method, path: b.path, body: b.body }; },
  r15_prepare_take_read: (c) => { const k = c.kwargs || {}; const r = readV2PrepareTake(k.reply, { status: k.status }); return { ok: r.ok, gated: r.gated, bundled_fee_supported: r.bundledFeeSupported, method: r.method, chain: r.chain, code: r.code }; },
  r15_bundled_fee: (c) => { const d = readV2BundledFee((c.kwargs || {}).reply); return { supported: d.supported, want_to: d.wantTo, want_lamports: d.wantLamports, fee_vault: d.feeVault, fee_lamports: d.feeLamports, memo: d.memo, reason: d.reason }; },
  r15_plan: (c) => { const k = c.kwargs || {}; const p = planV2TakePayment(k.reply, { bundledFee: k.bundled_fee }); return { mode: p.mode, fee_step: p.fee_step, bundled_fee_supported: p.bundled_fee_supported ?? null, reason: p.reason ?? null }; },
  r15_bundled_shape: (c) => { const k = c.kwargs || {}; const v = checkV2BundledFeeShape({ paymentB64: k.payment, want: k.want, feeLeg: k.fee_leg, taker: k.taker, offer: k.offer }); return { ok: v.ok, reason: v.reason, want_lamports: v.want ? v.want.lamports : null, fee_lamports: v.fee ? v.fee.lamports : null }; },
  r15_fee_next_step: (c) => { const k = c.kwargs || {}; return { next: v2FeeNextStep({ plan: k.plan, feeCheck: k.fee_check, paymentLanded: k.payment_landed }).next }; },
  r15_swaps_quote: (c) => { const b = buildSwapsQuote(c.kwargs || {}); return { method: b.method, path: b.path, query: b.query }; },
  // WS37 Round 17 item 7: the unsigned bundled Solana serializer. Project to the base64 bytes and money strings both SDKs must agree on
  // byte for byte. via_plan routes the reply through planV2TakePayment first, so the plan input path is covered too.
  r17_serialize_bundled: (c) => { const k = c.kwargs || {}; const input = k.via_plan ? planV2TakePayment(k.reply, { bundledFee: true, payer: k.payer }) : k.reply; const o = serializeV2BundledTx(input, { recentBlockhash: k.recent_blockhash, payer: k.payer }); return { ok: o.ok, transaction: o.transaction, message: o.message, want_lamports: o.want.lamports, fee_lamports: o.fee.lamports, offer: o.offer, payer: o.payer }; },
  // WS37 Round 17 item 7: planV2TakePayment's explicit payer option sets fee_check.payer; a missing payer surfaces payer_hint.
  r17_plan_payer: (c) => { const k = c.kwargs || {}; const p = planV2TakePayment(k.reply, { bundledFee: true, payer: k.payer }); return { payer: p.fee_check ? p.fee_check.payer : null, has_payer_hint: typeof p.payer_hint === "string" }; },
  // WS39 Round 19 item 1 to 3: the self-custody signed fill. Projected to the stable fields both runners agree on; free-text reasons
  // and guidance are left out of the comparison (identical across languages, not load-bearing for parity). The signing text is the
  // canonical JSON of the unsigned envelope, so a byte-identical signing_text proves JS and Python build the same envelope.
  ws39_validate_signed_fill: (c) => { const r = validateV2SignedFill((c.kwargs || {}).fill); return { ok: r.ok, codes: r.issues.map((i) => i.code) }; },
  ws39_fill_envelope: async (c) => { const k = c.kwargs || {}; const b = await buildV2FillEnvelope(null, { offer: k.offer, from: k.from, proof: k.proof, nonce: k.nonce, cid: k.cid, ts: k.ts }); return { ok: b.ok, submit_path: b.submit ? b.submit.path : null, signing_text: b.signingText ?? null, nonce: b.nonce ?? null, cid: b.cid ?? null }; },
  ws39_self_custody_take: (c) => { const k = c.kwargs || {}; try { const b = buildV2SelfCustodyTake({ fill: k.fill, idempotencyKey: k.idempotency_key, allowUnsignedEnvelope: k.allow_unsigned_envelope }); const f = b.body.fill; return { ok: true, path: b.path, fallback_path: b.fallback.path, body_offer: f && typeof f === "object" ? (f.offer ?? null) : null }; } catch (e) { return { ok: false, path: null, fallback_path: null, body_offer: null }; } },
  ws39_take: (c) => { const k = c.kwargs || {}; try { const b = buildV2Take({ offer: k.offer, signedTx: k.signed_tx, fill: k.fill, payer: k.payer, chain: k.chain, idempotencyKey: k.idempotency_key, allowUnsignedEnvelope: k.allow_unsigned_envelope }); return { ok: true, path: b.path, body_keys: Object.keys(b.body).sort(), has_fill: b.body.fill !== undefined, has_signed_tx: b.body.signed_tx !== undefined }; } catch (e) { return { ok: false, path: null, body_keys: [], has_fill: false, has_signed_tx: false }; } },
  ws39_plan: (c) => { const k = c.kwargs || {}; const p = planV2SelfCustodyTake({ offer: k.offer, fill: k.fill, signedTx: k.signed_tx, payer: k.payer, chain: k.chain, idempotencyKey: k.idempotency_key, maker: k.maker, verifiedPayer: k.verified_payer, nodeTime: k.node_time, route: k.route }); return { ok: p.ok, route: p.route, has_request: p.request !== null, poll_intent: p.pollPaths.intent, poll_offer: p.pollPaths.offer, maker_ok: p.checks.makerDistinct.ok, payer_ok: p.checks.payerVerified.ok, ts_ok: p.checks.tsFresh.ok, fee_next: p.fee.next }; },
};

const out = { version: pkgVersion, cases: [] };
for (const c of vectors.cases) {
  const fn = FNS[c.fn];
  if (!fn) throw new Error(`unknown fn in vectors.json: ${c.fn}`);
  out.cases.push({ id: c.id, fn: c.fn, out: await fn(c) });
}
process.stdout.write(JSON.stringify(out));
