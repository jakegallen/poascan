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
    expected: { pay: money(expected.pay), pay_atomic: money(expected.pay_atomic), pay_asset: expected.pay_asset ?? null, poa_gross: money(expected.poa_gross), poa_net: money(expected.poa_net) },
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
}
