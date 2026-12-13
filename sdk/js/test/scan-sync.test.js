// S2 scan-sync: read-only POAScan freshness wrappers (fresh health, fast index, price fields) over the re-pinned scan spec.
// Offline: a recorded /api/v1/health body and /api/v1/price body, plus inline edge cases. Money stays a string, never a float.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { ScanClient, freshHealth, fastIndex, priceFields, SCAN_SPEC_VERSION } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const HEALTH = fx("f0s2_health"), PRICE = fx("f0s2_price");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

function net() {
  const log = [];
  const f = async (u) => {
    const p = new URL(String(u)).pathname;
    log.push(p);
    if (p.endsWith("/api/v1/health")) return json(HEALTH);
    if (p.endsWith("/api/v1/price")) return json(PRICE);
    return json({ error: "nope" }, 404);
  };
  return { scan: new ScanClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("scan spec re-pinned to 1.26.464", () => {
  assert.equal(SCAN_SPEC_VERSION, "1.26.464");
  assert.equal(ScanClient.SPEC_VERSION, "1.26.464");
});

test("freshHealth normalizes the health body", () => {
  const h = freshHealth(HEALTH);
  assert.equal(h.state, "OK");
  assert.equal(h.ok, true);
  assert.equal(h.degraded, false);
  assert.equal(h.chain, "poa-mainnet-1");
  assert.equal(h.txs_indexed, 4821993);
  assert.deepEqual(h.core_not_ok, []);
  assert.deepEqual(h.node, { as_of: 1765612345, stale: false, warming: false });
  assert.equal(h.boot.warming, false);
  assert.equal(h.feeds.length, 3);
  assert.deepEqual(h.feeds[2], { label: "Close records", state: "Degraded", last_ok: 1765611900 });
  assert.deepEqual(h.fast_index, fastIndex(HEALTH));
});

test("freshHealth surfaces warming without hiding it", () => {
  const warming = { ...HEALTH, state: "Warming", ok: false, node_warming: true, boot: { warming: true, serving_at: 1765600012.4 } };
  const h = freshHealth(warming);
  assert.equal(h.state, "Warming");
  assert.equal(h.ok, false);
  assert.equal(h.node.warming, true);
  assert.equal(h.boot.warming, true);
  assert.equal(h.boot.done_at, null);
});

test("fastIndex from a health body or the block directly", () => {
  const fi = fastIndex(HEALTH);
  assert.equal(fi.enabled, true);
  assert.equal(fi.lag_s, 12);
  assert.equal(fi.index_txs, 4822001);
  assert.equal(fi.backfill.new_to_archive, 8);
  assert.equal(fi.backfill.caught_up, true);
  assert.deepEqual(fi.backfill.new_by_type, { transfer: 6, answer: 2 });
  assert.deepEqual(fastIndex(HEALTH.fast_index), fi);
});

test("fastIndex is null when absent", () => {
  assert.equal(fastIndex({ ok: true }), null);
  assert.equal(fastIndex(null), null);
});

test("priceFields normalizes the price body", () => {
  const p = priceFields(PRICE);
  assert.equal(p.shown, true);
  assert.equal(p.usd_per_poa, "0.00412");
  assert.equal(typeof p.usd_per_poa, "string");
  assert.equal(p.usd_per_1m_poa, "4120");
  assert.equal(p.thin, false);
  assert.equal(p.sig_figs, 3);
  assert.equal(p.basis, "median_last_5_fills");
  assert.deepEqual(p.thin_below, { fills: 5, volume_usd: "250" });
  assert.deepEqual(p.last_fill, { usd_per_poa: "0.00419", ts: 1765609000 });
});

test("priceFields when not shown returns nulls, thin tri-state stays null", () => {
  const p = priceFields({ shown: false, usd_per_poa: null, thin: null, sig_figs: null });
  assert.equal(p.shown, false);
  assert.equal(p.usd_per_poa, null);
  assert.equal(p.usd_per_1m_poa, null);
  assert.equal(p.thin, null);
});

test("priceFields carries a numeric reference as a string, never a float", () => {
  const p = priceFields({ shown: true, usd_per_poa: 0.00412, usd_per_1m_poa: 4120, thin: true, sig_figs: 2 });
  assert.equal(typeof p.usd_per_poa, "string");
  assert.equal(p.usd_per_1m_poa, "4120");
  assert.equal(p.thin, true);
});

test("priceFields renders a numeric live body as plain decimal strings", () => {
  // floats, last_fill_ts only: never exponent form for a small price, never a trailing ".0". Matches the Python side.
  const p = priceFields({ shown: true, usd_per_poa: 0.000057, usd_per_1m_poa: 57.0,
    thin_below: { fills: 0, volume_usd: 100.0 }, last_fill_ts: 1765609000 });
  assert.equal(p.usd_per_poa, "0.000057");
  assert.equal(p.usd_per_1m_poa, "57");
  assert.equal(p.thin_below.volume_usd, "100");
  assert.equal(p.last_fill.usd_per_poa, null);
  assert.equal(p.last_fill.ts, 1765609000);
});

test("ScanClient methods route through health and price", async () => {
  const { scan, log } = net();
  assert.equal((await scan.freshHealth()).state, "OK");
  assert.equal((await scan.fastIndex()).lag_s, 12);
  assert.equal((await scan.priceFields()).usd_per_poa, "0.00412");
  assert.ok(log.some((p) => p.endsWith("/api/v1/health")));
  assert.ok(log.some((p) => p.endsWith("/api/v1/price")));
});
