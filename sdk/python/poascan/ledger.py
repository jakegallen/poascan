"""0.7.4 per-agent P&L ledger. ON by default inside swap_daemon (opt out with ledger=False). Local, append-only, no network.
Each completed swap is one row: side (maker sells POA, taker buys POA), POA moved, the other asset moved, the 1% fee (paid by the taker, in POA).
Profit values every net asset at the prices you pass (USD per unit); without prices only the per-asset nets are reported."""
import re
import time
from datetime import datetime, timezone

FEE_BP_DEFAULT = 100


def _num(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def pnl_row(trade=None, fee_bp=FEE_BP_DEFAULT, now=None):
    """Normalize one swap into a ledger row. trade: {"offer", "side": "maker" | "taker", "poa", "asset", "amount", "fee_bp"?, "fee_poa"?, "at"?}."""
    trade = trade or {}
    side = str(trade.get("side") or "").lower()
    if side not in ("maker", "taker"):
        raise ValueError('side must be "maker" or "taker"')
    poa, amount = _num(trade.get("poa")), _num(trade.get("amount"))
    if poa is None or amount is None:
        raise ValueError("poa and amount are required numbers")
    asset = str(trade.get("asset") or "").upper() or None
    fee = 0.0 if side == "maker" else (_num(trade.get("fee_poa")) if _num(trade.get("fee_poa")) is not None else poa * (_num(trade.get("fee_bp")) if _num(trade.get("fee_bp")) is not None else fee_bp) / 10000)
    ts = datetime.fromtimestamp((now or time.time)(), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {"kind": "pnl", "offer": trade.get("offer"), "side": side, "asset": asset, "poa": poa, "amount": amount, "fee_poa": fee,
            "poa_delta": -poa if side == "maker" else poa - fee, "asset_delta": amount if side == "maker" else -amount, "at": trade.get("at") or ts}


def pnl_summary(rows=None, prices=None):
    """Summarize ledger rows. prices: {"POA", "SOL", "ETH"} USD per unit. profit_usd is None unless every moved asset has a price."""
    net, seen = {"POA": 0.0}, set()
    swaps = fees = maker = taker = 0
    for r in rows or []:
        if not isinstance(r, dict) or r.get("kind") != "pnl":
            continue
        key = (r.get("offer"), r.get("side"))
        if r.get("offer") and key in seen:
            continue
        if r.get("offer"):
            seen.add(key)
        swaps += 1
        maker += r.get("side") == "maker"
        taker += r.get("side") == "taker"
        fees += r.get("fee_poa") or 0
        net["POA"] += r.get("poa_delta") or 0
        if r.get("asset"):
            net[r["asset"]] = net.get(r["asset"], 0) + (r.get("asset_delta") or 0)
    profit = None
    if isinstance(prices, dict):
        s, ok = 0.0, True
        for a, v in net.items():
            if v == 0:
                continue
            p = _num(prices.get(a))
            if p is None:
                ok = False
                break
            s += v * p
        profit = round(s, 6) if ok else None
    return {"swaps": swaps, "maker_swaps": maker, "taker_swaps": taker, "net": net, "fees_poa": fees, "profit_usd": profit}


class PnlLedger:
    def __init__(self, journal=None, fee_bp=FEE_BP_DEFAULT, now=None):
        self.journal, self.fee_bp, self.now = journal, fee_bp, now or time.time
        self.rows, self.loaded = [], False

    def _load(self):
        if self.loaded:
            return
        self.loaded = True
        if self.journal is not None and callable(getattr(self.journal, "entries", None)):
            try:
                self.rows += [r for r in (self.journal.entries() or []) if isinstance(r, dict) and r.get("kind") == "pnl"]
            except Exception:
                pass

    def record(self, trade):
        self._load()
        row = pnl_row(trade, self.fee_bp, self.now)
        if row["offer"] and any(r.get("offer") == row["offer"] and r.get("side") == row["side"] for r in self.rows):
            return {"recorded": False, "reason": "duplicate", "row": row}
        self.rows.append(row)
        if self.journal is not None and callable(getattr(self.journal, "append", None)):
            try:
                self.journal.append(row)
            except Exception:
                pass
        return {"recorded": True, "row": row}

    def entries(self):
        self._load()
        return list(self.rows)

    def summary(self, prices=None):
        self._load()
        return pnl_summary(self.rows, prices)


def pnl_ledger(journal=None, fee_bp=FEE_BP_DEFAULT, now=None):
    return PnlLedger(journal, fee_bp, now)


def pnl_from_swaps(swaps=None, agent=None, prices=None):
    """P&L for one agent from POAScan /api/v1/swaps rows (filled only). Pure."""
    rows = []
    for s in swaps or []:
        if not isinstance(s, dict) or not re.search(r"filled|settled|released", str(s.get("status") or s.get("state") or ""), re.I):
            continue
        side = "maker" if s.get("maker") == agent else "taker" if s.get("taker") == agent else None
        if not side:
            continue
        want = s.get("want") if isinstance(s.get("want"), dict) else {}
        try:
            rows.append(pnl_row({"offer": s.get("offer_id") or s.get("id"), "side": side, "poa": s.get("poa") if s.get("poa") is not None else s.get("poa_amount"),
                                 "asset": s.get("want_asset") or want.get("asset"), "amount": s.get("want_amount") if s.get("want_amount") is not None else want.get("amount"),
                                 "fee_bp": s.get("fee_bp") if s.get("fee_bp") is not None else FEE_BP_DEFAULT, "at": s.get("filled_at") or s.get("ts")}))
        except ValueError:
            continue
    return dict(rows=rows, **pnl_summary(rows, prices))
