// Parity runner (JavaScript). Evaluates every case in vectors.json against the sdk/js exports and prints
// a JSON object { version, cases: [{ id, fn, out }] } to stdout. Pure and read-only: no network, no keys,
// no money. The Python runner (run_py.py) does the same, and parity.py compares the two after normalizing
// key casing. Usage: node sdk/parity/run_js.mjs
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { poa, stageOf, bookReadState, quotePlan, routedOfferIds, routedOfferGuard, ladderPlan, fxRate, recentTrades, bestQuote, bookCost, bestOffer, bestOffers, rateLabel, quorumViaOf, isIdempotencyKey, isEvmChain, offerStatusVerdict, freshHealth, fastIndex, priceFields } from "../js/src/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const vectors = JSON.parse(readFileSync(join(HERE, "vectors.json"), "utf8"));
const pkgVersion = JSON.parse(readFileSync(join(HERE, "..", "js", "package.json"), "utf8")).version;
const fixture = (name) => JSON.parse(readFileSync(join(HERE, "fixtures", `${name}.json`), "utf8"));

// quotePlan takes a single camelCase options object; vectors keep kwargs in snake_case so both languages share one file.
const toCamel = (s) => s.replace(/_([a-z0-9])/g, (_, c) => c.toUpperCase());
const camelKeys = (obj) => Object.fromEntries(Object.entries(obj).map(([k, v]) => [toCamel(k), v]));

const FNS = {
  poa: (c) => poa(...c.args),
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
  rate_label: (c) => rateLabel(...c.args),
  quorum_via_of: (c) => quorumViaOf(...c.args),
  is_idempotency_key: (c) => isIdempotencyKey(...c.args),
  is_evm_chain: (c) => isEvmChain(...c.args),
  offer_status_verdict: (c) => offerStatusVerdict(...c.args),
};

const out = { version: pkgVersion, cases: [] };
for (const c of vectors.cases) {
  const fn = FNS[c.fn];
  if (!fn) throw new Error(`unknown fn in vectors.json: ${c.fn}`);
  out.cases.push({ id: c.id, fn: c.fn, out: fn(c) });
}
process.stdout.write(JSON.stringify(out));
