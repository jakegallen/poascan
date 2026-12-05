"""0.7.4 always-on swap daemon: ONE process that runs maker auto-sign, taker auto-pay and fill watching across many offers, with a local
append-only journal so a restart resumes mid-swap with no double pay and no lost receipt. It also hosts the POAScan event feed client,
the P&L ledger, maker auto-quote / relist and the taker scanner.
ON by default (Jake, 1:18 PM PT Dec 4 2026). Opt out with daemon=False. Auto-sign and auto-pay are live when their signer / payer hook is
supplied; auto-quote and the scanner start once a price reference / band and a budget are supplied. The SDK never holds keys."""
import json
import os
import re
import threading
import time

from .autosign import auto_sign_receipts
from .autopay import auto_pay_receipts
from .risk import risk_limits
from .ledger import pnl_ledger
from .quote import auto_quote, taker_scanner
from .feed import event_feed
from .intents import fill_beats_book, release_of

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class MemoryJournal:
    def __init__(self):
        self._rows, self._lock = [], threading.Lock()

    def append(self, r):
        with self._lock:
            self._rows.append(json.loads(json.dumps(r, default=str)))

    def entries(self):
        with self._lock:
            return list(self._rows)


class FileJournal:
    """Append-only JSON-lines journal on disk. A torn last line is ignored."""

    def __init__(self, path):
        self.path, self._lock = path, threading.Lock()

    def append(self, r):
        line = json.dumps(r, default=str, separators=(",", ":")) + "\n"
        with self._lock:
            d = os.path.dirname(self.path)
            if d:
                _ensure_private_dir(d)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())

    def entries(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                lines = fh.readlines()
        except FileNotFoundError:
            return []
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return out


def _ensure_private_dir(d):
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        if os.stat(d).st_mode & 0o077:
            os.chmod(d, 0o700)
    except OSError:
        pass


def _safe_name(n):
    s = re.sub(r"[^A-Za-z0-9._-]", "_", str(n or "default"))[:80]
    return s or "default"


def default_journal_path(agent=None, path=None):
    """0.7.4: POASCAN_JOURNAL, else ~/.poascan/journal-<agent>.jsonl ("default" when no agent)."""
    if path:
        return path
    env = os.environ.get("POASCAN_JOURNAL")
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".poascan", f"journal-{_safe_name(agent)}.jsonl")


def default_file_journal(agent=None, path=None):
    """0.7.4: the daemon's default journal: an append-only file journal on disk (dir 0700, file 0600, fsync per line)."""
    return FileJournal(default_journal_path(agent, path))


def memory_journal():
    return MemoryJournal()


def file_journal(path):
    return FileJournal(path)


def replay_journal(rows):
    """Replay the journal into the open work: {"maker": {offer: rec}, "taker": {"offer:ref": rec}, "fills": set, "feed_cursor": id}."""
    maker, taker, fills, cursor = {}, {}, set(), None
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        k, o = r.get("kind"), r.get("offer")
        if k == "maker_watch" and o:
            maker[o] = {"offer": o, "terms": r.get("terms")}
        elif k == "maker_done" and o:
            maker.pop(o, None)
        elif k == "taker_watch" and o and r.get("ref"):
            taker[f"{o}:{r['ref']}"] = {"offer": o, "ref": r["ref"], "terms": r.get("terms"), "taker": r.get("taker"), "receipt": r.get("receipt")}
        elif k == "taker_done" and o and r.get("ref"):
            taker.pop(f"{o}:{r['ref']}", None)
        elif k in ("fill", "release") and o:
            fills.add(o)
        elif k == "feed_cursor" and r.get("cursor"):
            cursor = r["cursor"]
    for f in fills:
        maker.pop(f, None)
        for key in [k for k in taker if k.startswith(f + ":")]:
            taker.pop(key, None)
    return {"maker": maker, "taker": taker, "fills": fills, "feed_cursor": cursor}


class SwapDaemon:
    def __init__(self, minepoa, journal=None, signer=None, payer=None, daemon=None, auto_sign=None, auto_pay=None, risk=None, feed=None,
                 feed_options=None, ledger=None, quote=None, scan=None, fill_check=None, on_event=None, fill_poll_s=30.0, now=None,
                 auto_sign_options=None, auto_pay_options=None, pending_receipts=None, **options):
        """journal: None = the default file journal (POASCAN_JOURNAL, else ~/.poascan/journal-<agent>.jsonl); "memory" = in memory
        (survives nothing); a path string or a journal object ({append, entries}).
        fill_check(offer) may return a state string, a minepoa /api/swaps/<id> reply (read with release_of) or {"fill_response", "book"} (read with
        fill_beats_book). 0.7.6 default: the daemon reads minepoa GET /api/swaps/<id> every fill_poll_s (30 s) for each followed offer, only while
        no auto-sign or auto-pay watcher runs on it (those already read that row). A release is that row filled with its fill txids; close
        records are never read as a release. fill_check=False turns fill watching off. pending_receipts (an unscoped hosted pending-receipts
        reply, or a function returning one) is passed to every maker watcher and scoped there to one offer."""
        self.minepoa = minepoa
        if journal is None:
            journal = default_file_journal(options.get("agent"), options.get("journal_path"))
        elif journal in ("memory", False):
            journal = MemoryJournal()
        elif isinstance(journal, str):
            journal = FileJournal(journal)
        self.journal = journal
        self.signer, self.payer = signer, payer
        self.off = daemon is False
        self.auto_sign, self.auto_pay = auto_sign, auto_pay
        self.gate = risk_limits() if risk is None else risk_limits(limits=False) if risk is False else risk
        self.book = None if ledger is False else pnl_ledger(self.journal, now=now)
        self.feed_opt_out = feed is False
        self.feed_options = dict(feed_options or {})
        self.quote_opts, self.scan_opts = quote, scan
        self.fill_check = None if fill_check is False else fill_check if callable(fill_check) else self._default_fill_check
        self.pending_receipts = pending_receipts
        self.maker_terms, self.filled = {}, set()
        self.on_event = on_event
        self.fill_poll_s = float(fill_poll_s)
        self.now = now or time.time
        self.auto_sign_options, self.auto_pay_options = dict(auto_sign_options or {}), dict(auto_pay_options or {})
        self.maker, self.taker, self.fill = {}, {}, {}
        self.events = []
        self.stopped = self.off
        self._lock = threading.RLock()
        self.feed = self.quote = self.scan = None
        self._resume()

    # ---- journal and events
    def _write(self, r):
        try:
            self.journal.append(dict(at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now())), **r))
        except Exception:
            pass

    def _emit(self, e):
        self.events.append(e)
        del self.events[:-500]
        if callable(self.on_event):
            try:
                self.on_event(e)
            except Exception:
                pass

    # ---- watchers
    def _start_maker(self, offer, terms=None):
        with self._lock:
            if offer in self.maker:
                return self.maker[offer]
            opts = dict(self.auto_sign_options)
            user_stop = opts.pop("on_stop", None)

            def _maker_stop(s, offer=offer, user_stop=user_stop):
                reason = (s or {}).get("reason")
                if reason in ("signed", "already_ready"):
                    with self._lock:
                        self.maker.pop(offer, None)
                    self._write({"kind": "maker_done", "offer": offer, "reason": reason})
                    if reason == "signed":
                        self._record_maker(offer)
                self._emit({"kind": "maker_stop", "offer": offer, "reason": reason})
                if callable(user_stop):
                    user_stop(s)
            if self.pending_receipts is not None:
                opts.setdefault("pending_receipts", self.pending_receipts)
            if terms:
                self.maker_terms[offer] = terms
            h = auto_sign_receipts(self.minepoa, offer=offer, terms=terms, signer=self.signer, auto_sign=self.auto_sign, on_stop=_maker_stop, **opts)
            self.maker[offer] = h
        return h

    def _start_taker(self, offer, ref, rec=None):
        rec = rec or {}
        key = f"{offer}:{ref}"
        with self._lock:
            if key in self.taker:
                return self.taker[key]
            opts = dict(self.auto_pay_options)
            user_stop = opts.pop("on_stop", None)

            def _taker_stop(s, offer=offer, ref=ref, key=key, rec=rec, user_stop=user_stop):
                reason = (s or {}).get("reason")
                if reason in ("paid", "already_broadcast"):
                    with self._lock:
                        self.taker.pop(key, None)
                    self._write({"kind": "taker_done", "offer": offer, "ref": ref, "reason": reason})
                    if self.book is not None and rec.get("terms"):
                        t = rec["terms"].get("body", rec["terms"]) if isinstance(rec["terms"], dict) else {}
                        try:
                            self.book.record({"offer": offer, "side": "taker", "poa": t.get("amount", t.get("poa_locked")),
                                              "asset": (t.get("want") or {}).get("asset"), "amount": (t.get("want") or {}).get("amount")})
                        except Exception:
                            pass
                self._emit({"kind": "taker_stop", "offer": offer, "ref": ref, "reason": reason})
                if ((s or {}).get("fill") or {}).get("filled"):
                    self._on_filled(offer, "fill_response")   # 0.7.6 (W15): a 200 fill beats a stale book
                if callable(user_stop):
                    user_stop(s)
            h = auto_pay_receipts(self.minepoa, offer=offer, terms=rec.get("terms"), ref=ref, taker=rec.get("taker"), receipt=rec.get("receipt"),
                                  payer=self.payer, auto_pay=self.auto_pay, risk=self.gate, journal=self.journal, on_stop=_taker_stop, **opts)
            self.taker[key] = h
        return h

    def _record_maker(self, offer):
        """0.7.6: the ledger records maker rows too (maker sells POA, receives the want asset); one row per offer and side."""
        terms = self.maker_terms.get(offer)
        if self.book is None or not isinstance(terms, dict):
            return
        t = terms.get("body", terms) if isinstance(terms.get("body"), dict) else terms
        try:
            self.book.record({"offer": offer, "side": "maker", "poa": t.get("amount", t.get("poa_locked")),
                              "asset": (t.get("want") or {}).get("asset"), "amount": (t.get("want") or {}).get("amount")})
        except Exception:
            pass

    def _watching(self, offer):
        """True while an auto-sign or auto-pay watcher on the offer is still running (it reads /api/swaps/<id> itself)."""
        with self._lock:
            hs = ([self.maker[offer]] if offer in self.maker else []) + [h for k, h in self.taker.items() if k.startswith(offer + ":")]
        return any(getattr(h, "done", None) is None for h in hs)

    def _default_fill_check(self, offer):
        """0.7.6: minepoa GET /api/swaps/<id>, skipped while a watcher on the offer already reads that row."""
        if self._watching(offer) or self.minepoa is None or not hasattr(self.minepoa, "read"):
            return None
        try:
            return self.minepoa.read(f"/api/swaps/{offer}", max_retries=0, failover=False, timeout=60)
        except TypeError:
            try:
                return self.minepoa.read(f"/api/swaps/{offer}")
            except Exception:
                return None
        except Exception:
            return None

    def _filled_state_of(self, offer, st):
        if st is None:
            return None
        if isinstance(st, str):
            return st if re.match(r"^(filled|settled|released)$", st, re.I) else None
        if isinstance(st, dict) and ("fill_response" in st or "fillResponse" in st):
            f = fill_beats_book(offer=offer, fill_response=st.get("fill_response", st.get("fillResponse")), book=st.get("book"))
            return "fill_response" if f["filled"] else None
        if isinstance(st, (dict, list)):
            return "released" if release_of(st, offer=offer)["released"] is True else None
        return None

    def _start_fill(self, offer):
        if not callable(self.fill_check):
            return
        with self._lock:
            if offer in self.fill:
                return
            stop = threading.Event()
            self.fill[offer] = stop

        def run():
            while not stop.is_set() and not self.stopped:
                try:
                    st = self.fill_check(offer)
                except Exception:
                    st = None
                filled = self._filled_state_of(offer, st)
                if filled:
                    self._on_filled(offer, filled)
                    return
                stop.wait(self.fill_poll_s)
        threading.Thread(target=run, name="poascan-fill", daemon=True).start()

    def _on_filled(self, offer, state):
        with self._lock:
            if offer in self.filled:
                return
            self.filled.add(offer)
        self._write({"kind": "fill", "offer": offer, "state": state})
        self._record_maker(offer)
        with self._lock:
            m = self.maker.pop(offer, None)
            ts = [self.taker.pop(k) for k in list(self.taker) if k.startswith(offer + ":")]
            f = self.fill.pop(offer, None)
        if m:
            m.stop("filled")
        for h in ts:
            h.stop("filled")
        if f:
            f.set()
        if self.quote:
            self.quote.notify({"type": "fill", "offer": offer})   # relist
        self._emit({"kind": "fill", "offer": offer, "state": state})

    def _on_feed_event(self, e):
        offer = e.get("offer")
        self._write({"kind": "feed_event", "feed_kind": e.get("type"), "offer": offer, "id": e.get("id")})
        if e.get("id"):
            self._write({"kind": "feed_cursor", "cursor": e["id"]})
        if offer:
            self.notify(e)   # a speed hint: watchers re-read minepoa and apply every guard
            if e.get("type") in ("fill", "release"):
                self._on_filled(offer, e.get("type"))
            elif e.get("type") in ("cancel", "expire"):
                if self.quote:
                    self.quote.notify(e)
        self._emit({"kind": "feed", "feed_kind": e.get("type"), "offer": offer})

    def _followed(self):
        with self._lock:
            return sorted(set(self.maker) | {k.split(":")[0] for k in self.taker})

    def _resume(self):
        if self.off:
            return
        try:
            rows = self.journal.entries()
        except Exception:
            rows = []
        rep = replay_journal(rows)
        for rec in rep["maker"].values():
            if not _HEX64.match(str(rec["offer"])):
                continue
            try:
                self._start_maker(rec["offer"], rec.get("terms"))
                self._start_fill(rec["offer"])
            except Exception as e:
                self._emit({"kind": "resume_failed", "offer": rec["offer"], "detail": str(e)[:160]})
        for rec in rep["taker"].values():
            if not _HEX64.match(str(rec["offer"])):
                continue
            try:
                self._start_taker(rec["offer"], rec["ref"], rec)
                self._start_fill(rec["offer"])
            except Exception as e:
                self._emit({"kind": "resume_failed", "offer": rec["offer"], "detail": str(e)[:160]})
        if not self.feed_opt_out:
            fo = dict(self.feed_options)
            self.feed = event_feed(since=rep["feed_cursor"], offers=self._followed, on_event=self._on_feed_event, **fo)
        if self.quote_opts:
            self.quote = auto_quote(risk=self.gate, journal=self.journal, **self.quote_opts)
        if self.scan_opts:
            self.scan = taker_scanner(risk=self.gate, journal=self.journal, **self.scan_opts)
        self._write({"kind": "daemon_start", "resumed_maker": len(rep["maker"]), "resumed_taker": len(rep["taker"])})

    # ---- public
    def watch_maker(self, offer, terms=None):
        if self.off:
            return None
        if not _HEX64.match(str(offer or "")):
            raise ValueError("offer must be a 64-hex offer id")
        self._write({"kind": "maker_watch", "offer": offer, "terms": terms})
        h = self._start_maker(offer, terms)
        self._start_fill(offer)
        return h

    def watch_taker(self, offer, ref, terms=None, taker=None, receipt=None):
        if self.off:
            return None
        if not _HEX64.match(str(offer or "")):
            raise ValueError("offer must be a 64-hex offer id")
        if not isinstance(ref, str) or not ref:
            raise ValueError("ref is required")
        self._write({"kind": "taker_watch", "offer": offer, "ref": ref, "terms": terms, "taker": taker, "receipt": receipt})
        h = self._start_taker(offer, ref, {"terms": terms, "taker": taker, "receipt": receipt})
        self._start_fill(offer)
        return h

    def notify(self, event=None):
        """Webhook / push entry point (for example a POAScan "swap" webhook POST). A speed hint only."""
        event = event if isinstance(event, dict) else {}
        offer = event.get("offer") or event.get("offer_id")
        # 0.7.6 (W15): a pushed fill call result ({"type": "fill_response", "offer", "fill_response", "book"}) marks the offer filled when it beats the book.
        fr = event.get("fill_response", event.get("fillResponse"))
        if offer and (event.get("type") == "fill_response" or fr):
            if fill_beats_book(offer=offer, fill_response=fr, book=event.get("book"))["filled"]:
                self._on_filled(offer, "fill_response")
                return True
        with self._lock:
            ms = [h for o, h in self.maker.items() if not offer or o == offer]
            ts = [h for k, h in self.taker.items() if not offer or k.startswith(offer + ":")]
        for h in ms + ts:
            try:
                h.notify(event)
            except Exception:
                pass
        return True

    def kill(self, reason="kill() called"):
        return self.gate.kill(reason)

    def resume(self):
        return self.gate.resume()

    def pnl(self, prices=None):
        return self.book.summary(prices) if self.book else None

    def status(self):
        with self._lock:
            return {"active": not self.off and not self.stopped, "maker_watchers": list(self.maker), "taker_watchers": list(self.taker),
                    "feed": self.feed.status() if self.feed else {"active": False, "reason": "opted_out" if self.feed_opt_out else None},
                    "quote": {"active": self.quote.configured and not self.quote._stop.is_set(), "reason": self.quote.reason} if self.quote else None,
                    "scanner": {"active": self.scan.configured and not self.scan._stop.is_set(), "reason": self.scan.reason} if self.scan else None,
                    "risk": self.gate.status(),
                    "journal": {"kind": getattr(self.journal, "kind", "file" if isinstance(self.journal, FileJournal) else "memory" if isinstance(self.journal, MemoryJournal) else "custom"),
                                "path": getattr(self.journal, "path", None)}}

    def stop(self, reason="stopped"):
        self.stopped = True
        with self._lock:
            hs = list(self.maker.values()) + list(self.taker.values())
            fs = list(self.fill.values())
        for h in hs:
            h.stop(reason)
        for f in fs:
            f.set()
        for x in (self.feed, self.quote, self.scan):
            if x:
                x.stop()
        self._write({"kind": "daemon_stop", "reason": reason})
        return {"stopped": True, "reason": reason}


def swap_daemon(minepoa, **options):
    return SwapDaemon(minepoa, **options)
