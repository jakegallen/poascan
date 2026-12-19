"""0.7.4 maker auto-quote / relist and taker scanner. OFF until configured: each one starts on its own once the owner supplies a price
reference (or band) and a budget, with no separate toggle. Opt out explicitly with auto_quote=False / scanner=False.
Every new offer and take passes the risk gate (caps, kill switch) first. The SDK posts and takes only through caller-supplied hooks
(post(spec), take(offer)): it never holds keys."""
import re
import threading
import time
from datetime import datetime, timezone

from .risk import risk_limits

AUTO_QUOTE_POLL_S = 60.0
SCANNER_POLL_S = 30.0
_DP = {"SOL": 9, "ETH": 18}


def _num(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _iso(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _gate(risk):
    return risk_limits() if risk is None else risk_limits(limits=False) if risk is False else risk


class _Handle:
    """Background loop with stop() and notify()."""

    def __init__(self, loop, configured, off, background=True):
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.done = None
        self.configured, self.reason = configured, off
        self.events = []
        self._state = {}
        self._thread = None

        def run():
            self.done = loop(self)
        if configured and background:
            self._thread = threading.Thread(target=run, name="poascan-quote", daemon=True)
            self._thread.start()
        elif not background and configured:
            run()
        else:
            self.done = {"stopped": True, "reason": off, "ticks": 0}

    def sleep(self, s):
        self._wake.wait(max(0.0, s))
        self._wake.clear()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(10)
        return self.done

    def notify(self, event=None):
        self._wake.set()
        return True

    def wait(self, timeout=None):
        if self._thread is not None:
            self._thread.join(timeout)
        return self.done

    def emit(self, kind, now, **ev):
        e = dict(kind=kind, at=_iso(now()), **ev)
        self.events.append(e)
        del self.events[:-500]
        return e


def quote_plan(reference=None, budget_poa=None, spread_bp=100, size_poa=None, sold_poa=0, open_offers=0, max_offers=1, asset="SOL"):
    """Pure quote plan. reference: price of 1 POA in the want asset; spread_bp (100 = 1%) is added on top. budget_poa: total POA to sell."""
    ref, budget = _num(reference), _num(budget_poa)
    if ref is None or ref <= 0 or budget is None or budget <= 0:
        return {"configured": False, "reason": "needs a price reference and a budget", "offers": []}
    price = ref * (1 + (_num(spread_bp) or 0) / 10000)
    size = _num(size_poa) or budget
    left = budget - (_num(sold_poa) or 0)
    slots = max(0, int(_num(max_offers) or 1) - int(_num(open_offers) or 0))
    dp = min(_DP.get(str(asset).upper(), 9), 9)
    offers = []
    for _ in range(slots):
        if left <= 0:
            break
        poa = min(size, left)
        want = round(poa * price, dp)
        if not want > 0:
            break
        offers.append({"poa": poa, "asset": str(asset).upper(), "want_amount": want, "price": price})
        left -= poa
    return {"configured": True, "reason": None if offers else ("budget used" if slots else "max offers open"), "offers": offers, "price": price}


def auto_quote(post=None, list_open=None, reference=None, budget=None, spread_bp=100, size_poa=None, max_offers=1, asset="SOL", expires_s=3600,
               risk=None, usd_of=None, journal=None, auto_quote=None, poll_s=AUTO_QUOTE_POLL_S, on_posted=None, on_skip=None, now=None, offer_state=None,
               background=True):
    """Maker auto-quote and relist. OFF until reference and budget are supplied (and post is given); then on, no separate toggle."""
    gate = _gate(risk)
    now = now or time.time
    configured = auto_quote is not False and reference is not None and (_num(budget) or 0) > 0 and callable(post)
    off = "opted_out" if auto_quote is False else None if configured else "not_configured"
    posted = {}

    def ref_now():
        try:
            return _num(reference() if callable(reference) else reference)
        except Exception:
            return None

    def tick(h):
        h._state["ticks"] = h._state.get("ticks", 0) + 1
        if callable(list_open):
            try:
                open_ = list_open()
            except Exception:
                open_ = None
        else:
            open_ = []
        if open_ is None:
            e = h.emit("skip", now, reason="open_unreadable")
            on_skip and on_skip(e)
            return
        open_ids = {o if isinstance(o, str) else (o.get("offer_id") or o.get("id") or o.get("offer")) for o in open_ if o is not None}
        if callable(offer_state):
            for oid, poa in list(posted.items()):
                if oid in open_ids:
                    continue
                try:
                    st = offer_state(oid)
                except Exception:
                    st = None
                if st and re.match(r"^(filled|settled|released)$", str(st), re.I):
                    h._state["sold_poa"] = h._state.get("sold_poa", 0) + poa
                    posted.pop(oid, None)
                elif st and re.match(r"^(cancelled|canceled|expired|delisted|refunded)$", str(st), re.I):
                    posted.pop(oid, None)
        reserved = sum(posted.values())
        plan = quote_plan(ref_now(), budget, spread_bp, size_poa, h._state.get("sold_poa", 0) + reserved, len(open_), max_offers, asset)
        if not plan["configured"]:
            e = h.emit("skip", now, reason="reference_unavailable")
            on_skip and on_skip(e)
            return
        for o in plan["offers"]:
            spec = dict(o, expires_s=expires_s, reference=ref_now(), spread_bp=spread_bp)
            usd = None
            if callable(usd_of):
                try:
                    usd = usd_of(spec)
                except Exception:
                    usd = None
            rc = gate.check({"kind": "offer", "usd": usd, "asset": "POA", "amount": o["poa"], "open_offers": len(open_)})
            if not rc["ok"]:
                e = h.emit("skip", now, reason="kill_switch" if rc["killed"] else "risk_limit", reasons=rc["reasons"])
                on_skip and on_skip(e)
                return
            try:
                res = post(spec)
            except Exception as err:
                e = h.emit("skip", now, reason="post_failed", detail=str(err)[:160])
                on_skip and on_skip(e)
                return
            oid = res if isinstance(res, str) else (res.get("offer") or res.get("offer_id") or res.get("id")) if isinstance(res, dict) else None
            if oid:
                posted[oid] = o["poa"]
            else:
                h._state["sold_poa"] = h._state.get("sold_poa", 0) + o["poa"]
            gate.record({"kind": "offer", "usd": usd, "asset": "POA", "amount": o["poa"], "offer": oid})
            if journal is not None and callable(getattr(journal, "append", None)):
                try:
                    journal.append(dict(kind="quote_posted", offer=oid, at=_iso(now()), **spec))
                except Exception:
                    pass
            e = h.emit("posted", now, offer=oid, spec=spec)
            on_posted and on_posted(e)

    def loop(h):
        if journal is not None and callable(getattr(journal, "entries", None)):
            try:
                for r in journal.entries() or []:
                    if isinstance(r, dict) and r.get("kind") == "quote_posted" and r.get("offer"):
                        posted.setdefault(r["offer"], _num(r.get("poa")) or 0)
            except Exception:
                pass
        while not h._stop.is_set():
            tick(h)
            if h._stop.is_set():
                break
            h.sleep(max(10.0, float(poll_s or AUTO_QUOTE_POLL_S)))
        return {"stopped": True, "reason": "stopped", "ticks": h._state.get("ticks", 0), "sold_poa": h._state.get("sold_poa", 0)}
    return _Handle(loop, configured, off, background)


def _asks(book):
    b = book.get("body") if isinstance(book, dict) and isinstance(book.get("body"), dict) else book
    out = []
    if isinstance(b, list):
        return [x for x in b if isinstance(x, dict)]
    if isinstance(b, dict):
        for p in b.get("pairs") or []:
            if isinstance(p, dict):
                out += [a for a in p.get("asks") or [] if isinstance(a, dict)]
        for k in ("asks", "offers"):
            if isinstance(b.get(k), list):
                out += [a for a in b[k] if isinstance(a, dict)]
    return out


def _ask_want(a):
    return _num(a.get("want_amount") if a.get("want_amount") is not None else (a.get("want") or {}).get("amount") if isinstance(a.get("want"), dict) else None)


def scan_book(book, band=None, budget=None, spent=0, taken=None):
    """Pure book scan: asks inside band {"asset", "max_price", "min_price"?} and the remaining budget, cheapest first."""
    band = band or {}
    mx = _num(band.get("max_price", band.get("maxPrice")))
    mn = _num(band.get("min_price", band.get("minPrice"))) or 0
    b = _num(budget)
    if mx is None or b is None or b <= 0:
        return {"configured": False, "reason": "needs a price band and a budget", "picks": []}
    want = str(band.get("asset")).upper() if band.get("asset") else None
    cands = []
    for a in _asks(book):
        poa = _num(a.get("poa") if a.get("poa") is not None else a.get("poa_amount", a.get("amount")))
        cost = _ask_want(a)
        if not poa or cost is None:
            continue
        w = a.get("want") if isinstance(a.get("want"), dict) else {}
        asset = str(a.get("want_asset") or w.get("asset") or a.get("asset") or "").upper() or None
        oid = a.get("offer_id") or a.get("id") or a.get("offer")
        price = cost / poa
        st = str(a.get("state") or a.get("status") or "open").lower()
        if not oid or price > mx or price < mn or (want and asset and asset != want) or (taken and oid in taken) or st not in ("open", "live"):
            continue
        cands.append({"ask": a, "id": oid, "price": price, "asset": asset, "cost": cost})
    cands.sort(key=lambda c: c["price"])
    left, picks = b - (_num(spent) or 0), []
    for c in cands:
        if c["cost"] > left:
            continue
        picks.append(c)
        left -= c["cost"]
    return {"configured": True, "reason": None if picks else "nothing inside the band and budget", "picks": picks, "left": left}


def taker_scanner(book=None, take=None, band=None, budget=None, risk=None, usd_of=None, journal=None, scanner=None, poll_s=SCANNER_POLL_S,
                  on_taken=None, on_skip=None, now=None, background=True):
    """Taker scanner: watch the book and take offers inside the band and budget through take(ask). OFF until band and budget are supplied."""
    gate = _gate(risk)
    now = now or time.time
    configured = scanner is not False and _num((band or {}).get("max_price", (band or {}).get("maxPrice"))) is not None and (_num(budget) or 0) > 0 \
        and callable(take) and callable(book)
    off = "opted_out" if scanner is False else None if configured else "not_configured"
    taken = set()

    def tick(h):
        h._state["ticks"] = h._state.get("ticks", 0) + 1
        try:
            b = book()
        except Exception:
            e = h.emit("skip", now, reason="book_unreadable")
            on_skip and on_skip(e)
            return
        for c in scan_book(b, band, budget, h._state.get("spent", 0), taken)["picks"]:
            usd = None
            if callable(usd_of):
                try:
                    usd = usd_of(c["ask"])
                except Exception:
                    usd = None
            rc = gate.check({"kind": "take", "usd": usd, "asset": c["asset"] or (str(band.get("asset")).upper() if band.get("asset") else None), "amount": c["cost"]})
            if not rc["ok"]:
                e = h.emit("skip", now, reason="kill_switch" if rc["killed"] else "risk_limit", offer=c["id"], reasons=rc["reasons"])
                on_skip and on_skip(e)
                return
            taken.add(c["id"])
            h._state["spent"] = h._state.get("spent", 0) + c["cost"]
            if journal is not None and callable(getattr(journal, "append", None)):
                try:
                    journal.append({"kind": "scanner_take", "offer": c["id"], "cost": c["cost"], "price": c["price"], "asset": c["asset"], "at": _iso(now())})
                except Exception:
                    pass
            try:
                res = take(c["ask"])
            except Exception as err:
                e = h.emit("skip", now, reason="take_failed", offer=c["id"], detail=str(err)[:160])
                on_skip and on_skip(e)
                continue
            gate.record({"kind": "take", "usd": usd, "asset": c["asset"], "amount": c["cost"], "offer": c["id"]})
            e = h.emit("taken", now, offer=c["id"], price=c["price"], cost=c["cost"])
            on_taken and on_taken(e, res, c["ask"])

    def loop(h):
        if journal is not None and callable(getattr(journal, "entries", None)):
            try:
                for r in journal.entries() or []:
                    if isinstance(r, dict) and r.get("kind") == "scanner_take":
                        taken.add(r.get("offer"))
                        h._state["spent"] = h._state.get("spent", 0) + (_num(r.get("cost")) or 0)
            except Exception:
                pass
        while not h._stop.is_set():
            tick(h)
            if h._stop.is_set():
                break
            h.sleep(max(10.0, float(poll_s or SCANNER_POLL_S)))
        return {"stopped": True, "reason": "stopped", "ticks": h._state.get("ticks", 0), "spent": h._state.get("spent", 0)}
    return _Handle(loop, configured, off, background)
