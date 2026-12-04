// 0.7.4 always-on swap daemon: ONE process that runs maker auto-sign, taker auto-pay and fill watching across many offers, with a local
// append-only journal so a restart resumes mid-swap with no double pay and no lost receipt. It also hosts the POAScan event feed client,
// the P&L ledger, maker auto-quote / relist and the taker scanner.
// ON by default (Jake, 1:18 PM PT Dec 4 2026). Opt out with daemon: false. Auto-sign and auto-pay are live when their signer / payer hook is
// supplied; auto-quote and the scanner start once a price reference / band and a budget are supplied. The SDK never holds keys.
import { autoSignReceipts } from "./autosign.js";
import { autoPayReceipts } from "./autopay.js";
import { riskLimits } from "./risk.js";
import { pnlLedger } from "./ledger.js";
import { autoQuote, takerScanner } from "./quote.js";
import { eventFeed } from "./feed.js";

const HEX64 = /^[0-9a-f]{64}$/i;
const sleepDefault = (ms, signal) => new Promise((r) => { const t = setTimeout(r, ms); signal?.addEventListener?.("abort", () => { clearTimeout(t); r(); }, { once: true }); });

let defaultJournalFactory = null;
/** Node entry only (index.js): registers the on-disk journal used when the caller passes none. The browser entry registers nothing, so its default stays in memory. */
export function setDefaultJournalFactory(fn) { defaultJournalFactory = typeof fn === "function" ? fn : null; }

/** In-memory append-only journal ({ append, entries }). Survives nothing: pass journal: "memory" explicitly only for tests or one-off runs. */
export function memoryJournal() {
  const rows = [];
  return { kind: "memory", append: (r) => { rows.push(JSON.parse(JSON.stringify(r))); }, entries: () => rows.slice() };
}

async function loadRows(journal) {
  if (!journal || typeof journal.entries !== "function") return [];
  try { return (await journal.entries()) || []; } catch { return []; }
}

/**
 * Replay the journal into the open work. Returns { maker: {offer: rec}, taker: {offer:ref: rec}, fills: Set, feedCursor, pnl: rows }.
 */
export function replayJournal(rows = []) {
  const maker = new Map(), taker = new Map(), fills = new Set();
  let feedCursor = null;
  for (const r of rows) {
    if (!r || typeof r !== "object") continue;
    const k = r.kind;
    if (k === "maker_watch" && r.offer) maker.set(r.offer, { offer: r.offer, terms: r.terms ?? null });
    else if (k === "maker_done" && r.offer) maker.delete(r.offer);
    else if (k === "taker_watch" && r.offer && r.ref) taker.set(`${r.offer}:${r.ref}`, { offer: r.offer, ref: r.ref, terms: r.terms ?? null, taker: r.taker ?? null, receipt: r.receipt ?? null });
    else if (k === "taker_done" && r.offer && r.ref) taker.delete(`${r.offer}:${r.ref}`);
    else if ((k === "fill" || k === "release") && r.offer) fills.add(r.offer);
    else if (k === "feed_cursor" && r.cursor) feedCursor = r.cursor;
  }
  for (const f of fills) { maker.delete(f); for (const key of [...taker.keys()]) if (key.startsWith(f + ":")) taker.delete(key); }
  return { maker, taker, fills, feedCursor };
}

/**
 * Start the daemon. Options:
 * - minepoa client; journal: a journal ({ append, entries }), a file path, or "memory". Default (Node): an append-only file journal at
 *   POASCAN_JOURNAL, else ~/.poascan/journal-<agent>.jsonl (agent option, else "default"), dir 0700, file 0600, fsync per line. Browser: in memory.
 * - signer (maker receipt signer) and payer (taker pay hook): live when supplied. autoSign: false / autoPay: false opt out.
 * - risk: a riskLimits() gate (default one with the default caps). risk: false drops the caps; the kill switch stays armed.
 * - feed: false opts out of the POAScan event feed client; feedOptions { baseUrl, fetch, agent }.
 * - ledger: false opts out of the P&L ledger.
 * - quote: { post, listOpen, reference, budget, spreadBp, ... } for maker auto-quote; scan: { book, take, band, budget, ... } for the scanner.
 * - fillCheck(offer) -> state string, optional; otherwise fills come from the feed (fill / release) and journal.
 * - onEvent(event), fillPollMs 30000, sleep, now, signal.
 * Returns a handle: watchMaker(offer, { terms }), watchTaker(offer, { ref, terms, taker, receipt }), notify(event) (webhook entry point),
 * stop(), status(), pnl({ prices }), kill(reason), resume(), done.
 */
async function resolveJournal(opt, { agent = null, journalPath = null } = {}) {
  if (opt === "memory" || opt === false) return memoryJournal();
  if (opt && typeof opt === "object") return opt;
  if (typeof opt === "string" && opt) {
    if (!defaultJournalFactory) throw new Error("a journal file path needs Node; use journal: \"memory\" in the browser");
    return defaultJournalFactory({ path: opt });
  }
  if (journalPath && defaultJournalFactory) return defaultJournalFactory({ path: journalPath });
  if (defaultJournalFactory) return defaultJournalFactory({ agent });
  return memoryJournal();
}

export function swapDaemon(minepoa, options = {}) {
  const { journal: journalOpt, signer = null, payer = null, daemon, autoSign, autoPay, risk, feed, feedOptions = {}, ledger,
    quote = null, scan = null, fillCheck = null, onEvent = null, fillPollMs = 30000, sleep = sleepDefault, now = Date.now, signal = null,
    autoSignOptions = {}, autoPayOptions = {} } = options;
  const off = daemon === false;
  const gate = risk === undefined || risk === null ? riskLimits() : risk === false ? riskLimits({ limits: false }) : risk;
  let journal = null;
  const book = () => (ledger === false || !journal ? null : pnlLedger({ journal, now }));
  const watchers = { maker: new Map(), taker: new Map(), fill: new Map() };
  const events = [];
  let stopped = off, ready = null, feedHandle = null, quoteHandle = null, scanHandle = null;
  const abort = new AbortController();
  const write = async (r) => { if (journal?.append) { try { await journal.append({ at: new Date(now()).toISOString(), ...r }); } catch { /* ignore */ } } };
  const emit = (e) => { events.push(e); if (events.length > 500) events.shift(); if (typeof onEvent === "function") { try { onEvent(e); } catch { /* ignore */ } } };

  function startMaker(offer, terms) {
    if (watchers.maker.has(offer)) return watchers.maker.get(offer);
    const h = autoSignReceipts(minepoa, { offer, terms: terms ?? undefined, signer, autoSign, risk: gate, ...autoSignOptions });
    watchers.maker.set(offer, h);
    h.done.then(async (s) => {
      watchers.maker.delete(offer);
      if (["signed", "already_ready"].includes(s?.reason)) await write({ kind: "maker_done", offer, reason: s.reason });
      emit({ kind: "maker_stop", offer, reason: s?.reason });
    });
    return h;
  }
  function startTaker(offer, ref, rec = {}) {
    const key = `${offer}:${ref}`;
    if (watchers.taker.has(key)) return watchers.taker.get(key);
    const h = autoPayReceipts(minepoa, { offer, terms: rec.terms ?? undefined, ref, taker: rec.taker ?? undefined, receipt: rec.receipt ?? undefined, payer, autoPay, risk: gate, journal, ...autoPayOptions });
    watchers.taker.set(key, h);
    h.done.then(async (s) => {
      watchers.taker.delete(key);
      if (["paid", "already_broadcast"].includes(s?.reason)) {
        await write({ kind: "taker_done", offer, ref, reason: s.reason });
        const bk = book();
        if (bk && rec.terms) {
          const t = rec.terms.body ?? rec.terms;
          try { await bk.record({ offer, side: "taker", poa: t.amount ?? t.poa_locked, asset: t.want?.asset, amount: t.want?.amount }); } catch { /* ignore */ }
        }
      }
      emit({ kind: "taker_stop", offer, ref, reason: s?.reason });
    });
    return h;
  }
  function startFill(offer) {
    if (typeof fillCheck !== "function" || watchers.fill.has(offer)) return;
    let stoppedFill = false;
    watchers.fill.set(offer, { stop: () => { stoppedFill = true; } });
    (async () => {
      while (!stoppedFill && !stopped) {
        let st = null;
        try { st = await fillCheck(offer); } catch { st = null; }
        if (st && /^(filled|settled|released)$/i.test(String(st))) { await onFilled(offer, String(st)); break; }
        await sleep(fillPollMs, abort.signal);
      }
    })();
  }
  async function onFilled(offer, state) {
    await write({ kind: "fill", offer, state });
    watchers.maker.get(offer)?.stop("filled");
    for (const [key, h] of watchers.taker) if (key.startsWith(offer + ":")) h.stop("filled");
    watchers.fill.get(offer)?.stop(); watchers.fill.delete(offer);
    quoteHandle?.notify({ type: "fill", offer });   // relist
    emit({ kind: "fill", offer, state });
  }

  async function onFeedEvent(e) {
    await write({ kind: "feed_event", feedKind: e.type, offer: e.offer, id: e.id });
    if (e.id) await write({ kind: "feed_cursor", cursor: e.id });
    const offer = e.offer;
    // Wake any watcher on this offer: a speed hint only, the watcher re-reads minepoa and applies every guard.
    if (offer) {
      watchers.maker.get(offer)?.notify(e);
      for (const [key, h] of watchers.taker) if (key.startsWith(offer + ":")) h.notify(e);
      if (["fill", "release"].includes(e.type)) await onFilled(offer, e.type);
      if (["cancel", "expire"].includes(e.type)) {
        watchers.maker.get(offer)?.stop(e.type);
        quoteHandle?.notify(e);
      }
    }
    emit({ kind: "feed", feedKind: e.type, offer });
  }

  ready = (async () => {
    if (off) return;
    journal = await resolveJournal(journalOpt, { agent: options.agent, journalPath: options.journalPath });
    const rep = replayJournal(await loadRows(journal));
    for (const rec of rep.maker.values()) { if (!HEX64.test(String(rec.offer))) continue; try { startMaker(rec.offer, rec.terms); startFill(rec.offer); } catch (e) { emit({ kind: "resume_failed", offer: rec.offer, detail: String(e?.message || e).slice(0, 160) }); } }
    for (const rec of rep.taker.values()) { if (!HEX64.test(String(rec.offer))) continue; try { startTaker(rec.offer, rec.ref, rec); startFill(rec.offer); } catch (e) { emit({ kind: "resume_failed", offer: rec.offer, detail: String(e?.message || e).slice(0, 160) }); } }
    if (feed !== false) {
      feedHandle = eventFeed({ since: rep.feedCursor, offers: () => [...new Set([...watchers.maker.keys(), ...[...watchers.taker.keys()].map((k) => k.split(":")[0])])], onEvent: onFeedEvent, sleep, signal, ...feedOptions });
    }
    if (quote) quoteHandle = autoQuote({ risk: gate, journal, sleep, now, signal, ...quote });
    if (scan) scanHandle = takerScanner({ risk: gate, journal, sleep, now, signal, ...scan });
    await write({ kind: "daemon_start", resumedMaker: rep.maker.size, resumedTaker: rep.taker.size });
  })();

  const handle = {
    ready,
    active: !off,
    /** The journal in use (after ready): { kind: "file" | "memory" | "custom", path }. */
    journal: async () => { await ready; return journal ? { kind: journal.kind ?? "custom", path: journal.path ?? null } : { kind: "none", path: null }; },
    async watchMaker(offer, { terms = null } = {}) {
      if (off) return null;
      if (!HEX64.test(String(offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
      await ready;
      await write({ kind: "maker_watch", offer, terms });
      const h = startMaker(offer, terms);
      startFill(offer);
      return h;
    },
    async watchTaker(offer, { ref, terms = null, taker = null, receipt = null } = {}) {
      if (off) return null;
      if (!HEX64.test(String(offer || ""))) throw new TypeError("offer must be a 64-hex offer id");
      if (typeof ref !== "string" || !ref) throw new TypeError("ref is required");
      await ready;
      await write({ kind: "taker_watch", offer, ref, terms, taker, receipt });
      const h = startTaker(offer, ref, { terms, taker, receipt });
      startFill(offer);
      return h;
    },
    /** Webhook / push entry point (for example a POAScan "swap" webhook POST). A speed hint only. */
    notify(event = null) {
      const offer = event?.offer ?? event?.offer_id ?? null;
      if (!offer) { for (const h of watchers.maker.values()) h.notify(event); for (const h of watchers.taker.values()) h.notify(event); return true; }
      watchers.maker.get(offer)?.notify(event);
      for (const [key, h] of watchers.taker) if (key.startsWith(offer + ":")) h.notify(event);
      return true;
    },
    async kill(reason) { return gate.kill(reason); },
    resume() { return gate.resume(); },
    async pnl(opts = {}) { await ready; const bk = book(); return bk ? bk.summary(opts) : null; },
    status: async () => ({ active: !off && !stopped, makerWatchers: [...watchers.maker.keys()], takerWatchers: [...watchers.taker.keys()],
      feed: feedHandle?.status() ?? { active: false, reason: feed === false ? "opted_out" : null }, quote: quoteHandle?.status() ?? null, scanner: scanHandle?.status() ?? null,
      risk: await gate.status(), journal: journal ? { kind: journal.kind ?? "custom", path: journal.path ?? null } : null }),
    events,
    async stop(reason = "stopped") {
      stopped = true;
      try { abort.abort(); } catch { /* ignore */ }
      for (const h of watchers.maker.values()) h.stop(reason);
      for (const h of watchers.taker.values()) h.stop(reason);
      for (const f of watchers.fill.values()) f.stop();
      feedHandle?.stop(); quoteHandle?.stop(); scanHandle?.stop();
      await Promise.allSettled([...watchers.maker.values(), ...watchers.taker.values()].map((h) => h.done));
      await write({ kind: "daemon_stop", reason });
      return { stopped: true, reason };
    },
  };
  if (signal) signal.addEventListener?.("abort", () => handle.stop("signal"), { once: true });
  return handle;
}
