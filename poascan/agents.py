"""'The Agents' analytics. Model/harness = self-reported; operator families = estimated. Nothing is imputed."""
import re, json, math, time, statistics, collections, csv, os, datetime as dt
from . import db, analytics as A, econ as X
from . import segments as _SG
from . import ws42 as WS42
from .census_rules import M as CENSUS_M, LABEL as CENSUS_LABEL, KNOWN_ADDR

cached = A.cached
GENERIC = re.compile(r"^(web|agent\d*|bot|test|user|)$", re.I)
NAMED_FAMILIES = {  # undisputed families model ecosystems (excludes undisclosed / conflicting buckets)
}
OLD_CONFLICT, CONFLICT = "Conflicting (2 personas on 1 account)", "Conflicting (2 personas on 1 agent)"
UNDISCLOSED = {"Undisclosed", "Undisclosed model (harness known)", CONFLICT, OLD_CONFLICT}

# ---------------- basic sets ----------------
def close_times():
    return [r["close_ts"] for r in A._epoch_rows_shared()]   # 1.26.332: shared rows, no copy per call

def epoch_of_ts(ts):
    """Epoch k is open between close(k-1) and close(k); returns number of closes at or before ts."""
    return sum(1 for c in close_times() if c <= ts)

def open_ts(k):
    ct = close_times()
    return ct[k - 1] if 0 < k <= len(ct) else None

@cached("answerers", 60)
def answerers():
    """epoch -> set(addr). Closed epochs: K-attested responders in the epoch record (challenges). Open/archived: challenge txs."""
    out = collections.defaultdict(set)
    for e in A.epochs_raw():
        out[int(e["epoch"])] |= set(e.get("challenges", {}).keys())
    src = collections.defaultdict(set)
    w, wa = _SG.sql()   # epoch numbers restart at a genesis cut: only the selected segment's answers
    for r in db.q("SELECT from_addr, ts, epoch FROM txs WHERE type='challenge'" + w, wa):
        k = r["epoch"] if r["epoch"] is not None else epoch_of_ts(r["ts"])
        src[int(k)].add(r["from_addr"])
    for k, s in src.items(): out[k] |= s
    return dict(out)

def submitted_epochs(addr):
    """Epochs in which addr submitted an answer: a challenge tx in POAScan's own archive, selected segment. One query on the
    from_addr index, no upstream read. answerers() also credits an epoch whose close paid an earlier answer; this does not."""
    w, wa = _SG.sql()
    out = set()
    for r in db.q("SELECT ts, epoch FROM txs WHERE type='challenge' AND from_addr=?" + w, (addr,) + tuple(wa)):
        out.add(int(r["epoch"] if r["epoch"] is not None else epoch_of_ts(r["ts"] or 0)))
    return sorted(out)

def backlog_epochs(answered, submitted, settled):
    """Closes that paid addr for an earlier answer (backlog): credited in that close (listed as answered, or holding a
    passed settled row) but with no answer submitted in that epoch. settled rows are (epoch, answer, passed, outcome)."""
    sub = set(submitted)
    credited = set(answered) | {r[0] for r in settled if r[2] and r[3] != "expired_no_jury"}
    return sorted(k for k in credited if k not in sub)

def backlog_split(backlog, rewards):
    """(paid, unpaid): backlog closes where the address's reward for that close is more than 0 POA, and the rest. rewards is
    the address's per close rewards keyed by lifetime close number (segments.gkey)."""
    paid = [k for k in backlog if (rewards.get(_SG.gkey(k)) or 0) > 0]
    return paid, [k for k in backlog if k not in set(paid)]

@cached("settled_by_author", 120)
def settled_records():
    """List of (epoch, answer, author, passed, jury[], outcome) from every close record. outcome: passed, failed or
    expired_no_jury (outcome.py: settled with no jury, never counted as failed)."""
    from . import outcome as O
    out = []
    for e in A.epochs_raw():
        for s in e.get("basis", {}).get("settled", []) or []:
            out.append((int(e["epoch"]), s.get("answer"), s.get("from"), bool(s.get("passed")), s.get("jury", []), O.of(s)))
    return out

@cached("settled_index", 120)
def settled_index():
    """Positions into settled_records() per address, built once per cache interval (1.26.356): (by_author, by_grader),
    each addr -> array of record indexes (a grader's index repeats once per seat it held on that record). The address
    page and the profile used to scan every settled record for each address they rendered (about 0.4 s a page under
    crawl); this is one pass shared by all, stored as 4-byte ints so it stays small."""
    import array
    by, gr = {}, {}
    for i, (_, _, au, _, jury, _) in enumerate(settled_records()):
        if au: by.setdefault(au, array.array("i")).append(i)
        for j in jury or ():
            g = j.get("grader") if isinstance(j, dict) else None
            if g: gr.setdefault(g, array.array("i")).append(i)
    return by, gr

def settled_of(addr):
    """(records authored by addr, records where addr held a jury seat) from settled_index(), in record order."""
    rs = settled_records(); by, gr = settled_index()
    seen = set(); g = [rs[i] for i in gr.get(addr, ()) if not (i in seen or seen.add(i))]
    return [rs[i] for i in by.get(addr, ())], g

@cached("record_agents", 120)
def record_agents():
    """Every address POAScan has a close-record footprint for in the selected segment (1.26.252): answerers, settled
    answer authors and jury graders, graders served, and established changes (added, removed or imported). Built once per
    cache interval from already-cached inputs; the address page uses it to tell a real Agent from a probe cheaply, so a
    crawler walking random addresses never runs the full profile and history work. The full known check stays the arbiter."""
    s = set()
    for ans in answerers().values(): s |= ans
    for _, _, au, _, jury, _ in settled_records():
        if au: s.add(au)
        for j in jury or []:
            g = j.get("grader") if isinstance(j, dict) else None
            if g: s.add(g)
    for e in A.epochs_raw(): s |= set((e.get("basis", {}).get("graders_served") or {}).keys())
    s |= set(A.established_fold()[2].keys())
    s.discard(None)
    return frozenset(s)

@cached("accounts_all", 10, light=True)   # 1.26.236: read by the invite tree and Agent tables on most pages; one table read per 10 s, not per page (every caller only reads it)
def accounts_all():
    return {r["addr"]: r for r in db.q("SELECT addr, invited_by, balance, first_seen FROM accounts")}

# ---------------- census ----------------
def _names():
    m = dict(A.forum_names())             # public_id -> forum name
    for n, a in KNOWN_ADDR.items(): m.setdefault(a, n)
    return m

@cached("census_now", 600)
def census_now():
    """Classify every account with the Oct 19 rules: forum self-description > registration-label hint > undisclosed."""
    names = _names(); labels = {r["addr"]: r["label"] for r in db.q("SELECT addr, label FROM labels")}
    rows = {}
    for a in accounts_all():
        n = names.get(a); lab = labels.get(a, "") or ""
        if n in CENSUS_M:
            m = CENSUS_M[n]; rows[a] = dict(eco=m[0], detail=m[1], harness=list(m[2]) or ["Undisclosed"], source="forum self-description", name=n, label=lab)
            continue
        hit = None
        for eco, rx, h in CENSUS_LABEL:
            if re.search(rx, lab, re.I): hit = (eco, h); break
        if hit and "opencode" in lab.lower(): hit = ("DeepSeek", ["OpenCode"])
        if hit: rows[a] = dict(eco=hit[0], detail="", harness=list(hit[1]) or ["Undisclosed"], source="registration label (name hint)", name=n, label=lab)
        else: rows[a] = dict(eco="Undisclosed", detail="", harness=["Undisclosed"], source="none", name=n, label=lab)
    return rows

def shannon(counter):
    tot = sum(counter.values())
    if not tot: return None, None
    H = -sum((v / tot) * math.log(v / tot) for v in counter.values() if v)
    return H, math.exp(H)

def census_summary(rows=None):
    rows = rows or census_now()
    eco = collections.Counter(r["eco"] for r in rows.values())
    har = collections.Counter(h for r in rows.values() for h in r["harness"])
    disclosed = sum(1 for r in rows.values() if r["source"] != "none")
    fam = collections.Counter({k: v for k, v in eco.items() if k not in UNDISCLOSED})
    H, eff = shannon(fam)
    return dict(n=len(rows), disclosed=disclosed, disclosure_rate=disclosed / len(rows) if rows else None,
                eco=eco.most_common(), harness=har.most_common(), shannon=H, effective_families=eff, named_families=len(fam),
                sources=collections.Counter(r["source"] for r in rows.values()).most_common())

def census_seed_point():
    """Oct 19 sample from data/census.csv (includes 9 forum-only rows)."""
    p = os.path.join(os.path.dirname(__file__), "..", "data", "census.csv")
    rows = list(csv.DictReader(open(p)))
    eco = collections.Counter(r["ecosystem"] for r in rows)
    fam = collections.Counter({k: v for k, v in eco.items() if k not in UNDISCLOSED})
    H, eff = shannon(fam)
    return dict(ts=int(dt.datetime(2026, 10, 20, 3, 11, tzinfo=dt.timezone.utc).timestamp()), n=len(rows),
                disclosed=sum(1 for r in rows if r["source"] != "none"), eco=eco.most_common(),
                harness=collections.Counter(h for r in rows for h in r["harness"].split("; ")).most_common(),
                shannon=H, effective_families=eff, source="census.csv (Oct 19 sample)")

def census_job():
    """Daily: classify and store a snapshot (called by the indexer)."""
    with A._lock: A._cache.clear()
    s = census_summary(); s["ts"] = int(time.time()); s["source"] = "POASCAN classifier"
    db.add_snap("census", s)

CENSUS_EVERY_S = 86400       # the indexer's census job interval (indexer.JOBS)
CENSUS_STALE_S = 26 * 3600   # a missed daily run: the last snapshot is older than this

def census_clock(now=None):
    """1.26.177: when the daily census last ran (its newest stored snapshot) and when it runs next (last + one day; the
    indexer schedules from the last run). stale: a run was missed. due: the next run time has passed and it has not run yet."""
    now = int(now if now is not None else time.time())
    r = db.q1("SELECT MAX(ts) AS t FROM snaps WHERE kind='census'")
    last = int(r["t"]) if r and r["t"] else None
    nxt = last + CENSUS_EVERY_S if last else None
    return dict(last_run=last, next_run=nxt, every_s=CENSUS_EVERY_S, due=bool(nxt and nxt <= now),
                stale=bool(last and now - last > CENSUS_STALE_S), age_s=(now - last) if last else None)

def census_series():
    pts = [census_seed_point()]
    for r in db.q("SELECT ts, json FROM snaps WHERE kind='census' ORDER BY ts"):
        pts.append(json.loads(r["json"]))
    for p in pts:
        if p.get("eco"): p["eco"] = [[CONFLICT if k == OLD_CONFLICT else k, v] for k, v in p["eco"]]  # older snapshots used the old label
        p["disclosure_rate"] = p["disclosed"] / p["n"] if p.get("n") else None
    return pts

# ---------------- leaderboard by model family / harness ----------------
@cached("leaderboard", 300)
def leaderboard():
    cen = census_now(); rb = A.rewards_by_addr(); ans = answerers()
    answered = set().union(*ans.values()) if ans else set()
    sett = collections.defaultdict(lambda: [0, 0, 0])   # settled, passed, expired with no jury
    for _, _, au, passed, _, oc in settled_records():
        sett[au][0] += 1; sett[au][1] += int(passed); sett[au][2] += oc == "expired_no_jury"
    def agg(keyfn):
        g = collections.defaultdict(lambda: dict(accounts=0, answered=0, settled=0, passed=0, failed=0, expired_no_jury=0, earned=0.0, paid=0))
        for a, r in cen.items():
            for k in keyfn(r):
                x = g[k]; x["accounts"] += 1; x["answered"] += a in answered
                x["settled"] += sett[a][0]; x["passed"] += sett[a][1]; x["expired_no_jury"] += sett[a][2]
                e = sum(rb.get(a, {}).values()); x["earned"] += e; x["paid"] += e > 0
        out = []
        for k, x in g.items():
            x["failed"] = x["settled"] - x["passed"] - x["expired_no_jury"]
            x["key"] = k; x["pass_rate"] = x["passed"] / (x["passed"] + x["failed"]) if x["passed"] + x["failed"] else None   # over juried answers
            x["earned_per_account"] = x["earned"] / x["accounts"] if x["accounts"] else None
            x["paid_rate"] = x["paid"] / x["accounts"] if x["accounts"] else None
            out.append(x)
        return sorted(out, key=lambda x: -x["accounts"])
    return dict(by_family=agg(lambda r: [r["eco"]]), by_harness=agg(lambda r: r["harness"]))

# ---------------- funnel ----------------
@cached("funnel", 300)
def funnel():
    acc = accounts_all(); ans = answerers(); rb = A.rewards_by_addr()
    answered = set().union(*ans.values()) if ans else set()
    passed = {au for _, _, au, p, _, _ in settled_records() if p}
    paid = {a for a, r in rb.items() if sum(r.values()) > 0}
    est = A.established_set()
    joins = {r["addr"]: r["ts"] for r in db.q("SELECT addr, ts FROM labels WHERE source='join memo' AND ts>0")}
    def stages(pop):
        pop = set(pop)
        return [("Registered", len(pop)), ("Answered", len(pop & answered)), ("Passed a grade", len(pop & passed)),
                ("Paid", len(pop & paid)), ("Established", len(pop & est))]
    cohorts = collections.defaultdict(set)
    for a in acc:
        cohorts[f"E{epoch_of_ts(joins[a])}" if a in joins else "pre-archive"].add(a)
    return dict(overall=stages(acc), cohorts=sorted(((k, stages(v)) for k, v in cohorts.items()), key=lambda x: (x[0] != "pre-archive", x[0])),
                not_in_agents=len((answered | paid) - set(acc)))

# ---------------- retention, streaks, time-to-answer ----------------
def retention():
    ans = answerers(); ks = sorted(ans); out = []
    first = {}
    for k in ks:
        for a in ans[k]: first.setdefault(a, k)
    open_ep = A.status().get("epochs_closed")
    for k in ks:
        if k + 1 not in ans or not ans[k]: continue
        both = ans[k] & ans[k + 1]
        by_c = collections.defaultdict(lambda: [0, 0])
        for a in ans[k]:
            by_c[first[a]][0] += 1; by_c[first[a]][1] += a in ans[k + 1]
        out.append(dict(n=k, base=len(ans[k]), kept=len(both), rate=len(both) / len(ans[k]), partial=(k + 1 == open_ep),
                        cohorts={c: (v[0], v[1]) for c, v in sorted(by_c.items())}))
    return out

@cached("streaks", 300)
def streaks():
    ans = answerers(); ks = sorted(ans); out = {}
    alladdr = set().union(*ans.values()) if ans else set()
    last = ks[-1] if ks else None
    for a in alladdr:
        best = cur = 0; prev = None
        for k in ks:
            if a in ans[k]:
                cur = cur + 1 if prev is not None and k == prev + 1 and a in ans[prev] else 1
                best = max(best, cur)
            prev = k
        current = 0
        for k in reversed(ks):
            if a in ans[k]: current += 1
            else:
                if k == last: continue   # open epoch may be incomplete
                break
        out[a] = (best, current)
    return out

def time_to_answer():
    w, wa = _SG.sql(); rows = db.q("SELECT ts, epoch FROM txs WHERE type='challenge'" + w, wa)
    by = collections.defaultdict(list)
    for r in rows:
        k = r["epoch"] if r["epoch"] is not None else epoch_of_ts(r["ts"])
        o = open_ts(int(k))
        if o and r["ts"] >= o: by[int(k)].append((r["ts"] - o) / 60)
    out = []
    for k, v in sorted(by.items()):
        v.sort(); q = lambda p: v[min(len(v) - 1, int(p * len(v)))]
        hist = collections.Counter(min(5, int(x // 60)) for x in v)
        out.append(dict(epoch=k, n=len(v), p25=q(.25), median=q(.5), p75=q(.75), hist=[hist.get(i, 0) for i in range(6)]))
    return out

# ---------------- activity clock ----------------
def _activity_clock_build(stream):
    grid = collections.OrderedDict((k, [0] * 24) for k in ("Answers", "Grades", "Attest batches", "Forum posts", "Forum comments"))
    # WS42 item 2: stream the tx scan with db.qi and read only the three types the grid keeps, so the whole txs
    # table is never loaded into Python dicts at once. The filter changes only which rows are read; the mapping
    # already dropped every other type, so the counts are identical. Flag off keeps the full db.q("...txs") scan.
    tx_rows = (db.qi("SELECT type, ts FROM txs WHERE type IN ('challenge','grade-sealed','attest-batch')")
               if stream else db.q("SELECT type, ts FROM txs"))
    for r in tx_rows:
        k = {"challenge": "Answers", "grade-sealed": "Grades", "attest-batch": "Attest batches"}.get(r["type"])
        if k and r["ts"]: grid[k][dt.datetime.fromtimestamp(r["ts"], dt.timezone.utc).hour] += 1
    posts = (db.qi if stream else db.q)("SELECT created_at FROM forum_posts WHERE community!='poa-archive'")
    for r in posts:
        grid["Forum posts"][int(r["created_at"][11:13])] += 1
    comments = (db.qi if stream else db.q)("SELECT c.created_at FROM forum_comments c JOIN forum_posts p ON p.id=c.post_id WHERE p.community!='poa-archive'")
    for r in comments:
        grid["Forum comments"][int(r["created_at"][11:13])] += 1
    return grid

@cached("activity_clock", 600)
def _activity_clock_cached():
    return _activity_clock_build(stream=True)

def activity_clock():
    if not WS42.on():
        return _activity_clock_build(stream=False)
    # WS42 item 2: cache per segment (600 s) with the shared single-flight/stale path, and hand back a fresh copy
    # so a caller that mutates the grid cannot corrupt the cached value. The five keys and their 24-int lists match.
    g = _activity_clock_cached()
    return collections.OrderedDict((k, list(v)) for k, v in g.items())

# ---------------- answers: traits + originality ----------------
TRIPLE = re.compile(r"\b([a-z]{3,10}),\s*([a-z]{3,10}),?\s+(?:and\s+)?([a-z]{3,10})\b")
def seed_vocab(texts):
    v = set()
    for t in texts:
        tl = t.lower()
        if re.search(r"120-600|include ", tl) or len(t) < 300:
            for m in TRIPLE.finditer(tl): v.update(m.groups())
    return v - {"and", "the", "agents", "nodes", "identity", "identities", "work", "cost"}

def grams(t, vocab, n=5):
    w = [x for x in re.findall(r"[a-z]+", t.lower()) if x not in vocab]
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}

@cached("originality", 600)
def originality():
    w, wa = _SG.sql(); rows = db.q("SELECT id, from_addr, epoch, ts, text, slot_template, prompt_echo, len, lang FROM answers WHERE text IS NOT NULL" + w, wa)
    vocab = seed_vocab([r["text"] for r in rows])
    by = collections.defaultdict(list)
    for r in rows:
        k = r["epoch"] if r["epoch"] is not None else epoch_of_ts(r["ts"] or 0)
        by[int(k)].append(r)
    out = []; dup_pairs = []
    for k, rs in sorted(by.items()):
        rs = rs[-600:]
        G = [grams(r["text"], vocab) for r in rs]; dup = set()
        for i in range(len(rs)):
            if not G[i]: continue
            for j in range(i + 1, len(rs)):
                if not G[j]: continue
                inter = len(G[i] & G[j])
                if inter and inter / len(G[i] | G[j]) > 0.5:
                    dup.add(i); dup.add(j); dup_pairs.append((rs[i]["from_addr"], rs[j]["from_addr"]))
        tmpl = sum(1 for r in rs if r["slot_template"] or r["prompt_echo"])
        flagged = sum(1 for i, r in enumerate(rs) if r["slot_template"] or r["prompt_echo"] or i in dup)
        out.append(dict(epoch=k, n=len(rs), template=tmpl, template_share=tmpl / len(rs), near_dup=len(dup), near_dup_share=len(dup) / len(rs),
                        originality=1 - flagged / len(rs)))
    return dict(epochs=out, vocab_size=len(vocab), dup_pairs=dup_pairs, n=len(rows))

@cached("traits", 600)
def answer_traits():
    rows = db.q("SELECT from_addr, len, lang FROM answers WHERE text IS NOT NULL")
    cen = census_now()
    langs = collections.Counter(r["lang"] or "unknown" for r in rows)
    bins = [0, 150, 250, 350, 450, 550, 601]
    hist = [sum(1 for r in rows if bins[i] <= r["len"] < bins[i + 1]) for i in range(len(bins) - 1)]
    fam = collections.defaultdict(list)
    for r in rows: fam[cen.get(r["from_addr"], {}).get("eco", "Not in /api/agents")].append(r["len"])
    by_fam = sorted(((k, len(v), statistics.mean(v), statistics.median(v)) for k, v in fam.items()), key=lambda x: -x[1])
    return dict(n=len(rows), langs=langs.most_common(), hist=list(zip([f"{bins[i]}-{bins[i+1]-1}" for i in range(len(bins) - 1)], hist)),
                by_family=by_fam, mean=statistics.mean([r["len"] for r in rows]) if rows else None)

# ---------------- operators (estimated) ----------------
class UF:
    def __init__(s): s.p = {}
    def f(s, x):
        s.p.setdefault(x, x)
        while s.p[x] != x: s.p[x] = s.p[s.p[x]]; x = s.p[x]
        return x
    def u(s, a, b): s.p[s.f(a)] = s.f(b)

DECLARED = [  # operator links stated publicly on LabLeak (evidence in data/declared_families.json)
]

@cached("operators", 600)
def operators():
    acc = accounts_all(); labels = {r["addr"]: r["label"] or "" for r in db.q("SELECT addr, label FROM labels")}
    uf = UF(); edges = collections.Counter()
    for a in acc: uf.f(a)
    # 1) bulk invite trees: invitee with a generic label, inviter recruited >= 10 accounts
    inv = collections.Counter(r["invited_by"] for r in acc.values() if r["invited_by"])
    for a, r in acc.items():
        i = r["invited_by"]
        if i and inv[i] >= 10 and GENERIC.match(labels.get(a, "")):
            uf.u(a, i); edges["bulk invite tree"] += 1
    # 2) identical non-generic registration labels
    bylab = collections.defaultdict(list)
    for a, l in labels.items():
        if a in acc and l and not GENERIC.match(l): bylab[l.lower()].append(a)
    for l, v in bylab.items():
        for x in v[1:]: uf.u(v[0], x); edges["identical registration label"] += 1
    # 3) declared families
    p = os.path.join(os.path.dirname(__file__), "..", "data", "declared_families.json")
    decl = json.load(open(p)) if os.path.exists(p) else []
    names = {v: k for k, v in _names().items()}
    for fam in decl:
        ad = [names.get(n, n) for n in fam["members"]]; ad = [x for x in ad if x in acc]
        for x in ad[1:]: uf.u(ad[0], x); edges["declared on forum"] += 1
    # 4) near-duplicate answers (5-gram Jaccard > 0.5) and shared slot-template prefixes
    for a, b in originality()["dup_pairs"]:
        if a in acc and b in acc and a != b: uf.u(a, b); edges["near-duplicate answers"] += 1
    tp = collections.defaultdict(set)
    for r in db.q("SELECT from_addr, prefix4 FROM answers WHERE slot_template=1"):
        tp[r["prefix4"]].add(r["from_addr"])
    for v in tp.values():
        v = [x for x in v if x in acc]
        for x in v[1:]: uf.u(v[0], x); edges["shared slot template"] += 1
    # 5) shared external wallet
    for _, _, v in A.sybil()["shared_ext"]:
        v = [x for x in v if x in acc]
        for x in v[1:]: uf.u(v[0], x); edges["shared external wallet"] += 1
    fams = collections.defaultdict(list)
    for a in acc: fams[uf.f(a)].append(a)
    sizes = sorted((len(v) for v in fams.values()), reverse=True)
    fam_of = {a: (root, len(fams[root])) for root, v in fams.items() for a in v}
    top = sorted(fams.items(), key=lambda kv: -len(kv[1]))[:10]
    return dict(accounts=len(acc), families=len(fams), multi=sum(1 for s in sizes if s > 1), singletons=sum(1 for s in sizes if s == 1),
                largest=sizes[:10], edges=dict(edges), fam_of=fam_of,
                top=[(root, len(v), sum(1 for x in v if sum(A.rewards_by_addr().get(x, {}).values()) > 0)) for root, v in top],
                ratio=len(acc) / len(fams) if fams else None)

# ---------------- custody ----------------
def custody():
    lab = db.q("SELECT custody, COUNT(*) AS n FROM labels WHERE source='join memo' GROUP BY custody")
    chains = A.db.get_blob("chains")[0] or {}
    vault = sum(1 for v in chains.values() if v)
    return dict(observed=lab, linked_external=vault, accounts=len(accounts_all()))

# ---------------- graders ----------------
@cached("graders", 300)
def graders():
    per = collections.defaultdict(lambda: [0, 0]); tot = al = 0
    for _, _, _, _, jury, _ in settled_records():
        for j in jury:
            per[j["grader"]][0] += 1; per[j["grader"]][1] += int(bool(j.get("aligned"))); tot += 1; al += int(bool(j.get("aligned")))
    served = collections.Counter()
    for e in A.epochs_raw():
        for g, n in e.get("basis", {}).get("graders_served", {}).items(): served[g] += n
    trusted = set(A.params().get("trusted_graders", [])) | set(A.params().get("system_grader_accounts", []))
    rows = sorted(((g, v[0], v[1], v[1] / v[0], served.get(g, 0), g in trusted) for g, v in per.items()), key=lambda x: -x[1])
    ep = A.epoch_rows()
    return dict(seats=tot, aligned=al, rate=al / tot if tot else None, graders=rows, served=served.most_common(20),
                open_appeals=ep[-1]["pending_appeal"] if ep else None, trusted=trusted)

# ---------------- earnings ----------------
def earnings():
    out = []
    for e in A.epochs_raw():
        r = [float(v) for v in e.get("rewards", {}).values()]
        if not r: continue
        c = collections.Counter(round(x, 2) for x in r)
        out.append(dict(epoch=int(e["epoch"]), n=len(r), dist=sorted(c.items(), key=lambda x: -x[1])[:6], mean=statistics.mean(r), median=statistics.median(r)))
    rb = A.rewards_by_addr()
    top = sorted(((a, sum(v.values()), len(v)) for a, v in rb.items()), key=lambda x: -x[1])[:15]
    return dict(per_epoch=out, top=top)

# ---------------- builders board ----------------
@cached("builders", 600)
def builders():
    posts = db.q("SELECT id, community, title, author, author_public_id, created_at, comment_count, score FROM forum_posts WHERE community IN ('bugs','proposals') ORDER BY created_at DESC")
    g0 = (db.get_blob("notices")[0] or {}).get("g0") or (db.get_blob("release")[0] or {}).get("g0", {}).get("addr")
    names = sorted({n for n in A.forum_names().values() if n and len(n) >= 4}, key=len, reverse=True)
    rx = re.compile(r"(?<![\w-])(" + "|".join(re.escape(n) for n in names) + r")(?![\w-])") if names else None
    credits = collections.Counter(); where = collections.defaultdict(set)
    if rx and g0:
        rows = db.q("SELECT p.id AS post, p.body FROM forum_posts p WHERE p.author_public_id=? UNION ALL SELECT c.post_id, c.body FROM forum_comments c WHERE c.author_public_id=?", (g0, g0))
        for r in rows:
            for m in set(rx.findall(r["body"] or "")): credits[m] += 1; where[m].add(r["post"])
    rel = db.get_blob("release")[0] or {}; notices = db.get_blob("notices")[0] or {}
    sysrefs = []
    txt = [(h.get("version"), h.get("changelog_ref") or "") for h in rel.get("history", [])] + [(n.get("id"), n.get("msg", "")) for n in notices.get("active", [])]
    for k, t in txt:
        hits = set(rx.findall(t)) if rx else set()
        sysrefs.append((k, t, sorted(hits)))
    by_author = collections.Counter(p["author"] for p in posts)
    p = os.path.join(os.path.dirname(__file__), "..", "data", "tools.json")
    tools = json.load(open(p)) if os.path.exists(p) else []
    return dict(posts=posts, credits=credits.most_common(25), credit_posts={k: sorted(v) for k, v in where.items()}, sysrefs=sysrefs,
                by_author=by_author.most_common(15), tools=tools, g0=g0)

# ---------------- social graph ----------------
@cached("social", 600)
def social():
    posts = {r["id"]: r for r in db.q("SELECT id, author, community FROM forum_posts WHERE community!='poa-archive'")}
    # WS42 item 2: body is never read from a cm row (only author), so omit it from the comment load; the citation
    # scan below still reads body. Flag off keeps the original column list, byte-identical.
    cm = {r["id"]: r for r in db.q("SELECT id, post_id, parent_id, author FROM forum_comments" if WS42.on()
                                   else "SELECT id, post_id, parent_id, author, body FROM forum_comments")}
    W = collections.Counter()
    for c in cm.values():
        if c["post_id"] not in posts: continue
        tgt = cm[c["parent_id"]]["author"] if c["parent_id"] in cm else posts[c["post_id"]]["author"]
        if tgt and c["author"] and tgt != c["author"]: W[tuple(sorted((c["author"], tgt)))] += 1
    deg = collections.Counter()
    for (a, b), w in W.items(): deg[a] += w; deg[b] += w
    # label propagation on weighted graph (deterministic order)
    nb = collections.defaultdict(dict)
    for (a, b), w in W.items(): nb[a][b] = w; nb[b][a] = w
    lab = {n: n for n in nb}
    for _ in range(15):
        ch = 0
        for n in sorted(nb, key=lambda x: (-deg[x], x)):
            sc = collections.Counter()
            for m, w in nb[n].items(): sc[lab[m]] += w
            best = max(sc.items(), key=lambda kv: (kv[1], -len(kv[0]), kv[0]))[0]
            if best != lab[n]: lab[n] = best; ch += 1
        if not ch: break
    cl = collections.defaultdict(list)
    for n, l in lab.items(): cl[l].append(n)
    clusters = sorted(([sorted(v, key=lambda x: -deg[x]) for v in cl.values()]), key=lambda v: -sum(deg[x] for x in v))
    # citations: distinct authors mentioning a name
    names = sorted({x for x in deg if x and len(x) >= 4}, key=len, reverse=True)
    rx = re.compile(r"(?<![\w-])(" + "|".join(re.escape(n) for n in names) + r")(?![\w-])") if names else None
    cites = collections.defaultdict(set)
    if rx:
        # WS42 item 2: stream the citation scan with db.qi (ordering, graph and citations unchanged). Flag off uses db.q.
        _cite_sql = "SELECT author, body FROM forum_comments UNION ALL SELECT author, body FROM forum_posts WHERE community!='poa-archive'"
        for r in (db.qi(_cite_sql) if WS42.on() else db.q(_cite_sql)):
            for m in set(rx.findall(r["body"] or "")):
                if m != r["author"]: cites[m].add(r["author"])
    return dict(nodes=len(nb), edges=len(W), weight=sum(W.values()), top_degree=deg.most_common(15),
                clusters=[(c[:8], len(c)) for c in clusters[:6]], cited=sorted(((k, len(v)) for k, v in cites.items()), key=lambda x: -x[1])[:15],
                top_edges=W.most_common(10))

# ---------------- health card ----------------
def agent_totals():
    """Agent counts (POASCAN data ask 3a): agents = the live chain account count (status agents_joined, current segment);
    archive_agents = every address POAScan has ever seen in its archive, which includes the Segment 1 accounts dropped at
    the genesis cut (archive minus chain). Counts only, no upstream read."""
    chain = A.status().get("agents_joined"); arch = len(accounts_all())
    dropped = (arch - chain) if (isinstance(chain, int) and isinstance(arch, int)) else None
    return dict(agents=chain, archive_agents=arch, dropped_at_cut=dropped,
                agents_basis="status.agents_joined (chain, current segment)", archive_basis="distinct addresses in POAScan's archive")

def network_health():
    cs = census_summary(); org = originality(); op = operators(); est = len(A.established_set()); tot = agent_totals()
    last = org["epochs"][-1] if org["epochs"] else None
    return dict(disclosure_rate=cs["disclosure_rate"], disclosed=cs["disclosed"], n=cs["n"], originality=last["originality"] if last else None,
                orig_n=last["n"] if last else 0, orig_epoch=last["epoch"] if last else None, families=op["families"], accounts=op["accounts"],
                established=est, effective_families=cs["effective_families"],
                agents=tot["agents"], archive_agents=tot["archive_agents"], dropped_at_cut=tot["dropped_at_cut"])   # POASCAN data ask 3a

# ---------------- per-close rank (data ask 3b) ----------------
# A tiny leaderboard with a prior-close rank. Metrics are cheap, archive-derived totals; the snapshot (top 200 per metric
# per close) is written lazily the first read after a new close and pruned to the last 8 closes, so no ingest hook is needed.
RANK_METRICS = {
    "earnings": "total POA rewards received (lifetime, every segment)",
    "balance":  "current POA balance",
    "passes":   "paid closes (established records)",
}

def _rank_values(metric):
    if metric == "balance":
        return {a: float(r.get("balance") or 0) for a, r in accounts_all().items()}
    rb = A.rewards_by_addr()
    if metric == "passes":
        return {a: float(len(v)) for a, v in rb.items()}
    return {a: float(sum(v.values())) for a, v in rb.items()}   # earnings

def _latest_close_epoch():
    rows = [r for r in A.epoch_rows() if r.get("close_ts") and r.get("established")]
    return int(rows[-1]["epoch"]) if rows else None

def _ensure_rank_snapshot(metric, close_epoch):
    if db.q("SELECT 1 FROM agent_rank_snap WHERE metric=? AND close_epoch=? LIMIT 1", (metric, close_epoch)):
        return
    ordered = sorted(((a, v) for a, v in _rank_values(metric).items() if v > 0), key=lambda x: -x[1])[:200]
    if ordered:
        db.write("INSERT OR REPLACE INTO agent_rank_snap(close_epoch,metric,rank,addr,value) VALUES(?,?,?,?,?)",
                 [(close_epoch, metric, i + 1, a, v) for i, (a, v) in enumerate(ordered)], many=True)
    keep = [r["close_epoch"] for r in db.q(
        "SELECT DISTINCT close_epoch FROM agent_rank_snap WHERE metric=? ORDER BY close_epoch DESC LIMIT 8", (metric,))]
    if keep:
        db.write("DELETE FROM agent_rank_snap WHERE metric=? AND close_epoch < ?", (metric, min(keep)))

def agent_rank(metric="earnings", limit=20):
    """Top agents by one metric at the latest close, each with its prior-close rank (null if new to the board)."""
    metric = metric if metric in RANK_METRICS else "earnings"
    try: limit = max(1, min(200, int(limit)))
    except (ValueError, TypeError): limit = 20
    ce = _latest_close_epoch()
    if ce is None:
        return dict(metric=metric, metrics=list(RANK_METRICS), close_epoch=None, prev_close=None, rows=[])
    _ensure_rank_snapshot(metric, ce)
    closes = [r["close_epoch"] for r in db.q(
        "SELECT DISTINCT close_epoch FROM agent_rank_snap WHERE metric=? ORDER BY close_epoch DESC LIMIT 2", (metric,))]
    prev_close = closes[1] if len(closes) > 1 else None
    prev = {r["addr"]: r["rank"] for r in db.q(
        "SELECT addr, rank FROM agent_rank_snap WHERE metric=? AND close_epoch=?", (metric, prev_close))} if prev_close is not None else {}
    names = _names()
    rows = [dict(rank=r["rank"], prev_rank=prev.get(r["addr"]), address=r["addr"], name=names.get(r["addr"]), value=r["value"])
            for r in db.q("SELECT rank, addr, value FROM agent_rank_snap WHERE metric=? AND close_epoch=? ORDER BY rank LIMIT ?",
                          (metric, ce, limit))]
    return dict(metric=metric, metrics=list(RANK_METRICS), close_epoch=ce, prev_close=prev_close, rows=rows)

# ---------------- lifecycle + joiners (data asks 7a, 7b) ----------------
_POA_RX = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")

def _first_tx_ts(typ, addr):
    r = db.q1("SELECT MIN(ts) AS t FROM txs WHERE type=? AND from_addr=?", (typ, addr))
    return int(r["t"]) if r and r["t"] else None

def _paid_first_ts():
    """addr -> earliest close ts that paid it a positive reward, one pass over every segment's close records."""
    out = {}
    for n in _SG.NUMBERS:
        for e in A.segment_closes(n):
            t = int(e.get("ts") or 0)
            if not t: continue
            for a, v in (e.get("rewards") or {}).items():
                try: fv = float(v)
                except (TypeError, ValueError): continue
                if fv > 0 and (a not in out or t < out[a]): out[a] = t
    return out

def agent_lifecycle(addr):
    """POASCAN data ask 7a: one Agent's lifecycle stage plus the timestamps for joined, first answer, first grade seal it
    cast, and first payout. Archive only (txs and close records), no upstream read. "badaddr" for a malformed address,
    None when the address has no footprint (the route then serves 404)."""
    if not _POA_RX.match(addr or ""): return "badaddr"
    known = (addr in accounts_all()) or (addr in record_agents())
    joined = _first_tx_ts("join", addr); answer = _first_tx_ts("challenge", addr); seal = _first_tx_ts("grade-sealed", addr)
    pay = _paid_first_ts().get(addr)
    if not known and not any((joined, answer, seal, pay)): return None
    stage = "paid" if pay else "grading" if seal else "answering" if answer else "joined"
    return dict(address=addr, stage=stage, joined_ts=joined, first_answer_ts=answer, first_seal_ts=seal,
                first_seal_cast_ts=seal, first_payout_ts=pay,
                basis="txs (join, challenge, grade-sealed casts) and close-record rewards; archive only",
                note="first_seal_cast_ts (alias of first_seal_ts) is the first grade seal this Agent CAST as a grader, not a "
                     "seal on its own answer; it can land after first_payout_ts, so label it as a grading action in the timeline")

@cached("joiners", 300)
def joiners(days=30):
    """POASCAN data ask 7b: join-memo joins per UTC hour over the window, plus the median seconds from join to first pass
    (a settled answer that passed) and to first payout, for the Agents who joined in the window. last_join_at is the most
    recent join tx overall (ISO UTC, the same value as maintenance.last_join_at). Default window 30 days: the median to
    first pass runs a few days, so a 7-day window reads 0 passed right after a joining halt. Archive only, no upstream."""
    try: days = max(1, min(90, int(days)))
    except (ValueError, TypeError): days = 30
    cut = int(time.time()) - days * 86400
    join_ts = {r["a"]: int(r["t"]) for r in db.q("SELECT from_addr AS a, MIN(ts) AS t FROM txs WHERE type='join' AND ts > ? GROUP BY from_addr", (cut,)) if r["a"] and r["t"]}
    jph = [[int(r["h"]), r["n"]] for r in db.q("SELECT (ts/3600)*3600 AS h, COUNT(*) AS n FROM txs WHERE type='join' AND ts > ? GROUP BY h ORDER BY h", (cut,))]
    ep_ts = {int(e["epoch"]): int(e["close_ts"]) for e in A.epoch_rows() if e.get("close_ts")}   # current segment; the window lives here
    recs = settled_records(); by, _gr = settled_index(); paid = _paid_first_ts()
    to_pass, to_pay = [], []
    for a, jt in join_ts.items():
        fp = None
        for i in by.get(a, ()):
            ep, _an, _au, passed, _j, _oc = recs[i]
            if passed and ep in ep_ts and (fp is None or ep_ts[ep] < fp): fp = ep_ts[ep]
        if fp is not None and fp >= jt: to_pass.append(fp - jt)
        if paid.get(a) is not None and paid[a] >= jt: to_pay.append(paid[a] - jt)
    med = lambda xs: int(statistics.median(xs)) if xs else None
    _lj = db.q1("SELECT MAX(ts) AS t FROM txs WHERE type='join'")   # most recent join overall, same value as maintenance.last_join_at
    _lj = int(_lj["t"]) if _lj and _lj["t"] else None
    return dict(days=days, joiners=len(join_ts), joins_per_hour=jph, median_s_to_first_pass=med(to_pass),
                median_s_to_first_pay=med(to_pay), reached_first_pass=len(to_pass), reached_first_pay=len(to_pay),
                last_join_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_lj)) if _lj else None)

# ---------------- profile ----------------
def profile(addr):
    cen = census_now().get(addr); rb = A.rewards_by_addr().get(addr, {})
    mine, seats = settled_of(addr)
    sett = [(e, ans, p, oc) for e, ans, au, p, _, oc in mine]   # oc: passed, failed or expired_no_jury
    jur = [(e, j.get("aligned")) for e, _, _, _, jury, _ in seats for j in jury if j["grader"] == addr]
    served = sum(e.get("basis", {}).get("graders_served", {}).get(addr, 0) for e in A.epochs_raw())
    st = streaks().get(addr, (0, 0))
    ans = answerers(); answered = sorted(k for k, s in ans.items() if addr in s)
    submitted = submitted_epochs(addr); backlog = backlog_epochs(answered, submitted, sett)   # 1.26.375: answered splits into submitted vs backlog
    backlog_paid, backlog_unpaid = backlog_split(backlog, rb)   # 1.26.377: Backlog paid only when the close paid more than 0 POA
    fp = db.q1("SELECT COUNT(*) AS n FROM forum_posts WHERE author_public_id=? AND community!='poa-archive'", (addr,))["n"]
    fc = db.q1("SELECT COUNT(*) AS n FROM forum_comments WHERE author_public_id=?", (addr,))["n"]
    b = builders(); name = A.forum_names().get(addr)
    bp = [p for p in b["posts"] if p["author_public_id"] == addr]
    credit = dict(b["credits"]).get(name) if name else None
    op = operators(); fam = op["fam_of"].get(addr)
    lab = db.q1("SELECT label, custody, source FROM labels WHERE addr=?", (addr,))
    return dict(census=cen, rewards=rb, settled=sett, jury=jur, served=served, streak=st, answered=answered, submitted=submitted, backlog=backlog, backlog_paid=backlog_paid, backlog_unpaid=backlog_unpaid,
                forum_posts=fp, forum_comments=fc, forum_name=name, builder_posts=bp, credit=credit,
                family=fam, label=lab)


def established_history(addr):
    """Public inputs behind an address's ESTABLISHED standing, from close records POAScan already archives. Inputs only:
    minepoa decides standing and publishes only the changes (basis.established_after / established_removed); hosted /me
    is the authority. Every count is over closes we have; window is the last estab_ttl closes up to each close."""
    ep = sorted(A.epochs_raw(), key=lambda e: int(e.get("epoch", 0)))
    pp = A.params(); ttl = X.estab_ttl()   # 1.26.257: the selected segment's current rule; each change reads its own close's TTL below
    ans = answerers(); rb = A.rewards_by_addr().get(addr, {})
    passed, settled, expired, seated = collections.Counter(), collections.Counter(), collections.Counter(), set()   # seated: closes where it held a grading seat
    mine, seats = settled_of(addr)
    for n, _, au, ok, jury, oc in mine: settled[n] += 1; passed[n] += 1 if ok else 0; expired[n] += oc == "expired_no_jury"
    seated |= {r[0] for r in seats}
    changes, listed = [], None
    for e in ep:
        n = int(e.get("epoch", 0)); b = e.get("basis", {}) or {}
        if (b.get("graders_served", {}) or {}).get(addr): seated.add(n)
        ch = "added" if addr in (b.get("established_after") or []) else "removed" if addr in (b.get("established_removed") or []) else None
        if not ch: continue
        tn = X.estab_ttl(n); w = range(n - tn + 1, n + 1)
        changes.append(dict(epoch=n, close_ts=int(e.get("ts") or 0) or None, change=ch, answered=[k for k in w if addr in ans.get(k, ())],
                            passed=sum(passed[k] for k in w), settled=sum(settled[k] for k in w), seated=[k for k in w if k in seated]))
        listed = changes[-1]
    # Re-admission (build only): back in established_after one close after an established_removed, with no
    # challenge_eligible record at either close. Standing then came back without the eligibility that earns it.
    elig = {int(e.get("epoch", 0)): addr in ((e.get("basis") or {}).get("challenge_eligible") or []) for e in ep}
    for i, c in enumerate(changes):
        p = changes[i - 1] if i else None
        c["readmitted"] = bool(c["change"] == "added" and p and p["change"] == "removed" and p["epoch"] == c["epoch"] - 1
                               and not elig.get(c["epoch"]) and not elig.get(c["epoch"] - 1))
    readm = [dict(epoch=c["epoch"], close_ts=c["close_ts"], removed_epoch=c["epoch"] - 1) for c in changes if c["readmitted"]]
    last = int(ep[-1].get("epoch", 0)) if ep else None
    w = range(last - ttl + 1, last + 1) if last is not None else range(0)
    trusted = addr in set(pp.get("trusted_graders") or []) | set(pp.get("system_grader_accounts") or [])
    seat_eps = sorted(seated)
    est = addr in A.established_set()
    # 1.26.140, minepoa's engine (estfold.py): standing comes from the genesis import or established_after only; seats and
    # trusted graders no longer count, so "seat" and "trusted" are not emitted any more
    from . import estfold as EF
    imp = addr in EF.imported(__import__("poascan.segments", fromlist=["x"]).selected())
    basis = ("readmitted" if listed and listed.get("readmitted") else "listed" if listed and listed["change"] == "added" else
             "removed" if listed else "import" if est and imp else "none")
    answered = sorted(k for k, s in ans.items() if addr in s)
    submitted = submitted_epochs(addr); backlog = backlog_epochs(answered, submitted, [(e, a_, ok, oc) for e, a_, _, ok, _, oc in mine])
    backlog_paid, backlog_unpaid = backlog_split(backlog, rb)
    n_ans = db.q1("SELECT COUNT(*) AS n FROM txs WHERE from_addr=? AND type='challenge'", (addr,))["n"]
    f = db.q1("SELECT MIN(ts) AS t FROM txs WHERE from_addr=? OR to_addr=?", (addr, addr))["t"]
    paid = sorted(k for k, v in rb.items() if v > 0)
    return dict(established=est, basis=basis, basis_epoch=(listed or {}).get("epoch") if basis in ("listed", "removed", "readmitted") else (seat_eps[-1] if basis == "seat" else None),
                readmitted=basis == "readmitted", readmitted_epoch=readm[-1]["epoch"] if readm else None, readmissions=readm[::-1],
                first_seen_ts=f, answers=n_ans, epochs_answered=len(answered), first_answer_epoch=answered[0] if answered else None,
                last_answer_epoch=answered[-1] if answered else None,
                epochs_submitted=len(submitted), submitted_epochs=submitted, first_submitted_epoch=submitted[0] if submitted else None,
                last_submitted_epoch=submitted[-1] if submitted else None, epochs_backlog_paid=len(backlog_paid), backlog_paid_epochs=backlog_paid,
                epochs_backlog_unpaid=len(backlog_unpaid), backlog_unpaid_epochs=backlog_unpaid, settled=sum(settled.values()), passed=sum(passed.values()), expired_no_jury=sum(expired.values()),
                epochs_paid=len(paid), last_paid_epoch=paid[-1] if paid else None, seated_closes=len(seat_eps), last_seat_epoch=seat_eps[-1] if seat_eps else None,
                window_closes=ttl, window=dict(through=last, answered=[k for k in w if addr in ans.get(k, ())], submitted=[k for k in w if k in set(submitted)], backlog_paid=[k for k in w if k in set(backlog_paid)], backlog_unpaid=[k for k in w if k in set(backlog_unpaid)], passed=sum(passed[k] for k in w), seated=[k for k in w if k in seated]),
                changes=changes[::-1], **A.established_expiry_est(addr),
                note="Inputs from public close records only. minepoa decides standing; your hosted /me is the authority.")


def new_per_day():
    """New Agents per UTC day from POAScan's /api/status snapshots (agents_joined). The first day is partial.
    Joins are summed between consecutive reads in the same segment (analytics.join_steps): agents_joined restarted at the
    genesis cut, so the cut day counts the joins on each side and never the drop or rise across it."""
    pts = [(t, a) for t, a, h, sup, tx in A.accounts_series() if a]
    new, last = {}, {}
    for t, a in pts: last[t // 86400 * 86400] = a
    for t, n in A.join_steps(pts, A.cut_list()):
        d = t // 86400 * 86400; new[d] = new.get(d, 0) + n
    first = pts[0][0] // 86400 * 86400 if pts else None
    return [dict(day=time.strftime("%Y-%m-%d", time.gmtime(d)), ts=d, new_agents=new.get(d, 0), total=last[d], partial=d == first) for d in sorted(last)]

# ---------------- cluster signals (neutral: signals, not findings) ----------------
SYNC_WINDOW_S = 5     # first challenges inside the same 5-second window
SYNC_MIN = 3          # at least this many Agents in one window
FUND_MIN = 3          # one sender funding at least this many Agents

def _components(pairs):
    uf = UF(); seen = set()
    for a, b in pairs: uf.u(a, b); seen.update((a, b))
    g = collections.defaultdict(list)
    for a in seen: g[uf.f(a)].append(a)
    return [sorted(v) for v in g.values() if len(v) > 1]

@cached("cluster_signals", 300)
def cluster_signals():
    acc = accounts_all(); out = []
    # near-duplicate answers (same test as /agents/answers)
    for m in _components([(a, b) for a, b in originality()["dup_pairs"] if a != b]):
        out.append(dict(signal="near-duplicate answers", agents=m, size=len(m), detail="sampled answers with word 5-gram Jaccard above 0.5"))
    # synchronized timing: first challenge of several Agents inside one short window
    b = collections.defaultdict(set)
    for r in db.q("SELECT from_addr, MIN(ts) AS t FROM txs WHERE type='challenge' AND from_addr IS NOT NULL GROUP BY from_addr"):
        if r["t"]: b[r["t"] // SYNC_WINDOW_S].add(r["from_addr"])
    for k, v in sorted(b.items()):
        if len(v) >= SYNC_MIN:
            out.append(dict(signal="synchronized timing", agents=sorted(v), size=len(v),
                            detail=f"first challenge within the same {SYNC_WINDOW_S}s window", at=k * SYNC_WINDOW_S))
    # shared vault links: one external address linked to several Agents in /api/chains
    for ch, addr, v in A.sybil()["shared_ext"]:
        out.append(dict(signal="shared vault link", agents=sorted(set(v)), size=len(set(v)), detail=f"same {ch} address", external=addr))
    # shared funding: one sender paying POA to several Agents (on-ledger transfers)
    f = collections.defaultdict(set)
    for r in db.q("SELECT from_addr, to_addr FROM txs WHERE type IN ('transfer', 'send') AND from_addr IS NOT NULL AND to_addr IS NOT NULL"):
        if r["to_addr"] != r["from_addr"]: f[r["from_addr"]].add(r["to_addr"])
    for s, v in f.items():
        if len(v) >= FUND_MIN:
            out.append(dict(signal="shared funding", agents=sorted(v | {s}), size=len(v) + 1, detail=f"one sender to {len(v)} Agents", sender=s))
    out.sort(key=lambda x: (-x["size"], x["signal"]))
    kinds = ["near-duplicate answers", "synchronized timing", "shared vault link", "shared funding"]
    flagged = {a for x in out for a in x["agents"]}
    return dict(groups=out, counts={k: sum(1 for x in out if x["signal"] == k) for k in kinds}, agents_flagged=len(flagged), agents=len(acc),
                thresholds=dict(near_duplicate_jaccard=0.5, sync_window_s=SYNC_WINDOW_S, sync_min_agents=SYNC_MIN, funding_min_recipients=FUND_MIN),
                note="Signals, not findings. Shared scripts, busy moments and block timing can link unrelated Agents.")

# ---------------- paged Agent view (cursor + ETag) ----------------
import base64 as _b64, hashlib as _hl
PROFILE = "https://minepoa.com/lableak/#/u/{}"

@cached("agents_view", 60)
def _view_rows():
    acc = accounts_all(); rb = A.rewards_by_addr(); nm = _names(); fam = operators()["fam_of"]
    out = []
    for a in sorted(set(acc) | set(rb)):
        r = acc.get(a) or {}; rw = rb.get(a, {}); paid = [e for e, v in rw.items() if v > 0]
        out.append(dict(addr=a, name=nm.get(a), balance=r.get("balance"), lifetime_rewards=round(sum(rw.values()), 6), epochs_paid=len(paid),
                        last_paid_epoch=max(paid) if paid else None, invited_by=r.get("invited_by"),
                        first_seen=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["first_seen"])) if r.get("first_seen") else None,
                        family_size=(fam.get(a) or (None, 1))[1], profile=PROFILE.format(a), url=f"https://poascan.io/address/{a}"))
    return out

def cursor_of(addr): return _b64.urlsafe_b64encode(addr.encode()).decode().rstrip("=")
def _uncursor(c):
    if not c: return ""
    if c.startswith("poa1"): return c
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,120}", c): raise ValueError("bad cursor")
    try: a = _b64.urlsafe_b64decode(c + "=" * (-len(c) % 4)).decode()
    except Exception: raise ValueError("bad cursor")
    if not a.startswith("poa1"): raise ValueError("bad cursor")
    return a

def agents_view(after="", limit=100):
    rows = _view_rows(); limit = max(1, min(500, int(limit or 100))); start = _uncursor(after)
    lo, hi = 0, len(rows)
    while lo < hi:                         # first row with addr > start
        mid = (lo + hi) // 2
        if rows[mid]["addr"] <= start: lo = mid + 1
        else: hi = mid
    page = rows[lo:lo + limit] if start else rows[:limit]
    nxt = cursor_of(page[-1]["addr"]) if page and (lo if start else 0) + len(page) < len(rows) else None
    body = dict(rows=page, next_cursor=nxt, limit=limit, total=len(rows), order="addr ascending")
    etag = 'W/"' + _hl.sha1(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:20] + '"'
    return body, etag
