"""Swap data as the explorer shows it: the ≈$ beside POA amounts, the price figures on the Token tab and the swap rows
on /tx. Everything here reads the swap module through its API (swapclient), never its tables."""
from html import escape as E
from . import swapclient as SC
from .ui import plain, stat, addr_link, short, tx_link

# ---------------- USD: one reference, from /api/v1/price ----------------
def _sig(v, n): return float(f"{v:.{n}g}") if v else v

def money(v, n=3):
    """$ with n significant figures: $13K, $710, $0.11."""
    if v is None: return None
    v = _sig(v, n)
    for d, u in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= d: return f"${plain(v / d, n)}{u}"
    return f"${plain(v, n)}"

def price(): return SC.price()

# Consolidation: POA only. The page UI shows no USD, no POA/USD toggle and no reference label. The public /api/v1/price,
# /api/v1/swaps/* and the MCP price fields are served by swapclient and agentapi and are untouched. The three helpers stay so
# every caller keeps working; they render nothing.
def usd_of(amount):
    return ""

def usd_src():
    return ""

def usd_toggle():
    return ""

# ---------------- price formatting, from /api/v1/swaps/status ----------------
from .views2 import ICON_SWAP   # noqa: E402

def _pfmt(per_m, asset):
    if per_m is None: return '<span class="na">···</span>'
    return f'<span class="num">{plain(per_m, 6)}</span> <span class="unit">{E(asset or "")}</span>'

def open_escrow():
    """POA locked in open offers (for reconciliation)."""
    return [r.get("poa") for r in SC.offers("open")]

# ---------------- /tx: offer and payment rows, from /api/v1/swaps/<offer_id> ----------------
CHAIN_NAME = {"solana": "Solana", "base": "Base", "ethereum": "Ethereum"}
EXPL = {"solana": ("https://solscan.io/account/", "https://solscan.io/tx/"),
        "base": ("https://basescan.org/address/", "https://basescan.org/tx/"),
        "ethereum": ("https://etherscan.io/address/", "https://etherscan.io/tx/")}

def net_logo(chain):
    """Small round network mark (static/net-*.svg)."""
    c = (chain or "").lower(); n = CHAIN_NAME.get(c, c.capitalize() or "Network")
    if c not in CHAIN_NAME: return f'<span class="netl" role="img" aria-label="{E(n)}" title="{E(n)}"></span>'
    return f'<img class="netl" src="/static/net-{c}.svg?v=1" width="16" height="16" alt="{E(n)}" aria-label="{E(n)}" title="{E(n)}">'

def _ext(chain, addr, tx=False):
    if not addr: return '<span class="na">···</span>'
    e = EXPL.get((chain or "").lower())
    if not e: return f'<span class="mono">{E(short(addr, 6, 4))}</span>'
    return f'<a class="mono" href="{e[1 if tx else 0]}{E(addr)}" target="_blank" rel="noopener noreferrer">{E(short(addr, 6, 4))} ↗</a>'

def take_rows(o):
    """1.26.464: Takes (counts, last take, take_path when published) and the maker's 10-close Record, for one offer row."""
    from . import takesview as TV, makerrec as MR
    rows = TV.detail_rows(o)
    if o.get("maker"): rows.append(("Record", MR.html(o["maker"], "chips")))
    return rows

def _filled_or_settling(o):
    """True when the offer is filled, or a v2 fill still settling."""
    if not isinstance(o, dict):
        return False
    if o.get("status") == "filled":
        return True
    return o.get("state_label") in ("Settling", "Released", "Filled")

def _taker_of(o, events=None):
    """Taker address from the offer, else the swap-fill event addr."""
    t = o.get("taker") if isinstance(o, dict) else None
    if t:
        return t
    for e in events or []:
        if not isinstance(e, dict):
            continue
        kind = e.get("kind") or e.get("event")
        if kind in ("swap-fill", "filled") and e.get("addr"):
            return e["addr"]
    return None

def fill_party_rows(o, events=None, nm=None):
    """Taker and Fill tx rows for a filled or Settling offer. Missing values are omitted."""
    if not _filled_or_settling(o):
        return []
    rows = []
    taker = _taker_of(o, events)
    if taker:
        rows.append(("Taker", addr_link(taker, nm, (48, 0))))
    ft = o.get("fill_txid")
    if ft:
        rows.append(("Fill tx", tx_link(ft)))
    return rows

def _v2_extra_rows(o, oid, ch, held, include_proof=True, include_intents=False):
    """Additive v2 detail rows (release, deadlines, intents, payer, proof) when POASCAN_SWAP_V2 is on and offer is v2."""
    from . import swapv2 as _SV2
    if not (_SV2.swap_v2_on() and o.get("version") == 2):
        return []
    from .swaprefund import v2_detail_rows
    intents = None
    if include_intents and oid and o.get("status") == "open":
        iv = SC.intents(oid)
        if isinstance(iv, dict) and isinstance(iv.get("intents"), list):
            intents = iv["intents"]
    rows = v2_detail_rows(o, intents=intents, held=held)
    pr = o.get("proof") if isinstance(o.get("proof"), dict) else None
    pch = ((pr.get("chain") if pr else None) or ch or "").lower()
    if o.get("payer"):
        rows.append(("Payer", f'{net_logo(pch)}{_ext(pch, o["payer"])}'))
    if include_proof and pr and pr.get("ref"):
        rows.append(("Proof", f'{net_logo(pch)}{_ext(pch, pr["ref"], tx=True)}'))
    return rows

def offer_tx_rows(oid, nm=None):
    """1.26.464: the Offer, Takes and Record rows for a swap-offer tx itself (/tx/<offer id>); [] when POAScan has no row for it."""
    d = SC.offer(oid) if oid else None
    o = (d.get("offer") if isinstance(d, dict) else None)
    if not o: return []
    ev = d.get("events") if isinstance(d, dict) else None
    from .swaprefund import state_html, held_detail_rows
    ch = (o["chain"] or "").lower(); asset = E(o["asset"] or "")
    held = o.get("status") == "held" or o.get("state_label") == "Pending"
    o2 = dict(o)
    if held and (o.get("payment_landed") is not None or o.get("payment_landed_at")): o2.pop("warning", None)
    from . import swapv2 as _SV2
    has_v2_ap = bool(_SV2.swap_v2_on() and o.get("version") == 2 and isinstance(o.get("attestation_progress"), dict))
    out = [("Offer", f'{net_logo(ch)}<b>POA / {asset}</b> {state_html(o2, counts=not (held or has_v2_ap))}')]
    if held: out.extend(held_detail_rows(o))
    out.extend(_v2_extra_rows(o, oid, ch, held, include_proof=True, include_intents=True))
    out.extend(fill_party_rows(o, ev, nm))
    return out + take_rows(o)

def tx_rows(b, nm=None):
    """Offer and payment-proof rows for swap txs on /tx: pair, amounts, maker and the external-chain payment."""
    out = []; oid = b.get("offer") or ""; pr = b.get("proof") or {}
    d = SC.offer(oid) if oid else None
    o = (d.get("offer") if isinstance(d, dict) else None)
    ev = d.get("events") if isinstance(d, dict) else None
    if o:
        ch = (o["chain"] or "").lower(); asset = E(o["asset"] or "")
        fee = (o.get("fee_bp") or 100) / 1e4; net = o["poa"] * (1 - fee) if o["poa"] else None
        out.append(("To", addr_link(o["maker"], nm, (48, 0)) + ' <span class="dim small">maker</span>'))
        out.append(("Amount", f'<span class="num">{plain(o["poa"], 6)}</span> <span class="unit">POA</span> for <span class="num">{plain(o["want"], 6)}</span> <span class="unit">{asset}</span>'
                    + (f' <span class="dim small">· taker gets {plain(net, 6)} POA after the {fee * 100:g}% fee</span>' if net else "")))
        from .swaprefund import state_html, held_detail_rows
        # 1.26.463: held offers get Payment landed and attestation counts as their own rows, so those tags stay off the Offer cell
        held = o.get("status") == "held" or o.get("state_label") == "Pending"
        o2 = dict(o)
        if held and (o.get("payment_landed") is not None or o.get("payment_landed_at")):
            o2.pop("warning", None)
        from . import swapv2 as _SV2
        has_v2_ap = bool(_SV2.swap_v2_on() and o.get("version") == 2 and isinstance(o.get("attestation_progress"), dict))
        out.append(("Offer", f'{net_logo(ch)}<b>POA / {asset}</b> {state_html(o2, counts=not (held or has_v2_ap))}'
                    f'<div class="mono wrap small">{E(oid)}</div>'))
        if held:
            out.extend(held_detail_rows(o))
        out.extend(_v2_extra_rows(o, oid, ch, held, include_proof=not bool(pr.get("ref")), include_intents=False))
        out.extend(fill_party_rows(o, ev, nm))
        out.extend(take_rows(o))
    elif oid:
        out.append(("Offer", f'<span class="mono wrap">{E(oid)}</span>'))
    if pr.get("ref"):
        ch = (pr.get("chain") or "").lower()
        out.append(("Payment", f'{net_logo(ch)}{_ext(ch, pr["ref"], tx=True)}'))
    return out
