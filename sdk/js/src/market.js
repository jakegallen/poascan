// S1 (SDK 0.9.0): read-only POASwap market wrappers over the pinned 1.1.25 spec: fx, recent trades, best quote (quote2),
// book cost and USD price. Each one routes through the hosted SwapClient, so the 1% swap fee is set and applied once by
// POASwap server-side and carried through in the cost and fee fields. Read only and keyless: these never sign, pay, hold a
// key, or take a fee-override parameter. Money stays as the server's Decimal strings and integers; nothing here parses it to
// a float, so no precision is lost.

// The 1% swap fee. POASwap sets and applies it once, server-side; the SDK only mirrors it. It is not configurable from here.
export const SWAP_FEE_BP = 100;
// A caller may not try to strip or zero the fee from the client: the fee is anchored server-side.
const FEE_OVERRIDE_KEYS = ["fee", "fee_bp", "fee_bps", "feeBps", "feeBp", "skip_fee", "skipFee", "no_fee", "noFee"];

/** Reject any client-side fee-bypass or override parameter before the request leaves. Returns the options unchanged when clean. */
export function noFeeOverride(options = {}) {
  const o = options || {};
  for (const k of FEE_OVERRIDE_KEYS) {
    if (Object.prototype.hasOwnProperty.call(o, k)) {
      throw new TypeError(`${k} is not allowed: the 1% swap fee is anchored server-side and cannot be overridden from the SDK`);
    }
  }
  return o;
}

// Keep a money value as the server's string (or stringify a plain integer/bigint), else null. Never returns a float.
const money = (v) => {
  if (v === null || v === undefined) return null;
  if (typeof v === "string") return v;
  if (typeof v === "bigint") return v.toString();
  if (typeof v === "number" && Number.isInteger(v)) return String(v);
  return v === v ? String(v) : null;   // fall back to a string form for any other finite value, never a float type
};
const flag = (v) => v === true;
// A strict boolean passes through; any non-boolean the server sent (string, number, missing) reads as null, not a silent false.
const triFlag = (v) => (v === true || v === false ? v : null);

// S10 item 1: the net POA a quote2 buyer receives after the 1% fee. POASwap sends this under one of three keys across spec
// versions: poa_net (newest), receive_poa, or poa_out. Read the first one present, preferring poa_net then receive_poa when
// more than one is sent and they disagree; a present key with a null value is skipped (not "present"). Kept as a Decimal string
// through money(), never recomputed from poa_gross and the fee, never a float. Returns null when none of the three is present.
const netPoa = (expected) => {
  const e = expected && typeof expected === "object" ? expected : {};
  for (const k of ["poa_net", "receive_poa", "poa_out"]) {
    if (e[k] !== null && e[k] !== undefined) return money(e[k]);
  }
  return null;
};

// Feature detection (SDK rule): a host on an older POASwap that does not know the pick param answers 400 or 404. Return
// { unsupported: true } for those two, the same shape the S5 to S7 helpers use, instead of throwing; rethrow anything else.
function pickUnsupported(e) {
  if (e && (e.status === 400 || e.status === 404)) return { unsupported: true };
  throw e;
}

/** GET /fx normalized. rate is the Decimal SOL/USD string, or null when the server marks it stale (never a guess). */
export function fxRate(fx) {
  const f = fx && typeof fx === "object" ? fx : {};
  const stale = flag(f.stale);
  return { pair: f.pair ?? null, rate: stale ? null : money(f.rate), as_of: f.as_of ?? null, age_s: f.age_s ?? null, stale, source: f.source ?? null };
}

/** GET /trades/recent normalized. poa and px stay Decimal strings; want_lamports stays an integer. Newest first. */
export function recentTrades(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const trades = Array.isArray(d.trades) ? d.trades : [];
  return {
    pair: d.pair ?? null,
    count: d.count ?? trades.length,
    min_fill_poa: money(d.min_fill_poa),
    trades: trades.filter((t) => t && typeof t === "object").map((t) => ({
      id: t.id ?? null, ts: t.ts ?? null, poa: money(t.poa), want_lamports: t.want_lamports ?? null, px: money(t.px), self_fill: flag(t.self_fill),
    })),
  };
}

/** GET /quote2 normalized: best execution over whole offers, with the 1% fee surfaced once. Every money field is a Decimal string. */
export function bestQuote(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const route = d.route && typeof d.route === "object" ? d.route : {};
  const levels = Array.isArray(route.levels) ? route.levels : [];
  const fee = d.fee && typeof d.fee === "object" ? d.fee : {};
  const expected = d.expected && typeof d.expected === "object" ? d.expected : {};
  return {
    quote_id: d.quote_id ?? null,
    side: d.side ?? null,
    amount_poa: money(d.amount_poa),
    expected: { pay: money(expected.pay), pay_atomic: money(expected.pay_atomic), pay_asset: expected.pay_asset ?? null, poa_gross: money(expected.poa_gross), poa_net: netPoa(expected) },
    // The 1% fee POASwap applied to this quote. applied is "once"; the SDK never adds it a second time.
    fee: { bp: fee.bp ?? null, poa: money(fee.poa), applied: fee.applied ?? null, paid_by: fee.paid_by ?? null },
    avg_price_per_1m: money(d.avg_price_per_1m),
    best_ask_per_1m: money(d.best_ask_per_1m),
    covers: flag(route.covers),
    count: route.count ?? levels.length,
    levels: levels.filter((l) => l && typeof l === "object").map((l) => ({
      offer_id: l.offer_id ?? null, poa: money(l.poa), pay: money(l.pay), pay_atomic: money(l.pay_atomic), price_per_1m_poa: money(l.price_per_1m_poa), asset: l.asset ?? null, chain: l.chain ?? null, test: flag(l.test),
    })),
    thin: flag(d.thin),
    expires_ts: d.expires_ts ?? null,
    book_version: d.book_version ?? null,
  };
}

/** GET /book flattened to the per-offer cost of taking the whole ask. cost_lamports, fee_lamports, cost_sol and cost_usd come
 *  straight from POASwap with the 1% fee already applied once; all four are Decimal or integer strings. px, poa and want are the
 *  server's display values, kept as Decimal strings through money() so no precision is lost. Pass pair ("SOL|solana" or "SOL-solana") to filter. */
export function bookCost(book, { pair } = {}) {
  const b = book && typeof book === "object" ? book : {};
  const pairs = Array.isArray(b.pairs) ? b.pairs : [];
  const want = pair == null ? null : String(pair);
  const asks = [];
  for (const p of pairs) {
    if (!p || typeof p !== "object") continue;
    if (want && p.key !== want && `${p.asset}-${p.chain}` !== want) continue;
    for (const a of Array.isArray(p.asks) ? p.asks : []) {
      if (!a || typeof a !== "object") continue;
      asks.push({
        offer_id: a.id ?? null, asset: p.asset ?? null, chain: p.chain ?? null,
        px: money(a.px), poa: money(a.poa), want: money(a.want),
        cost_lamports: money(a.cost_lamports), fee_lamports: money(a.fee_lamports), cost_sol: money(a.cost_sol), cost_usd: money(a.cost_usd),
        takeable: flag(a.takeable), held: flag(a.held), test: flag(a.test),
      });
    }
  }
  return { v: b.v ?? null, synced_at: b.synced_at ?? null, stale: flag(b.stale), fee_bp: SWAP_FEE_BP, asks };
}

// S4 (WS16, WS23): best-offer and best-offers reads over the same hosted /quote2, plus USD-sized quoting. Each walks the book
// from the cheapest ask and returns one whole offer (WS16) or the n cheapest whole offers that each fully cover the amount
// (WS23). The 1% swap fee stays set and applied once by POASwap server-side; the SDK only surfaces it. USD sizing (amount_usd)
// is converted once by POASwap with the WS21 SOL/USD rate and echoed back, never recomputed here. Read only and keyless.

/** The fee block (bp, poa, applied "once", paid_by) normalized; poa stays a Decimal string, never a float. */
function quoteFee(fee) {
  const f = fee && typeof fee === "object" ? fee : {};
  return { bp: f.bp ?? null, poa: money(f.poa), applied: f.applied ?? null, paid_by: f.paid_by ?? null };
}

/** One candidate offer from a pick=best_offer or best_offers reply (the whole-offer level shape plus the pick extras).
 *  Every money field stays a Decimal/integer string; fee_leg is passed through as the server sent it (null when absent). */
function offerCandidate(level) {
  const l = level && typeof level === "object" ? level : {};
  return {
    offer_id: l.offer_id ?? l.id ?? null,
    poa: money(l.poa),
    pay: money(l.pay),
    pay_atomic: money(l.pay_atomic),
    price_per_1m_poa: money(l.price_per_1m_poa),
    asset: l.asset ?? null,
    chain: l.chain ?? null,
    total_lamports: money(l.total_lamports),                              // pick=best_offer
    cost_lamports: money(l.cost_lamports),                                // pick=best_offers
    fully_payable: Object.prototype.hasOwnProperty.call(l, "fully_payable") ? flag(l.fully_payable) : null,   // pick=best_offers
    fee_leg: l.fee_leg ?? null,                                           // passed through while the wallet is live
    test: flag(l.test),
  };
}

/** GET /quote2?pick=best_offer normalized (WS16): the single cheapest whole offer that covers the amount, with the 1% fee
 *  surfaced once. covers is false and offer may be null when no one offer covers it; route_hint then carries the multi-offer
 *  route unchanged. Every money field is a Decimal/integer string. */
export function bestOffer(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  return {
    quote_id: d.quote_id ?? null,
    side: d.side ?? null,
    pick: "best_offer",
    amount_poa: money(d.amount_poa),
    covers: flag(d.covers),
    shortfall_poa: money(d.shortfall_poa),
    offer: d.offer && typeof d.offer === "object" ? offerCandidate(d.offer) : null,
    fee: quoteFee(d.fee),
    avg_price_per_1m: money(d.avg_price_per_1m),
    best_ask_per_1m: money(d.best_ask_per_1m),
    route_hint: d.route_hint ?? null,
    thin: flag(d.thin),
    expires_ts: d.expires_ts ?? null,
    book_version: d.book_version ?? null,
  };
}

/** GET /quote2?pick=best_offers normalized (WS23): the n cheapest whole offers that each fully cover the amount, cheapest
 *  first, each carrying its own cost_lamports and fully_payable, with the 1% fee surfaced once. route_hint carries the
 *  multi-offer route when no single offer covers the whole amount. When the request was sized in USD (amount_usd), conversion
 *  echoes the one WS21 SOL/USD rate POASwap used (usd, sol, rate, as_of); it is null otherwise. Every money field is a Decimal/integer string. */
export function bestOffers(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const offers = Array.isArray(d.offers) ? d.offers : [];
  const q = d.quote && typeof d.quote === "object" ? d.quote : null;
  return {
    quote_id: d.quote_id ?? null,
    side: d.side ?? null,
    pick: "best_offers",
    amount_poa: money(d.amount_poa),
    offers: offers.filter((l) => l && typeof l === "object").map(offerCandidate),
    count: d.count ?? offers.length,
    fee: quoteFee(d.fee),
    avg_price_per_1m: money(d.avg_price_per_1m),
    best_ask_per_1m: money(d.best_ask_per_1m),
    route_hint: d.route_hint ?? null,
    conversion: q ? { usd: money(q.usd), sol: money(q.sol), rate: money(q.rate), as_of: q.as_of ?? null } : null,
    thin: flag(d.thin),
    expires_ts: d.expires_ts ?? null,
    book_version: d.book_version ?? null,
  };
}

// S3 (WS14, POASwap #219): read-only live book and trade deltas. The polling fallback GET /book/deltas?since=<v>[&pair=]
// returns { v, events[], resync } (plus a snapshot when resync), small events instead of a fresh ~263 KB book on every change,
// so an agent keeps a local book in step cheaply. Feature-detected: a host without POASWAP_BOOK_DELTAS answers 404 and the
// client returns { unsupported: true }. Read only and keyless; money stays Decimal strings (px exact, poa 6-decimal) and
// want_lamports an integer, never a float.

/** The event types the polling feed carries in events[]. snapshot, resync and hb ride the SSE stream or the resync snapshot, not events[]. */
export const BOOK_DELTA_TYPES = Object.freeze(["offer_added", "offer_removed", "offer_changed", "trade"]);

// One compact ask row (snapshot asks[]): id, px (asset per 1M POA, exact string), poa (6-decimal string), want_lamports (integer) and exp.
function deltaAsk(a) {
  const o = a && typeof a === "object" ? a : {};
  return { id: o.id ?? null, px: money(o.px), poa: money(o.poa), want_lamports: o.want_lamports ?? null, exp: o.exp ?? null };
}

// One trade row (trade events and snapshot trades[]): the recent-trades shape, money kept as Decimal strings, want_lamports an integer.
function deltaTrade(t) {
  const o = t && typeof t === "object" ? t : {};
  return { id: o.id ?? null, ts: o.ts ?? null, poa: money(o.poa), want_lamports: o.want_lamports ?? null, px: money(o.px), self_fill: flag(o.self_fill) };
}

// One event normalized by its type. A field the server omits (offer_changed carries only what moved) stays absent, never a guess.
function deltaEvent(ev) {
  const e = ev && typeof ev === "object" ? ev : {};
  const type = e.type ?? null;
  const out = { type, v: e.v ?? null, id: e.id ?? null };
  if (type === "offer_removed") { out.reason = e.reason ?? null; return out; }
  if (type === "trade") return { ...out, ...deltaTrade(e), v: e.v ?? null, id: e.id ?? null };
  // offer_added carries the full ask row; offer_changed only the fields that moved (price, size or expiry).
  if ("px" in e) out.px = money(e.px);
  if ("poa" in e) out.poa = money(e.poa);
  if ("want_lamports" in e) out.want_lamports = e.want_lamports ?? null;
  if ("exp" in e) out.exp = e.exp ?? null;
  if ("created" in e) out.created = e.created ?? null;
  return out;
}

// The whole compact book a snapshot or resync carries ({ v, pair, asks[], trades[] }), each row normalized by the S3 shapes
// (money stays a Decimal string, want_lamports an integer). A non-object or missing list reads as empty, never a guess.
function compactBook(snap) {
  const s = snap && typeof snap === "object" ? snap : {};
  return {
    v: s.v ?? null,
    pair: s.pair ?? null,
    asks: (Array.isArray(s.asks) ? s.asks : []).filter((a) => a && typeof a === "object").map(deltaAsk),
    trades: (Array.isArray(s.trades) ? s.trades : []).filter((t) => t && typeof t === "object").map(deltaTrade),
  };
}

/** GET /book/deltas?since=<v>[&pair=] normalized (S3, POASwap #219): the polling fallback for live book and trade deltas.
 *  Returns { v, resync, events[], snapshot }. events[] are offer_added / offer_removed / offer_changed / trade, each money
 *  field a Decimal string and want_lamports an integer; offer_removed carries a reason (expired, cancelled, delisted, taken,
 *  pending). resync is true when the client was too far behind the ring to replay; snapshot then carries the whole compact
 *  book ({ v, pair, asks[], trades[] }) to reload from, else null. Pass the last v you saw as since to get only what changed. */
export function bookDeltas(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const events = Array.isArray(d.events) ? d.events : [];
  const snap = d.snapshot && typeof d.snapshot === "object" ? d.snapshot : null;
  return {
    v: d.v ?? null,
    resync: flag(d.resync),
    events: events.filter((e) => e && typeof e === "object").map(deltaEvent),
    snapshot: snap ? compactBook(snap) : null,
  };
}

/** The live book-deltas SSE route (S10 item 4, POASwap #219). Feature-detected: a host without POASWAP_BOOK_DELTAS answers 404. */
export const BOOK_DELTAS_STREAM_PATH = "/book/deltas/stream";

// Parse the SSE event id POASwap stamps on each book-deltas frame: "v" or "v.<seq>". Returns { v, seq } as integers (null when absent).
function parseDeltaId(id) {
  if (id === undefined || id === null || id === "") return { v: null, seq: null };
  const [a, b] = String(id).split(".");
  const v = /^\d+$/.test(a) ? Number(a) : null;
  const seq = b !== undefined && /^\d+$/.test(b) ? Number(b) : null;
  return { v, seq };
}

/** Normalize one book-deltas SSE frame ({ event, id, data } from the stream reader) into the S3 delta shapes. snapshot and resync
 *  carry the whole compact book under `snapshot`; offer_added / offer_removed / offer_changed / trade carry the normalized event
 *  fields; hb is a heartbeat with no body. `v` and `seq` come from the frame's id (data.v wins for the version when present). */
export function deltaStreamEvent(frame) {
  const f = frame && typeof frame === "object" ? frame : {};
  const name = f.event || "message";
  const data = f.data && typeof f.data === "object" ? f.data : {};
  const { v: idV, seq } = parseDeltaId(f.id);
  if (name === "hb") return { event: "hb", v: idV, seq };
  if (name === "snapshot" || name === "resync") return { event: name, v: data.v ?? idV, seq, snapshot: compactBook(data) };
  if (BOOK_DELTA_TYPES.includes(name)) {
    const norm = deltaEvent({ ...data, type: name });
    return { event: name, seq, ...norm, v: norm.v ?? idV };
  }
  return { event: name, v: idV, seq, data: f.data };
}

// S10 item 5: the batched pending-state read for a set of takes. POST /my/swaps/pending with { takes: [{ offer, ref? }] },
// at most 20, each offer a 64-hex id and each ref (when given) a base58 Solana signature. Read only and keyless: no session,
// no key, nothing in a URL; a key-shaped field anywhere in a take is refused before the request leaves. Feature-detected: a
// host without POASWAP_MY_SWAPS_PENDING answers 404 and the client returns { unsupported: true }.
// The POST route for the batched pending-state read.
export const MY_SWAPS_PENDING_PATH = "/my/swaps/pending";
// The per-call cap: at most 20 takes in one read.
export const MY_SWAPS_PENDING_MAX = 20;
const PENDING_HEX64 = /^[0-9a-f]{64}$/i;
// A base58 Solana tx signature (no 0, O, I or l); 64 bytes encodes to about 86 to 88 chars, kept loose on both ends.
const PENDING_SIG_RE = /^[1-9A-HJ-NP-Za-km-z]{64,100}$/;
// Any field that looks like key material is refused: this route takes no session and no key, so none should ever be here.
const PENDING_SECRET_KEYS = ["privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk", "keypair", "key", "token", "authorization", "password", "session"];

/** Validate and reduce caller takes to the wire shape [{ offer, ref? }]. Throws TypeError on an empty list, more than 20, a bad
 *  offer or ref, or any key-shaped field. Returns a fresh array carrying only offer and ref, in input order. */
export function cleanPendingTakes(takes) {
  if (!Array.isArray(takes)) throw new TypeError("takes must be an array of { offer, ref? }");
  if (takes.length === 0) throw new TypeError("takes must have at least one { offer, ref? }");
  if (takes.length > MY_SWAPS_PENDING_MAX) throw new TypeError(`takes is limited to ${MY_SWAPS_PENDING_MAX} per call, got ${takes.length}`);
  return takes.map((t, i) => {
    const row = t && typeof t === "object" && !Array.isArray(t) ? t : {};
    const leak = PENDING_SECRET_KEYS.filter((k) => Object.prototype.hasOwnProperty.call(row, k));
    if (leak.length) throw new TypeError(`takes[${i}] must not carry key material (${leak.join(", ")}); pass only { offer, ref? }`);
    const offer = typeof row.offer === "string" ? row.offer : typeof row.offer_id === "string" ? row.offer_id : null;
    if (!offer || !PENDING_HEX64.test(offer)) throw new TypeError(`takes[${i}].offer must be a 64-hex offer id`);
    const out = { offer };
    if (row.ref !== undefined && row.ref !== null) {
      if (typeof row.ref !== "string" || !PENDING_SIG_RE.test(row.ref)) throw new TypeError(`takes[${i}].ref must be a base58 Solana signature when given`);
      out.ref = row.ref;
    }
    return out;
  });
}

/** Normalize one /my/swaps/pending row. Money (poa) stays a Decimal string; the three state flags are strict booleans when the
 *  server sent a boolean and null otherwise (a non-boolean is unknown, not false); payment is passed through only when sent. */
function pendingRow(r) {
  const o = r && typeof r === "object" ? r : {};
  const out = {
    offer_id: o.offer_id ?? o.offer ?? null,
    offer_state: o.offer_state ?? o.state ?? null,
    label: o.label ?? null,
    filled: triFlag(o.filled),
    refunded: triFlag(o.refunded),
    pending: triFlag(o.pending),
    poa: money(o.poa),
  };
  if (o.payment !== undefined) out.payment = o.payment;
  return out;
}

/** POST /my/swaps/pending normalized: the per-take pending state in input order under rows[]. The server echoes rows under rows,
 *  swaps or takes (or a bare list); each is normalized, poa kept as a Decimal string. Nothing here signs, pays or holds a key. */
export function pendingSwaps(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const rows = Array.isArray(d) ? d
    : Array.isArray(d.rows) ? d.rows
    : Array.isArray(d.swaps) ? d.swaps
    : Array.isArray(d.takes) ? d.takes
    : [];
  return { rows: rows.map(pendingRow) };
}

/** A host without POASWAP_MY_SWAPS_PENDING answers 404: return { unsupported: true } for that one status, rethrow anything else
 *  (local validation errors throw before the request, so a 400 here is a real bad request and is not swallowed). */
function myPendingUnsupported(e) {
  if (e && e.status === 404) return { unsupported: true };
  throw e;
}

/** Install the read-only market wrappers on a SwapClient class. Each routes through the hosted endpoint so the fee stays server-anchored. */
export function installMarket(Cls) {
  /** Reliable SOL/USD rate (GET /fx), normalized. */
  Cls.prototype.marketFx = function (options = {}) { return this.fx(noFeeOverride(options)).then(fxRate); };
  /** Latest real trades (GET /trades/recent), normalized; money stays Decimal strings. */
  Cls.prototype.marketTrades = function (options = {}) { return this.tradesRecent(noFeeOverride(options)).then(recentTrades); };
  /** Best-execution buy quote (GET /quote2) with the 1% fee surfaced once. */
  Cls.prototype.bestQuote = function (options = {}) { return this.quote2(noFeeOverride(options)).then(bestQuote); };
  /** Per-offer cost of taking (GET /book), the 1% fee already in cost_lamports / cost_sol / cost_usd. */
  Cls.prototype.bookCost = function (options = {}) { const { pair, ...rest } = options || {}; return this.book(noFeeOverride(rest)).then((b) => bookCost(b, { pair })); };
  /** POA in USD from filled swaps only (GET /price). Passed through: usd_per_poa may be null when the window is thin. */
  Cls.prototype.usdPrice = function (options = {}) { return this.price(noFeeOverride(options)); };
  /** S4 WS16: the single cheapest whole offer that covers the amount (GET /quote2?pick=best_offer), 1% fee surfaced once. Returns { unsupported: true } when the host answers 400 or 404 for pick. */
  Cls.prototype.bestOffer = function (options = {}) { return this.quote2({ ...noFeeOverride(options), pick: "best_offer" }).then(bestOffer, pickUnsupported); };
  /** S4 WS23: the n cheapest whole offers that each fully cover the amount (GET /quote2?pick=best_offers); USD sizing (amount_usd) echoed in conversion. Returns { unsupported: true } when the host answers 400 or 404 for pick. */
  Cls.prototype.bestOffers = function (options = {}) { return this.quote2({ ...noFeeOverride(options), pick: "best_offers" }).then(bestOffers, pickUnsupported); };
  /** S3 WS14 (POASwap #219): live book and trade deltas, the polling fallback (GET /book/deltas?since=<v>&pair=), normalized. Pass the last v you saw as since. Returns { unsupported: true } when the host answers 400 or 404 (no POASWAP_BOOK_DELTAS). */
  Cls.prototype.bookDeltas = function (options = {}) {
    const { since, pair, signal, headers, timeoutMs, maxRetries } = noFeeOverride(options || {});
    const query = {};
    if (since !== undefined && since !== null) query.since = since;
    if (pair !== undefined && pair !== null) query.pair = pair;
    return this.request("GET", "/book/deltas", { query, signal, headers, timeoutMs, maxRetries }).then(bookDeltas, pickUnsupported);
  };
  /** S10 item 5: the pending state of up to 20 of your takes in one read (POST /my/swaps/pending with { takes: [{ offer, ref? }] }).
   *  Each offer is a 64-hex id and each ref (when given) a base58 Solana signature; more than 20, a bad shape or a key-shaped field
   *  throw before the request leaves. Read only and keyless: no session, no key, nothing in a URL. Returns { rows } in input order,
   *  poa a Decimal string, or { unsupported: true } when the host answers 404 (no POASWAP_MY_SWAPS_PENDING). */
  Cls.prototype.mySwapsPending = function (takes, options = {}) {
    const clean = cleanPendingTakes(takes);
    const { signal, headers, timeoutMs, maxRetries } = noFeeOverride(options || {});
    return this.request("POST", MY_SWAPS_PENDING_PATH, { body: { takes: clean }, signal, headers, timeoutMs, maxRetries }).then(pendingSwaps, myPendingUnsupported);
  };
}
