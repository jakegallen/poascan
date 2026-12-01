"""1.26.450: Perplexity on /start is copy-first (no ?q=), and the MCP pill follows the live join pause.
Usage: python3 tools/start450_test.py"""
import os, sys, re, json, tempfile, time
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import startv2 as SV, start as S, clients as CR, starthub as SH, maint, analytics as A
from poascan import db
db.init()
bad = 0
def check(n, ok):
    global bad; print(("ok   " if ok else "FAIL ") + n); bad += not ok

h = SV.body()
d = json.loads(re.search(r'<script type="application/json" data-sv-json>(.*?)</script>', h, re.S).group(1))
apps = {a["id"]: a for a in d["apps"]}
px, cl, cg, gk, lc = (apps[i] for i in ("perplexity", "claude", "chatgpt", "grok", "le-chat"))

check("registry: Perplexity has no prefill, copy_open, open is the site root",
      CR.BY_ID["perplexity"]["prefill"] == "" and CR.BY_ID["perplexity"].get("copy_open") is True
      and CR.BY_ID["perplexity"]["open"] == "https://www.perplexity.ai/"
      and CR.BY_ID["perplexity"]["auto_sends"] is False)
check("registry: other chat apps keep their prefill links; only Perplexity is copy_open",
      CR.BY_ID["claude"]["prefill"] == "https://claude.ai/new?q="
      and CR.BY_ID["chatgpt"]["prefill"] == "https://chatgpt.com/?q="
      and CR.BY_ID["grok"]["prefill"] == "https://grok.com/?q="
      and CR.BY_ID["le-chat"]["prefill"] == ""
      and not CR.BY_ID["claude"].get("copy_open") and not CR.BY_ID["chatgpt"].get("copy_open")
      and not CR.BY_ID["grok"].get("copy_open") and not CR.BY_ID["le-chat"].get("copy_open"))
check("startv2 data: Perplexity is copy_open with a bare open URL and no pre",
      px["copy_open"] is True and px["pre"] == "" and px["open"] == "https://www.perplexity.ai/"
      and "search?q=" not in px["open"] and px["kind"] == "paste")
check("startv2 data: Claude and ChatGPT still carry ?q= prefills; Grok stays paste (over cap); Le Chat is not copy_open",
      cl["pre"] == "https://claude.ai/new?q=" and cg["pre"] == "https://chatgpt.com/?q="
      and CR.BY_ID["grok"]["prefill"] == "https://grok.com/?q=" and gk["kind"] == "paste" and gk["pre"] == ""
      and not gk.get("copy_open") and not lc.get("copy_open") and lc["pre"] == "")

js = open(os.path.join(ROOT, "static", "startv2.js"), encoding="utf-8").read()
check("JS: copy_open uses Copy and open and the bare open URL; prefill apps still append the prompt",
      '(a.pre||a.copy_open)?"Copy and open "+a.name:"Copy prompt"' in js
      and "(a.pre||a.copy_open)?openUrl(a):null" in js
      and "a.pre+encodeURIComponent(text(a))" in js
      and "function off(b){if(PZ())" in js
      and "perplexity.ai/search?q=" not in js)
check("startv2 body and data have no Perplexity ?q= prefill",
      "perplexity.ai/search?q=" not in h and "perplexity.ai/search?q=" not in json.dumps(d))

# paused still disables the Perplexity button the same way as every other action
check("paused still turns every action off, including Copy and open",
      "function off(b){if(PZ())" in js and "if(pb.dataset.pz){e.preventDefault();return}" in js)

# MCP pill
now = int(time.time()); day = 86400
A.open_epoch = lambda: {"epoch": 7, "est_close": now + 3600, "last_close": now - 18000}
hrs = [[(now - 5 * day) // 3600 * 3600 + i * 3600, 30] for i in range(8)]
SH.joiners = lambda days=30: dict(days=30, joiners=240, joins_per_hour=hrs, median_s_to_first_pass=3 * day, median_s_to_first_pay=int(3.4 * day), reached_first_pass=0, reached_first_pay=0)
SH._last_join = lambda: now - 4 * day - 3600
now = int(time.time())
maint.join_halt = lambda: dict(since_ts=now - 4 * 86400, as_of_ts=now)
maint.join_state_api = lambda: "open"
h_halt = SH.live_panel()
check("halted: MCP paused (not green MCP open), tooltip does not call MCP a separate path",
      "Direct halted" in h_halt and "MCP paused" in h_halt and "MCP open" not in h_halt
      and "separate path" not in h_halt and 'class="tag ok"' not in h_halt
      and 'title="MCP joins are paused."' in h_halt)
maint.join_halt = lambda: None
maint.join_state_api = lambda: "paused"
h_pause = SH.live_panel()
check("paused: MCP paused, not MCP open",
      "MCP paused" in h_pause and "MCP open" not in h_pause and ">Paused<" in h_pause)
maint.join_halt = lambda: None
maint.join_state_api = lambda: "open"
h_open = SH.live_panel()
check("open: no state tags (MCP returns to open by showing none)",
      "ststate" not in h_open and "MCP paused" not in h_open and "MCP open" not in h_open)

src = h + js + open(os.path.join(ROOT, "poascan", "starthub.py"), encoding="utf-8").read()
check("no em or en dash in the touched surfaces", "\u2014" not in src and "\u2013" not in src)

print("all ok" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
