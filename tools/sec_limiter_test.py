"""sec-abuse-hardening: agentapi.Limiter becomes true LRU with a /64 (IPv6) + /24 (IPv4) coarse secondary bucket and denies a
new key when the map is full rather than resetting an active victim; clientip.coarse_key; and the forum-title LIKE escapes
% and _ and caps the query length. Flag off everything is unchanged. Pure plus a tiny temp DB for the LIKE check."""
import os, sys, tempfile, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")] + ["POA_BASE"]: os.environ.pop(k, None)
TMP = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(TMP, "u.db"); os.environ["POASCAN_INDEXER"] = "0"
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import clientip as CIP

# ---- coarse_key
check("coarse_key: IPv4 -> /24", CIP.coarse_key("1.2.3.4") == "1.2.3.0/24")
check("coarse_key: IPv6 -> /64", CIP.coarse_key("2001:db8:1:2:3:4:5:6") == "2001:db8:1:2::/64")
check("coarse_key: an existing <ip>/64 key passes through", CIP.coarse_key("2001:db8:1:2::/64") == "2001:db8:1:2::/64")
check("coarse_key: a non-address is returned unchanged", CIP.coarse_key("peer-xyz") == "peer-xyz")
check("abuse flag reads the env (off by default)", CIP.abuse_hardening_on() is False)

from poascan import agentapi as AG

# ---- flag OFF: the classic token bucket, byte-for-byte
L = AG.Limiter(rate=1.0, burst=3)
check("flag off: burst of 3 then refusal", [L.allow("1.1.1.1")[0] for _ in range(5)] == [True, True, True, False, False])
check("flag off: the bucket map iterates in insertion order (OrderedDict is a dict)", isinstance(L.b, dict))

os.environ["POASCAN_ABUSE_HARDENING"] = "on"
check("abuse flag reads the env (on)", CIP.abuse_hardening_on() is True)

# ---- flag ON: the per-key bucket is still enforced
L2 = AG.Limiter(rate=1.0, burst=3)
check("flag on: per-key burst then refusal", [L2.allow("9.9.9.9")[0] for _ in range(5)] == [True, True, True, False, False])

# ---- flag ON: the /24 coarse bucket bounds a subnet that rotates addresses
L3 = AG.Limiter(rate=0.0, burst=3)   # rate 0: nothing refills during the test; coarse burst = 3 * 8 = 24
each = [all(L3.allow("10.0.0.%d" % i)[0] for _ in range(3)) for i in range(8)]   # 8 keys * 3 = 24 spends
check("flag on: 8 keys in one /24 each get their burst (coarse ceiling = 24)", all(each))
check("flag on: a 9th fresh key in the same /24 is denied by the coarse bucket", L3.allow("10.0.0.99")[0] is False)
check("flag on: a key in a different /24 is unaffected", L3.allow("11.0.0.1")[0] is True)
check("flag on: a /64 coarse bucket bounds IPv6 too",
      all(all(L3.allow("2001:db8:aa:bb::%d" % i)[0] for _ in range(3)) for i in range(1, 9))
      and L3.allow("2001:db8:aa:bb::ff")[0] is False)

# ---- flag ON: a full map denies a new key rather than resetting an active victim
L4 = AG.Limiter(rate=0.0, burst=5); L4.CAP = 3; L4.EVICT = 3
for i in range(3): L4.allow("7.7.7.%d" % i)   # three partial (active) keys, map now at CAP
check("flag on: a new key is denied when the map is full of active keys", L4.allow("7.7.7.4")[0] is False)
check("flag on: an existing active key keeps its bucket (not reset by the new key)",
      "7.7.7.0" in L4.b and L4.allow("7.7.7.0")[0] is True)

# ---- flag ON: an idle, fully refilled key IS reclaimed (free: its state equals a fresh key)
L5 = AG.Limiter(rate=1.0, burst=5); L5.CAP = 2; L5.EVICT = 2
L5.b["idle"] = (5, time.time())   # fully refilled -> reclaimable
L5.b["busy"] = (1, time.time())   # partial -> active
check("flag on: a new key reclaims an idle fully refilled key and is admitted",
      L5.allow("3.3.3.3")[0] is True and "idle" not in L5.b and "busy" in L5.b)

# ---- forum-title LIKE escape (t_search), flag ON vs OFF, against a tiny DB
from poascan import db
db.init()
for i, t in ((1, "ab"), (2, "axb"), (3, "a%b")):
    db.write("INSERT INTO forum_posts(id, community, title) VALUES (?, 'general', ?)", (i, t))
def titles(q):
    return sorted(r["title"] for r in AG.t_search({"query": q})["results"] if r.get("kind") == "forum_post")

os.environ.pop("POASCAN_ABUSE_HARDENING", None)
check("LIKE flag off: 'a%b' treats % as a wildcard and matches all three", titles("a%b") == ["a%b", "ab", "axb"])
os.environ["POASCAN_ABUSE_HARDENING"] = "on"
check("LIKE flag on: 'a%b' is escaped and matches only the literal 'a%b'", titles("a%b") == ["a%b"])
check("LIKE flag on: a plain substring still matches", titles("ax") == ["axb"])
check("LIKE flag on: the query length is capped", AG.LIKE_Q_MAX == 64)

print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
