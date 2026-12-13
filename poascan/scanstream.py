"""WS13 Agent event stream, pure core (spec poascan PR 323 section 13).

GET /api/v1/stream (SSE) for new txs, closes, notices, releases and swap status changes, behind
POASCAN_STREAM_V2 (default off). This module is the pure, keyless core: an in-memory ring of the last
RING_MAX events with monotonic integer ids, resume by Last-Event-ID (an id before the retained window
yields event: reset), and an emit-and-close SSE body that matches the swap events feed and POASwap item
14 (PR 219) conventions (a version frame and a hb comment) so the SDK has one stream reader.

Nothing here is wired: no app route, OpenAPI path or MCP tool, so the served surface is byte-identical
flag on or off. Route wiring (flag on serves, flag off returns 404) and the indexer hook that emits on
new rows land in a separate reviewed slice. No upstream read: prime_from_db() assembles events from rows
the indexer already stores (txs activity, epoch closes, notices, the release blob). This pure core never
imports the swap module or reads its tables: the swap module enters POAScan only via host.py, so swap
status changes are read through the swap events API (events.events in poascan/swap/events.py) by the
wiring slice and passed in to prime_from_db() as swaps."""
import json, os, threading, time

STREAM_VERSION = 1
RING_MAX = 2000               # the last N events kept for resume; spec section 13
HB_EVERY_S = 15               # the stream sends a hb comment every 15 s
RETRY_MS = 15000              # client reconnect hint, aligned to the hb cadence
SKEW_S = 300                  # tolerate a small forward clock skew on source timestamps
WINDOW_S = 24 * 3600          # default floor for a cold prime: the last 24 h of stored rows
EVENT_TYPES = ("tx", "close", "notice", "release", "swap")
_ORDER = {t: i for i, t in enumerate(EVENT_TYPES)}

# txs rows that count as agent activity on this feed, mirroring poascan/livehub.py _feed and views.
TX_TYPES = ("challenge", "attest-batch", "grade-sealed", "join")


def flag_on():
    return os.environ.get("POASCAN_STREAM_V2", "0") in ("1", "true")


def parse_id(v):
    """Last-Event-ID (a monotonic integer) or None. A non-positive or unparseable value is None."""
    if v is None:
        return None
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


class Ring:
    """Thread-safe ring of the last maxlen events. ids are monotonic from 1 and never reused."""

    def __init__(self, maxlen=RING_MAX):
        self.maxlen = max(1, int(maxlen))
        self._lock = threading.Lock()
        self._buf = []            # oldest..newest, each dict(id, event, data, ts)
        self._next = 1

    def emit(self, event, data, ts=None):
        if event not in EVENT_TYPES:
            raise ValueError("unknown event type: %r" % (event,))
        with self._lock:
            e = {"id": self._next, "event": event, "data": data,
                 "ts": int(time.time() if ts is None else ts)}
            self._next += 1
            self._buf.append(e)
            if len(self._buf) > self.maxlen:
                del self._buf[:len(self._buf) - self.maxlen]
            return e["id"]

    def head(self):
        with self._lock:
            return self._next - 1

    def oldest(self):
        with self._lock:
            return self._buf[0]["id"] if self._buf else None

    def since(self, last_id):
        """(reset, events). A fresh reader (last_id None or <=0) gets the whole retained ring with reset
        False. A reader whose last id sits before the oldest id still held missed events: reset True, and
        it gets the whole ring to catch up. Otherwise it gets the events strictly newer than last_id."""
        with self._lock:
            buf = list(self._buf)
        if last_id is None or last_id <= 0:
            return False, buf
        oldest = buf[0]["id"] if buf else None
        if oldest is not None and last_id < oldest - 1:
            return True, buf
        return False, [e for e in buf if e["id"] > last_id]


def _frame(event, data, eid=None):
    s = "" if eid is None else "id: %d\n" % eid
    return s + "event: %s\ndata: %s\n\n" % (event, json.dumps(data, separators=(",", ":"), default=str))


def sse(ring, last_event_id=None):
    """Emit-and-close catch-up SSE body: a retry hint, a version frame, an optional reset marker, the
    pending events with their monotonic ids, and a trailing hb comment. The client reconnects with
    Last-Event-ID to resume. Matches poascan/swap/events.py events_sse plus the PR 219 version/hb shape."""
    last = parse_id(last_event_id)
    reset, events = ring.since(last)
    out = ["retry: %d\n" % RETRY_MS,
           ": agent event stream catch-up; reconnect with Last-Event-ID for more\n\n",
           _frame("version", {"version": STREAM_VERSION, "head": ring.head(),
                              "types": list(EVENT_TYPES), "hb_s": HB_EVERY_S})]
    if reset:
        out.append(_frame("reset", {"from": last, "oldest": ring.oldest(),
                                    "reason": "last-event-id is before the retained window"}))
    for e in events:
        out.append(_frame(e["event"], e["data"], eid=e["id"]))
    out.append(": hb\n\n")
    return "".join(out)


def collect(now=None, floor_ts=None, *, txs=None, closes=None, notices=None, releases=None, swaps=None):
    """Merge the five already-normalized source lists into one time-ordered event list. Every source row
    must carry a numeric ts. Rows outside (floor_ts, now + SKEW_S] are dropped. The result is sorted by
    (ts, event-type order) so emitting it into a Ring assigns monotonic ids in chronological order."""
    now = int(time.time() if now is None else now)
    floor = int(now - WINDOW_S if floor_ts is None else floor_ts)
    pairs = (("tx", txs), ("close", closes), ("notice", notices), ("release", releases), ("swap", swaps))
    out = []
    for typ, rows in pairs:
        for r in (rows or []):
            ts = r.get("ts")
            if ts is None:
                continue
            ts = int(ts)
            if ts <= floor or ts > now + SKEW_S:
                continue
            out.append({"event": typ, "data": dict(r), "ts": ts})
    out.sort(key=lambda e: (e["ts"], _ORDER[e["event"]]))
    return out


def prime(ring, events):
    """Emit a time-ordered event list (from collect) into the ring; returns the number emitted."""
    n = 0
    for e in events:
        ring.emit(e["event"], e["data"], ts=e["ts"])
        n += 1
    return n


# ---- source adapters: read-only over rows the indexer already stores, no upstream call ----

def _src_txs(now, floor):
    from . import db, views as V
    names = V.names()
    rows = db.q("SELECT id, type, from_addr, ts FROM txs WHERE type IN (%s) AND ts > ? ORDER BY ts ASC LIMIT 2000"
                % ",".join("?" * len(TX_TYPES)), tuple(TX_TYPES) + (floor,))
    return [dict(txid=r["id"], type=r["type"], addr=r["from_addr"],
                 name=names.get(r["from_addr"]), ts=int(r["ts"] or 0)) for r in rows]


def _src_closes(now, floor):
    from . import analytics as A
    out = []
    for r in A.epoch_rows():
        t = r.get("close_ts")
        if t and int(t) > floor:
            out.append(dict(epoch=r.get("epoch"), pool=r.get("pool"), minted=r.get("minted"),
                            burned=r.get("burned"), paid=r.get("paid"), ts=int(t)))
    return out


def _src_notices(now, floor):
    from . import views as V
    out = []
    for r in V.notices_rows():
        t = r.get("issued_ts")
        if t and int(t) > floor:
            out.append(dict(id=r.get("id"), severity=r.get("severity"), active=r.get("active"),
                            msg=r.get("msg"), txid=r.get("txid"), ts=int(t)))
    return out


def _src_releases(now, floor):
    from . import db
    blob, bts = db.get_blob("release")
    if not blob or not bts or int(bts) <= floor:
        return []
    ref = blob.get("version") or blob.get("ref") or blob.get("tag")
    return [dict(ref=ref, ts=int(bts))]


def prime_from_db(ring, now=None, floor_ts=None, swaps=None):
    """Fill the ring from already-stored rows (no upstream read). Each source is read defensively so a
    missing table or accessor just yields fewer events rather than failing the whole prime. Swap status
    changes are not sourced here: this pure core never imports the swap module or reads its tables (the
    swap module enters POAScan only via host.py). The wiring slice reads them through the swap events API
    (events.events in poascan/swap/events.py) and passes them in as swaps, already normalized with a ts."""
    now = int(time.time() if now is None else now)
    floor = int(now - WINDOW_S if floor_ts is None else floor_ts)
    kw = {"swaps": list(swaps or [])}
    for key, fn in (("txs", _src_txs), ("closes", _src_closes), ("notices", _src_notices),
                    ("releases", _src_releases)):
        try:
            kw[key] = fn(now, floor)
        except Exception:
            kw[key] = []
    return prime(ring, collect(now=now, floor_ts=floor, **kw))
