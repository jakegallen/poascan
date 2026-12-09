"""1.26.464: swap take history as the explorer shows it. minepoa's per-offer takes {registered, released, lapsed_unsigned, other,
pending, last_take_ts} and take_path (hosted, node or self_custody) arrive on each /api/v1/swaps row; this module only formats them.
Read only: POAScan has no take or swap buttons."""
from html import escape as E
from .ui import rel, addr_link, na, card, table, poa

PATH_LABEL = {"hosted": "Hosted", "node": "Node", "self_custody": "Self-custody"}
PAGE = 20

def HEAD():
    """The lazy maker-record script (static/mrec.js, cache busted by its hash). Pages that show a record add it to their head."""
    import hashlib, os
    try: v = hashlib.sha256(open(os.path.join(os.path.dirname(__file__), "..", "static", "mrec.js"), "rb").read()).hexdigest()[:10]
    except OSError: v = "0"
    return f'<script src="/static/mrec.js?v={v}" defer></script>'

def path_html(tp):
    return E(PATH_LABEL[tp]) if tp in PATH_LABEL else '<span class="na">···</span>'

def chips(t, last=True):
    """Counts as tags, nonzero outcomes only (released, lapsed unsigned, pending, other), then the last take time. A registered
    count of 0 reads None; no data at all reads ···."""
    if not isinstance(t, dict): return '<span class="na">···</span>'
    reg = t.get("registered")
    out = []
    for k, label, cls in (("released", "released", "tag ok"), ("lapsed_unsigned", "lapsed unsigned", "tag warn"), ("pending", "pending", "tag"), ("other", "other", "tag")):
        v = t.get(k)
        if isinstance(v, int) and v > 0: out.append(f'<span class="{cls}">{v:,} {label}</span>')
    if not out:
        out.append(f'<span class="tag">{reg:,} registered</span>' if isinstance(reg, int) and reg > 0 else '<span class="na">None</span>')
    s = " ".join(out)
    if last and t.get("last_take_ts"): s += f' <span class="dim">{rel(t["last_take_ts"])}</span>'
    return s

def has_takes(r):
    t = r.get("takes")
    return isinstance(t, dict) and isinstance(t.get("registered"), int) and t["registered"] > 0

def detail_rows(o):
    """Offer detail rows: Takes (counts, last take, the path when published). Empty when the row carries no takes."""
    t = o.get("takes")
    if not isinstance(t, dict): return []
    s = chips(t)
    if o.get("take_path") in PATH_LABEL: s += f' <span class="tag">{E(PATH_LABEL[o["take_path"]])}</span>'
    return [("Takes", s)]

def takes_rows(rows, offset=0):
    """Offers with at least one registered take, newest take first. (page rows, total, offset), 20 a page."""
    rs = [r for r in rows if has_takes(r)]
    rs.sort(key=lambda r: (-int((r.get("takes") or {}).get("last_take_ts") or 0), r.get("offer_id") or ""))
    total = len(rs); off = max(0, int(offset or 0))
    if total and off >= total: off = (total - 1) // PAGE * PAGE
    return rs[off:off + PAGE], total, off

def takes_card(offers, offset=0, names=None):
    """The /swaps Takes card: every offer with a take on record, whatever its state."""
    from .govhub import pager
    from .swaprefund import state_html
    from . import makerrec as MR
    rows, total, off = takes_rows(offers, offset)
    if not rows: return card("History", na("No takes yet."), id="takes")
    def offer(r):
        o = r.get("offer_id") or ""
        return f'<a class="mono" href="/tx/{E(o)}">{E(o[:10])}</a>' if o else "···"
    body = table(["Offer", "Maker", "State", "Takes", "Path", "Record"],
                 [[offer(r), addr_link(r.get("maker"), names, (6, 4)) if r.get("maker") else "···", state_html(r), chips(r.get("takes")),
                   path_html(r.get("take_path")), MR.html(r["maker"], "rate") if r.get("maker") else "···"] for r in rows],
                 cls="wrapt", pri=[0, 2, 3])
    pg = pager(total, off, lambda o: "/swaps" + (f"?toffset={o}" if o else "") + "#takes")
    return card("History", body + pg, id="takes")

def maker_card(a):
    """Address page: this address as a maker, 10 closes. '' when it never made an offer (read from the swap API's cached list)."""
    from . import swapclient as SC, makerrec as MR
    try:
        if not any(r.get("maker") == a for r in (SC.offers() or [])): return ""
    except Exception:
        return ""
    return card("Record", MR.html(a, "kv"), id="maker")
