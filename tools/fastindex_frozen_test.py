"""WS2 frozen guard (fastindex.py, flag POASCAN_FX_FROZEN_GUARD): a local fake index on 127.0.0.1, a temp database, no
network. The overview keeps answering but its synced_at stops moving, so POASCAN must notice (Paused), stop spending the
read budget on ids the index cannot have, and resume on its own when synced_at moves again.
Checks: synced_moved_at tracked across overview reads; Paused detected only while the overview is fresh; feed row,
/api/v1/health and the status note carry frozen, frozen_since and the exact paused copy; while frozen no tx page, no
address, no seal body reads and tx_detail only for ids the index already has at or before its tip; resume on movement;
flag off reads the same Down as today with no frozen fields. Usage: python3 tools/fastindex_frozen_test.py"""
import os, sys, tempfile, time, json, threading, http.server, urllib.parse, socketserver
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"   # minepoa.com unreachable: any read we did not expect fails loudly
os.environ["POASCAN_FX_FROZEN_GUARD"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())
H = lambda c, i=0: (c * 63 + format(i % 16, "x"))[:64]
A1, A2 = ("poa1" + c * 40 for c in "AB")
TXS = [dict(id=H("1", i)[:-2] + format(i, "02x"), type="transfer", from_addr=A1, to_addr=A2, amount="1.000000",
            epoch=None, ts=NOW - 7200 + i * 60, memo="", atts=8, final=1) for i in range(15)]
TXS.sort(key=lambda r: (r["ts"], r["id"]))
NEWEST = TXS[-1]["ts"]   # the index's own tip while frozen
BODY_ID = TXS[0]["id"]   # one id the index holds at the tip, with a signed body
BODIES = {BODY_ID: dict(TXS[0], body=dict(type="transfer", to=A2, amount="1.000000", nonce=1, cid="poa-mainnet-1", sig="SIG", ts=TXS[0]["ts"]))}
AFTER_ID = H("d", 3)     # an id after the tip the index cannot have

STATE = dict(mode="ok", hits=[], synced=NOW - 300, newest=NEWEST)

class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query); p = u.path
        STATE["hits"].append(p.rsplit("/", 1)[-1])
        if not p.startswith("/x/api/"): return self._send(404, {"error": "not found"})
        ep = p[len("/x/api/"):]
        if ep == "overview":
            return self._send(200, dict(rows=[dict(txs=len(TXS), identities=3, addresses=2, anchors=0, chain="poa-mainnet-1",
                                                    synced_at=str(STATE["synced"]), newest_tx_ts=STATE["newest"])], ok=True))
        if ep == "txs":
            lim = min(int(q.get("limit", ["1000"])[0]), 10); cur = q.get("cursor", [None])[0]
            rows = TXS
            if cur:
                ts, i = cur.split(":"); rows = [r for r in TXS if (r["ts"], r["id"]) > (int(ts), i)]
            rows = rows[:lim]
            d = dict(rows=rows, ok=True)
            if rows: d["next_cursor"] = f'{rows[-1]["ts"]}:{rows[-1]["id"]}'
            return self._send(200, d)
        if ep == "tx":
            t = q.get("q", [""])[0]; r = BODIES.get(t)
            return self._send(200, dict(rows=[r] if r else [], ok=True))
        if ep == "address":
            return self._send(200, dict(rows=[dict(poa_address=A1, balance="1.000000", tx_count=1, external="")], history=[], ok=True))
        return self._send(404, {"error": "not found"})
    def _send(self, code, d, hd=None):
        b = json.dumps(d).encode(); self.send_response(code); self.send_header("Content-Type", "application/json")
        for k, v in (hd or {}).items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

class TS(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True

def main():
    srv = TS(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["FAST_INDEX_URL"] = f"http://127.0.0.1:{srv.server_address[1]}/x"
    import importlib
    from poascan import db, fastindex as FX
    FX = importlib.reload(FX)
    FX.LIMIT = 10; FX.PAGES = 2; FX.PAGE_GAP_S = 0; FX.FROZEN_S = 3600
    from poascan import indexer as I
    I._FX = FX
    db.init(); FX.init()
    check("guard on: FROZEN_GUARD reads POASCAN_FX_FROZEN_GUARD", FX.FROZEN_GUARD is True)

    # ---- synced_moved_at tracked across overview reads
    FX.sync(now=NOW, sleep=lambda s: None)
    st = FX._state()
    check("first sync stores the segment rows", db.q1("SELECT COUNT(*) AS n FROM txs WHERE source='fast-index'")["n"] == len(TXS))
    check("synced_moved_at seeded on the first read", st.get("synced_moved_at") == NOW)
    check("not frozen right after a fresh, moving sync", FX._frozen(NOW, st)[0] is False and FX.feed(NOW)["state"] != "Paused")
    FX.sync(now=NOW + 100, sleep=lambda s: None)
    check("synced_at unchanged keeps synced_moved_at", FX._state().get("synced_moved_at") == NOW)

    # ---- frozen: one overview read a run, no tx page; feed, health and the note
    STATE["hits"].clear()
    FX.sync(now=NOW + 5000, sleep=lambda s: None)
    check(f"frozen sync: one overview read, no tx page ({STATE['hits']})", STATE["hits"] == ["overview"])
    st = FX._state()
    check("synced_moved_at not advanced while frozen", st.get("synced_moved_at") == NOW)
    f = FX.feed(now=NOW + 5000)
    check(f"feed Paused with frozen and frozen_since at the index tip ({f})",
          f["state"] == "Paused" and f.get("frozen") is True and f["frozen_since"] == NEWEST)
    ps = FX.public_state(now=NOW + 5000)
    check("/api/health frozen, reason and ISO UTC frozen_since", ps.get("frozen") is True and ps.get("reason") == "index not syncing"
          and ps.get("frozen_since") == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NEWEST)))
    check("/api/health never carries the index URL", "127.0.0.1" not in json.dumps(ps))
    pl = FX.pill_line(now=NOW + 5000)
    want = f"Fast index paused at {FX._pt_human(NEWEST)}. Reading minepoa.com."
    check(f"status note names the pause time and the fallback ({pl[0] if pl else None})", pl and pl[0] == want and " PT" not in pl[0])

    # ---- resume automatically when synced_at moves; the cursor continues
    STATE["synced"] = NOW + 9999; STATE["hits"].clear()
    FX.sync(now=NOW + 6000, sleep=lambda s: None)
    st = FX._state()
    check("resume: synced_moved_at advances when synced_at moves", st.get("synced_moved_at") == NOW + 6000)
    check(f"resume: not frozen, a tx page is read again ({STATE['hits']})", FX._frozen(NOW + 6000, st)[0] is False and "txs" in STATE["hits"])

    # ---- lookups while frozen (real time): tx_detail only for ids at or before the tip, no address or seal body reads
    rn = int(time.time()); st = FX._state()
    st.update(synced_moved_at=rn - 10000, ok_at=rn, newest_tx_ts=NEWEST); db.put_blob("fx:state", st)
    check("real-time frozen for lookups", FX._frozen()[0] is True)
    FX._win.clear(); FX._vwin.clear(); STATE["hits"].clear()
    check("tx_detail of an id after the tip: None without a read", FX.tx_detail(AFTER_ID) is None and STATE["hits"] == [])
    d = FX.tx_detail(BODY_ID)
    check(f"tx_detail of a stored id at or before the tip still reads the index ({STATE['hits']})",
          d and d["body"]["sig"] == "SIG" and STATE["hits"].count("tx") == 1)
    STATE["hits"].clear()
    check("address skipped while frozen, no read", FX.address(A1) is None and STATE["hits"] == [])
    check("seal bodies stop while frozen, no read", FX.bodies(sleep=lambda s: None) == 0 and STATE["hits"] == [])
    rr = FX.requests_report()
    check("no index URL in the request report", "127.0.0.1" not in json.dumps(rr))

    # ---- flag off: the same condition is the Down of today, no frozen fields
    os.environ.pop("POASCAN_FX_FROZEN_GUARD", None)
    FX2 = importlib.reload(FX)
    check("guard off: FROZEN_GUARD False", FX2.FROZEN_GUARD is False)
    st = FX2._state()
    st.update(synced_moved_at=NOW, ok_at=NOW + 5000, synced_at=NOW - 300, newest_tx_ts=NOW + 5000 - 5 * FX2.DOWN_S)
    db.put_blob("fx:state", st); FX2._last["ok"] = None
    f = FX2.feed(now=NOW + 5000)
    check(f"flag off: the frozen condition reads Down, never Paused, no frozen key ({f})", f["state"] == "Down" and "frozen" not in f)
    ps = FX2.public_state(now=NOW + 5000)
    check("flag off: no frozen or reason on /api/health", "frozen" not in ps and "reason" not in ps)
    pl = FX2.pill_line(now=NOW + 5000)
    check("flag off: the Down note copy is unchanged", pl and pl[0] == "Fast index unavailable. Reading minepoa.com.")

    # ---- no em or en dash
    for fn in ("poascan/fastindex.py", "tools/fastindex_frozen_test.py"):
        s = open(os.path.join(ROOT, fn), encoding="utf-8").read()
        check(f"{fn}: no em or en dash", "\u2014" not in s and "\u2013" not in s)

    srv.shutdown()
    print(f"\n{len(fails)} failed" if fails else "\nall passed"); sys.exit(1 if fails else 0)

main()
