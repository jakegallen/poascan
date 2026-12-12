// Parity runner (JavaScript). Evaluates every case in vectors.json against the sdk/js exports and prints
// a JSON object { version, cases: [{ id, fn, out }] } to stdout. Pure and read-only: no network, no keys,
// no money. The Python runner (run_py.py) does the same, and parity.py compares the two after normalizing
// key casing. Usage: node sdk/parity/run_js.mjs
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { poa, stageOf, bookReadState, quotePlan, routedOfferIds, routedOfferGuard, bestOffer, bestOffers, rateLabel, quorumViaOf, isIdempotencyKey, isEvmChain, offerStatusVerdict } from "../js/src/index.js";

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
