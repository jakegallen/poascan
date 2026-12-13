// S2 (SDK scan-sync): read-only POAScan freshness wrappers over the re-pinned scan spec. Three pure normalizers:
// freshHealth over GET /api/v1/health (service and indexer freshness), fastIndex over the same body's fast_index block
// (fast-index lag and backfill), and priceFields over GET /api/v1/price (the POA USD reference). Read only and keyless:
// these never sign, pay, or hold a key. The price fields are a reference value from filled swaps; each money field is
// carried as the server's value turned into a string, so nothing here parses it to a float and no precision is lost.
// Output keys are snake_case in both languages so the cross-language parity check compares them directly.

const flag = (v) => v === true;
// Tri-state: keep a real boolean, else null. Used where the server distinguishes false from not-known (thin).
const flag3 = (v) => (typeof v === "boolean" ? v : null);
// Keep a plain integer (not a boolean), else null. Never coerces a float or string to int.
const int = (v) => (typeof v === "number" && Number.isInteger(v) ? v : null);
// Shortest round-trip decimal string for a JS number: plain form, never exponent, no trailing ".0". Number.toString()
// is already shortest round-trip but switches to exponent form for small or large magnitudes (1e-7, 1e21); this expands
// that back to plain digits. Mirrors the Python _num_str so the cross-language parity check sees one money string.
function numToDecimalString(v) {
  if (!Number.isFinite(v)) return String(v);
  let s = v.toString();
  const m = /^(-?)(\d+)(?:\.(\d+))?[eE]([+-]?\d+)$/.exec(s);
  if (m) {
    const sign = m[1];
    const digits = m[2] + (m[3] || "");
    const exp = parseInt(m[4], 10);
    const point = m[2].length + exp;
    if (point <= 0) s = sign + "0." + "0".repeat(-point) + digits;
    else if (point >= digits.length) s = sign + digits + "0".repeat(point - digits.length);
    else s = sign + digits.slice(0, point) + "." + digits.slice(point);
  }
  if (s.indexOf(".") >= 0) s = s.replace(/0+$/, "").replace(/\.$/, "");
  return s;
}

// Keep a money value as the server's string, or render a number/bigint as a plain decimal string; else null. Never
// returns a float: the reference price is carried, never recomputed. A number goes through numToDecimalString so a USD
// price never comes out in exponent form or with a trailing ".0".
const money = (v) => {
  if (v === null || v === undefined || typeof v === "boolean") return null;
  if (typeof v === "string") return v;
  if (typeof v === "bigint") return v.toString();
  if (typeof v === "number") return numToDecimalString(v);
  return String(v);
};

// The per-feed freshness rows (label, state, last_ok) as the server sent them. last_ok is a unix second or null.
function feeds(list) {
  const out = [];
  for (const f of Array.isArray(list) ? list : []) {
    if (f && typeof f === "object") out.push({ label: f.label ?? null, state: f.state ?? null, last_ok: int(f.last_ok) });
  }
  return out;
}

/** GET /api/v1/health fast_index block normalized. Accepts the whole health body or the fast_index object itself.
 *  Returns null when the body has no fast_index. lag_s is the indexer's own reported lag; backfill carries catch-up
 *  progress. Read only, no money. */
export function fastIndex(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  let fi = d.fast_index && typeof d.fast_index === "object" ? d.fast_index
    : ("enabled" in d || "lag_s" in d || "backfill" in d) ? d : null;
  if (!fi || typeof fi !== "object") return null;
  const bf = fi.backfill && typeof fi.backfill === "object" ? fi.backfill : {};
  return {
    enabled: flag(fi.enabled),
    chain: fi.chain ?? null,
    lag_s: int(fi.lag_s),
    index_txs: int(fi.index_txs),
    checked_at: int(fi.checked_at),
    backfill: {
      caught_up: flag(bf.caught_up),
      cursor_ts: int(bf.cursor_ts),
      new_to_archive: int(bf.new_to_archive),
      rows_read: int(bf.rows_read),
      new_by_type: bf.new_by_type && typeof bf.new_by_type === "object" ? bf.new_by_type : {},
    },
  };
}

/** GET /api/v1/health normalized to a compact freshness view. state is the headline (OK, Partial, ...); ok and degraded
 *  are booleans; node carries the upstream node's own freshness (as_of, stale, warming); feeds is the per-feed last_ok rows;
 *  fast_index is the nested fast-index view. Faithful passthrough of the server's own freshness, read only and no money. */
export function freshHealth(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const boot = d.boot && typeof d.boot === "object" ? d.boot : {};
  return {
    state: d.state ?? null,
    ok: flag(d.ok),
    degraded: flag(d.degraded),
    chain: d.chain ?? null,
    commit: d.commit ?? null,
    started: d.started ?? null,
    txs_indexed: int(d.txs_indexed),
    core: Array.isArray(d.core) ? d.core.slice() : [],
    core_not_ok: Array.isArray(d.core_not_ok) ? d.core_not_ok.slice() : [],
    core_basis: d.core_basis ?? null,
    node: { as_of: d.node_as_of ?? null, stale: flag(d.node_stale), warming: flag(d.node_warming) },
    boot: { warming: flag(boot.warming), serving_at: boot.serving_at ?? null, done_at: boot.done_at ?? null },
    feeds: feeds(d.feeds),
    fast_index: fastIndex(d),
  };
}

/** GET /api/v1/price normalized. shown is false when no swap filled in the window; usd_per_poa and usd_per_1m_poa are then
 *  null. thin is tri-state (true, false, or null when not reported); sig_figs is the rounding the server applied. basis is
 *  last_fill or median_last_5_fills. Every money field is carried as the server's value as a string, never a float. */
export function priceFields(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const tb = d.thin_below && typeof d.thin_below === "object" ? d.thin_below : {};
  const shown = flag(d.shown);
  return {
    shown,
    usd_per_poa: shown ? money(d.usd_per_poa) : null,
    usd_per_1m_poa: shown ? money(d.usd_per_1m_poa) : null,
    thin: flag3(d.thin),
    sig_figs: int(d.sig_figs),
    basis: d.basis ?? null,
    window_s: int(d.window_s),
    thin_below: { fills: int(tb.fills), volume_usd: money(tb.volume_usd) },
    last_fill: { usd_per_poa: money(d.last_fill_usd_per_poa), ts: int(d.last_fill_ts) },
  };
}

/** Install the read-only scan-sync methods on the ScanClient: freshHealth(), fastIndex() (both over GET /api/v1/health) and
 *  priceFields() (over GET /api/v1/price). Keyless and read only; nothing here signs, pays, or holds a key. */
export function installScanSync(Cls) {
  Cls.prototype.freshHealth = function (options = {}) { return this.health(options).then(freshHealth); };
  Cls.prototype.fastIndex = function (options = {}) { return this.health(options).then(fastIndex); };
  Cls.prototype.priceFields = function (options = {}) { return this.price(options).then(priceFields); };
  return Cls;
}
