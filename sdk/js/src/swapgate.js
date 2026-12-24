// WS30 (SDK Swap v2 Round 11, spec jakegallen/poascan#323): the public Swap v2 status gate and the /start/agent.json discovery.
// Pure and read-only: no keys, nothing signed, nothing broadcast, no socket opened by the pure helpers. The one client helper does
// at most one status GET and, only when the status carries no v2 booleans, one health GET. Browser safe: no node: imports.
//
// Why a gate: until POASwap ships v2_write_ok / v2_take_ok (POASwap #56, POAScan WS29 #408) the live status reads status "paused",
// code "v1_off", available false while Swap v2 is live. agent.json says: do not stop on v1_off alone; until the v2 booleans ship, use
// the health fallback (swaps.live or available). So v1 being off is NOT a reason to refuse a v2 trade.

// Only these hosts may appear in a path read from agent.json. A URL to any other host is dropped, never followed.
const POASWAP_ORIGIN = "https://poaswap.io";
const MINEPOA_LINK_HOSTS = Object.freeze(["https://minepoa.com", "https://minepoa.org"]);
// Built-in defaults, used when agent.json is absent or not version 1. The live contract at f2deeb3 (Dec 24).
const START_AGENT_DEFAULTS = Object.freeze({
  version: 1,
  baseUrl: POASWAP_ORIGIN,
  endpoints: Object.freeze({
    book: "/api/v1/book", quote: "/api/v1/quote", hostedTake: "/api/v1/v2/take", selfCustodyTake: "/api/v1/v2/self-custody",
    fee: "/api/wallet/v2/fee", feeCheck: "/api/wallet/v2/fee-check", linkAuto: "https://minepoa.com/api/link-auto",
  }),
  lotMinPoa: 1,
  fee: Object.freeze({ rateBps: 100, currency: "SOL", separateTx: true, memoPrefix: "poaswap-fee:v2:" }),
  statusGate: Object.freeze({ endpoint: "/api/v1/swaps/status", fields: ["v2_write_ok", "v2_take_ok"], fallbackEndpoint: "/api/health", fallbackFields: ["swaps.live", "available"] }),
});

// A real JSON boolean, nothing else. The string "true" is NOT a boolean and is ignored (edge case: status fields present but strings).
const asBool = (v) => (v === true ? true : v === false ? false : null);
// Read a dotted path (e.g. "swaps.live") from a plain object, returning undefined when any hop is missing.
function dotGet(obj, path) {
  let cur = obj;
  for (const k of String(path).split(".")) {
    if (!cur || typeof cur !== "object") return undefined;
    cur = cur[k];
  }
  return cur;
}

/**
 * The pure Swap v2 status gate. Decides whether listing and taking v2 offers are allowed from a status body and, when the status
 * carries no real v2 booleans, a health body. Never opens a socket. Returns { listOk, takeOk, basis, reasons, v2Basis, v2Gate }:
 *   - basis "fields": the status sent real boolean v2_write_ok and v2_take_ok; they decide.
 *   - basis "health_fallback": the booleans were absent (or not real booleans), so swaps.live === true or available === true in the
 *     health body means v2 is live. take_paused.paused === true still refuses taking.
 *   - basis "closed": a real take pause with no list signal, v2_paused, maintenance, or an unreadable status with no usable health.
 * Never stops on code "v1_off", status "paused" with that code, available false, state "unknown" or top-level stale alone when the v2
 * booleans or the health fallback say live. When POAScan sends v2_basis / v2_gate (WS29), they are passed through unchanged.
 */
export function v2StatusGate(status, { health } = {}) {
  const st = status && typeof status === "object" ? status : null;
  const hl = health && typeof health === "object" ? health : null;
  const reasons = [];
  const v2Basis = st && (typeof st.v2_basis === "string" || typeof st.v2_basis === "object") ? st.v2_basis : null;
  const v2Gate = st && typeof st.v2_gate === "object" && st.v2_gate !== null ? st.v2_gate : null;

  // Hard stops that fail closed no matter the source: an explicit v2 pause or node maintenance.
  const v2Paused = st && (asBool(st.v2_paused) === true || st.code === "v2_paused" || st.status === "v2_paused");
  const maintenance = st && (asBool(st.maintenance) === true || st.code === "maintenance" || st.status === "maintenance");
  const takePaused = st && st.take_paused && typeof st.take_paused === "object" && asBool(st.take_paused.paused) === true;

  const done = (listOk, takeOk, basis) => ({ listOk: !!listOk, takeOk: !!(takeOk && listOk), basis, reasons, v2Basis, v2Gate });

  if (v2Paused) { reasons.push("v2_paused: swaps v2 are paused by the operator"); return done(false, false, "closed"); }
  if (maintenance) { reasons.push("maintenance: the node is in maintenance"); return done(false, false, "closed"); }

  // Real boolean v2 fields decide (basis "fields"). A string like "true" is not a boolean and is ignored.
  const writeOk = st ? asBool(st.v2_write_ok) : null;
  const takeOk = st ? asBool(st.v2_take_ok) : null;
  if (writeOk !== null && takeOk !== null) {
    if (takePaused && takeOk) reasons.push("take_paused: the node is refusing swap-take");
    if (!writeOk) reasons.push("v2_write_ok is false: listing refused");
    if (!takeOk) reasons.push("v2_take_ok is false: taking refused");
    return done(writeOk, takeOk && !takePaused, "fields");
  }

  // No usable v2 booleans: the health fallback. swaps.live === true OR available === true means v2 is live.
  const live = hl && (asBool(dotGet(hl, "swaps.live")) === true || asBool(hl.available) === true);
  if (live) {
    if (takePaused) reasons.push("take_paused: the node is refusing swap-take");
    reasons.push("health_fallback: v2 booleans absent, swaps.live or available says live (v1_off is not a stop)");
    return done(true, !takePaused, "health_fallback");
  }
  // Health says not live, or there is no usable health at all: closed, with a reason.
  if (!hl) reasons.push("closed: no v2 booleans in status and no usable health to fall back on");
  else reasons.push("closed: v2 booleans absent and health reports neither swaps.live nor available true");
  return done(false, false, "closed");
}

/**
 * Optional client helper around v2StatusGate. Does at most one status GET (client.swapsStatus) and, only when the status carries no
 * real v2 booleans and is not already a hard stop, one health GET (client.health). Never throws: an unreadable status or health
 * becomes a closed gate with a reason. Returns the same shape as v2StatusGate plus { status, healthRead }.
 */
export async function readV2StatusGate(client, { signal } = {}) {
  const swap = client && typeof client.swapsStatus === "function" ? client : client && client.swap && typeof client.swap.swapsStatus === "function" ? client.swap : null;
  if (!swap) return { ...v2StatusGate(null, {}), status: null, healthRead: false };
  let status = null;
  try { const s = await swap.swapsStatus({ signal }); status = s && typeof s === "object" ? s : null; }
  catch (e) { if (signal?.aborted) throw e; status = null; }
  // Only read health when the status has no real v2 booleans and is not an explicit v2 pause / maintenance.
  const hasFields = status && asBool(status.v2_write_ok) !== null && asBool(status.v2_take_ok) !== null;
  const hardStop = status && (asBool(status.v2_paused) === true || status.code === "v2_paused" || status.status === "v2_paused" || asBool(status.maintenance) === true || status.code === "maintenance" || status.status === "maintenance");
  let health = null, healthRead = false;
  if (!hasFields && !hardStop && typeof swap.health === "function") {
    healthRead = true;
    try { const h = await swap.health({ signal }); health = h && typeof h === "object" ? h : null; }
    catch (e) { if (signal?.aborted) throw e; health = null; }
  }
  return { ...v2StatusGate(status, { health }), status, healthRead };
}

// Keep only a path this SDK is allowed to follow: a relative path, a path on poaswap.io, or a link-auto path on a minepoa host.
// Anything else (a foreign host) is dropped to null, never followed. Every path in agent.json is treated as data, not trusted.
// Accepts the live object form { method, path } (and link_auto's alt) as well as a bare string; always returns the safe path string.
function safePath(v) {
  // Live contract: each endpoint is an object { method, path } (link_auto also carries an alt host). Read the path out of it.
  if (v && typeof v === "object" && !Array.isArray(v)) return safePath(v.path);
  if (typeof v !== "string" || !v.trim()) return null;
  const s = v.trim();
  if (s.startsWith("/")) {
    // Reject a protocol-relative ("//host") or backslash-escaped ("/\\host") path that is really a foreign host, not a local path.
    if (s.length >= 2 && (s[1] === "/" || s[1] === "\\")) return null;
    return s;                                              // a real relative path on the base
  }
  if (s === POASWAP_ORIGIN || s.startsWith(POASWAP_ORIGIN + "/")) return s;
  for (const h of MINEPOA_LINK_HOSTS) if (s === h || s.startsWith(h + "/")) return s;
  return null;                                             // a URL to another host: dropped
}

// The HTTP method an endpoint advertises in the object form { method, path }, upper-cased; null for the bare-string form.
function endpointMethod(v) {
  return v && typeof v === "object" && typeof v.method === "string" ? v.method.toUpperCase() : null;
}

/**
 * Parse a /start/agent.json body. PURE: no network. Validates version === 1; a different version returns { supported: false } and the
 * caller keeps the built-in defaults. Returns { supported, version, baseUrl, endpoints, lotMinPoa, fee, statusGate } with every path
 * kept only if it is relative, on poaswap.io, or a minepoa link-auto host (a foreign-host URL is dropped). Unknown fields are ignored.
 */
export function parseStartAgent(json) {
  const j = json && typeof json === "object" ? json : null;
  if (!j || j.version !== 1) return { supported: false, version: j ? j.version ?? null : null, ...START_AGENT_DEFAULTS, supportedReason: "version is not 1" };
  const base = safePath(j.base_url) || (typeof j.base_url === "string" && j.base_url.trim() === POASWAP_ORIGIN ? POASWAP_ORIGIN : null) || POASWAP_ORIGIN;
  const ep = j.endpoints && typeof j.endpoints === "object" ? j.endpoints : {};
  const endpoints = {
    book: safePath(ep.book) || START_AGENT_DEFAULTS.endpoints.book,
    quote: safePath(ep.quote) || START_AGENT_DEFAULTS.endpoints.quote,
    hostedTake: safePath(ep.hosted_take) || START_AGENT_DEFAULTS.endpoints.hostedTake,
    selfCustodyTake: safePath(ep.self_custody_take) || START_AGENT_DEFAULTS.endpoints.selfCustodyTake,
    fee: safePath(ep.fee) || START_AGENT_DEFAULTS.endpoints.fee,
    feeCheck: safePath(ep.fee_check) || START_AGENT_DEFAULTS.endpoints.feeCheck,
    linkAuto: safePath(ep.link_auto) || START_AGENT_DEFAULTS.endpoints.linkAuto,
    // link_auto's object form also advertises an alt host; keep it only if it is a safe minepoa link-auto host.
    linkAutoAlt: (ep.link_auto && typeof ep.link_auto === "object" ? safePath(ep.link_auto.alt) : null) || null,
  };
  // The advertised HTTP method per endpoint, kept from the object form { method, path } (null when the doc used a bare string).
  const endpointMethods = {
    book: endpointMethod(ep.book), quote: endpointMethod(ep.quote), hostedTake: endpointMethod(ep.hosted_take),
    selfCustodyTake: endpointMethod(ep.self_custody_take), fee: endpointMethod(ep.fee), feeCheck: endpointMethod(ep.fee_check), linkAuto: endpointMethod(ep.link_auto),
  };
  const f = j.fee && typeof j.fee === "object" ? j.fee : {};
  const fee = {
    rateBps: Number.isFinite(f.rate_bps) ? f.rate_bps : START_AGENT_DEFAULTS.fee.rateBps,
    currency: typeof f.currency === "string" ? f.currency : START_AGENT_DEFAULTS.fee.currency,
    separateTx: asBool(f.separate_tx) === null ? START_AGENT_DEFAULTS.fee.separateTx : f.separate_tx,
    memoPrefix: typeof f.memo_prefix === "string" ? f.memo_prefix : START_AGENT_DEFAULTS.fee.memoPrefix,
  };
  const sg = j.status_gate && typeof j.status_gate === "object" ? j.status_gate : {};
  const statusGate = {
    endpoint: safePath(sg.endpoint) || START_AGENT_DEFAULTS.statusGate.endpoint,
    fields: Array.isArray(sg.fields) ? sg.fields.filter((x) => typeof x === "string") : [...START_AGENT_DEFAULTS.statusGate.fields],
    fallbackEndpoint: safePath(sg.fallback_endpoint) || START_AGENT_DEFAULTS.statusGate.fallbackEndpoint,
    fallbackFields: Array.isArray(sg.fallback_fields) ? sg.fallback_fields.filter((x) => typeof x === "string") : [...START_AGENT_DEFAULTS.statusGate.fallbackFields],
  };
  const lotMinPoa = Number.isFinite(j.lot_min_poa) && j.lot_min_poa > 0 ? j.lot_min_poa : START_AGENT_DEFAULTS.lotMinPoa;
  return { supported: true, version: 1, baseUrl: base, endpoints, endpointMethods, lotMinPoa, fee, statusGate };
}

/**
 * Fetch and parse https://poaswap.io/start/agent.json with a caller-supplied fetch. A 404 or non-JSON body returns
 * { supported: false } with the built-in defaults, never a throw. The fetch is only ever called for the agent.json URL on poaswap.io.
 */
export async function readStartAgent(fetchLike, { signal } = {}) {
  const f = typeof fetchLike === "function" ? fetchLike : (typeof fetch === "function" ? fetch : null);
  if (!f) return { supported: false, ...START_AGENT_DEFAULTS, supportedReason: "no fetch available" };
  try {
    const res = await f(`${POASWAP_ORIGIN}/start/agent.json`, { signal });
    if (!res || res.ok === false || (typeof res.status === "number" && res.status >= 400)) return { supported: false, ...START_AGENT_DEFAULTS, supportedReason: `status ${res && res.status}` };
    const body = typeof res.json === "function" ? await res.json() : res;
    return parseStartAgent(body);
  } catch { return { supported: false, ...START_AGENT_DEFAULTS, supportedReason: "fetch or JSON failed" }; }
}

/**
 * The lot minimum in whole POA. Uses lot_min_poa from a parsed agent.json when it is present and positive, else the SDK default of 1
 * (never the retired 100). PURE. Pass the result of parseStartAgent / readStartAgent, or null to get the default.
 */
export function lotMinPoaOf(agent) {
  const v = agent && typeof agent === "object" ? agent.lotMinPoa : null;
  return Number.isFinite(v) && v > 0 ? v : START_AGENT_DEFAULTS.lotMinPoa;
}
