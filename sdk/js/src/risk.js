// 0.7.4: risk limits and kill switch, enforced inside the SDK before any new offer, take or payment.
// ON by default with conservative starting caps. Kill switch is armed by default: a kill file, the env var
// POASCAN_KILL_SWITCH=1 (Node), or kill() halts every new offer, take and payment immediately.
// Opt out of the limits with limits: false (the kill switch stays armed unless killSwitch: false).
// Browser safe: no node: imports. File checks use a caller-supplied fileExists(path) (Node: nodeFileExists from "@poascan/sdk/keys-file").
const DEFAULTS = Object.freeze({
  perTradeUsd: 25,          // one offer, take or payment
  dailyUsd: 100,            // rolling 24 h of offers, takes and payments
  maxOpenOffers: 5,
  inventoryBands: null,     // { SOL: { min, max }, ETH: {...}, POA: {...} }: the balance after the action must stay inside
  // Native-unit caps, used when the USD value is unknown (no price source), so auto-pay works out of the box.
  perTradeNative: Object.freeze({ SOL: 0.25, ETH: 0.01, POA: 50000 }),
  dailyNative: Object.freeze({ SOL: 1, ETH: 0.04, POA: 200000 }),
});
export const RISK_DEFAULTS = DEFAULTS;
export const KILL_SWITCH_ENV = "POASCAN_KILL_SWITCH";
const DAY_MS = 24 * 3600 * 1000;

const num = (v) => (v == null || v === "" ? null : Number.isFinite(Number(v)) ? Number(v) : null);
const truthy = (v) => /^(1|true|yes|on)$/i.test(String(v ?? "").trim());

/** In-memory usage log for the rolling daily cap. Pass a persistent one (journal) to survive a restart. */
export function memoryUsageLog() {
  const rows = [];
  return { add: (r) => { rows.push(r); }, list: () => rows.slice() };
}

/**
 * Create a risk gate. limits: false turns the caps off. killSwitch: false disarms the kill switch.
 * killFile: path checked before each action (Node: fs.existsSync; browsers: pass fileExists).
 */
export function riskLimits(options = {}) {
  const { limits = null, killSwitch = true, killFile = null, fileExists = null, env = null, usage = memoryUsageLog(), now = Date.now } = options;
  const capsOff = limits === false;
  const cfg = { ...DEFAULTS, ...(limits && typeof limits === "object" ? limits : {}) };
  let killedByApi = false, killReason = null;

  async function fileHit() {
    if (!killFile) return false;
    if (typeof fileExists === "function") { try { return !!(await fileExists(killFile)); } catch { return false; } }
    return false;   // no fileExists supplied (browser): the file check is skipped; env and API still apply
  }
  function envHit() {
    let e = env;
    if (!e) { try { e = globalThis["process"]?.env ?? null; } catch { e = null; } }   // Node env; absent in browsers
    return !!(e && truthy(e[KILL_SWITCH_ENV]));
  }

  async function killed() {
    if (killSwitch === false) return { killed: false, by: null };
    if (killedByApi) return { killed: true, by: "api", reason: killReason };
    if (envHit()) return { killed: true, by: "env", reason: `${KILL_SWITCH_ENV} is set` };
    if (await fileHit()) return { killed: true, by: "file", reason: `kill file ${killFile} exists` };
    return { killed: false, by: null };
  }

  function dailyUsed(t) {
    const since = t - DAY_MS;
    let sum = 0;
    for (const r of usage.list()) if (r.at >= since && Number.isFinite(r.usd)) sum += r.usd;
    return sum;
  }
  function dailyNativeUsed(t, asset) {
    const since = t - DAY_MS;
    let sum = 0;
    for (const r of usage.list()) if (r.at >= since && r.asset === asset && Number.isFinite(r.amount)) sum += r.amount;
    return sum;
  }

  /**
   * Check one action. action: { kind: "offer" | "take" | "payment", usd, asset, amount, balanceAfter, openOffers }.
   * usd is the action's value in USD. When it is unknown, the native caps for asset are checked against amount;
   * with neither, the caps block (fail closed).
   * Returns { ok, reasons: [{ code, msg }], killed }.
   */
  async function check(action = {}) {
    const t = now();
    const k = await killed();
    const reasons = [];
    if (k.killed) reasons.push({ code: "kill_switch", msg: `kill switch engaged (${k.by}): ${k.reason || "halted"}` });
    if (!capsOff) {
      const usd = num(action.usd);
      const per = num(cfg.perTradeUsd), day = num(cfg.dailyUsd);
      const asset0 = action.asset ? String(action.asset).toUpperCase() : null;
      const amt = num(action.amount);
      const nPer = asset0 && cfg.perTradeNative ? num(cfg.perTradeNative[asset0]) : null;
      const nDay = asset0 && cfg.dailyNative ? num(cfg.dailyNative[asset0]) : null;
      if (usd == null && amt != null && (nPer != null || nDay != null)) {
        // No USD value: check the native-unit caps for this asset instead.
        if (nPer != null && amt > nPer) reasons.push({ code: "per_trade_cap", msg: `${amt} ${asset0} is over the per-trade cap ${nPer} ${asset0}` });
        const usedN = dailyNativeUsed(t, asset0);
        if (nDay != null && usedN + amt > nDay) reasons.push({ code: "daily_cap", msg: `${usedN + amt} ${asset0} in 24 h would pass the daily cap ${nDay} ${asset0}` });
      } else if (per != null) {
        if (usd == null) reasons.push({ code: "usd_unknown", msg: "action value in USD is unknown: the per-trade cap cannot be checked (fail closed)" });
        else if (usd > per) reasons.push({ code: "per_trade_cap", msg: `$${usd} is over the per-trade cap $${per}` });
      }
      if (day != null && !(usd == null && amt != null && (nPer != null || nDay != null))) {
        const used = dailyUsed(t);
        if (usd == null) reasons.push({ code: "usd_unknown", msg: "action value in USD is unknown: the daily cap cannot be checked (fail closed)" });
        else if (used + usd > day) reasons.push({ code: "daily_cap", msg: `$${used + usd} in 24 h would pass the daily cap $${day}` });
      }
      const maxOpen = num(cfg.maxOpenOffers);
      if (maxOpen != null && action.kind === "offer" && num(action.openOffers) != null && num(action.openOffers) >= maxOpen) {
        reasons.push({ code: "max_open_offers", msg: `${action.openOffers} open offers: max ${maxOpen}` });
      }
      const bands = cfg.inventoryBands && typeof cfg.inventoryBands === "object" ? cfg.inventoryBands : null;
      const asset = action.asset ? String(action.asset).toUpperCase() : null;
      if (bands && asset && bands[asset]) {
        const b = bands[asset], after = num(action.balanceAfter);
        if (after == null) reasons.push({ code: "inventory_unknown", msg: `${asset} balance after the action is unknown: the inventory band cannot be checked (fail closed)` });
        else {
          if (num(b.min) != null && after < num(b.min)) reasons.push({ code: "inventory_below_min", msg: `${asset} would be ${after}, below the band minimum ${b.min}` });
          if (num(b.max) != null && after > num(b.max)) reasons.push({ code: "inventory_above_max", msg: `${asset} would be ${after}, above the band maximum ${b.max}` });
        }
      }
    }
    return { ok: reasons.length === 0, reasons, killed: k.killed, killSwitchBy: k.by, limitsOn: !capsOff, caps: capsOff ? null : { ...cfg } };
  }

  /** Record a completed action against the rolling daily cap. */
  function record(action = {}) {
    usage.add({ at: now(), kind: action.kind ?? null, usd: num(action.usd), asset: action.asset ? String(action.asset).toUpperCase() : null,
      amount: num(action.amount), offer: action.offer ?? null, ref: action.ref ?? null });
  }

  return {
    check, record, killed,
    kill(reason = "kill() called") { killedByApi = true; killReason = reason; return { killed: true, by: "api" }; },
    resume() { killedByApi = false; killReason = null; },
    status: async () => ({ ...(await killed()), limitsOn: !capsOff, caps: capsOff ? null : { ...cfg }, dailyUsedUsd: dailyUsed(now()) }),
  };
}
