"""WS13 Agent event stream pure-core test (spec poascan#323 section 13). No server, DB or network:
it exercises the ring, resume by Last-Event-ID, the reset-on-gap marker, the emit-and-close SSE body
(version frame, monotonic ids, trailing hb) and the collector's ordering and windowing.
Usage: python3 tools/scan_stream_test.py"""
import os, sys
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("POASCAN_INDEXER", "0")
from poascan import scanstream as S

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
def _raises(fn):
    try:
        fn(); return False
    except Exception:
        return True

# ---- Ring: monotonic ids, overflow trimming ----
r = S.Ring(maxlen=5)
ids = [r.emit("tx", {"txid": "t%d" % i}, ts=1000 + i) for i in range(8)]
check("ids are monotonic from 1, never reused", ids == list(range(1, 9)))
check("ring trims to maxlen", r.oldest() == 4 and r.head() == 8)
check("emit rejects an unknown event type", _raises(lambda: r.emit("bogus", {})))

# ---- resume by Last-Event-ID ----
reset, evs = r.since(6)
check("resume returns only events newer than the last id", not reset and [e["id"] for e in evs] == [7, 8])
reset, evs = r.since(8)
check("resume at the head returns nothing", not reset and evs == [])
reset, evs = r.since(None)
check("a fresh reader gets the whole retained ring, no reset", not reset and [e["id"] for e in evs] == [4, 5, 6, 7, 8])
reset, evs = r.since(0)
check("a non-positive last id is treated as fresh", not reset and len(evs) == 5)

# ---- reset on a gap (last id before the retained window) ----
reset, evs = r.since(1)
check("a last id before the oldest held id yields reset and the full ring", reset and [e["id"] for e in evs] == [4, 5, 6, 7, 8])
reset, evs = r.since(3)
check("the boundary id just before oldest is contiguous, no reset", not reset and len(evs) == 5)

# ---- parse_id ----
check("parse_id reads a plain integer", S.parse_id("42") == 42)
check("parse_id rejects junk and non-positive", S.parse_id("x") is None and S.parse_id("0") is None and S.parse_id(None) is None)

# ---- SSE body: version frame, ids, trailing hb ----
body = S.sse(r, last_event_id="6")
check("sse opens with the retry hint", body.startswith("retry: %d\n" % S.RETRY_MS))
check("sse emits one version frame with the head and types", body.count("event: version\n") == 1 and '"version":1' in body and '"head":8' in body)
check("sse carries the monotonic id and type of each pending event", "id: 7\nevent: tx\n" in body and "id: 8\nevent: tx\n" in body)
check("sse ends with a hb comment", body.rstrip("\n").endswith(": hb"))
check("sse for a resumed reader does not replay delivered events", "id: 6\n" not in body)

# a gapped reader sees a reset marker before the catch-up events
gap = S.sse(r, last_event_id="1")
check("sse emits a reset marker when the last id is before the window", "event: reset\n" in gap and '"oldest":4' in gap)
# a fresh reader gets no reset
fresh = S.sse(r, last_event_id=None)
check("sse for a fresh reader has no reset marker", "event: reset\n" not in fresh)

# ---- heartbeat cadence constants aligned ----
check("heartbeat cadence and retry are aligned (15 s / 15000 ms)", S.HB_EVERY_S == 15 and S.RETRY_MS == 15000)

# ---- collect: ordering, windowing, type coverage ----
now = 2000
ev = S.collect(now=now, floor_ts=1000,
               txs=[{"txid": "a", "ts": 1500}, {"txid": "b", "ts": 1200}],
               closes=[{"epoch": 7, "ts": 1300}],
               notices=[{"id": "n1", "ts": 1300}],
               releases=[{"ref": "v0.158.2", "ts": 1800}],
               swaps=[{"offer": "o1", "ts": 1900}])
check("collect sorts by ts then event-type order", [(e["event"], e["ts"]) for e in ev] ==
      [("tx", 1200), ("close", 1300), ("notice", 1300), ("tx", 1500), ("release", 1800), ("swap", 1900)])
check("collect covers all five event types", {e["event"] for e in ev} == set(S.EVENT_TYPES))
out = S.collect(now=now, floor_ts=1000, txs=[{"txid": "old", "ts": 1000}, {"txid": "future", "ts": now + 9999}, {"txid": "noneg"}])
check("collect drops rows at or before the floor, far in the future, or with no ts", out == [])

# ---- prime feeds a ring in chronological order ----
r2 = S.Ring(maxlen=S.RING_MAX)
n = S.prime(r2, ev)
check("prime emits every collected event", n == len(ev))
check("prime preserves chronological order in the ring", [e["ts"] for e in r2.since(None)[1]] == sorted(e["ts"] for e in ev))

# ---- flag default is off ----
os.environ.pop("POASCAN_STREAM_V2", None)
check("POASCAN_STREAM_V2 defaults off", S.flag_on() is False)
os.environ["POASCAN_STREAM_V2"] = "1"
check("POASCAN_STREAM_V2=1 turns the flag on", S.flag_on() is True)
os.environ.pop("POASCAN_STREAM_V2", None)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
