// 0.7.4 maker auto-quote / relist and taker scanner. OFF until configured: each one starts on its own once the owner supplies a price
// reference (or band) and a budget, with no separate toggle. Opt out explicitly with autoQuote: false / scanner: false.
// Every new offer and take passes the risk gate (caps, kill switch) first. The SDK posts and takes only through caller-supplied hooks
// (post(spec), take(offer)): it never holds keys.
import { riskLimits } from "./risk.js";

const num = (v) => (v == null || v === "" ? null : Number.isFinite(Number(v)) ? Number(v) : null);
const round = (v, dp) => { const f = 10 ** dp; return Math.round(v * f) / f; };
const sleepDefault = (ms, signal) => new Promise((r) => { const t = setTimeout(r, ms); signal?.addEventListener?.("abort", () => { clearTimeout(t); r(); }, { once: true }); });
export const AUTO_QUOTE_POLL_MS = 60000;
export const SCANNER_POLL_MS = 30000;
const DECIMALS = { SOL: 9, ETH: 18 };

/**
 * Pure quote plan. reference: price of 1 POA in the want asset. spreadBp (default 100 = 1%) is added on top (the maker sells above reference).
 * budgetPoa: total POA this quoter may sell; soldPoa: already sold or listed. Returns { configured, reason, offers: [{ poa, asset, wantAmount, price }] }.
 */
export function quotePlan({ reference = null, budgetPoa = null, spreadBp = 100, sizePoa = null, soldPoa = 0, openOffers = 0, maxOffers = 1, asset = "SOL" } = {}) {
  const ref = num(reference), budget = num(budgetPoa);
  if (ref == null || ref <= 0 || budget == null || budget <= 0) return { configured: false, reason: "needs a price reference and a budget", offers: [] };
  const price = ref * (1 + (num(spreadBp) ?? 0) / 10000);
  const size = num(sizePoa) ?? budget;
  let left = budget - (num(soldPoa) ?? 0);
  const slots = Math.max(0, (num(maxOffers) ?? 1) - (num(openOffers) ?? 0));
  const offers = [];
  const dp = Math.min(DECIMALS[String(asset).toUpperCase()] ?? 9, 9);
  for (let i = 0; i < slots && left > 0; i++) {
    const poa = Math.min(size, left);
    const wantAmount = round(poa * price, dp);
    if (!(wantAmount > 0)) break;
    offers.push({ poa, asset: String(asset).toUpperCase(), wantAmount, price });
    left -= poa;
  }
  return { configured: true, reason: offers.length ? null : slots ? "budget used" : "max offers open", offers, price };
}

/**
 * Maker auto-quote and relist. Keeps up to maxOffers offers posted at reference + spread, and reposts when one fills or expires
 * (each tick counts open offers through listOpen()). OFF until reference and budget are supplied; then on with no separate toggle.
 * Options: post(spec) (required to post; returns { offer } or the offer id), listOpen() -> open offers of this agent, reference (number or
 * async () => number), budget (POA), spreadBp 100, sizePoa, maxOffers 1, asset "SOL", expiresS 3600, risk, usdOf(spec), journal,
 * autoQuote (false opts out), pollMs 60000, onPosted, onSkip, sleep, now, signal.
 */
export function autoQuote(options = {}) {
  const { post = null, listOpen = null, reference = null, budget = null, spreadBp = 100, sizePoa = null, maxOffers = 1, asset = "SOL", expiresS = 3600,
    risk, usdOf = null, journal = null, autoQuote: enabled, pollMs = AUTO_QUOTE_POLL_MS, onPosted, onSkip, sleep = sleepDefault, now = Date.now, signal = null } = options;
  const gate = risk === undefined || risk === null ? riskLimits() : risk === false ? riskLimits({ limits: false }) : risk;
  const configured = enabled !== false && reference != null && num(budget) > 0 && typeof post === "function";
  const events = [];
  let stopped = !configured, soldPoa = 0, wake = null, ticks = 0;
  const posted = new Map();   // offer -> poa, offers this quoter posted and has not yet classified
  const closedUnsold = new Set();   // cancelled or expired: their POA goes back to the budget
  const abort = new AbortController();
  const emit = (kind, ev) => { const e = { kind, at: new Date(now()).toISOString(), ...ev }; events.push(e); if (events.length > 500) events.shift(); return e; };
  const off = enabled === false ? "opted_out" : !configured ? "not_configured" : null;
  async function refNow() { try { return typeof reference === "function" ? num(await reference()) : num(reference); } catch { return null; } }

  async function tick() {
    ticks += 1;
    const open = typeof listOpen === "function" ? await Promise.resolve(listOpen()).catch(() => null) : [];
    if (open == null) { const e = emit("skip", { reason: "open_unreadable" }); onSkip?.(e); return; }
    const ref = await refNow();
    if (typeof offerState === "function") {
      const openIds = new Set(open.map((o) => (typeof o === "string" ? o : o?.offer_id ?? o?.id ?? o?.offer)));
      for (const [id, poa] of [...posted]) {
        if (openIds.has(id)) continue;
        let st = null;
        try { st = await offerState(id); } catch { st = null; }
        if (st && /^(filled|settled|released)$/i.test(String(st))) { soldPoa += poa; posted.delete(id); }
        else if (st && /^(cancelled|canceled|expired|delisted|refunded)$/i.test(String(st))) { posted.delete(id); closedUnsold.add(id); }
        // unknown: keep counting it as listed (reserved) until the state is known
      }
    }
    const reservedPoa = [...posted.values()].reduce((a, b) => a + b, 0);
    const plan = quotePlan({ reference: ref, budgetPoa: budget, spreadBp, sizePoa, soldPoa: soldPoa + reservedPoa, openOffers: open.length, maxOffers, asset });
    if (!plan.configured) { const e = emit("skip", { reason: "reference_unavailable" }); onSkip?.(e); return; }
    for (const o of plan.offers) {
      const spec = { ...o, expiresS, reference: ref, spreadBp };
      const usd = typeof usdOf === "function" ? await Promise.resolve(usdOf(spec)).catch(() => null) : null;
      const rc = await gate.check({ kind: "offer", usd, asset: "POA", amount: o.poa, openOffers: open.length });
      if (!rc.ok) { const e = emit("skip", { reason: rc.killed ? "kill_switch" : "risk_limit", reasons: rc.reasons }); onSkip?.(e); return; }
      let res;
      try { res = await post(spec); } catch (err) { const e = emit("skip", { reason: "post_failed", detail: String(err?.message || err).slice(0, 160) }); onSkip?.(e); return; }
      const offer = typeof res === "string" ? res : res?.offer ?? res?.offer_id ?? res?.id ?? null;
      if (offer) posted.set(offer, o.poa); else soldPoa += o.poa;   // no id back: count it as used (conservative)
      gate.record({ kind: "offer", usd, asset: "POA", amount: o.poa, offer });
      if (journal?.append) { try { await journal.append({ kind: "quote_posted", offer, ...spec, at: new Date(now()).toISOString() }); } catch { /* ignore */ } }
      const e = emit("posted", { offer, spec }); onPosted?.(e);
    }
  }
  async function loop() {
    if (off) return { stopped: true, reason: off, ticks };
    if (journal?.entries) {   // restart: offers this quoter posted before count against the budget until classified
      try { for (const r of (await journal.entries()) || []) if (r?.kind === "quote_posted" && r.offer && !posted.has(r.offer)) posted.set(r.offer, num(r.poa) || 0); } catch { /* ignore */ }
    }
    while (!stopped) {
      await tick();
      if (stopped) break;
      await new Promise((r) => { wake = r; sleep(Math.max(10000, Number(pollMs) || AUTO_QUOTE_POLL_MS), abort.signal).then(r, r); });
      wake = null;
    }
    return { stopped: true, reason: "stopped", ticks, soldPoa };
  }
  const done = Promise.resolve().then(loop);
  const handle = {
    active: configured, reason: off, done, events,
    stop() { stopped = true; try { abort.abort(); } catch { /* ignore */ } if (wake) wake(); return done; },
    notify() { if (wake) wake(); return true; },   // a fill or expiry event: relist now
    status: () => ({ active: configured && !stopped, reason: off, ticks, soldPoa, budget: num(budget) }),
  };
  if (signal) signal.addEventListener?.("abort", () => handle.stop(), { once: true });
  return handle;
}

const askPrice = (a) => { const poa = num(a.poa ?? a.poa_amount ?? a.amount), want = num(a.want_amount ?? a.want?.amount); return poa > 0 && want != null ? want / poa : null; };
const askAsset = (a) => String(a.want_asset ?? a.want?.asset ?? a.asset ?? "").toUpperCase() || null;
const askId = (a) => a.offer_id ?? a.id ?? a.offer ?? null;

/**
 * Pure book scan. band: { asset, maxPrice, minPrice? } (price = want amount per POA). budget: total want-asset units to spend; spent so far.
 * Returns the asks to take, cheapest first, inside the band and the remaining budget, skipping ids in taken.
 */
export function scanBook(book, { band = null, budget = null, spent = 0, taken = null } = {}) {
  const max = num(band?.maxPrice), min = num(band?.minPrice) ?? 0, b = num(budget);
  if (max == null || b == null || b <= 0) return { configured: false, reason: "needs a price band and a budget", picks: [] };
  const want = band.asset ? String(band.asset).toUpperCase() : null;
  const body = book?.body && typeof book.body === "object" ? book.body : book;
  const asks = [];
  if (Array.isArray(body)) asks.push(...body);
  else if (body && typeof body === "object") { for (const p of body.pairs || []) asks.push(...(p?.asks || [])); for (const k of ["asks", "offers"]) if (Array.isArray(body[k])) asks.push(...body[k]); }
  const cands = asks.filter((a) => a && typeof a === "object").map((a) => ({ ask: a, id: askId(a), price: askPrice(a), asset: askAsset(a), cost: num(a.want_amount ?? a.want?.amount) }))
    .filter((c) => c.id && c.price != null && c.price <= max && c.price >= min && (!want || !c.asset || c.asset === want) && !(taken && taken.has?.(c.id)))
    .filter((c) => { const st = String(c.ask.state ?? c.ask.status ?? "open").toLowerCase(); return st === "open" || st === "live"; })
    .sort((x, y) => x.price - y.price);
  let left = b - (num(spent) ?? 0);
  const picks = [];
  for (const c of cands) { if (c.cost == null || c.cost > left) continue; picks.push(c); left -= c.cost; }
  return { configured: true, reason: picks.length ? null : "nothing inside the band and budget", picks, left };
}

/**
 * Taker scanner: watch the book and take offers inside the band and budget, through take(ask). OFF until band and budget are supplied.
 * Options: book() -> book body, take(ask) -> { ref, offer, ... }, band, budget, risk, usdOf, journal, scanner (false opts out),
 * pollMs 30000 (never below 10 s), onTaken, onSkip, sleep, now, signal.
 */
export function takerScanner(options = {}) {
  const { book = null, take = null, band = null, budget = null, risk, usdOf = null, journal = null, scanner: enabled, pollMs = SCANNER_POLL_MS,
    onTaken, onSkip, sleep = sleepDefault, now = Date.now, signal = null } = options;
  const gate = risk === undefined || risk === null ? riskLimits() : risk === false ? riskLimits({ limits: false }) : risk;
  const configured = enabled !== false && num(band?.maxPrice) != null && num(budget) > 0 && typeof take === "function" && typeof book === "function";
  const off = enabled === false ? "opted_out" : !configured ? "not_configured" : null;
  const taken = new Set(), events = [];
  let spent = 0, stopped = !configured, wake = null, ticks = 0;
  const abort = new AbortController();
  const emit = (kind, ev) => { const e = { kind, at: new Date(now()).toISOString(), ...ev }; events.push(e); if (events.length > 500) events.shift(); return e; };
  async function load() {
    if (journal?.entries) { try { for (const r of (await journal.entries()) || []) if (r?.kind === "scanner_take") { taken.add(r.offer); spent += num(r.cost) || 0; } } catch { /* ignore */ } }
  }
  async function tick() {
    ticks += 1;
    let b;
    try { b = await book(); } catch { const e = emit("skip", { reason: "book_unreadable" }); onSkip?.(e); return; }
    const scan = scanBook(b, { band, budget, spent, taken });
    for (const c of scan.picks) {
      const usd = typeof usdOf === "function" ? await Promise.resolve(usdOf(c.ask)).catch(() => null) : null;
      const rc = await gate.check({ kind: "take", usd, asset: c.asset ?? (band?.asset ? String(band.asset).toUpperCase() : null), amount: c.cost });
      if (!rc.ok) { const e = emit("skip", { reason: rc.killed ? "kill_switch" : "risk_limit", offer: c.id, reasons: rc.reasons }); onSkip?.(e); return; }
      taken.add(c.id); spent += c.cost;   // reserved before the call: never take the same offer twice
      if (journal?.append) { try { await journal.append({ kind: "scanner_take", offer: c.id, cost: c.cost, price: c.price, asset: c.asset, at: new Date(now()).toISOString() }); } catch { /* ignore */ } }
      let res = null;
      try { res = await take(c.ask); } catch (err) { const e = emit("skip", { reason: "take_failed", offer: c.id, detail: String(err?.message || err).slice(0, 160) }); onSkip?.(e); continue; }
      gate.record({ kind: "take", usd, asset: c.asset, amount: c.cost, offer: c.id });
      const e = emit("taken", { offer: c.id, price: c.price, cost: c.cost, result: res && typeof res === "object" ? { ref: res.ref ?? null, status: res.status ?? null } : null });
      onTaken?.(e, res, c.ask);
    }
  }
  async function loop() {
    if (off) return { stopped: true, reason: off, ticks };
    await load();
    while (!stopped) {
      await tick();
      if (stopped) break;
      await new Promise((r) => { wake = r; sleep(Math.max(10000, Number(pollMs) || SCANNER_POLL_MS), abort.signal).then(r, r); });
      wake = null;
    }
    return { stopped: true, reason: "stopped", ticks, spent };
  }
  const done = Promise.resolve().then(loop);
  const handle = {
    active: configured, reason: off, done, events,
    stop() { stopped = true; try { abort.abort(); } catch { /* ignore */ } if (wake) wake(); return done; },
    notify() { if (wake) wake(); return true; },   // a new offer event: scan now
    status: () => ({ active: configured && !stopped, reason: off, ticks, spent, budget: num(budget), taken: [...taken] }),
  };
  if (signal) signal.addEventListener?.("abort", () => handle.stop(), { once: true });
  return handle;
}
