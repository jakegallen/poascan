// 0.7.4 per-agent P&L ledger. ON by default inside swapDaemon (opt out with ledger: false). Local, append-only, no network.
// Each completed swap is one row: side (maker sells POA, taker buys POA), POA moved, the other asset moved, and the 1% fee (paid by the taker, in POA).
// Profit is the net of every asset valued at the prices you pass (USD per unit); without prices only the per-asset nets are reported.

export const FEE_BP_DEFAULT = 100;   // POASwap fee: 1%, paid by the taker
const num = (v) => (v == null || v === "" ? null : Number.isFinite(Number(v)) ? Number(v) : null);

/** Normalize one swap into a ledger row. trade: { offer, side: "maker" | "taker", poa, asset, amount, feeBp?, feePoa?, at? }. */
export function pnlRow(trade = {}, { feeBp = FEE_BP_DEFAULT, now = Date.now } = {}) {
  const side = String(trade.side || "").toLowerCase();
  if (side !== "maker" && side !== "taker") throw new TypeError('side must be "maker" or "taker"');
  const poa = num(trade.poa), amount = num(trade.amount);
  if (poa == null || amount == null) throw new TypeError("poa and amount are required numbers");
  const asset = String(trade.asset || "").toUpperCase() || null;
  const fee = side === "taker" ? (num(trade.feePoa) ?? (poa * (num(trade.feeBp) ?? feeBp)) / 10000) : 0;
  return {
    kind: "pnl", offer: trade.offer ?? null, side, asset, poa, amount, feePoa: fee,
    poaDelta: side === "maker" ? -poa : poa - fee,
    assetDelta: side === "maker" ? amount : -amount,
    at: trade.at ?? new Date(now()).toISOString(),
  };
}

/** Summarize ledger rows. prices: { POA, SOL, ETH } in USD per unit. profitUsd is null unless every moved asset has a price. */
export function pnlSummary(rows = [], { prices = null } = {}) {
  const net = { POA: 0 }, seen = new Set();
  let swaps = 0, feesPoa = 0, makerSwaps = 0, takerSwaps = 0;
  for (const r of rows) {
    if (!r || r.kind !== "pnl") continue;
    const key = `${r.offer}:${r.side}`;
    if (r.offer && seen.has(key)) continue;   // one row per offer and side
    if (r.offer) seen.add(key);
    swaps += 1; if (r.side === "maker") makerSwaps += 1; else takerSwaps += 1;
    feesPoa += r.feePoa || 0;
    net.POA += r.poaDelta || 0;
    if (r.asset) net[r.asset] = (net[r.asset] || 0) + (r.assetDelta || 0);
  }
  let profitUsd = null;
  if (prices && typeof prices === "object") {
    let sum = 0, ok = true;
    for (const [a, v] of Object.entries(net)) { if (v === 0) continue; const p = num(prices[a]); if (p == null) { ok = false; break; } sum += v * p; }
    profitUsd = ok ? Math.round(sum * 1e6) / 1e6 : null;   // micro-USD precision: swap profits are often fractions of a cent
  }
  return { swaps, makerSwaps, takerSwaps, net, feesPoa, profitUsd };
}

/**
 * Ledger bound to a journal ({ append, entries }). record(trade) appends one row (deduped per offer and side); summary({ prices }) reports.
 * Pass ledger: false to swapDaemon to opt out.
 */
export function pnlLedger({ journal = null, feeBp = FEE_BP_DEFAULT, now = Date.now } = {}) {
  const rows = [];
  let loaded = false;
  async function load() {
    if (loaded) return rows;
    loaded = true;
    if (journal && typeof journal.entries === "function") { try { for (const r of (await journal.entries()) || []) if (r?.kind === "pnl") rows.push(r); } catch { /* ignore */ } }
    return rows;
  }
  return {
    async record(trade) {
      await load();
      const row = pnlRow(trade, { feeBp, now });
      if (row.offer && rows.some((r) => r.offer === row.offer && r.side === row.side)) return { recorded: false, reason: "duplicate", row };
      rows.push(row);
      if (journal && typeof journal.append === "function") { try { await journal.append(row); } catch { /* ignore */ } }
      return { recorded: true, row };
    },
    async entries() { await load(); return rows.slice(); },
    async summary(opts = {}) { await load(); return pnlSummary(rows, opts); },
  };
}

/**
 * P&L for one agent from POAScan /api/v1/swaps rows (filled only). Pure. Rows: { offer_id, maker, taker, poa, want_asset, want_amount, fee_bp, status }.
 */
export function pnlFromSwaps(swaps = [], agent, opts = {}) {
  const rows = [];
  for (const s of swaps || []) {
    if (!s || !/filled|settled|released/i.test(String(s.status ?? s.state ?? ""))) continue;
    const side = s.maker === agent ? "maker" : s.taker === agent ? "taker" : null;
    if (!side) continue;
    try {
      rows.push(pnlRow({ offer: s.offer_id ?? s.id, side, poa: s.poa ?? s.poa_amount, asset: s.want_asset ?? s.want?.asset, amount: s.want_amount ?? s.want?.amount,
        feeBp: s.fee_bp ?? FEE_BP_DEFAULT, at: s.filled_at ?? s.ts ?? null }));
    } catch { /* skip malformed */ }
  }
  return { rows, ...pnlSummary(rows, opts) };
}
