"""Dec 9 2026: Established until E<n> with a SOON warning at 8 closes or fewer, AT RISK at 2. The end to end checks (API
fields on a seeded Agent, the card row) are in tools/standing_test.py. Usage: python3 tools/until_1209_test.py"""
import os, re, sys
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")); sys.path.insert(0, ROOT)
os.environ.setdefault("POASCAN_DB", os.path.join(__import__("tempfile").mkdtemp(), "t.db")); os.environ.setdefault("POASCAN_INDEXER", "0")
from poascan import db; db.init()
from poascan import analytics as A, views as V, standing as SD
FAILS = []
def check(n, ok, d=""):
    print(("ok   " if ok else "FAIL ") + n + ((" :: " + str(d)[:400]) if d and not ok else ""))
    ok or FAILS.append(n)

check("thresholds: SOON at 8 closes, AT RISK at 2", A.ESTAB_WARN_CLOSES == 8 and SD.AT_RISK_CLOSES == 2)
t = {n: V._risk_tag({"established_expires_closes_left": n}) for n in (None, 1, 2, 3, 8, 9, 22)}
check("no tag when unknown or more than 8 closes away", t[None] == t[9] == t[22] == "")
check("SOON at 3 and 8 closes, links the method", all(">SOON<" in t[n] and "/about#established-expiry" in t[n] and "AT RISK" not in t[n] for n in (3, 8)), t)
check("AT RISK at 1 and 2 closes, not SOON", all(">AT RISK<" in t[n] and "SOON" not in t[n] for n in (1, 2)))
x = A.established_expiry_est("poa1NotAnAgent")
check("unknown Agent: until null, warn false, threshold present", x["established_until_epoch"] is None and x["established_warn"] is False and x["established_warn_closes"] == 8)
src = open(os.path.join(ROOT, "poascan", "views.py"), encoding="utf-8").read()
check("card labels: Status and Established until (Established is not a label twice)", '("Status", f\'{tag}' in src and '("Established until", ' in src and '("Established", f\'{tag}' not in src)
m = re.search(r"<b>SOON</b>.*?</p>", src)
check("/about#established-expiry documents SOON: 8 closes, about 48 h, go.md, established_warn", m is not None and all(k in m.group(0) for k in ("8 closes", "48 h", "minepoa.com/go.md", "established_warn", "a missed day is safe")))
api = open(os.path.join(ROOT, "poascan", "agentapi.py"), encoding="utf-8").read()
check("OpenAPI and MCP text name established_until_epoch and established_warn", api.count("established_until_epoch") >= 3 and api.count("established_warn") >= 3)
for f in ("poascan/views.py", "tools/until_1209_test.py"):
    seg = open(os.path.join(ROOT, f), encoding="utf-8").read()
    check(f"{f}: no em or en dashes in the new text", not re.search(r"[\u2013\u2014]", "".join(t.values()) + (m.group(0) if m else "")))
print("all ok" if not FAILS else f"{len(FAILS)} failure(s)"); sys.exit(1 if FAILS else 0)
