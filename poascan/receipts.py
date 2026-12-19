"""Answer receipts: one record per answer (challenge tx) built only from data POAScan already archives:
the tx itself, close records (basis.pending / basis.settled / rewards) and cached grade-sealed details.
Fields that the public records cannot show are None (unknown), never a guess."""
import json, time
from . import db, analytics as A, indexer as I, segments as S, outcome as O

QUORUM_DEFAULT = 4

@A.close_memo("receipt_closes")
def _close_index():
    """The close record part of index() (1.26.235: once per close, each close's pending list read from disk)."""
    ep = sorted(A.epochs_raw(), key=lambda e: int(e.get("epoch", 0)))
    out, credited, elig, chal = {}, {}, {}, {}
    for e in ep:
        n = int(e.get("epoch", 0)); b = e.get("basis") or {}
        credited[n] = set((e.get("rewards") or {}).keys())
        elig[n] = set(b.get("challenge_eligible") or []); chal[n] = dict(e.get("challenges") or {})
        for t, p in (A.pending_of(e) or {}).items():
            r = out.setdefault(t, {}); r.setdefault("first", n); r["last"] = n
            r.update(since=A.since_of(t, p), panel=len(p.get("panel") or []), kind=p.get("kind"),
                     graded=len({g.get("grader") for g in p.get("grades") or []}) if "grades" in p else None)   # grades: the live seal list, from the merge on
        for s in b.get("settled") or []:
            t = s.get("answer")
            if t: out.setdefault(t, {})["settled"] = dict(close=n, passed=bool(s.get("passed")), outcome=O.of(s), seals=len(s.get("jury") or []), author=s.get("from"))
    return out, credited, elig, chal, [int(e.get("epoch", 0)) for e in ep]

@A.close_memo("receipt_light")
def _light():
    """What one receipt reads from the close records besides its own pending rows (1.26.235): the last close, each close by
    epoch (rewards, challenge_eligible, challenges) and each settled answer. Small; built once per close."""
    ep = sorted(A.epochs_raw(), key=lambda e: int(e.get("epoch", 0)))
    by, st = {}, {}
    for e in ep:
        n = int(e.get("epoch", 0)); by[n] = e
        for x in (e.get("basis") or {}).get("settled") or []:
            t = x.get("answer")
            if t: st[t] = dict(close=n, passed=bool(x.get("passed")), outcome=O.of(x), seals=len(x.get("jury") or []), author=x.get("from"))
    raw = A.epochs_raw(); ok = all(A._loc(e) is not None and A._loc(e)[1] == i for i, e in enumerate(raw)) and [int(e.get("epoch", 0)) for e in raw] == [int(e.get("epoch", 0)) for e in ep]
    return dict(by=by, settled=st, last=int(ep[-1].get("epoch", 0)) if ep else None, rows_ok=ok, kind=S.blob_kind())

SEAL_DETAIL = ("SELECT json_extract(json, '$.from_addr') AS f FROM tx_detail WHERE json_extract(json, '$.type') = 'grade-sealed' "
               "AND json_extract(json, '$.body.assignment') = ?")   # uses tx_detail_assign (db.init)

def one(tid):
    """(rec, ix) for one answer: index()["rec"][tid] and the parts of index() a receipt reads, from pend_ix, the slim
    records and two indexed seal queries; nothing over every answer (1.26.235). Falls back to index() when the rows are
    not in epoch order."""
    L = _light()
    if not L["rows_ok"]:
        ix = index(); return ix["rec"].get(tid, {}), ix
    raw = A.epochs_raw(); r = {}
    runs = db.q("SELECT pos0, pos1, v FROM pend_ix WHERE kind=? AND tx=?", (L["kind"], tid))
    if runs:
        n_of = lambda pos: int(raw[pos].get("epoch", 0))
        lr = max(runs, key=lambda x: x["pos1"]); p = json.loads(lr["v"])
        r = dict(first=min(n_of(x["pos0"]) for x in runs), last=n_of(lr["pos1"]), since=A.since_of(tid, p), panel=len(p.get("panel") or []), kind=p.get("kind"),
                 graded=len({g.get("grader") for g in p.get("grades") or []}) if "grades" in p else None)
    if tid in L["settled"]: r["settled"] = L["settled"][tid]
    s = {x["f"] for x in db.q(SEAL_DETAIL, (tid,)) if x["f"]}
    try: s |= {x["f"] for x in db.q("SELECT t.from_addr AS f FROM seal_links s JOIN txs t ON t.id = s.seal WHERE s.answer = ?", (tid,)) if x["f"]}
    except Exception: pass   # table not created yet (fast index off)
    by = L["by"]
    class _Per(dict):   # credited / elig / chal for the closes a receipt asks about, built on first read
        def __init__(self, f): super().__init__(); self.f = f
        def __missing__(self, k):
            if k not in by: raise KeyError(k)
            v = self[k] = self.f(by[k]); return v
        def __contains__(self, k): return k in by
        def get(self, k, d=None): return self[k] if k in by else d
    ix = dict(credited=_Per(lambda e: set((e.get("rewards") or {}).keys())), elig=_Per(lambda e: set((e.get("basis") or {}).get("challenge_eligible") or [])),
              chal=_Per(lambda e: dict(e.get("challenges") or {})), seals={tid: len(s)} if s else {}, last=L["last"])
    return r, ix

@A.cached("receipt_index", 60)
def index():
    """Per answer txid: first/last close it sat in pending, its record there, and the close that settled it."""
    out, credited, elig, chal, closes = _close_index()
    seals = {}
    for r in db.q("SELECT json_extract(json, '$.body.assignment') AS a, json_extract(json, '$.from_addr') AS f FROM tx_detail "
                  "WHERE json_extract(json, '$.type') = 'grade-sealed'"):
        if r["a"] and r["f"]: seals.setdefault(r["a"], set()).add(r["f"])
    try:   # seal links read from the fast index (fastindex.bodies): same (answer, grader) pairs, one per seal tx
        for r in db.q("SELECT s.answer AS a, t.from_addr AS f FROM seal_links s JOIN txs t ON t.id = s.seal"):
            if r["a"] and r["f"]: seals.setdefault(r["a"], set()).add(r["f"])
    except Exception: pass   # table not created yet (fast index off)
    return dict(rec=out, credited=credited, elig=elig, chal=chal, seals={k: len(v) for k, v in seals.items()}, last=closes[-1] if closes else None)

# expired_no_jury (1.26.224): settled with expired true and no jury; never a failure (outcome.py).
# basis_state (LabLeak 1375 c3176): where the answer sits in the close records. settled: in a close's basis.settled;
# pending: in the latest close's basis.pending; absent: its epoch has closed and it is in neither (vanished from pending,
# or never recorded); None: its epoch has not closed yet.
BASIS = {"passed": "settled", "failed": "settled", "expired_no_jury": "settled", "pending": "pending", "vanished": "absent", "unrecorded": "absent"}

def _num(v):
    try: return float(v)
    except (TypeError, ValueError): return None

def _detail(tid, fetch):
    try: return I.get_tx_detail(tid, allow_fetch=fetch)
    except Exception: return I.get_tx_detail(tid, allow_fetch=False)

def receipt(tid, fetch=False, row=None):
    """Receipt for one answer tx, or None when tid is not a known answer. fetch=True may read the tx once from
    minepoa.com (same as viewing /tx); it is cached for good once final. Read against the close records of the tx's own
    segment (segments.py): a segment 1 answer is never matched to a segment 2 close with the same number."""
    tid = tid.lower()
    row = row or db.q1("SELECT id, type, from_addr, epoch, ts, final, segment FROM txs WHERE id=?", (tid,))
    seg = (row or {}).get("segment") or S.of_ts((row or {}).get("ts"))
    with S.use(seg):
        r = _receipt(tid, fetch, row)
    if r and r.get("accepted"): r["segment"] = seg
    return r

def _receipt(tid, fetch, row):
    d = _detail(tid, fetch) if (fetch or not row) else (I.get_tx_detail(tid, allow_fetch=False) or {})
    d = d or {}
    typ = (row or {}).get("type") or d.get("type")
    if typ != "challenge":
        bad = db.q1("SELECT error FROM invalid_txs WHERE txid=?", (tid,))
        if bad: return dict(tx=tid, accepted=False, status="refused", note=bad["error"])
        return None
    r, ix = one(tid); body = d.get("body") or {}
    ts = int((row or {}).get("ts") or d.get("ts") or 0) or None
    ep = (row or {}).get("epoch")
    if ep is None: ep = d.get("epoch") if d.get("epoch") is not None else body.get("epoch")
    author = (row or {}).get("from_addr") or d.get("from_addr") or (r.get("settled") or {}).get("author")
    last = ix["last"]; st = r.get("settled"); q = int(A.params().get("grade_quorum") or QUORUM_DEFAULT)
    if st: status = st.get("outcome") or ("passed" if st["passed"] else "failed")
    elif r.get("last") is not None and last is not None and r["last"] < last: status = "vanished"
    elif r.get("last") is not None: status = "pending"
    elif ep is not None and last is not None and int(ep) <= last: status = "unrecorded"
    else: status = "awaiting_close"
    seals_close = None
    if st: seals, seals_exact = st["seals"], True
    else:
        n = ix["seals"].get(tid); g = r.get("graded")
        if g is not None and (n or 0) <= g: seals, seals_exact, seals_close = g, True, r.get("last")   # exact as of that close
        else: seals, seals_exact = (n, False) if n else (None, False)
    counting = need = None; src = "close_record" if seals_exact else "archived_txs" if seals is not None else None; seals_as_of = None
    if not st:   # 1.26.137: a pending answer in minepoa's grading list: exact seals, the ones that count, and need
        from . import grading as GR
        g = GR.row_of(tid)
        if g: seals, seals_exact, seals_close, counting, need, src, seals_as_of = g["raw"], True, None, g["qual"], g["need"], "minepoa_grading", GR.upstream_as_of(); q = int((GR.current() or {}).get("quorum") or q)
    paid_close = None; paid = None
    if st:
        if st["passed"] and author: paid = author in ix["credited"].get(st["close"], set()); paid_close = st["close"] if paid else None
        elif not st["passed"]: paid = False
    since = r.get("since") if r.get("since") is not None else ep
    # The answer's own close, keyed on (author, epoch) in challenge_eligible and challenges, not on rewards (LabLeak 1370 c3269, c3502).
    k = int(ep) if ep is not None else None
    have = k is not None and k in ix["elig"] and author is not None
    ce = (author in ix["elig"][k]) if have else None
    ca = ix["chal"][k].get(author) if have else None
    bs = BASIS.get(status)
    return dict(tx=tid, address=author, epoch=ep, accepted=True, final=bool((row or {}).get("final") or d.get("final")),
                seed=body.get("seed"), submitted_at=ts, age_s=int(time.time() - ts) if ts else None,
                closes_waited=(last - int(since)) if (last is not None and since is not None and status in ("pending", "vanished")) else None,
                status=status, kind=r.get("kind"), panel=r.get("panel") if status in ("pending", "vanished") else None,
                seals=seals, seals_exact=seals_exact, seals_as_of_close=seals_close, quorum=q, seals_counting=counting, seals_need=need, seals_source=src, seals_as_of=seals_as_of,
                settled_close=st["close"] if st else None, passed=st["passed"] if st else None, expired_no_jury=(status == O.EXPIRED) if st else None,
                paid_close=paid_close, address_credited=paid, reward_attributable=None,
                paid_state=("unconfirmed" if S.unconfirmed(paid_close, (row or {}).get("segment") or S.selected()) else "recorded") if paid_close is not None else None,
                vanished=status == "vanished", last_pending_close=r.get("last"),
                basis_state=bs, challenge_eligible=ce, challenges_amount=ca,
                paid_via_challenge_eligible=(bs == "absent" and bool(ce) and (_num(ca) or 0) > 0) if have and bs else None)

def for_address(a, limit=50):
    rows = db.q("SELECT id, type, from_addr, epoch, ts, final, segment FROM txs WHERE from_addr=? AND type='challenge' ORDER BY ts DESC LIMIT ?", (a, limit))
    return [x for x in (receipt(r["id"], row=r) for r in rows) if x]

# ---------------------------------------------------------------- HTML
from html import escape as E
from .ui import dur, short, table

UNK = '<span class="na">Unknown</span>'
TAG = {"passed": "ok", "failed": "bad", "vanished": "warn", "refused": "bad"}
LABEL = {"passed": "Passed", "failed": "Failed", "expired_no_jury": O.LABEL[O.EXPIRED], "pending": "Pending", "awaiting_close": "Awaiting close",
         "vanished": "Dropped at close", "unrecorded": "No record", "refused": "Refused"}

def _e(r, n):
    """E5, or S1 E5 for an answer from an archived segment."""
    sg = r.get("segment") or S.CURRENT
    return f"E{n}" if sg == S.CURRENT else f"S{sg} E{n}"

def status_tag(r, short=False):
    s = r["status"]; c = r.get("settled_close") if s in ("passed", "failed", O.EXPIRED) else r.get("last_pending_close") if s == "vanished" else None
    at = f' · {_e(r, c)}' if c is not None else ""
    if s == O.EXPIRED and short: return f'<span class="tag" title="{LABEL[s]}">{O.SHORT[s]}{at}</span>'   # narrow lists: Expired, full label on hover
    return f'<span class="tag {TAG.get(s, "")}">{LABEL[s]}{at}</span>'   # pending, awaiting close and expired stay neutral

def seals_txt(r):
    q = r["quorum"]
    if r["seals"] is None: return f'{UNK} <span class="dim">/ {q}</span>'
    if r.get("seals_counting") is not None: return f'<span class="num">{r["seals_counting"]}</span> <span class="dim">/ {q} · {r["seals"]} seal{"" if r["seals"] == 1 else "s"}</span>'
    return f'<span class="num">{"" if r["seals_exact"] else "≥"}{r["seals"]}</span> <span class="dim">/ {q}</span>'

def paid_txt(r):
    if r.get("paid_via_challenge_eligible"): return f'{_e(r, r["epoch"])} <span class="dim">· challenge-eligible, not in basis</span>'
    if r["address_credited"] is True: return _e(r, r["paid_close"]) + (' <span class="tag warn">Unconfirmed</span>' if r.get("paid_state") == "unconfirmed" else "")
    if r["passed"] is True: return f'No credit at {_e(r, r["settled_close"])}'
    if r["passed"] is False: return "No"
    return '<span class="dim">Not settled</span>'

def age_txt(r):
    a = dur(r["age_s"]) if r.get("age_s") is not None else UNK
    w = r.get("closes_waited") if r["status"] == "pending" else None
    return a + (f' <span class="dim">· {w} close{"" if w == 1 else "s"} pending</span>' if w else "")

def card_html(r):
    """kv rows for the /tx receipt card."""
    rows = [("Accepted", "Yes" if r["accepted"] else "No"), ("Seed", f'<span class="mono">{E(r["seed"])}</span>' if r.get("seed") else UNK),
            ("Age", age_txt(r)), ("Status", status_tag(r)),
            ("Seals", seals_txt(r) + (f' <span class="dim">· panel {r["panel"]}</span>' if r.get("panel") is not None else "")),
            ("Paid", paid_txt(r))]   # vanished shows as the status, not a second row
    return "".join(f'<div class="kv"><span>{k}</span><div>{v}</div></div>' for k, v in rows)

def list_html(rs):
    """Compact list: quorum sits in the header, unsettled rows leave Paid blank."""
    q = rs[0]["quorum"] if rs else None
    def sl(r): return UNK if r["seals"] is None else f'<span class="num">{"" if r["seals_exact"] else "≥"}{r["seals"]}</span>'
    def pd(r): return paid_txt(r) if r["passed"] is not None or r.get("paid_via_challenge_eligible") else '<span class="dim">·</span>'
    return table(["Answer", "Status", f"Seals / {q}" if q else "Seals", "Paid"],
                 [[f'<span class="ep dim">{_e(r, r["epoch"])}</span> <a class="mono hash" href="/tx/{E(r["tx"])}" title="{E(r["tx"])}">{E(short(r["tx"], 4, 4))}</a>',
                   status_tag(r, True), sl(r), pd(r)] for r in rs], cls="rcpt")

# ---------------------------------------------------------------- graded answers (1.26.465)
# Every graded answer of one address: the answers a close settled (basis.settled), newest first, 20 a page by default.
# Result is passed, failed (a jury failed it) or expired_no_jury (settled with no jury: never counted as failed). Pay is
# POAScan's attribution from public close records: the address's `challenges` amount in the close that settled the answer,
# split evenly over its passed answers that close settled (pay_shared_by). Rewards are published per address, so this is
# not an official per answer figure, and grading pay is not in it. Close records and the archive only, no upstream read.
GRADED_PAGE = 20
GRADED_MAX = 100

def _graded_all(a):
    L = _light(); st = L["settled"]
    w, wa = S.sql()
    rows = db.q("SELECT id, epoch, ts FROM txs WHERE from_addr=? AND type='challenge'" + w + " ORDER BY ts DESC, id DESC", (a,) + wa)
    out = []
    for r in rows:
        s = st.get(r["id"]) or st.get((r["id"] or "").lower())
        if not s: continue
        oc = s.get("outcome") or (O.PASSED if s["passed"] else O.FAILED)
        out.append(dict(tx=r["id"], epoch=r["epoch"], settled_close=s["close"], result=oc, seals=s.get("seals"), ts=r["ts"]))
    passes = {}
    for x in out:
        if x["result"] == O.PASSED: passes[x["settled_close"]] = passes.get(x["settled_close"], 0) + 1
    for x in out:
        x["pay"] = None; x["pay_shared_by"] = None
        if x["result"] != O.PASSED: x["pay"] = 0.0; continue
        e = L["by"].get(x["settled_close"]) or {}
        v = _num((e.get("challenges") or {}).get(a))
        n = passes.get(x["settled_close"], 1)
        if v is not None: x["pay"] = round(v / n, 6); x["pay_shared_by"] = n
    return out

def graded(a, offset=0, limit=GRADED_PAGE):
    """{address, total, passed, failed, expired_no_jury, offset, limit, next_offset, prev_offset, rows, ...} for one address."""
    offset = max(0, int(offset)); limit = max(1, min(GRADED_MAX, int(limit)))
    allr = _graded_all(a)
    n = len(allr); page = allr[offset:offset + limit]
    cnt = lambda k: sum(1 for x in allr if x["result"] == k)
    return dict(address=a, total=n, passed=cnt(O.PASSED), failed=cnt(O.FAILED), expired_no_jury=cnt(O.EXPIRED),
                offset=offset, limit=limit, next_offset=offset + limit if offset + limit < n else None,
                prev_offset=max(0, offset - limit) if offset > 0 else None, rows=page, segment=S.selected(),
                pay_basis="challenges amount in the settling close, split over that close's passed answers; not an official per answer figure",
                method="https://poascan.io/about#graded")

RESULT_LABEL = {O.PASSED: "Pass", O.FAILED: "Fail", O.EXPIRED: "Expired, no jury"}
RESULT_TAG = {O.PASSED: "ok", O.FAILED: "bad", O.EXPIRED: ""}

def _graded_cells(g):
    from .ui import poa
    out = []
    for x in g["rows"]:
        sg = {"segment": g.get("segment")}
        res = f'<span class="tag {RESULT_TAG[x["result"]]}">{RESULT_LABEL[x["result"]]}</span>'
        if x["result"] != O.PASSED: pay = ""   # Dec 9 follow-up: a Fail or expired row leaves Pay empty, not a lone dot
        else:
            pay = poa(x["pay"], mined=True) if x["pay"] is not None else UNK
            if (x.get("pay_shared_by") or 1) > 1: pay += f' <span class="dim" title="Split evenly over the {x["pay_shared_by"]} passed answers that close settled">÷{x["pay_shared_by"]}</span>'
        out.append([f'<span class="ep dim">{_e(sg, x["epoch"])}</span> <a class="mono hash" href="/tx/{E(x["tx"])}" title="{E(x["tx"])}">{E(short(x["tx"], 4, 4))}</a>',
                    res, f'<a href="/epoch/{int(x["settled_close"])}">{_e(sg, x["settled_close"])}</a>', pay])
    return out

def graded_table(g):
    return table(["Answer", "Outcome", "Settled", "Pay"], _graded_cells(g), cls="rcpt graded", pri=(0, 1, 3), usd=(3,))

def graded_rows_html(g):
    """The tbody rows of one page (the pager swaps them in place)."""
    t = graded_table(g); i = t.find("<tbody>"); j = t.rfind("</tbody>")
    return t[i + 7:j] if i >= 0 and j > i else ""

def graded_pager(g):
    """'21 to 40 of 121' with Back and Next buttons. One page at a time, never infinite scroll."""
    if not g["total"]: return ""
    a = E(g["address"]); lo = g["offset"] + 1; hi = g["offset"] + len(g["rows"])
    def b(lbl, o):
        if o is None: return f'<button type="button" class="btn ghost" disabled>{lbl}</button>'
        return f'<button type="button" class="btn ghost pg-btn" data-pg="/fragment/graded?address={a}&amp;offset={int(o)}">{lbl}</button>'
    return f'<div class="pager"><span class="dim pg-at">{lo:,} to {hi:,} of {g["total"]:,}</span>' + b("Back", g["prev_offset"]) + b("Next", g["next_offset"]) + '</div>'

def graded_card_html(g):
    """The Graded card body: totals, one page of rows and the pager."""
    if not g["total"]: return '<p class="na">No graded answers yet.</p>'
    tot = (f'<div class="gsum"><span>Pass <b class="num">{g["passed"]:,}</b></span><span>Fail <b class="num">{g["failed"]:,}</b></span>'
           f'<span>Expired, no jury <b class="num">{g["expired_no_jury"]:,}</b></span></div>')
    return tot + graded_table(g) + graded_pager(g)

def graded_fragment(qs):
    """/fragment/graded: {html, pager} for one page. ValueError on a bad address or offset."""
    import re as _re
    a = (qs.get("address") or [""])[0]
    if not _re.fullmatch(r"poa1[1-9A-HJ-NP-Za-km-z]{20,60}", a): raise ValueError("address")
    o = int((qs.get("offset") or ["0"])[0])
    if o < 0 or o > 10 ** 6: raise ValueError("offset")
    g = graded(a, o, GRADED_PAGE)
    return dict(html=graded_rows_html(g), pager=graded_pager(g), offset=g["offset"], total=g["total"])
