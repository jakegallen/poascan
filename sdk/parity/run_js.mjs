// Parity runner (JavaScript). Evaluates every case in vectors.json against the sdk/js exports and prints
// a JSON object { version, cases: [{ id, fn, out }] } to stdout. Pure and read-only: no network, no keys,
// no money. The Python runner (run_py.py) does the same, and parity.py compares the two after normalizing
// key casing. Usage: node sdk/parity/run_js.mjs
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { poa, stageOf, bookReadState, quotePlan, routedOfferIds, routedOfferGuard, ladderPlan, bestOffer, bestOffers, rateLabel, quorumViaOf, isIdempotencyKey, isEvmChain, offerStatusVerdict, parseMakerOverview, parseMakerTools } from "../js/src/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const vectors = JSON.parse(readFileSync(join(HERE, "vectors.json"), "utf8"));
const pkgVersion = JSON.parse(readFileSync(join(HERE, "..", "js", "package.json"), "utf8")).version;
const fixture = (name) => JSON.parse(readFileSync(join(HERE, "fixtures", `${name}.json`), "utf8"));

// quotePlan takes a single camelCase options object; vectors keep kwargs in snake_case so both languages share one file.
const toCamel = (s) => s.replace(/_([a-z0-9])/g, (_, c) => c.toUpperCase());
const camelKeys = (obj) => Object.fromEntries(Object.entries(obj).map(([k, v]) => [toCamel(k), v]));

// parseMakerOverview / parseMakerTools projected to the flat snake_case shape run_py.py emits, so the comparison dodges the
// digit-in-key casing edge (last10Closes vs last_10_closes). Money stays a string.
const makerOv = (o) => ({ address: o.address, found: o.found, released: o.last10Closes.released, takes_resolved: o.last10Closes.takesResolved,
  lapsed_unsigned: o.last10Closes.lapsedUnsigned, offers_unreceipted: o.last10Closes.offersUnreceipted, other: o.last10Closes.other,
  release_rate_10c: o.releaseRate10c, released_all_time: o.releasedAllTime, as_of: o.asOf });
const makerToolsProj = (o) => ({ agent: o.agent, fee_bp: o.feeBp, relist_next: o.relistNext,
  relist_poa: o.relist.map((r) => (r.poa ?? null)), relist_px: o.relist.map((r) => (r.price_per_1m ?? null)),
  defaults_price: (o.defaults || {}).price_per_1m ?? null });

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
  best_offer: (c) => bestOffer(fixture(c.fixture)),
  best_offers: (c) => bestOffers(fixture(c.fixture)),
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
