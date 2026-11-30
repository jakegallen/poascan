"""1.26.442 attestations off the tx stream (poascan/attlog.py, minepoa v0.142 params att_open_log_from_epoch).
* attlog: the param is read as an int only; active from that epoch; since_ts is the close before it; last_close and lane
  take the newest close that lists attestations; lane is None before the switch and {} when no close lists any.
* Bench lane (Home, Agents, Live): after the switch with no attest-batch txs in the window, the Attests lane shows the newest
  close's figure (3 sig figs, data-fix so app.js leaves it) and a terse tag, never a false 0; before the switch, or with
  attest-batch txs still in the window, it counts txs as before; with no close figure it shows the placeholder.
* /ops/network daily report: attest_batches and attesters are null for days after the switch, and epochs.attestations sums
  the close records. Fixture database, no network. Usage: python3 tools/attlog_test.py"""
import os, re, sys, tempfile, time
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tools"))
tmp = tempfile.mkdtemp(); os.environ.update(POASCAN_DB=os.path.join(tmp, "f.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
import fixture
fixture.seed()
from poascan import db, attlog as AL, bench as BN, analytics as A

# ---- attlog units (explicit rows and params: no archive read)
R = [dict(epoch=143, close_ts=1000, attestations=120000, attesters=900), dict(epoch=144, close_ts=2000, attestations=130000, attesters=905),
     dict(epoch=145, close_ts=3000, attestations=137960, attesters=909)]
P = {"att_open_log_from_epoch": 145}
check("from_epoch: an int only (unset, a bool, a string or a negative is None)",
      AL.from_epoch(P) == 145 and AL.from_epoch({}) is None and AL.from_epoch({"att_open_log_from_epoch": True}) is None
      and AL.from_epoch({"att_open_log_from_epoch": "145"}) is None and AL.from_epoch({"att_open_log_from_epoch": -1}) is None)
check("active: from that epoch on, not before, never when unset", AL.active(145, P) and AL.active(146, P) and not AL.active(144, P) and not AL.active(146, {}))
check("since_ts: the close of the epoch before the switch", AL.since_ts(R, P) == 2000 and AL.since_ts(R, {}) is None and AL.since_ts(R[2:], P) is None)
check("last_close: the newest close with attestations (E145: 137,960 from 909)", AL.last_close(R) == dict(epoch=145, n=137960, agents=909))
check("last_close: a newer close without attestations is skipped", AL.last_close(R + [dict(epoch=146, close_ts=4000, attestations=0, attesters=0)])["epoch"] == 145)
check("lane: open E146 after a switch at E145 gives the E145 figure", AL.lane(R, P) == dict(epoch=145, n=137960, agents=909))
check("lane: None before the switch (open E146, switch at E150) and when unset",
      AL.lane(R, {"att_open_log_from_epoch": 150}) is None and AL.lane(R, {}) is None)
check("lane: {} when no close lists attestations", AL.lane([dict(epoch=145, close_ts=3000, attestations=0, attesters=0)], P) == {})

# ---- bench lane against the fixture (12 closes E0 to E11, each lists {A1: 3}; the open epoch is E12)
lane_c = lambda h, k: re.search(r'data-k="%s".*?<b class="c num"[^>]*>([^<]*)</b>' % k, h, re.S).group(1)
def render(params_extra, rows=()):
    p = dict(db.get_blob("params")[0]); p.pop("att_open_log_from_epoch", None); p.update(params_extra); db.put_blob("params", p)
    db.write("DELETE FROM txs WHERE id LIKE 'al%'")
    now = int(time.time())
    for i, (typ, dt) in enumerate(rows):
        db.write("INSERT OR REPLACE INTO txs(id, type, from_addr, epoch, ts, atts, k, final) VALUES(?,?,?,?,?,?,?,?)", (f"al{i:062x}", typ, fixture.A1, 12, now - dt, 20, 5, 1))
    BN._cache.update(t=0, v=None); AL.reset()
    return BN.score_html(now)

h0 = render({}, [("challenge", 30)])
check("unset: the Attests lane counts attest-batch txs as before (0 here, no tag, no data-fix)", lane_c(h0, "t") == "0" and "lnote" not in h0 and "data-fix" not in h0)
h1 = render({"att_open_log_from_epoch": 12}, [("challenge", 30), ("grade-sealed", 40)])
check("switched, no attest-batch txs: the lane shows the E11 close figure, never 0", lane_c(h1, "t") == "3" and 'data-fix="1"' in h1)
check("switched: a terse tag names the close and the full value is in the title", '<span class="lnote">E11 total</span>' in h1 and 'title="3 attests in the E11 close"' in h1)
check("switched: the other lanes still count txs", lane_c(h1, "a") == "1" and re.search(r'data-k="s"', h1))
tipx = BN.ATT_TIP.format(f=12, e=11, n=3, a=1)
check("switched: the tip says why (open epoch log, off the tx stream), plain words, no dashes",
      "open epoch log, off the tx stream" in tipx and "E11 close: 3 attests from 1 Agents" in tipx and "\u2014" not in tipx + BN.ATT_TIP0 and "\u2013" not in tipx + BN.ATT_TIP0
      and ("About Attests" in h1 or "About Answers" not in h1))
check("no em or en dashes; three lanes; tag words not repeated in the strip", "\u2014" not in h1 and "\u2013" not in h1 and h1.count('class="lane"') == 3
      and len(re.findall(r"\btotal\b", re.sub(r'title="[^"]*"|<[^>]+>', " ", re.sub(r'<span class="qt.*?</span>', "", h1)), re.I)) <= 1)
h2 = render({"att_open_log_from_epoch": 12}, [("attest-batch", 60)])
check("switched, attest-batch txs still in the window: the lane counts them (no tag)", lane_c(h2, "t") == "1" and "lnote" not in h2)
h3 = render({"att_open_log_from_epoch": 13}, [])
check("switch in a later epoch: the lane counts txs (0), unchanged", lane_c(h3, "t") == "0" and "lnote" not in h3)
h4 = BN.att_lane_html({}, "", "", 0, 0)
check("switched, no close lists attestations: the placeholder, never 0", re.search(r'<b class="c num"[^>]*>···</b>', h4) and '<span class="lnote">Awaiting</span>' in h4 and ">0<" not in h4)

# ---- /ops/network daily report
import json
from poascan import network as NW
p = dict(db.get_blob("params")[0]); p["att_open_log_from_epoch"] = 5; db.put_blob("params", p); A._er.clear()
off = AL.since_ts()
today = time.strftime("%Y-%m-%d", time.gmtime()); start = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 4 * 86400))
rep = NW._compute(start, today); days = {d["day"]: d for d in rep["days"]}
t = days.get(today)
check("network: since_ts is the E4 close", off is not None and off == [r for r in A.epoch_rows() if r["epoch"] == 4][0]["close_ts"])
check("network: a day after the switch has null attest_batches and attesters, not 0", t is not None and t["mining"]["attest_batches"] is None and t["mining"]["attesters"] is None)
pre = [d for k, d in days.items() if (time.mktime(time.strptime(k, "%Y-%m-%d")) - time.timezone) < off]
check("network: days before the switch keep their tx counts (an int)", all(isinstance(d["mining"]["attest_batches"], int) for d in pre))
check("network: epochs.attestations sums the close records (3 per close)", all(d["epochs"]["attestations"] == 3 * d["epochs"]["closed"] for d in rep["days"]) and any(d["epochs"]["closed"] for d in rep["days"]))
check("network: both fields are documented", "epochs.attestations" in rep["metrics"] and "att_open_log_from_epoch" in rep["metrics"]["mining.attest_batches"])

# ---- app.js and CSS (390 px: the count fits the 36 px column, the tag never wraps)
js = open(os.path.join(ROOT, "static/app.js")).read(); css = open(os.path.join(ROOT, "static/style.css")).read()
check("app.js: lane recount leaves a data-fix count alone", "if(c&&!c.dataset.fix&&odv(c)!==String(n))laneCount(c,n)" in js)
check("css: the tag is centered over the plot, nowrap, no pointer events", re.search(r"\.lane \.lnote\{[^}]*position:absolute[^}]*white-space:nowrap[^}]*pointer-events:none", css))
from poascan.ui import compact3
check("390 px: close figures stay at most 4 characters (138K, 1.23M)", all(len(compact3(v)) <= 5 for v in (3, 909, 137960, 999999, 1234567, 98765432)) and compact3(137960) == "138K")

print("\n%d failed" % len(fails) if fails else "\nall ok"); sys.exit(1 if fails else 0)
