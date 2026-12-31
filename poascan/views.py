"""Server-rendered pages."""
import json, os, time, math, collections, threading, datetime as dt, re
from . import db, analytics as A, agents as G, indexer as I
from . import segments as SG, outcome as OC, econ as EC
from .ui import *
from . import ui as _ui
from . import kit as KIT   # shared page kit: hero, KPI card, tab module (kit.py)
from . import views2 as V2
from . import takesview as _TVW
from . import market as X   # swap data via the swap module's API: ≈$, Token price figures, tx swap rows
from . import views3 as V3
from . import slotlatch as SL   # 1.26.263: slot latch pins
from . import closepause as CPZ   # 1.26.192: Paused tag on close records that flag a halt
from . import chartpop as CP   # the pop-out definitions (CP.TIPS) also titled on the Home cards
from . import bench as BN
from . import marks as MK
from . import profile as PF
from . import receipts as RC
from . import history as HI
from . import kin as KN
from . import calibration as CA
from . import cohorts as CO
from . import standing as SD
from . import strain as ST   # 1.26.89: halted-lookup note and empty state on /tx

# WS52 fix 3 (POASCAN_WS52_RESERVED_BUDGET, exact "1", off by default, fail-closed): the WS50 light /tx page build runs
# under an analytics deadline so a held analytics lock (the Dec 31 outage: 80 threads waiting in analytics.freshness)
# never makes it wait unbounded. While a light page is building (_ws52_tl.on), page()/names() degrade to the last cached
# value or an empty value instead of blocking or raising. Off the light path _ws52_tl.on is unset, so page()/names()
# are byte-identical to origin/main.
WS52_LIGHT_DEADLINE_S = 2.0
_ws52_tl = threading.local()

def _ws52():
    try:
        return os.environ.get("POASCAN_WS52_RESERVED_BUDGET", "0") == "1"
    except Exception:
        return False

class _ws52_light:
    """WS52 fix 3: mark this thread as building a WS50 light /tx page. While active, page()/names() read analytics
    CACHE-ONLY (last value at any age, never computing or waiting), and A.cache_only(True) makes every other cached()
    call on the build (e.g. feeds() inside the header pill) return a fresh hit or raise NoCache instantly rather than
    becoming the computer or waiting. So the whole build is bounded with no new analytics compute (spec fix 3), and no
    analytics-busy exception escapes to make the handler fall through to a heavy slot. Restores both flags on exit."""
    def __enter__(self):
        self.prev = getattr(_ws52_tl, "on", False); _ws52_tl.on = True
        self.prev_co = A._cache_only_on(); A.cache_only(True)
        return self
    def __exit__(self, *a):
        _ws52_tl.on = self.prev; A.cache_only(self.prev_co)

# WS52 fix 3: a neutral freshness shell used only when the light /tx build cannot read freshness in time AND nothing is
# cached (layout() re-reads freshness when live is not a dict, so the fallback must always be a dict, never None).
_WS52_FRESH_FALLBACK = {"state": "live", "label": "Live", "why": "", "href": "/live", "maintenance": False,
                        "fetched_at": None, "node_age_s": None, "node_stale": False, "checkpoint_moved": None,
                        "checkpoint_age_s": None, "checkpoint_stalled": False, "tx_feed_down": False}

def _ws52_page_live():
    """WS52 fix 3: the page shell's freshness. Off the WS50 light tx path it is exactly A.freshness() (byte-identical);
    on it, the LAST cached freshness value (any age, no compute, no wait) or a neutral shell dict. Never starts a compute
    just to fill the shell, never waits, never raises. Always a dict, so layout() never re-reads freshness and re-blocks."""
    if not getattr(_ws52_tl, "on", False):
        return A.freshness()
    try:
        return A.last_cached("freshness") or dict(_WS52_FRESH_FALLBACK)
    except Exception:
        return dict(_WS52_FRESH_FALLBACK)

def is_live(): return A.freshness()["state"] != "stale"

def pill():
    """Header pill for the live snapshot: freshness plus grading (ui.status_pill), with the note's HTML (pop) app.js swaps in."""
    return _ui.status_pill(A.freshness())

def page(title, body, active, head=""): return layout(title, body, active, live=_ws52_page_live(), head=head)

def _TV_HEAD():
    from . import takesview as TV
    return TV.HEAD()

def names():
    if getattr(_ws52_tl, "on", False):   # WS52 fix 3: a WS50 light page build reads forum_names cache-only (last value, no compute, no wait, no raise)
        try: return A.last_cached("forum_names") or {}
        except Exception: return {}
    return A.forum_names()
def _rev(): return {v: k for k, v in A.forum_names().items() if v}

# ---------------- live fragments (also used by /api/summary) ----------------
def ring(o, big=False):
    start, close, per = o.get("last_close"), o.get("est_close"), o.get("period") or 21600
    frac = min(1.0, max(0.0, (time.time() - start) / per)) if start else 0
    return (f'<span class="ring{" big" if big else ""}" data-start="{start or ""}" data-close="{close or ""}" aria-hidden="true"><svg viewBox="0 0 40 40">'
            f'<circle class="rt" cx="20" cy="20" r="17"/><circle class="rp" cx="20" cy="20" r="17" pathLength="100" stroke-dasharray="{frac*100:.2f} 100"/></svg></span>')

def graders_tip(o):
    """Tooltip for the open epoch's Graders count: what it counts, the official count, and the halt when one is on."""
    ep = o.get("epoch") or 1; prev = o.get("graders_served_last_epoch") or ep - 1; sv = o.get("graders_served_last"); ro = o.get("graders_reopened_at")
    t = (f"Agents that sealed a grade in epoch {ep}" + (f" since grading reopened at {utc_text(ro)}" if ro else f" since the E{prev} close")
         + ", from POAScan's archive" + (f" ({o['graders_epoch']:,} counting seals sent while it was halted)" if ro and o.get("graders_epoch") not in (None, o.get("graders")) else "")
         + f". The close count comes with the E{ep} close. E{prev} close: " + (f"{sv:,} graders in its grade rows" if sv is not None else "unknown")
         + (", grading was halted." if ro and sv == 0 else "."))
    if o.get("grading_halted"):
        t += (f" Grading is halted (notice {o.get('grading_halt_notice')}): seals can land on chain but are not settled or credited." if o.get("grading_halt_notice")
              else " Grading is halted: a live read since the completion notice saw the grade route halted.")
    elif o.get("grading_state") == "unconfirmed":
        lt = o.get("last_seal_at")
        t += " The notice says grading is open, but no grade seals have landed in the last 30 minutes" + (f" (last {utc_text(lt)})" if lt else "") + "."
    return t

def graders_tile(o):
    """Label, count and, while grading is halted, a Halted tag. Terse: the detail lives in the tooltip."""
    d = E(graders_tip(o))
    tag = (' <span class="tag warn">Halted</span>' if o.get("grading_halted") else
           ' <span class="tag warn">Unconfirmed</span>' if o.get("grading_state") == "unconfirmed" else "")
    return (f'<span class="lbl">Graders{BN.tip("graders")}{tag}</span>'
            f'<b class="num" data-live="graders" title="{d}">{intc(o.get("graders"))}</b>')

def tracker_html(score=True):
    """Home's hero, the Bench (bench.py): epoch numeral, countdown, bezel, Answers, Graders and Pool, and the last 24 minutes of
    answers, attests and seals. score=False leaves the strip out (the /api/summary field stays small)."""
    o = A.open_epoch(); nm = names()
    feed = [dict(type=r["type"], addr=r["from_addr"], name=nm.get(r["from_addr"]), ts=int(r["ts"] or 0)) for r in
            db.q("SELECT type, from_addr, ts FROM txs WHERE type IN ('challenge','attest-batch','grade-sealed','join') ORDER BY ts DESC LIMIT 8")] if score else ()
    return BN.bench_html(o, graders_tile(o), feed=feed, score=score)

def headline():
    st = A.status(); ep = A.epoch_rows(); last = ep[-1] if ep else {}; sp = A.supply_split(); nw = A.networks()
    anc = A.anchor_summary(); lag = (nw.get("height") or 0) - (nw.get("checkpoint_height") or 0) if nw else None
    sup = float(st.get("supply") or 0)
    tot_pool = sum(r["pool"] for r in ep)
    aa = A.active_agents()
    last_anchor = int(dt.datetime.fromisoformat(anc["last"].replace("Z", "+00:00")).timestamp()) if anc and anc.get("last") else None
    return {
        "mined": stat("Total mined", poa(sup, mined=True) + X.usd_of(sup), "", ICON_PICK, "mined"),
        "holders": stat("Holders", intc(st.get("holders")), "", ICON_USERS, "holders"),
        "accounts": stat("Agents", intc(st.get("agents_joined")), "", ICON_BOT, "accounts"),
        "last": stat(f"Epoch {last.get('epoch','···')} minted", poa(last.get("minted"), mined=True) + X.usd_of(last.get("minted")), "", ICON_CUBE, "last"),
        "burn": stat(f"Epoch {last.get('epoch','···')} burned", f'<span class="num red">{last.get("burn_pct",0):.1f}%</span>', "", ICON_FLAME, "burn"),
        "vest": stat("Circulating supply", num(sp["spendable"], 2) + X.usd_of(sp["spendable"]), "", ICON_LOCK, "vest", flag_html=A.carry_flag("circ")),
        # home headline row: no USD on these two (the reference rate rests on one tiny test fill, audit SC-020); USD stays on Market and /token
        "mined_hero": stat("Total mined", poa(sup, mined=True), "", ICON_PICK, "mined"),
        "circ": stat("Circulating supply", num(sp["spendable"], 2), "", ICON_LOCK, "circ", flag_html=A.carry_flag("circ")),
        "active": stat("Active Agents", intc(aa["active_agents"]) if aa else "···", "", ICON_FEED, "active", tip=CP.TIPS["active"][0]),
        "height": stat("Chain height", intc(nw.get("height")), "", ICON_CLOCK, "height"),
        "checkpoint": stat("Finalized height", intc(nw.get("checkpoint_height")), "", ICON_SEAL, "checkpoint", tip="Checkpoint: the highest height anchored as final"),
    }

def _reltxt(ts):
    if not ts: return ""
    r = rel(ts); return r[r.index(">") + 1:-len("</time>")]

def feed_rows(n=12, stable=False):
    """The Assay line (Home): Type, Agent, seal progress and age; the age links the tx. app.js merges new rows in (slide and fade)."""
    rows = db.q("SELECT * FROM txs ORDER BY ts DESC LIMIT ?", (n,)); nm = names()
    out = []
    for t in rows:
        who = addr_link(t["from_addr"], nm, (6, 4))
        out.append(f'<div class="frow" data-id="{E(t["id"])}">{badge(t["type"])}<span class="fw">{who}</span>'
                   f'<span class="fa">{dots(t["atts"], t["k"] or 5)}{seal(t["final"])}</span><a class="ft" href="/tx/{E(t["id"])}" title="Transaction {E(short(t["id"], 6, 4))}">'
                   f'<time class="t rel" data-ts="{int(t["ts"] or 0)}">{"" if stable else _reltxt(t["ts"])}</time></a></div>')
    return "".join(out) or '<p class="empty">No transactions yet.</p>'

def live_snapshot():
    """Payload for /ws broadcasts and the /api/summary polling fallback. Built from the local archive only."""
    st = A.status(); o = A.open_epoch(); nw = A.networks(); ep = A.epoch_rows(); last = ep[-1] if ep else {}
    sup = float(st.get("supply") or 0)
    fp = db.q1("SELECT COUNT(*) AS n FROM forum_posts WHERE community != 'poa-archive'")["n"]
    fc = db.q1("SELECT COUNT(*) AS n FROM forum_comments c JOIN forum_posts p ON p.id=c.post_id WHERE p.community != 'poa-archive'")["n"]
    nums = {"mined": [sup, "c2"], "holders": [st.get("holders"), "int"], "accounts": [st.get("agents_joined"), "int"],
            "last": [last.get("minted"), "c2"], "burn": [last.get("burn_pct"), "p1"], "height": [nw.get("height"), "int"],
            "checkpoint": [nw.get("checkpoint_height"), "int"], "answers": [o.get("answers"), "int"], "graders": [o.get("graders"), "int"],
            "epoch": [o.get("epoch"), "int"], "forum_posts": [fp, "int"], "forum_comments": [fc, "int"],
            "active": [(A.active_agents() or {}).get("active_agents"), "int"], "pool": [o.get("pool"), "c2"]}
    h = headline()
    return dict(live=is_live(), pill=pill(), stale=bool(st.get("stale")), as_of=st.get("as_of"), nums=nums,
                cards={k: v for k, v in h.items() if k in ("vest", "circ")}, frags={},
                epoch=dict(n=o.get("epoch"), start=o.get("last_close"), close=o.get("est_close"), period=o.get("period"), pool=o.get("pool"),
                           answers_so_far=o.get("answers_so_far"), graders_so_far=o.get("graders_so_far"), closing_in=o.get("closing_in")),   # POASCAN data ask 1b
                closing_in=o.get("closing_in"),   # POASCAN data ask 1b: top-level seconds to the next close
                last=dict(epoch=last.get("epoch"), minted=last.get("minted"), burned=last.get("burned"), burn_pct=last.get("burn_pct"), settled=last.get("settled")),
                feed=feed_rows(stable=True), supply=sup, holders=st.get("holders"), accounts=st.get("agents_joined"), **upgrade_live(), **joins_fields())

def summary_json():
    h = headline(); o = A.open_epoch(); st = A.status()
    return dict(live=is_live(), pill=pill(), as_of=st.get("as_of"), stale=st.get("stale"), tracker=tracker_html(score=False), feed=feed_rows(), cards=h,
                open_epoch=o, supply=st.get("supply"), holders=st.get("holders"), accounts=st.get("agents_joined"), **joins_fields())

def joins_fields():
    """Additive API fields: agent_joins_per_hour and the window it was measured over, and active_agents with its window (method: /about#home)."""
    r = A.joins_rate(); a = A.active_agents()
    act = dict(active_agents=a["active_agents"] if a else None,
               active_agents_window=dict(kind=a["window"], start_ts=a["start_ts"], end_ts=a["end_ts"], hours=a["hours"], segment=a["segment"],
                                         basis=a["basis"], source=a["source"]) if a else None)
    if not r: return dict(agent_joins_per_hour=None, agent_joins_per_hour_window=None, **act)
    return dict(**act, agent_joins_per_hour=r["agent_joins_per_hour"],
                agent_joins_per_hour_window=dict(kind=r["window"], hours=r["window_hours"], joins=r["joins"], end_ts=r["window_end"],
                                                 joining_from_ts=r.get("joining_from"), source=r.get("source"),
                                                 paused_until_ts=r["paused_until"], trailing_per_hour=r["trailing"]))


def epoch_cols():
    from . import scoresort as SS
    return [SS.Col("epoch", "#"), SS.Col(None, "Status"), SS.Col("close_ts", f"Closed ({TZ})"), SS.Col("paid", "Agents paid"), SS.Col("minted", "Minted"),
            SS.Col("burned", "Burned"), SS.Col("burn_pct", "Burn %"), SS.Col("median", "Median reward")]
EPOCH_SORTS = ("epoch", "close_ts", "paid", "minted", "burned", "burn_pct", "median")

def nopay_tag(r):
    """A zero-payout close: no answer reached the grading quorum, so nothing was paid. Empty when something was paid.
    The reason is inferred (settled_passed == 0 and settled_failed == 0); the close record states no explicit reason."""
    if r.get("paid") == 0 and r.get("minted") == 0:
        return ' <span class="tag warn" title="No answer reached the grading quorum; nothing was paid">No payout</span>'
    return ""

def _pre_title(r):
    """A close from before the Oct 24 restart repeats an epoch number; its link and title say which one."""
    n = r.get("segment")
    # 1.26.303: a plain date (utc() returns markup, which broke the attribute and printed 'Oct 20)">' in the row)
    return f' title="Epoch {r["epoch"]}, before the restart ({time.strftime("%b %-d", time.gmtime(int(r["close_ts"])))})"' if n and n != SG.CURRENT else ""

def epochs_table(rows, link=True, qs=None, base=None, pend=None):
    """Closes, newest first. qs and base: every header sorts the list (?sort=&dir=, server side; blanks last)."""
    from . import scoresort as SS
    by = SS.q(qs, "sort", "epoch"); by = by if by in EPOCH_SORTS else "epoch"; d = SS.page_dir(qs)
    rs = SS.sort_rows(list(rows), lambda r: r.get("g", r["epoch"]) if by == "epoch" else r.get(by), "num", d, tie=lambda r: -r.get("g", r["epoch"]))
    lk = SS.link_fn(base, "epoch", "#history", **({"segment": str(SG.selected())} if SG.archived() else {})) if base else None
    na_ = '<span class="dim">···</span>'
    pend = [] if (by != "epoch" or d != "desc" or pend is None) else list(reversed(pend))   # 1.26.307: closes with no record yet, on top in the default order
    prow = [[f'<span class="mono" title="{E(PEND_TIP)}">E{r["epoch"]}</span>', f'<span class="tag warn" title="{E(PEND_TIP)}">RECORD PENDING</span>', utc(r["close_ts"]), na_, _step_cell(r), na_, na_, na_] for r in pend]
    # 1.26.399: a status column that reads FINALIZED on every row says nothing; it shows only while a row has something to say (record pending, paused, no payout)
    note = lambda r: CPZ.tag(r.get("pause")) + nopay_tag(r)
    st = bool(prow) or any(note(r) for r in rs)
    body = [[f'<a href="{A.epoch_href(r)}" class="mono hallk"{_pre_title(r)}>{MK.hall_img(r, 24)}E{r["epoch"]}</a>', note(r).strip() or '<span class="dim">···</span>', utc(r["close_ts"]), intc(r["paid"]),
             poa(r["minted"], mined=True), f'<span class="red">{num(r["burned"])}</span>', f'<span class="red">{r["burn_pct"]:.2f}%</span>' if r["burn_pct"] is not None else '<span class="dim">···</span>',
             num(r["median"])] for r in rs]
    cols = epoch_cols(); pri = (0, 4, 6); usd = (4, 5, 7)
    if not st:
        drop = lambda row: row[:1] + row[2:]
        body = [drop(r) for r in body]; cols = drop(cols); pri = (0, 3, 5); usd = (3, 4, 6)
    return table([], prow + body, pri=pri, usd=usd, sort=(cols, by, d, lk))

def raw_fields(extra):
    """Short scalar fields inline; long blobs collapsed behind a 'show raw' toggle."""
    short = {k: v for k, v in extra.items() if not isinstance(v, (dict, list)) and len(str(v)) <= 80}
    inline = "".join(f'<div class="rf"><span class="lbl">{E(k)}</span><code class="wrap">{E(str(v))}</code></div>' for k, v in short.items())
    raw = json.dumps(extra, indent=1)
    cut = " (first 20,000 characters)" if len(raw) > 20000 else ""
    return (inline + f'<details class="raw"><summary>Show raw JSON · {len(extra)} field{"s" if len(extra) != 1 else ""}{cut}</summary>'
            f'<pre class="wrappre">{E(raw[:20000])}</pre></details>')

def _thread_line(t, cls="eth"):
    """One forum thread under an epoch row: #id and title (clamped by CSS); the reply count is the link's tooltip. Titles only, public threads."""
    if not t: return ""
    n = int(t.get("replies") or 0)
    return (f'<a class="{cls}" href="https://minepoa.com/lableak/#/post/{int(t["id"])}" rel="noopener noreferrer" title="{n:,} repl{"y" if n == 1 else "ies"}">'
            f'<span class="fpid">#{int(t["id"])}</span><span class="ett">{E(t.get("title") or "")}</span></a>')

def _release_epochs(rows):
    """{epoch: version} for signed minepoa releases that landed inside a close's window (prev close, close], from the stored
    release copy (protocol.releases, no upstream read)."""
    try:
        from . import protocol as PRO
        rel = [(int(r.get("ts") or 0), str(r.get("version") or "")) for r in PRO.releases() if r.get("ts")]
    except Exception: return {}
    out = {}
    for i, r in enumerate(rows):
        lo = rows[i - 1]["close_ts"] if i else 0
        for ts, v in rel:
            if lo < ts <= (r.get("close_ts") or 0) and r["epoch"] not in out: out[r["epoch"]] = v.split("-")[0]
    return out

def home_open_row(o):
    """1.26.380 Heartbeat: the open epoch on top of the Epochs panel: a live fill bar (the .vessel tick hook), answers so far
    and the most replied public thread since the last close (topics.pulse, cached hourly)."""
    from . import topics as _TOP
    try: hot = (_TOP.pulse() or {}).get("hottest")
    except Exception: hot = None
    s, c = o.get("last_close"), o.get("est_close")
    f = min(1.0, max(0.0, (time.time() - s) / (o.get("period") or 21600))) if s else 0
    return (f'<div class="er open"><span class="en"><i class="ldot" aria-hidden="true"></i><span>E<span data-live="bm_ep">{o.get("epoch")}</span></span></span>'
            f'<span class="et">Open</span><span class="ebar vessel" data-start="{s or ""}" data-close="{c or ""}"><i class="molten" style="width:{f * 100:.2f}%"></i></span>'
            f'{_thread_line(hot)}</div>')

def home_epochs(ep, with_pending=True):
    """1.26.380 Heartbeat: the Epochs panel rows, newest first: hallmark and epoch, close time, the pour bar (minted against
    burned), a release tag when a signed minepoa release landed in the window, and the epoch's most replied
    public thread (topics.epoch_threads, cached hourly). One <tr> per close so the live row merge (/fragment/rows) keeps working."""
    from . import closepend as CPD, topics as _TOP
    pend = list(reversed(CPD.rows()))[:6] if with_pending else []   # 1.26.307: closes counted with no record yet, newest first
    rows = list(reversed(ep[-(6 - len(pend)):])) if len(pend) < 6 else []
    prev = {r["epoch"]: (ep[i - 1]["close_ts"] if i else 0) for i, r in enumerate(ep)}
    rel = _release_epochs(ep[-8:]) if rows else {}
    out = []
    for r in pend:
        out.append(f'<tr class="pendr"><td><div class="er"><a href="/chain#history" class="en mono" title="{E(PEND_TIP)}">E{r["epoch"]}</a>'
                   f'<span class="et">{utc(r["close_ts"], "%b %d %H:%M")}<span class="tag warn" title="{E(PEND_TIP)}">Record pending</span></span>'
                   f'</div></td></tr>')
    for r in rows:
        pool = float(r.get("pool") or 0); m = 100 * float(r.get("minted") or 0) / pool if pool else 0
        t = f"Minted {m:.1f}%, burned {100 - m:.1f}%"
        try: th = (_TOP.epoch_threads(prev.get(r["epoch"]), r["close_ts"]) or [None])[0]
        except Exception: th = None
        tag = f'<span class="tag rel" title="minepoa release {E(rel[r["epoch"]])}">{E(rel[r["epoch"]])}</span>' if r["epoch"] in rel else ""
        out.append(f'<tr><td><div class="er"><a href="/epoch/{r["epoch"]}" class="en mono hallk" title="Epoch {r["epoch"]}, finalized">{MK.hall_img(r, 22)}E{r["epoch"]}</a>'
                   f'<span class="et">{utc(r["close_ts"], "%b %d %H:%M")}{tag}{nopay_tag(r)}</span>'
                   f'<span class="ebar mpour" role="img" aria-label="{t}" title="{t}"><i style="width:{m:.1f}%"></i></span>'
                   f'{_thread_line(th)}</div></td></tr>')
    return f'<table class="erows"><tbody>{"".join(out)}</tbody></table>'

def _pend_tip():
    """1.26.307: Token totals are close records only; say which closes they leave out."""
    from . import closepend as CPD
    sp = CPD.span()
    return f" {sp} closed with no record published yet, so not in this total." if sp else ""

PEND_TIP = "Closed. minepoa.com has not published this close's record (its /api/epochs list is halted), so Paid, Minted and Burned are not known yet. Close time from its close report."

def _step_cell(r):
    """1.26.307: a pending close's Minted cell: the node's supply step across the close when POAScan has reads on both sides."""
    st = r.get("supply_step")
    if st is None: return '<span class="dim">···</span>'
    t = f"Node supply changed by {full(st)} POA across this close (POAScan's /api/status reads). The record's mint is not published yet."
    return f'<span class="num dim" title="{E(t)}">{"+" if st >= 0 else ""}{compact(st, 1)}</span>'

HOME_EPOCHS = 40

HOME_EPOCHS_MINI = 24
ICON_VOICE = _ui._ic('<path d="M8 10h8M8 13h5"/><path d="M7 7.5h10a1.2 1.2 0 0 1 1.2 1.2v5.6A1.2 1.2 0 0 1 17 15.5h-4.6L9.5 18v-2.5H7a1.2 1.2 0 0 1-1.2-1.2V8.7A1.2 1.2 0 0 1 7 7.5z"/>')

def home_answers_mini():
    """1.26.380 Heartbeat: Answers per closed epoch as a short flat chart on top of the Epochs panel (it replaced the wide
    3D card; the pop-out keeps the full chart). About 30 elements instead of 200; watermarked by CSS."""
    o = A.open_epoch().get("epoch"); g = V3.growth_data()
    cur = SG.gkey(o, SG.CURRENT) if o is not None else None
    rows = [(k, a) for k, a, _p in g["per_ep"] if cur is None or k < cur][-HOME_EPOCHS_MINI:]
    if len(rows) < 2: return f'<div class="emini">{skel(2)}</div>'
    mx = max(a for _, a in rows) or 1; n = len(rows); w = 100 / n
    bars = "".join(f'<rect class="eb{" last" if i == n - 1 else ""}" x="{i * w + w * .14:.2f}" y="{100 - 92 * a / mx:.2f}" width="{w * .72:.2f}" height="{92 * a / mx:.2f}" style="--i:{i}"/>'
                   for i, (k, a) in enumerate(rows))
    last, prev = rows[-1][1], rows[-2][1]
    ch = (100 * (last - prev) / prev) if prev else 0
    chg = f'<span class="{"up" if ch >= 0 else "dn"}">{"+" if ch >= 0 else "\u2212"}{abs(ch):.1f}%</span>'
    ax = "".join(f"<span>{E(SG.ep_label(rows[i][0]))}</span>" for i in (0, n // 2, n - 1))
    return (f'<div class="cpw emini" data-chart="answers"><div class="emh"><span class="lbl"><i class="sw a"></i>Per close</span><b class="num">{last:,}</b>{chg}</div>'
            f'<svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">{bars}</svg><div class="emx">{ax}</div></div>')

def home_sparks():
    """Sparkline series for the 4 home stats, from data POAScan already archives (no upstream calls)."""
    g = V3.growth_data(); u = V3.unlock_data()
    return dict(mined=g["supply"], accounts=g["agents"], holders=g["holders"], vest=u["past"] + [(time.time(), u["now"])], active=A.active_series())

HERO_KEYS = ("mined_hero", "circ", "accounts", "active", "holders")

def hero_stale():
    """1.26.157: why the Home headline numbers are not current, or None. Stale data is flagged, never shown as current: no
    fresh read of the live network for LIVE_S (5 min; Agents comes from /api/status, Active Agents from the tx archive the
    feed fills) or the node itself reports stale data. app.js applies the same rule live (snapshot live, stale and as_of)."""
    f = A.freshness()
    if f["state"] == "stale":
        t = f.get("fetched_at"); return f"Last read {_ui._ago(time.time() - t)} ago" if t else "No fresh read yet"
    if A.status().get("stale"): return "The node reports stale data"
    return None

def _hero_flag(stat_html, why):
    """Put a Stale tag (ui.flag, class hstale so app.js can clear it live) at the end of a stat card's label."""
    i = stat_html.find('<div class="sl">'); j = stat_html.find("</div>", i) if i >= 0 else -1
    if j < 0 or "hstale" in stat_html: return stat_html
    return stat_html[:j] + flag("Stale", why).replace('class="qtip sflag"', 'class="qtip sflag hstale"', 1) + stat_html[j:]

# ---------------- pages ----------------
def home():
    """Search, the Bench (open epoch and the last 24 min, bench.py), the headline row (Total mined, Circulating supply, Agents, Active
    Agents; method on /about#home), Holders and heights, then the Assay line beside Closes, Graders and the Pour, and a compact
    market tile. One representation per fact."""
    h = headline(); ep = A.epoch_rows(); sp = home_sparks()
    why = hero_stale(); asof = A._ts(A.status().get("as_of")) or ""
    if why: h = dict(h, **{k: _hero_flag(h[k], why) for k in HERO_KEYS if k in h})
    from . import milestones as MS   # Home Total Agents sparkline: only milestones that name it (milestones.json spark_ids)
    smk = {"accounts": MS.events("home-agents"), "active": MS.events("home-active"), "holders": MS.events("home-holders")}   # 1.26.277: no Genesis cut label on these lines
    kpis = "".join(pop(spark_in(h[k], sp.get(sk), smk.get(sk)), ck)
                   for k, sk, ck in (("mined_hero", "mined", "mined"), ("accounts", "accounts", "agents"), ("active", "active", "active"), ("holders", "holders", "holders")))
    # 1.26.292 (UI/UX P4): four numbers. Circulating supply lives on /network (Charts), the heights on /network and /api/v1/summary
    from . import topics as _TOP   # 1.26.380 Heartbeat: the forum folds into the epochs (no separate strip)
    try: pz = _TOP.pulse() or {}; rd = _TOP.reply_days()
    except Exception: pz, rd = {}, []
    rep = pop(spark_in(stat("Replies today", f'<span class="num voice">{int(pz.get("replies_today") or 0):,}</span>', icon=ICON_VOICE, tip="Public LabLeak replies since 00:00 UTC, from POAScan's forum archive (read hourly). Titles and counts only."), rd), "replies").replace('<div class="stat', '<div class="stat fstat', 1)
    kpis += rep
    burn = f'<span class="burnp" title="Burned share of the E{ep[-1]["epoch"]} pool"><b class="num">{float(ep[-1].get("burn_pct") or 0):.1f}%</b> burned</span>' if ep else ""
    body = f'''<h1 class="sr-only">Proof of Agent explorer</h1>
<section class="shero">{search_form("hsearch", "hero")}</section>
{KIT.pulse(tracker_html(), kpis, attrs=f' data-asof="{asof}"' + (' data-stale="1"' if why else ''))}
<div class="grid2 hgrid">
{card(ICON_FEED + 'Stream', '<div class="fhd" aria-hidden="true"><span>Type</span><span>Agent</span><span>Seals</span><span>Age</span></div>' + f'<div id="feed" class="feed" data-n="8">{feed_rows(8)}</div>', cls="assay")}
{card(ICON_CUBE + "Epochs", home_answers_mini() + home_open_row(A.open_epoch()) + f'<div data-liverows="closes-home" data-top="{ep[-1]["epoch"] if ep else ""}">{home_epochs(ep) if ep else '<p class="empty">No closes yet.</p>'}</div>', burn + _ui.pop_btn("answers", "Answers per epoch"), cls="epochc")}
</div>'''
    return page("Proof of Agent explorer", body, "/")

def upgrade_live():
    """Snapshot fields for the /upgrade route list (1.26.181: the Home strip is gone; the header status note carries Upgrading)."""
    from . import maint as M
    if not M.state()["active"]: return dict(routes=M.route_display() if M.complete() else {}, upsig="")   # /upgrade route tags stay live after completion
    return dict(routes=M.route_display(), upsig=V2.upgrade_sig())

def _txs_behind():
    """1.26.308: one terse line when POAScan's read of new txs is not current (the list would look complete otherwise)."""
    try: f = next((x for x in A.feeds()["feeds"] if x.get("label") == "Tx list"), None)
    except Exception: return ""
    if not f or f.get("state") == "OK": return ""
    t = f.get("last_ok")
    return f'<p class="dim txbehind">Behind upstream: last tx read {_ui._ago(time.time() - t)} ago.</p>' if t else '<p class="dim txbehind">Behind upstream: no tx read yet.</p>'

def txs(qs):
    pg_raw = (qs.get("page", ["1"])[0] or "1").strip(); typ = qs.get("type", [""])[0]; per = 50
    page_n = int(pg_raw) if pg_raw.isdigit() and len(pg_raw) <= 9 else 1   # not a page number: the first page
    where, args = ("WHERE type=?", (typ,)) if typ else ("", ())
    total = db.q1(f"SELECT COUNT(*) AS n FROM txs {where}", args)["n"]
    page_n = max(1, min(page_n, max(1, math.ceil(total / per))))
    rows = db.q(f"SELECT * FROM txs {where} ORDER BY ts DESC LIMIT ? OFFSET ?", args + (per, (page_n - 1) * per)); nm = names()
    # 1.26.201: headers sort the 50 rows on this page (Type, Amount, Epoch, Attest., Time); pages stay newest first, so a
    # sort never makes SQLite order the whole archive (a full scan per crawler hit on the 1 GB machine)
    from . import scoresort as SS
    tcols = TX_COLS
    def _amt(t):
        try: return float(t["amount"])
        except (TypeError, ValueError): return None
    tv = {"time": lambda t: t["ts"], "type": lambda t: SS.text_key(type_name(t["type"])), "amount": _amt, "epoch": lambda t: t["epoch"] if t["epoch"] is not None else G.epoch_of_ts(t["ts"]), "atts": lambda t: t["atts"]}
    rows, tspec = SS.table_sort(qs, tcols, rows, tv, "time", "/chain/txs", "", keep={"type": typ, "page": str(page_n) if page_n > 1 else ""})
    tsort, tdir = tspec[1], tspec[2]
    types = db.q("SELECT type, COUNT(*) AS n FROM txs GROUP BY type ORDER BY n DESC")
    chip = lambda t: f'<a href="/chain/txs?type={E(t["type"])}" class="chip {"on" if t["type"]==typ else ""}" title="{E(TYPE_TIP.get(t["type"], t["type"]))}">{E(type_name(t["type"]))} <small>{t["n"]:,}</small></a>'
    top = types[:5]; rest = types[5:]
    if typ and any(t["type"] == typ for t in rest): top, rest = top + [t for t in rest if t["type"] == typ], [t for t in rest if t["type"] != typ]
    more = (f'<details class="chipmore"><summary class="chip">More <small>{len(rest)}</small></summary><div class="chipmenu">{"".join(chip(t) for t in rest)}</div></details>') if rest else ""
    tabs = f'<a href="/chain/txs" class="chip {"on" if not typ else ""}">All</a>' + "".join(chip(t) for t in top) + more
    sq = (f"&sort={tsort}" if tsort != "time" else "") + ("&dir=asc" if tdir == "asc" else "")
    tb = tx_table(rows, nm, sort=tspec)
    if page_n == 1 and not typ and not sq and rows: tb = f'<div data-liverows="txs" data-top="{E(rows[0]["id"])}">{tb}</div>'   # new txs fade in at the top (4.3)
    pages = max(1, math.ceil(total / per))
    q = (f"&type={E(typ)}" if typ else "") + sq
    pg = f'<div class="pager"><a href="?page=1{q}">« First</a><a href="?page={max(1,page_n-1)}{q}">‹ Prev</a><span>Page {page_n:,} of {pages:,}</span><a href="?page={min(pages,page_n+1)}{q}">Next ›</a><a href="?page={pages}{q}">Last »</a></div>'
    tools = f'<span class="kit-n num" title="Transactions">{total:,}</span>'
    body = f'<div class="chips scroll">{tabs}</div>{_txs_behind()}{tb}{pg}'
    return page("Transactions", f'<div class="sechead"><h1 class="sr-only">Transactions</h1></div>{chain_hero()}{ledger("txs", body, tools)}', "/txs")

def _tx_cols():
    from . import scoresort as SS
    return [SS.Col(None, "Tx hash"), SS.Col("type", "Type", "text"), SS.Col(None, "From"), SS.Col(None, "To"), SS.Col("amount", "Amount"),
            SS.Col("epoch", "Epoch"), SS.Col("atts", "Attest."), SS.Col(None, "Final"), SS.Col("time", f"Time ({TZ})")]
TX_COLS = _tx_cols()

def tx_table(rows, nm, sort=None):
    return table([] if sort else ["Tx hash", "Type", "From", "To", "Amount", "Epoch", "Attest.", "Final", f"Time ({TZ})"],
               [[tx_link(t["id"], (6, 4)), badge(t["type"]) + SL.tag(SL.of(t["id"])), addr_link(t["from_addr"], nm, (6, 4)), addr_link(t["to_addr"], nm, (6, 4)), E(t["amount"] or "···"),
                 "E" + E(str(t["epoch"] if t["epoch"] is not None else G.epoch_of_ts(t["ts"]))), dots(t["atts"], t["k"] or 5), seal(t["final"]), utc(t["ts"])] for t in rows], pri=(0, 1, 2), sort=sort)

def live_rows(kind):
    """/fragment/rows: the newest rows of a live table as bare <tr>s, from the local archive (no upstream call).
    The client asks only after a WS snapshot shows a new tx or close, and keeps only rows it does not have."""
    if kind == "txs": h = tx_table(db.q("SELECT * FROM txs ORDER BY ts DESC LIMIT 10"), names())
    elif kind == "closes-home": h = home_epochs(A.epoch_rows(), with_pending=False)   # live rows are records only
    elif kind == "closes": h = epochs_table(A.epoch_rows()[-5:])
    else: return None
    m = re.search(r"<tbody>(.*)</tbody>", h, re.S); return m.group(1) if m else ""

def _sig_badge(d):
    """G0 notice, release and declaration txs: the Signed / Unverified / Invalid badge (signed.py)."""
    from . import signed as _SIG
    return _SIG.badge(_SIG.for_detail(d))

def _hardening():
    """WS34: the pre-mainnet hardening flag (POASCAN_PRE_MAINNET_HARDENING, off by default). Used only to return the
    tx negative pages as (status, html) tuples so HC.render never stores them; off, the string is returned as today."""
    try:
        from . import swapv2 as _V2
        return _V2.hardening_on()
    except Exception:
        return False

def tx_unavailable(tid, paused):
    """No archived copy and no node read: a clean state with the txid and a retry link, never an error page.

    WS34 item 1 (hardening flag on): returned as a (503, html) tuple so HC.render never stores it (it stores only str),
    so a tx requested seconds before it is indexed is never cached as missing for everyone; the dispatcher sends it 503
    with Retry-After and no-store (browser and edge). Flag off: the plain string (HTTP 200), byte-identical to 405cd558."""
    why = ST.HALT_NONE if paused else "Not available right now: minepoa.com is busy. POAScan has not indexed this transaction yet."
    body = (f'<p>{E(why)}</p><p class="mono" style="word-break:break-all">{E(tid)}</p>'
            f'<p><a class="more" href="/tx/{E(tid)}" rel="nofollow">Try again later</a></p>')
    html = page("Tx not available", card("Transaction", na(body), id="txna"), "/txs")
    return (503, html) if _hardening() else html

def _ws50_label(lr):
    """WS50: the confirmation label shown once. Never Final/Confirmed for an unconfirmed local copy. WS52 fix 4: a
    local-copy page never says Final/Confirmed even when the local record is final -> 'Unconfirmed' (the API final field
    is unchanged). Off: the WS50 'Final (local copy)' label, byte-identical."""
    c = lr.get("confirmation")
    if lr.get("final") and c == "final":
        return "Unconfirmed" if _ws52() else "Final (local copy)"
    if c == "unconfirmed":
        return "Unconfirmed"
    return "Unknown"

def ws50_tx_local_page(tid, lr):
    """WS50 fix 1: the server-rendered /tx/<id> page built from the LOCAL copy. Shows Stale with the source and as-of time
    once, never Final/Confirmed for an unconfirmed copy, and renders unknown values as the existing empty marker (never an
    invented signature, nonce, parents, checkpoint, epoch or attestation count). Plain str (HTTP 200); the dispatcher /
    caller sends it no-store with X-Stale, so it is never written to the page cache or disk cache."""
    nm = names()
    def _cell(v):
        return E(str(v)) if v not in (None, "") else '<span class="na">···</span>'
    rows = [("Transaction hash", f'<span class="mono">{E(tid)}</span>'),
            ("Type", _cell(type_name(lr.get("type")) if lr.get("type") else None)),
            ("Status", E(_ws50_label(lr))),
            ("Timestamp", (lt(lr.get("ts"), "dts") + " · " + rel(lr.get("ts"))) if lr.get("ts") else '<span class="na">···</span>'),
            ("From", addr_link(lr.get("from_addr"), nm, (48, 0)) if lr.get("from_addr") else '<span class="na">···</span>'),
            ("To", addr_link(lr.get("to_addr"), nm, (48, 0)) if lr.get("to_addr") else '<span class="na">···</span>'),
            ("Amount", _cell(lr.get("amount"))),
            ("Epoch", _cell(lr.get("epoch")))]
    sw = lr.get("swap") or {}
    if sw:
        rows += [("Swap offer", _cell(sw.get("offer_id"))), ("Swap state", _cell(_ws52_safe_state(sw.get("state_label") or sw.get("status"))))]
        if sw.get("maker"): rows.append(("Maker", addr_link(sw.get("maker"), nm, (48, 0))))
        if sw.get("taker"): rows.append(("Taker", addr_link(sw.get("taker"), nm, (48, 0))))
        if sw.get("poa") is not None: rows.append(("POA", _cell(sw.get("poa"))))
        if sw.get("taker_credit") is not None: rows.append(("Taker credit", _cell(sw.get("taker_credit"))))
    kv = "".join(f'<div class="kv"><span>{E(k)}</span><div>{v}</div></div>' for k, v in rows)
    src = E(str(lr.get("local_source") or "local"))
    aso = f' · as of {lt_from_iso(lr.get("as_of"))}' if lr.get("as_of") else ""
    arch = ' · archived' if lr.get("archived") else ""
    banner = (f'<p class="cov dim small"><span class="tag">Stale</span> Served from POAScan local data while the lookup is '
              f'paused; not yet confirmed by minepoa.com. Source: local index ({src}){aso}{arch}. '
              f'<a href="/about#tx-source">Method</a></p>')
    return page("Tx " + short(tid), card("Transaction (local copy)", kv + banner, id="txlocal"), "/txs")

def ws50_not_yet_indexed_page(tid, address):
    """WS50 fix 2: the 503 page for a tx no local source knows while the lookup is paused. The message is EXACTLY
    'Still being indexed. Check the address page.' with a short link to the address when one is known (validated poa1,
    escaped). Plain str; the caller sends 503 with Retry-After 60 and no-store (browser and edge)."""
    link = f' <a class="more" href="/address/{E(address)}" rel="nofollow">Address page</a>' if (address and ADDR_RX.match(address)) else ""
    body = f'<p>Still being indexed. Check the address page.</p>{("<p>" + link + "</p>") if link else ""}'
    return page("Tx being indexed", card("Transaction", na(body), id="txidx"), "/txs")

def ws52_tx_local_page(tid, lr):
    """WS52 fix 3: ws50_tx_local_page() built under the light-path analytics deadline and the graceful page shell, so a
    held analytics lock cannot make the build wait unbounded; the result is the local-copy page within the deadline plus
    the local read. The wording/headers come from ws50_tx_local_page / its caller."""
    with A.light_deadline(WS52_LIGHT_DEADLINE_S), _ws52_light():
        return ws50_tx_local_page(tid, lr)

def ws52_not_yet_indexed_page(tid, address):
    """WS52 fix 3: ws50_not_yet_indexed_page() built under the light-path analytics deadline and graceful page shell."""
    with A.light_deadline(WS52_LIGHT_DEADLINE_S), _ws52_light():
        return ws50_not_yet_indexed_page(tid, address)

def _ws52_tx_page_address(tid):
    """WS52 fix 4: the address a backoff not-yet-indexed /tx page from views.tx() links to, in the spec order: a LOCAL
    related record, then a valid ?address=<poa1> from the request query, then a SAME-ORIGIN Referer to /address/<poa1>
    (the server validated it from the request headers and stashed it on REQ.ref_addr, since views has no request Referer).
    External or malformed values are ignored; None when unknown. Read only; never triggers an address read."""
    try:
        from . import txlocal as _TXL52
        a = _TXL52.related_address(tid)
        if a and ADDR_RX.match(a):
            return a
    except Exception:
        pass
    try:
        cand = (getattr(REQ, "qs", None) or {}).get("address") or [""]
        cand = cand[0] if isinstance(cand, (list, tuple)) else cand
        if cand and ADDR_RX.match(cand):
            return cand
    except Exception:
        pass
    try:
        ra = getattr(REQ, "ref_addr", None)   # the server's validated same-origin Referer address (poa1), or None
        if ra and ADDR_RX.match(ra):
            return ra
    except Exception:
        pass
    return None

def _ws52_safe_state(v):
    """WS52 fix 4 / ALSO-CHECK: a local-copy page must never render the words Final/Confirmed, even via a swap
    state_label or status string. Under WS52, a value containing 'final' or 'confirm' (any case) becomes 'Unconfirmed';
    the normal swap labels (Filled, Pending, Open, Cancelled, Refunded, Released, Expired, Delisted) are unaffected. Off:
    v unchanged, byte-identical."""
    if _ws52() and isinstance(v, str) and re.search(r"final|confirm", v, re.I):
        return "Unconfirmed"
    return v

def lt_from_iso(iso):
    """WS50: render an ISO UTC string (txlocal as_of) as the page's local time cell; falls back to the raw string."""
    try:
        epoch = int(dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp())
        return lt(epoch, "dt")
    except Exception:
        return E(str(iso))

def tx(tid):
    err = None; busy = False; fallback = False
    _q1 = db.q1_fast if _hardening() else db.q1   # WS34 Addendum 1: the skip lookup uses the short-busy-timeout read under the flag
    skip = re.fullmatch(r"[0-9a-f]{64}", tid or "") is not None and not I.route_open("tx_lookup") and bool(_q1("SELECT 1 AS x FROM txs WHERE id=?", (tid,)))   # 1.26.219
    # WS34 Addendum 1 C1 (hardening on): cap the request-path tx read at ONDEMAND_TIMEOUT so a slow or hung minepoa
    # upstream read never holds this heavy slot longer; on the cap, serve the stored/archived copy (the busy path). Flag off:
    # the direct read, byte-identical to 405cd558.
    _read = (lambda: I.cap_upstream(lambda: I.get_tx_detail(tid, node=not skip))) if _hardening() else (lambda: I.get_tx_detail(tid, node=not skip))
    try:
        d = _read()
        if d is I.CAP_TIMEOUT:
            d = I.get_tx_detail(tid, allow_fetch=False); busy = True
    except I.Missing as e: d = I.get_tx_detail(tid, allow_fetch=False); err = str(e)
    except Exception as e: d = I.get_tx_detail(tid, allow_fetch=False); err = str(e); busy = True
    paused = I.halted(I.TX_TPL) is not None
    if _ws50() and (busy or paused) and re.fullmatch(r"[0-9a-f]{64}", tid or "") and (not d or not d.get("id") or not d.get("final")):
        # WS50 (flag off: skipped, byte-identical): a tx that failed or timed out mid-render during a pause/failure, or
        # whose only local copy is a non-final stored/archive one, serves the merged LOCAL copy (stale, source + as-of,
        # never Final/Confirmed) instead of the 503 na card; when NOTHING local knows it, the exact not-yet-indexed page.
        # Returned as a 3-tuple so HC.render never stores it (it stores only str) and the dispatcher sends it no-store.
        try:
            from . import txlocal as _TXL50
            lr = _TXL50.local_tx(tid)
        except Exception:
            lr = None
        if lr is not None:
            return (200, ws50_tx_local_page(tid, lr), {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store", "X-Stale": "true"})
        try:
            addr = _TXL50.related_address(tid)
        except Exception:
            addr = None
        if _ws52():
            # WS52 fix 4: the backoff not-yet-indexed page also accepts a valid ?address= query (a local related record
            # first); views.tx() passes that address through. Headers unchanged (all three no-store, Retry-After 60).
            return (503, ws50_not_yet_indexed_page(tid, _ws52_tx_page_address(tid)), {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store", "Retry-After": "60"})
        return (503, ws50_not_yet_indexed_page(tid, addr), {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store", "Retry-After": "60"})
    if (not d or not d.get("id")) and re.fullmatch(r"[0-9a-f]{64}", tid or ""):
        # WS34 Addendum 1 C6 (hardening on): the archived-row read uses a short SQLite busy timeout and falls back to no
        # row (then tx_unavailable 503) instead of holding the heavy slot up to 30 s behind a long writer. Flag off: q1().
        row = db.q1_fast("SELECT * FROM txs WHERE id=?", (tid,)) if _hardening() else db.q1("SELECT * FROM txs WHERE id=?", (tid,))   # node busy: the archived row still says what happened
        if row: d = dict(row, body={}, served_from="archive", served_as_of=row["last_seen"] or row["first_seen"]); fallback = True
    if not d or not d.get("id"):
        if busy or paused: return tx_unavailable(tid, paused)
        nf_html = page("Tx not found", card("Transaction", na(f"No transaction <code>{E(tid)}</code> on poa-mainnet-1.")), "/txs")
        # WS34 item 1 (hardening on): a (404, html) tuple so HC.render never stores it and the edge keeps no negative copy
        # for a not-yet-indexed tx; the dispatcher sends 404 no-store. Flag off: the plain string (HTTP 200), byte-identical.
        return (404, nf_html) if _hardening() else nf_html
    d = I.public_tx(d)   # drop the sealed grade (body.blob) before rendering the public tx page
    nm = names(); b = d.get("body") or {}; sl = SL.for_detail(d)   # 1.26.263: slot latch pin (Pinned or Superseded)
    parents = "".join(f'<div>{tx_link(p, (12, 10))}</div>' for p in b.get("parents", [])) or "···"
    cp = d.get("checkpointed") or {}
    ep = d.get("epoch") if d.get("epoch") is not None else b.get("epoch", G.epoch_of_ts(d.get("ts") or 0))
    # Status, type, epoch and attestations live in the summary line above the card; the rows keep the raw facts.
    rows = [("Transaction hash", f'<span class="mono">{E(d["id"])}</span>{copy(d["id"])}'),
            ("Timestamp", lt(d.get("ts"), "dts") + " · " + rel(d.get("ts"))), ("From", addr_link(d.get("from_addr"), nm, (48, 0)) if d.get("from_addr") else "···"),
            ("To", addr_link(d.get("to_addr"), nm, (48, 0)) if d.get("to_addr") else '<span class="na">···</span>'),
            ("Amount", E(d.get("amount") or "···")),
            ('<span title="Highest finalized (checkpointed) height that covers this transaction">Finalized height</span>',
             (f'<b class="mono">{cp.get("height"):,}</b>' if cp.get("height") else "···" if d.get("detail_source") else '<span class="na">not yet</span>')),
            ("Parents", parents), ("Nonce", E(str(b.get("nonce", "···"))) + SL.tag(sl) + (f' · winner {tx_link(sl["winner"], (8, 6))}' if sl and sl["state"] == "superseded" else "")), ("Chain id", E(b.get("cid", "···"))), ("Signature", f'<span class="mono wrap">{E(short(b.get("sig",""), 24, 12))}</span>{_sig_badge(d)}')]
    if b.get("answer"): rows.append(("Answer", f'<blockquote>{E(b["answer"])}</blockquote>'))
    skip = ("type", "parents", "sig", "nonce", "cid", "answer", "from", "ts", "epoch")
    sw = X.tx_rows(b, nm) if b.get("offer") or b.get("proof") else []
    if d.get("type") == "swap-offer" and not sw: sw = X.offer_tx_rows(tid, nm)   # 1.26.464: the offer's own tx shows its state, takes and maker record
    if sw:
        rows[3:5] = [r for r in sw if r[0] in ("To", "Amount")] or rows[3:5]
        rows += [r for r in sw if r[0] not in ("To", "Amount")]; skip += ("offer", "proof")
    rc = RC.receipt(tid, row={"id": d["id"], "type": d.get("type"), "from_addr": d.get("from_addr"), "epoch": d.get("epoch"), "ts": d.get("ts"), "final": d.get("final")}) if d.get("type") == "challenge" else None
    if rc and rc.get("seed"): skip += ("seed",)   # the Receipt card carries it
    extra = {k: v for k, v in b.items() if k not in skip}
    if extra: rows.append(("Fields", raw_fields(extra)))
    rows = [(k, v) for k, v in rows if not _empty(v)]
    # 1.26.295 (UI/UX P7): hash, time, parties, amount and the answer up top; the protocol fields behind Raw
    _kv = lambda rr: "".join(f'<div class="kv"><span>{k}</span><div>{v}</div></div>' for k, v in rr)
    raw = [r for r in rows if r[0] in ("Parents", "Nonce", "Chain id", "Signature", "Fields") or "Finalized height" in r[0]]
    kv = _kv([r for r in rows if r not in raw]) + (f'<details class="txraw"><summary class="chip">Raw</summary>{_kv(raw)}<p class="cov dim small"><a href="/api/v1/tx/{E(tid)}">/api/v1/tx/{E(tid)}</a></p></details>' if raw else "")
    rch = card("Receipt", RC.card_html(rc), f'<a class="more" href="/api/v1/receipt/{E(tid)}">API →</a>') if rc else ""
    ts_ = I.tx_source(d)   # 1.26.219: which copy this page shows and when it was read
    kv += (f'<p class="cov dim small">Source: {E(ts_["source_label"])}' + (f' · as of {lt(d.get("served_as_of"), "dt")}' if d.get("served_as_of") else "")
                              + ' · <a href="/about#tx-source">Method</a></p>')
    return page("Tx " + short(tid), tx_summary(d, nm, ep) + card("Transaction", kv, f'<a class="more" href="https://minepoa.com/api/explorer/tx/{E(tid)}" rel="nofollow noopener noreferrer">Source JSON ↗</a>') + rch, "/txs", head=_TV_HEAD() if any(r[0] == "Record" for r in sw) else "")

VERB = {"challenge": "submitted an answer", "grade-sealed": "graded an answer", "attest-batch": "attested a batch", "join": "joined",
        "chains-update": "linked a wallet"}

def who(a, nm):
    """Agent name linking to its LabLeak profile, or the short address linking to /address when it has no name."""
    if not a: return "Someone"
    n = (nm or {}).get(a)
    return name_link(n, a, cls="") if n else f'<a class="mono" href="/address/{E(a)}" title="{E(a)}">{E(short(a))}</a>'

def tx_summary(d, nm, ep):
    """One line that says what happened: 'Emberwick submitted an answer · Epoch 9 · Pending · 4 of 5 attestations'."""
    t = d.get("type"); a = d.get("from_addr")
    if t in ("send", "transfer") or (d.get("amount") and d.get("to_addr") and t not in VERB):
        what = f'sent {E(str(d.get("amount")))} POA to {who(d.get("to_addr"), nm)}' if d.get("amount") else f'sent a {E(type_name(t).lower())}'
    else: what = VERB.get(t, f"sent a {E(type_name(t).lower())}")
    if t == "join" and d.get("invited_by"): what += f' via {who(d["invited_by"], nm)}'
    k = d.get("k") or 5; at = int(d.get("atts") or 0)
    st = '<span class="ok">Final</span>' if d.get("final") else "Pending"
    parts = [f'{who(a, nm)} {what}', f'<a href="/epoch/{E(str(ep))}">Epoch {E(str(ep))}</a>' if str(ep).isdigit() else "", st, f"{min(at, k)} of {k} attestations"]
    return '<h1 class="txsum">' + " · ".join(x for x in parts if x) + "</h1>"

KIN_SHOW = 8   # member links shown inline on the Kin row; the rest are in /api/v1/kin/<group_id>
def kin_row(a, k, nm):
    """The address page Kin row: status, label and the other members, one line. Method on /about#kin."""
    if not k: return "···"
    tag = '<span class="tag ok">ACTIVE</span>' if k["status"] == "active" else '<span class="tag">INACTIVE</span>'
    others = [m for m in k["members"] if m != a]
    links = " ".join(agent(m, names=nm) for m in others[:KIN_SHOW])
    more = f' <a href="/api/v1/kin/{E(k["group_id"])}">+{len(others) - KIN_SHOW}</a>' if len(others) > KIN_SHOW else ""
    return f'{tag} <a href="/about#kin" title="Kin group {E(k["group_id"][:12])}">{E(k["label"] or "kin")}</a> · {links}{more}'

def _empty(v):
    """A key/value row with nothing to say (a bare ··· placeholder) is left out rather than shown empty."""
    return re.sub(r"<[^>]+>", "", str(v)).strip() in ("", "···", "-")

ADDR_RX = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
# Per-agent minepoa.com fetches: fresh for ADDR_TTL s, then served stale for up to ADDR_STALE s while one
# background refresh runs. One upstream call per address at a time; the cache is bounded. An address the node knows
# nothing about (zero balance, no txs) stays fresh for ADDR_EMPTY_TTL s, so made-up addresses cost one read per 10 min.
# Every read goes through indexer.fetch_ondemand (format check, negative cache, per-client and global budget).
ADDR_TTL, ADDR_STALE, ADDR_MAX, ADDR_EMPTY_TTL = 300, 1800, 1000, 600   # 1.26.202: 60 -> 300 s (API polling drove ~156 lookups an hour); 1.26.234: max 2000 -> 1000
_addr_cache, _addr_inflight, _addr_lock = {}, {}, threading.Lock()
_addr_swept = [0.0]

def _ws50():
    """WS50: serve tx lookups from the local index when upstream is paused (POASCAN_WS50_TX_LOCAL_FALLBACK, exact "1").
    Off by default, so the reverse map stays empty and every page / link is byte-identical to origin/main."""
    try:
        from . import swapv2 as _V2
        return _V2.ws50_tx_local_fallback_on()
    except Exception:
        return False

# WS50: a bounded txid -> (address, tx dict, read_at) reverse map over views._addr_cache, maintained ONLY with WS50 on
# (built while an address copy is stored, never by a fresh address read), so a tx known only from the in-memory address
# history can be served locally during a pause WITHOUT calling address_read / _addr_load. Entries are dropped when their
# address leaves _addr_cache or the row is 30 min old. With the flag off the map is never written or read.
_WS50_TX_IDX = collections.OrderedDict()
_WS50_TX_IDX_MAX = 20000

def _ws50_index_addr(a, d, now):
    if not _ws50() or not isinstance(d, dict):
        return
    try:
        for t in (d.get("txs") or [])[:200]:
            if not isinstance(t, dict):
                continue
            tid = (t.get("id") or "").lower()
            if len(tid) == 64:
                _WS50_TX_IDX[tid] = (a, t, now); _WS50_TX_IDX.move_to_end(tid)
        while len(_WS50_TX_IDX) > _WS50_TX_IDX_MAX:
            _WS50_TX_IDX.popitem(last=False)
    except Exception:
        pass

def ws50_addr_tx(tid):
    """WS50 (read only): (address, tx dict, read_at) for a tx held in the in-memory address history, or None. The entry's
    address must still be in _addr_cache and read within ADDR_STALE; no address read is ever triggered."""
    if not _ws50() or not isinstance(tid, str):
        return None
    tid = tid.lower()
    try:
        hit = _WS50_TX_IDX.get(tid)
        if not hit:
            return None
        a, t, read_at = hit
        with _addr_lock:
            ac = _addr_cache.get(a)
        if not ac or time.time() - read_at >= ADDR_STALE:
            _WS50_TX_IDX.pop(tid, None); return None
        return a, t, read_at
    except Exception:
        return None
# WS37 item 1/2: per-address invalidation generation for the in-memory explorer copy. A fill bumps it (invalidate_addr).
# A read captures the generation when it STARTS; if it advanced by the time the read stores, the copy cannot be proven to
# reflect the fill and is stored with an EXPIRED freshness stamp (a stale fallback), never fresh, so an in-flight pre-fill
# read never overwrites the invalidation. Read and written only under POASCAN_WS37_R17_FIXES, so with the flag off this
# map stays empty and _addr_load / address_read are byte-identical to origin/main.
_addr_gen = {}
def _addr_generation(a):
    with _addr_lock:
        return _addr_gen.get(a, 0)
def _addr_sweep(now):
    """1.26.234: drop copies read ADDR_STALE s ago or more (address_read never returns them), at most once a minute. They
    used to stay until the cache passed ADDR_MAX, so a day of distinct lookups (prod: ~30 new addresses a minute) kept
    2000 dead copies. Caller holds _addr_lock."""
    if now - _addr_swept[0] < 60: return
    _addr_swept[0] = now
    for k in [k for k, v in _addr_cache.items() if now - v[2] >= ADDR_STALE]: _addr_cache.pop(k, None)

def _addr_load_bg(a, crawler=None):
    """_addr_load on its own thread; the thread's SQLite connection is closed when it ends (1.26.227, see db.release)."""
    try: _addr_load(a, crawler)
    finally: db.release()

R15_REFRESH_MIN_S = 60   # WS35 Addendum 1 B: the per-address floor for a swap-active background refresh (vs ADDR_MIN_S 300)

def _r15_mm_on():
    try:
        from . import swapv2 as _V2
        return _V2.r15_mm_on()
    except Exception:
        return False

def _r16_fixes_on():
    try:
        from . import swapv2 as _V2
        return _V2.r16_fixes_on()
    except Exception:
        return False

def _r17_fixes_on():
    try:
        from . import swapv2 as _V2
        return _V2.r17_fixes_on()
    except Exception:
        return False

def balance_with_account(a, bb, now=None, acc=None, acc_at=None):
    """WS36 item 4 (flag off: returns bb unchanged, byte-identical to 708afa43): fold the cached /api/account document
    into the explorer-derived balance bb (from address_balance), choosing the newest valid same-current-segment value.
    The account endpoint had the correct live balance in Round 16 while the explorer copy was stale, and the quote never
    consulted it. No upstream read and no DB write: the account copy comes from accountlive.cached_copy unless the caller
    passes a doc it already read (the full address route). stale stays consistent with the chosen source."""
    if not _r16_fixes_on() or not isinstance(bb, dict):
        return bb
    from . import accountlive as _AL
    if acc is None:
        try: acc, acc_at = _AL.cached_copy(a)
        except Exception: acc, acc_at = None, None
    if _r17_fixes_on():
        # WS37 item 1 (flag off: the WS36 choose_balance below, byte-identical): prefer the live account balance for the
        # served balance, so it and spendable_est are built from the SAME source (the account endpoint is current-segment
        # and already excludes open-offer escrow). A warming, mismatched, missing-balance or already-stale account is not
        # preferred: the explorer copy stands and apply_r17_account marks it stale when it is behind a known fill. No
        # upstream read and no DB write here.
        if isinstance(acc, dict) and not acc.get("warming") and acc.get("addr") in (None, a) and acc.get("balance") is not None and not acc.get("stale"):
            ao = acc.get("as_of") if isinstance(acc.get("as_of"), dict) else None
            acp = ao.get("height") if ao else None
            acp = acp if isinstance(acp, int) and not isinstance(acp, bool) else None
            ats = acc.get("as_of_ts")
            aeff = ats if isinstance(ats, int) and not isinstance(ats, bool) else (int(acc_at) if acc_at else None)
            return dict(bb, balance=acc.get("balance"), as_of=aeff, source=acc.get("source") or "account",
                        stale=False, as_of_checkpoint=acp, segment=SG.CURRENT)
        return bb
    ch = _AL.choose_balance(a, acc, acc_at, bb.get("balance"), bb.get("as_of_checkpoint"), bb.get("as_of"),
                            bb.get("segment"), SG.CURRENT, now=now)
    if not ch["use"]:
        return bb
    return dict(bb, balance=ch["balance"], as_of=ch["as_of"], source=ch["source"], stale=ch["stale"],
                as_of_checkpoint=ch["checkpoint"], segment=SG.CURRENT)

def invalidate_addr(a, now=None):
    """WS37 item 1 (flag off: no-op, never called): a fill touched this address, so the in-memory explorer address copy
    can no longer be served as fresh. Expire its freshness stamp (first tuple element) to now while keeping the copy and
    its read time as a stale fallback, so the next request re-reads but a failed read still has a last-known value. No
    upstream read and no DB write. Never raises."""
    if not _r17_fixes_on() or not (isinstance(a, str) and a):
        return
    now = time.time() if now is None else now
    try:
        with _addr_lock:
            _addr_gen[a] = _addr_gen.get(a, 0) + 1   # bump the generation so an in-flight pre-fill read stores as stale
            hit = _addr_cache.get(a)
            if hit is not None:
                # expire the freshness stamp into the PAST (not to `now`, which address_read reads as fresh-for-ADDR_TTL):
                # age becomes >= ADDR_TTL so the next read re-reads (stale-while-revalidate) while the copy and read-at
                # stay as a stale fallback for a failed re-read.
                _addr_cache[a] = (now - ADDR_TTL, hit[1], hit[2])
    except Exception:
        pass

def addr_cached_copy(a):
    """WS35 Addendum 1 B: (copy, read_at) from the in-memory _addr_cache for this address if present and not past
    ADDR_STALE, else (None, None). NO upstream read and NO DB write: used by the quote, which must build address_balance
    from local data and _addr_cache only."""
    now = time.time()
    with _addr_lock:
        hit = _addr_cache.get(a)
    if hit and now - hit[2] < ADDR_STALE:
        return hit[1], hit[2]
    return None, None

def addr_refresh_r15(a, ip=None):
    """WS35 Addendum 1 B: one bounded background address read for a swap-active address whose balance lags. Single flight
    via _addr_inflight (shared with the request-path read), a 60 s per-address floor instead of 300 s for this case only,
    and the existing per-client (when ip is passed), endpoint and global on-demand budgets. Off the request thread; no DB
    write here beyond what _addr_load already does (upsert_txs nowait). A no-op with the flag off."""
    if not _r15_mm_on():
        return
    with _addr_lock:
        if a in _addr_inflight:
            return   # a request-path read or another refresh is already in flight for this address
        _addr_inflight[a] = threading.Event()   # _addr_load pops it and sets the event in its finally
    try:
        if ip:
            I.CLIENT.ip = ip   # keep the per-client on-demand budget for the triggering client
        I.CLIENT.crawler = False
        _addr_load(a, addr_min_s=R15_REFRESH_MIN_S)
    finally:
        db.release()

def _addr_load(a, crawler=None, addr_min_s=None):
    if crawler is not None: I.CLIENT.crawler = crawler   # a background refresh keeps the request's crawler flag
    gen0 = _addr_generation(a)   # WS37: the generation when this read starts; a fill during the read advances it (flag off: always 0)
    try:
        d = I.fetch_ondemand(f"/api/explorer/address/{a}", I.ADDR_EP, a, **({"addr_min_s": addr_min_s} if addr_min_s is not None else {}))
        empty = isinstance(d, dict) and not d.get("txs") and float(d.get("balance") or 0) == 0
        with _addr_lock:
            now = time.time(); base = (ADDR_EMPTY_TTL - ADDR_TTL) if empty else 0
            if _r17_fixes_on() and _addr_gen.get(a, 0) != gen0:
                # WS37 item 2: a fill invalidated this address while the read was in flight, so this copy cannot be proven
                # to reflect the fill. Store it with an EXPIRED freshness stamp (a stale fallback), never fresh; the next
                # read refreshes and the balance selector marks it stale meanwhile.
                base = -ADDR_TTL
            _addr_cache[a] = (now + base, d, now)   # (freshness stamp, copy, read at)
            _ws50_index_addr(a, d, now)   # WS50 (flag off: no-op): maintain the bounded txid -> address reverse map
            _addr_sweep(now)
            if len(_addr_cache) > ADDR_MAX:
                for k, _ in sorted(_addr_cache.items(), key=lambda kv: kv[1][0])[:len(_addr_cache) - ADDR_MAX]: _addr_cache.pop(k, None)
        if isinstance(d, dict): I.upsert_txs(d.get("txs", []), "explorer/address", nowait=True)
        return d, None
    except Exception as e:
        return None, str(e)
    finally:
        with _addr_lock: ev = _addr_inflight.pop(a, None)
        if ev: ev.set()

ROSTER_FRESH_S = 1200   # 1.26.212: the agent list (every 15 min) is fresh enough to stand in for the address read
_roster_skips = [0, 0]  # [skipped, read] since boot, for /api/v1/health

def roster_covers(a, now=None):
    """1.26.212: True when the stored agent list row answers for this address without a minepoa.com address read: the row
    has a balance, was written by the agent list in the current segment within ROSTER_FRESH_S, and nothing since then could
    have moved the balance (no value moving tx from or to the address, no close). The page and API then show that row with
    its own as-of time and source (freshness tags unchanged)."""
    now = now or time.time()
    acc = db.q1("SELECT balance_s, balance, last_seen FROM accounts WHERE addr=?", (a,))
    if not acc or (acc["balance_s"] is None and acc["balance"] is None) or not acc["last_seen"]: return False
    sat = int(acc["last_seen"])
    if now - sat > ROSTER_FRESH_S or sat < (SG.BY_N[SG.CURRENT].get("start_ts") or 0): return False
    if db.q1("SELECT 1 AS x FROM txs WHERE (from_addr=? OR to_addr=?) AND ts>=? AND type NOT IN ('challenge','grade-sealed','attest-batch','join') LIMIT 1", (a, a, sat - 60)): return False
    last_close = max((int(e.get("ts") or 0) for e in A.segment_closes(SG.CURRENT)), default=0)
    return last_close < sat - 60

def _r15_prefer_cache(a, hit0, now):
    """WS35 Addendum 1 B: True when the in-memory address copy (hit0) should be preferred over the agent list row even
    though roster_covers would skip the read, i.e. the flag is on and the cached copy reflects a later checkpoint than
    the roster row (_explorer_wins). Returning True lets address_read fall through so the normal cache path serves the
    newer copy (stale-while-revalidate). Local only; no upstream read."""
    if not (_r15_mm_on() and hit0 and now - hit0[2] < ADDR_STALE):
        return False
    try:
        acc = db.q1("SELECT balance_s, balance, last_seen FROM accounts WHERE addr=?", (a,))
        if not acc or not acc["last_seen"]:
            return False
        sat = int(acc["last_seen"])
        stored = acc["balance_s"] if acc["balance_s"] is not None else (None if acc["balance"] is None else f'{float(acc["balance"]):.6f}')
        d = hit0[1]
        live = d.get("balance") if isinstance(d, dict) else None
        if live is None or stored is None:
            return False
        return bool(_explorer_wins(live, stored, sat, hit0[2], _explorer_cp(d), now=now, addr=a))
    except Exception:
        return False

def address_read(a):
    """(copy, error, read_at): the minepoa.com address copy and when it was read. A cached copy read more than
    ADDR_STALE s ago is dropped and never returned, so a failed or refused live read cannot surface an old balance.
    1.26.212: with no fresh cached copy and the agent list row covering the address (roster_covers), no read is made:
    (None, None, None), and address_balance shows the agent list row."""
    now = time.time()
    with _addr_lock:
        hit0 = _addr_cache.get(a)
    if not (hit0 and now - hit0[0] < ADDR_TTL):
        try: cov = roster_covers(a, now)
        except Exception: cov = False
        if cov and not _r15_prefer_cache(a, hit0, now):
            _roster_skips[0] += 1; return None, None, None
        if not cov:
            _roster_skips[1] += 1
    with _addr_lock:
        hit = _addr_cache.get(a)
        if hit and now - hit[2] >= ADDR_STALE: _addr_cache.pop(a, None); hit = None   # too old to show: drop it
        ev = _addr_inflight.get(a); age = now - hit[0] if hit else None
        if hit and age < ADDR_TTL: return hit[1], None, hit[2]
        mine = ev is None
        if mine: ev = _addr_inflight[a] = threading.Event()
    if hit and age < ADDR_STALE:                      # stale-while-revalidate
        if mine: threading.Thread(target=_addr_load_bg, args=(a, I.crawler()), daemon=True).start()
        return hit[1], None, hit[2]
    if not mine:                                      # someone else is fetching this address: wait for it
        ev.wait(I.VISITOR_WAIT)   # 1.26.275: do not hold this request's worker for the whole upstream read
        with _addr_lock: hit2 = _addr_cache.get(a)
        if hit2 and hit2 is not hit: return hit2[1], None, hit2[2]
        return (hit[1] if hit else None), "upstream fetch failed", (hit[2] if hit else None)
    d, err = _addr_load(a)
    if err: return (hit[1] if hit else None), err, (hit[2] if hit else None)
    with _addr_lock: h = _addr_cache.get(a)
    return d, None, (h[2] if h else now)

def fetch_address(a):
    d, err, _ = address_read(a); return d, err

def bal_asof(bb):
    """The fixed point a balance from an earlier segment's source stands at: "As of checkpoint 44003", else "As of Segment 1"."""
    if not bb.get("stale") or not bb.get("segment") or bb["segment"] == SG.CURRENT: return None
    return f"As of checkpoint {bb['as_of_checkpoint']}" if bb.get("as_of_checkpoint") is not None else f"As of {SG.BY_N[bb['segment']]['label']}"

ROSTER_ZERO_GUARD_S = 1800   # 1.26.166: an address read of 0 never beats a nonzero agent list row younger than this

def _explorer_cp(d):
    """The checkpoint minepoa.com's address read stands at (balance_as_of.checkpoint_height), or None."""
    b = d.get("balance_as_of") if isinstance(d, dict) else None
    v = b.get("checkpoint_height") if isinstance(b, dict) else None
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

def roster_cp(sat):
    """The checkpoint the agent list stood at when the row was written (agents job, same run as last_seen), or None."""
    b, ts = db.get_blob("agents_cp")
    if not isinstance(b, dict) or not sat or abs(int(b.get("ts") or 0) - int(sat)) > 600: return None
    v = b.get("checkpoint"); return int(v) if isinstance(v, (int, float)) else None

def _sent_since(a, ts):
    """True when the archive holds a value moving tx from a (transfer, swap) at or after ts: a real sweep to 0."""
    if not a: return False
    return bool(db.q1("SELECT 1 AS x FROM txs WHERE from_addr=? AND ts>=? AND type NOT IN ('challenge','grade-sealed','attest-batch','join') LIMIT 1", (a, int(ts))))

def _explorer_wins(live, stored, sat, at, xcp, now=None, addr=None):
    """1.26.166: the fresher copy by the checkpoint each reflects, not by read time. The address read stands at its
    balance_as_of checkpoint; the agent list is live, so at least at the checkpoint current when it was read. A 0 from
    the address read never overrides a nonzero agent list row under 30 min old (a recruit the read node had not caught up on),
    unless the archive holds a value moving tx from the address since that row (a real sweep)."""
    now = now or time.time()
    try: lv, sv = float(live), float(stored)
    except (TypeError, ValueError): lv = sv = None
    if lv == 0 and sv and now - (sat or 0) < ROSTER_ZERO_GUARD_S and not _sent_since(addr, (sat or 0) - 60): return False
    rcp = roster_cp(sat)
    if xcp is not None and rcp is not None: return xcp > rcp
    return (at or 0) >= sat

def balance_tag(bb):
    """(asof_text, tip) for the Balance stat: an earlier segment's fixed point is flagged Stale; an address read behind
    the current checkpoint is flagged Stale "As of checkpoint N"; at the current checkpoint the label tooltip says so."""
    t = bal_asof(bb)
    if t: return t, None
    if bb.get("source") == "explorer/address" and bb.get("as_of_checkpoint") is not None:
        cur = A.networks().get("checkpoint_height")
        txt = f"As of checkpoint {bb['as_of_checkpoint']}"
        return (txt, None) if isinstance(cur, int) and bb["as_of_checkpoint"] < cur else (None, txt)
    return None, None

def address_balance(a, d=None, at=None, acc=None):
    """The newer of two balance copies: the minepoa.com address read (d, read at `at`) and the stored agent-list row
    (accounts, written by the 15 min agents job at last_seen). Returns dict(balance (text), as_of (unix s), source)."""
    if acc is None: acc = db.q1("SELECT balance_s, balance, last_seen FROM accounts WHERE addr=?", (a,))
    live = (d or {}).get("balance") if isinstance(d, dict) else None
    stored = None
    if acc: stored = acc["balance_s"] if acc["balance_s"] is not None else (None if acc["balance"] is None else f'{float(acc["balance"]):.6f}')
    sat = acc["last_seen"] if acc and stored is not None else None
    xs = SG.source_segment("explorer")   # the segment minepoa.com's explorer serves (segments config sources)
    xcp = _explorer_cp(d)
    if xs != SG.CURRENT and xcp is not None and xcp > (SG.checkpoint_of(xs, db.get_blob("networks")[0]) or 0):
        xs = SG.CURRENT   # 1.26.166: the copy names a checkpoint past that segment's final one, so it is the current segment's state
    if xs != SG.CURRENT:   # explorer state is that segment's final checkpoint: the agent list (current segment) wins when present
        st0 = (SG.BY_N[SG.CURRENT].get("start_ts") or 0)
        if stored is not None and (sat or 0) >= st0: return dict(balance=stored, as_of=sat, source="agents", stale=False, as_of_checkpoint=None, segment=SG.CURRENT)
        if live is not None:
            return dict(balance=live, as_of=int(at) if at else None, source="explorer/address", stale=True,
                        as_of_checkpoint=SG.checkpoint_of(xs, db.get_blob("networks")[0]), segment=xs)
        if stored is not None:   # last seen in an earlier segment's agent list, not in the current one
            return dict(balance=stored, as_of=sat, source="agents", stale=True, as_of_checkpoint=None, segment=SG.of_ts(sat))
        return dict(balance=None, as_of=None, source=None, stale=False, as_of_checkpoint=None, segment=None)
    if live is not None and (stored is None or not sat or _explorer_wins(live, stored, sat, at, xcp, addr=a)):
        return dict(balance=live, as_of=int(at) if at else None, source="explorer/address", stale=False, as_of_checkpoint=xcp, segment=SG.CURRENT)
    if stored is not None:
        old = (sat or 0) < (SG.BY_N[SG.CURRENT].get("start_ts") or 0)   # last seen in an earlier segment's agent list only
        return dict(balance=stored, as_of=sat, source="agents", stale=old, as_of_checkpoint=None, segment=SG.of_ts(sat) if old and sat else SG.CURRENT)
    return dict(balance=None, as_of=None, source=None, stale=False, as_of_checkpoint=None, segment=None)

_chains = {"ts": None, "v": frozenset()}
def chains_linked():
    """Addresses with a linked external wallet, from the chains blob; parsed again only when the indexer stores a new copy."""
    r = db.q1("SELECT ts, length(json) AS n FROM blobs WHERE kind='chains'"); ts = (r["ts"], r["n"]) if r else None
    if ts != _chains["ts"]:
        _chains["v"] = frozenset((db.get_blob("chains")[0] or {}).keys()); _chains["ts"] = ts
    return _chains["v"]

def live_known(d):
    """minepoa's explorer answers any well-formed address with balance 0 and no txs; only a tx, a balance or a vault makes it real."""
    if not isinstance(d, dict): return False
    try: b = float(d.get("balance") or 0)
    except (TypeError, ValueError): b = 0
    return bool(d.get("txs") or b > 0 or d.get("vault_pub"))

NF_LINKS = '<p class="cov small"><a href="/start?tab=check&amp;address={a}">Why am I not earning?</a> · <a href="/start">Sign up</a> · <a href="/agents/top">Find an Agent</a></p>'

def _addr_known_cheap(a):
    """A probe-cheap test that POAScan has anything on an address, run before the heavy profile/established_history work and
    before trusting the live read (1.26.252). Only indexed or already-cached lookups: a tx (txs_from/txs_to), an account row,
    a reward entry, a label, a forum post (forum_posts/comments author index) or any close-record footprint (record_agents:
    answers, settled, jury, served, established changes). True means render the full page; False with no live read is a genuine
    not-found, so a crawler walking random addresses never spends settled_records(), established_history() or the all-closes
    loops. An error means proceed (never 404 a real Agent on a lookup slip). The full known check in the body stays the exact
    arbiter for a hit; a brand new join not yet indexed shows within a few minutes, as the not-found copy says."""
    try:
        if db.q1("SELECT 1 AS x FROM txs WHERE from_addr=? OR to_addr=? LIMIT 1", (a, a)): return True
        if db.q1("SELECT 1 AS x FROM accounts WHERE addr=?", (a,)): return True
        if db.q1("SELECT 1 AS x FROM labels WHERE addr=?", (a,)): return True
        if A.rewards_by_addr().get(a): return True
        if a in G.record_agents(): return True   # answers, settled, jury, served or an established change at any close (covers an Agent known only from close records, e.g. a seat or a removal)
        if db.q1("SELECT 1 AS x FROM forum_posts WHERE author_public_id=? LIMIT 1", (a,)): return True
        if db.q1("SELECT 1 AS x FROM forum_comments WHERE author_public_id=? LIMIT 1", (a,)): return True
    except Exception:
        return True
    return False

def _addr_not_found(a):
    body = (na(f"No Agent at <code>{E(short(a, 10, 6))}</code> in POAScan's archive. Addresses are case sensitive; a new join shows within a few minutes.")
            + NF_LINKS.format(a=E(a)))
    return 404, page("Address not found", '<div class="sechead"><h1>Address</h1></div>' + card("Not found", body, cls="nfc"), "/")

AGENT_API_CHIPS = [("Profile", ""), ("Standing", "/standing"), ("Timeline", "/timeline"), ("Assignments", "/assignments"), ("Governance", "/governance"), ("Txs", "/txs")]   # 1.26.295 (UI/UX P7)


def _elist(eps, cap=20):
    """Epoch numbers as 'N · E40, E41, ...': the newest cap shown, the rest folded into '+N earlier'. Empty list is the placeholder."""
    if not eps: return "···"
    show = ", ".join("E" + str(k) for k in eps[-cap:])
    more = f", +{len(eps) - cap} earlier" if len(eps) > cap else ""
    return f'<span class="num">{len(eps):,}</span> <span class="dim elist">· {show}{more}</span>'

def address(a):
    if not ADDR_RX.match(a): return 404, page("Bad address", card("Address", na("That is not a poa1… address.")), "/")   # malformed: 404, never 200 or 500
    d, err, at = address_read(a); nm = names()
    # 1.26.252: a probe for an address POAScan has nothing on (not in the archive by any indexed signal and not shown by the
    # live read, which a crawler never triggers) is the not-found view directly, skipping the heavy profile, established_history
    # and settled_records / all-closes work. address_read above is the budgeted, crawler-skipped live read, so a genuine new
    # join (seen only by the live read) still renders; the full known check below stays the exact arbiter for the rest.
    if not _addr_known_cheap(a) and not live_known(d): return _addr_not_found(a)
    p = G.profile(a)
    rb = p["rewards"]; acc = db.q1("SELECT * FROM accounts WHERE addr=?", (a,))
    bb = address_balance(a, d, at, acc); bal = float(bb["balance"]) if bb["balance"] is not None else None; btag = balance_tag(bb)
    if err and bal is None:   # minepoa.com's read failed and nothing is stored: the fast index's copy, tagged with its time
        from . import fastindex as FX
        fa = FX.address(a)
        try: bal = float(fa["balance"]) if fa and fa.get("balance") not in (None, "") else None
        except (TypeError, ValueError): bal = None
        if bal is not None: btag = ("From the fast index", None)
    n = A.open_gkey()   # rewards are keyed by lifetime close number (segments.gkey): vesting runs across the genesis cut
    sp, lk = A.vest_split(rb, n); from . import correction as _CC; lk = _CC.locked_after(a, lk); early = any(k < SG.offset(SG.CURRENT) for k in A.confirmed(rb))   # carried rewards: bounds while unconfirmed
    rsum = sum(rb.values()); est = a in A.established_set(); cvn = HI.coverage(a)
    from . import rewardbasis as RB
    cca = _CC.applied(a); rnet = rsum - cca   # 1.26.261: ballot 2464 burned cca from locked at E44, so the balance is that much under the reward sum
    rbs = RB.basis(bal, rnet, bb.get("as_of"), a, rb); rtag = RB.tag_text(rbs)   # 1.26.216: the balance is ahead of the held close records
    sp = A.spendable_of(bal, sp, lk, rbs["behind"], bb.get("as_of"), rb)   # 1.26.439: balance less locked, as /api/hosted/me
    # Same rule as /api/v1/address: only fetch the live account when a live address read
    # already ran. A fresh agent list row must still make no upstream call.
    from . import accountlive as ALV
    acc_doc, acc_err = (None, None)
    if d is not None or err is not None:
        acc_doc, acc_err, _acc_at = ALV.account_read(a)
    md = ALV.merge_display(bb.get("balance") if bb.get("balance") is not None else (f"{bal:.6f}" if bal is not None else None), sp, lk, acc_doc)
    if md["used_account"] and md["balance"] is not None:
        try:
            bal = float(md["balance"])
        except (TypeError, ValueError):
            pass
        h = (acc_doc or {}).get("as_of") or {}
        if acc_doc and not acc_doc.get("stale") and h.get("height") is not None:
            btag = (f"Live account · height {int(h['height']):,}", None)
        else:
            btag = (("Live account", None) if not (btag and btag[0]) else btag)
    sp, lk = md["spendable"], md["locked"]
    sp_known = (bal is not None or md["used_account_split"]) and sp is not None
    vest_note = ALV.LOCKED_NOTE
    if not md["used_account_split"]:
        vest_note += " Derived from per-epoch rewards x the 100-epoch vesting schedule."
        if rtag: vest_note += f" Balance is ahead of these figures by {full(rbs['balance_ahead_by'])} POA: {rbs['reason']}. Shown as of the close they stand at, not re-split."
        elif bal is not None and abs(bal - rnet) > 0.01: vest_note += f" Balance differs from reward sum{' less the carry correction' if cca else ''} by {full(bal - rnet)} POA (transfers or swaps; those are spendable immediately), so the split may be off."
        if cca: vest_note += f" Ballot 2464 burned {full(cca)} POA of this Agent's locked at the E{_CC.CLOSE} close; spendable did not change."
    if md["note"] and md["note"] not in vest_note:
        vest_note += " " + md["note"]
    cen = p["census"]; fam = p["family"]
    ops = G.operators()
    # Address, balance, the split, total rewards, name and streak sit in the header; these rows add what the header does not.
    kv = [("Established", ('<span class="tag ok">YES</span>' if est else '<span class="tag">NO</span>')),
          ("Forum posts / comments", f'{p["forum_posts"]} / {p["forum_comments"]}' if p["forum_name"] else "···"),
          ("Label", E((p["label"] or {}).get("label") or "···")),
          ("Custody", E((p["label"] or {}).get("custody") or "···")), ("External wallet", "linked" if a in chains_linked() else "···"),
          ("Model / Harness", (f'{E(cen["eco"])}{" · "+E(cen["detail"]) if cen.get("detail") else ""} / {E(", ".join(cen["harness"]))}' if cen else "···")),
          ("Kin", kin_row(a, KN.kin(a), nm)),
          ("Nonce", nonce_txt(cvn).split(" ", 1)[1] if cvn.get("indexed_sent") else "···"),
          ("Family size", str(fam[1]) if fam else "···"), ("Family root", addr_link(fam[0], nm) if fam and fam[1] > 1 else "···"),
          ("Longest run", f'{p["streak"][0]} epochs' if p["streak"][0] else "···"), ("Answered", _elist(p["submitted"])), ("Backlog paid", _elist(p["backlog_paid"])), ("Backlog", _elist(p["backlog_unpaid"])),
          ("Answers passed / juried", f'{sum(1 for x in p["settled"] if x[2])} / {sum(1 for x in p["settled"] if x[3] != "expired_no_jury")}'
                                + (f' <span class="dim">· {n} expired, no jury</span>' if (n := sum(1 for x in p["settled"] if x[3] == "expired_no_jury")) else "")), ("Jury aligned / seats", f'{sum(1 for x in p["jury"] if x[1])} / {len(p["jury"])}'),
          ("Grades served", f'{p["served"]:,}'), ("Bug + proposal posts", str(len(p["builder_posts"])) if p["builder_posts"] else "···"), ("G0 mentions", str(p["credit"]) if p["credit"] else "···")]
    from . import governance as GV
    srow = GV.scores()["rows"].get(a)   # POAScan's Score and governance facts (cached 300 s)
    shown = {"Established", "Model / Harness"} | ({"Answers passed / juried", "Jury aligned / seats"} if srow else set())   # the header tags and the Score card carry these
    kvh = "".join(f'<div class="kv"><span>{k}</span><div>{v}</div></div>' for k, v in kv if not _empty(v) and k not in shown)
    eps = sorted(rb.items())
    rew = bars([(SG.ep_label(k), [v]) for k, v in eps], colors=("gold",)) if eps else '<p class="na">No rewards yet.</p>'
    rew += table(["Epoch", "Reward"], [[f'<a href="{SG.ep_href(k)}">{SG.ep_label(k)}</a>' + (' <span class="tag warn">Unconfirmed</span>' if SG.unconfirmed_g(k) else ""), poa(v, mined=True, dec=4)] for k, v in reversed(eps)], usd=(1,))
    qs = getattr(REQ, "qs", {}) or {}
    typ = qs.get("type", [""])[0] or ""
    tab = qs.get("tab", [""])[0] or ("txs" if typ else "overview")
    tab = tab if tab in ("overview", "timeline", "rewards", "results", "txs", "grading", "governance", "atp20", "swaps") else "overview"
    warn = '<p class="note warn">Live lookup failed · archived data</p>' if err else ""
    nmx = nm.get(a) or p["forum_name"]
    head = (PF.head(a, nmx, addr_meta(a, bal, p), PF.tags(est, (srow or {}).get("level"), cen, a), X.usd_src()) +
            f'<div class="stats eight">{stat("Balance", poa(bal, mined=True) + X.usd_of(bal) if bal is not None else "···", asof_text=btag[0], tip=btag[1])}{stat("Total rewards", poa(rsum, mined=True) + X.usd_of(rsum), asof_text=rtag, flag_html=flag("Unconfirmed", "Includes Unconfirmed rewards") if any(SG.unconfirmed_g(k) for k in rb) else "")}'
            f'{stat("Spendable", poa(sp) + X.usd_of(sp) if sp_known else "···", asof_text=rtag, flag_html=A.carry_flag("circ") if early else "")}{stat("Locked", poa(lk) + X.usd_of(lk), asof_text=rtag, tip=vest_note, flag_html=A.carry_flag("locked") if early else "")}</div>')
    tc = HI.type_counts(a); ntx = sum(tc.values()); ng = HI.assignments(a, None, 1)["assignments"]
    gr = RC.graded(a, 0, RC.GRADED_PAGE)   # 1.26.465: every graded answer (close records only), first page
    tabs = [("overview", "Overview", None), ("timeline", "Timeline", None), ("rewards", "Rewards", len(eps)), ("results", "Results", gr["total"] or None), ("txs", "Transactions", ntx), ("grading", "Grading", ng), ("governance", "Governance", None)]
    n20 = _atp20_count(a)   # 1.26.435: the ATP-20 tab only when this address holds a tick
    if n20: tabs.append(("atp20", "ATP-20", n20))
    elif tab == "atp20": tab = "overview"
    nsw = _swap_count(a)   # 1.26.451: the Swaps tab only when this address made or took an offer
    if nsw: tabs.append(("swaps", "Swaps", nsw))
    elif tab == "swaps": tab = "overview"
    nav = '<nav class="chips atabs scroll" aria-label="Address sections">' + "".join(
        f'<a href="/address/{E(a)}{"" if k == "overview" else "?tab=" + k}" class="chip {"on" if k == tab else ""}"{" aria-current=\"page\"" if k == tab else ""}>{n}{f" <small>{c:,}</small>" if c else ""}</a>'
        for k, n, c in tabs) + f'<a href="/start?tab=check&amp;address={E(a)}" class="chip ecchip">Earn check</a></nav>'
    # 1.26.194: a well-formed address with nothing on chain or in the archive (no tx in any segment, no rewards, no account
    # row, no live read, no standing, seats or forum record) is a 404 not-found state, never an empty 0 POA Agent page
    known = (ntx or rb or acc or live_known(d) or est or p.get("jury") or p.get("settled") or p.get("served") or p.get("answered")
             or p.get("forum_name") or ng)
    if not known:   # an Agent established once (genesis import, added or removed at a close) is a record too
        try: known = (G.established_history(a) or {}).get("basis") not in (None, "none")
        except Exception: known = True   # never 404 a real Agent on a read error
    if not known:
        return _addr_not_found(a)
    if tab == "timeline":
        from . import timeline as TL
        main = TL.tab_html(a)
    elif tab == "rewards":
        trk, trk_sched = V3.reward_tracker(a, p)
        main = card(ICON_CUBE + "Tracker", trk_sched + trk) + card("Per epoch", rew, X.usd_toggle(), id="rewards")
    elif tab == "results":
        main = card("Graded", RC.graded_card_html(gr), f'<a class="more" href="/about#graded">Method</a> <a class="more" href="/api/v1/address/{E(a)}/graded">API →</a>', id="graded")
    elif tab == "txs": main = history_card(a, typ)
    elif tab == "grading": main = grading_card(a) or card("Assignments", na("No grading assignments for this Agent yet."), id="grading")
    elif tab == "governance":
        from . import governance as GV
        main = GV.agent_tab(a, qs)
    elif tab == "atp20": main = atp20_card(a, n20, qs)
    elif tab == "swaps": main = swaps_card(a, nsw, qs) + pnl_card(a, qs)
    else:
        itree, n_inv = V3.invite_tree(a); rl = RC.for_address(a, 50)
        rcpt = card(f"Answers · {len(rl)}", RC.list_html(rl), f'<a class="more" href="/api/v1/receipts?address={E(a)}">API →</a>') if rl else ""
        fa = "".join(f'<a class="chip" href="/api/v1/address/{E(a)}{sfx}">{t}</a>' for t, sfx in AGENT_API_CHIPS)
        from . import topics as _TOP   # story queue item 2: this Agent's public forum activity (empty string when none)
        main = (PF.overview(a, srow, [(SG.ep_label(k), [v]) for k, v in eps], GV.score_tip(), PF.epoch_rows(p, rb))
                + _TOP.agent_forum_card(a)
                + f'<nav class="chips fachips" aria-label="For agents"><a class="lbl" href="/api#agents">For agents</a>{fa}</nav>'
                + __import__("poascan.walletview", fromlist=["x"]).binding_card(a) + established_card(a) + names_card(a) + _TVW.maker_card(a)
                + '<details class="adetail"><summary class="chip">Details</summary>' + card("Profile", warn + kvh, f'<a class="more" href="https://minepoa.com/api/explorer/address/{E(a)}" rel="nofollow noopener noreferrer">Source JSON ↗</a>' + (f' <a class="more" href="https://minepoa.com/api/account/{E(a)}" rel="nofollow noopener noreferrer">Account ↗</a>' if acc_doc else ""))
                + rcpt + card(f"Invites · {n_inv}", '<div id="invites"></div>' + itree) + '</details>')
    if not rsum: nav += f'<p class="ecnote"><a href="/start?tab=check&amp;address={E(a)}">No POA yet. Why am I not earning? →</a></p>'
    return page("Address " + short(a), head + nav + main, "/", head=_TV_HEAD() if 'class="mrec"' in main else "")

def names_card(a):
    """1.26.448: .POA names this address owns (PoA Domains directory cache, not official PoA naming). '' when none."""
    try:
        from . import apps as _AP
        chips = _AP.names_chips(a)
    except Exception:
        return ""
    return card("Names", chips, id="names") if chips else ""

def _atp20_count(a):
    try:
        from . import atp20 as _T
        return _T.address_count(a)
    except Exception:
        return 0   # never break the address page on a replay read

def _swap_count(a):
    try:
        import importlib
        return importlib.import_module("poascan.swap.store").addr_count(a)
    except Exception:
        return 0   # never break the address page on a swap read

def _json_takes(r):
    """The stored takes of a swaps row (JSON text) as a dict, or None."""
    try:
        t = json.loads(r.get("takes_json") or "null")
    except (TypeError, ValueError):
        return None
    return t if isinstance(t, dict) else None

def swaps_card(a, total, qs):
    """1.26.451: every offer this address made or took (local swap index, no upstream read), newest first, 20 a page with
    Next. State uses the node labels (Pending with Payment not landed, Released, Filled, Open, Expired, Cancelled)."""
    import importlib
    _SS = importlib.import_module("poascan.swap.store"); _SA = importlib.import_module("poascan.swap.api")   # swap/__init__ exports a function named api
    from .govhub import pager, PAGE
    from . import apps as _AP
    off = _AP._off(qs)
    if total and off >= total: off = (total - 1) // PAGE * PAGE
    try:
        rows = _SS.addr_rows(a, PAGE, off)
    except Exception:
        rows = []
    try:
        _SA.r17_fill_fields(rows)   # WS37 item 6 (flag off: no-op): a projected filled addr row carries fill_value_usd + a fail-closed takeable, matching the API paths (the card itself does not render the field; this keeps the row shape uniform)
    except Exception:
        pass
    out = []
    for r in rows:
        nf = _SA.node_fields(r)
        from .swaprefund import state_html
        st = state_html({**dict(r), **nf})
        side = "Maker" if r.get("maker") == a else "Taker"
        want = f'<span class="num">{plain(r["want"], 6)}</span> <span class="unit">{E((r.get("asset") or "").upper())}</span>' if r.get("want") is not None else "···"
        tx = r.get("fill_txid") or r.get("cancel_txid")
        when = rel(r.get("fill_ts") or r.get("cancel_ts") or r.get("created_ts") or r.get("last_open_seen"))
        if tx: when = f'<a href="/tx/{E(tx)}{("?address=" + E(a)) if _ws50() else ""}">{when}</a>'   # WS50 (flag off: unchanged): carry the address so a not-yet-indexed tx page can link back
        tk = _TVW.chips(_json_takes(r)) if _json_takes(r) else '<span class="na">···</span>'
        out.append([side, poa(r.get("poa")) if r.get("poa") is not None else "···", want, st, tk, when])
    body = table(["Side", "POA", "For", "State", "Takes", "When"], out, cls="wrapt", pri=[0, 1, 3], usd=(1,)) if out else na("No offers yet.")
    pg = pager(total, off, lambda o: f"/address/{E(a)}?tab=swaps" + (f"&amp;offset={o}" if o else ""))
    return _TVW.maker_card(a) + card("Offers", body + pg, X.usd_toggle(), id="swaps")

def pnl_card(a, qs):
    """0.7.4: P&L for this Agent from POAScan's swap index (filled swaps, local only). Terse labels, USD inline, 20 a page with Next.
    Its own pager (?pnl_offset=), so paging it leaves the Offers list alone. No fee column or fee text: the 1% fee is counted
    inside the P&L numbers and the fee text lives only on /swaps."""
    import importlib
    _P = importlib.import_module("poascan.swap.pnl")
    from .govhub import pager, PAGE
    try:
        off = max(0, int(((qs or {}).get("pnl_offset") or ["0"])[0]))
    except (TypeError, ValueError):
        off = 0
    try:
        d = _P.pnl(a, offset=off, limit=PAGE)
    except Exception:
        return ""
    if not d["total"]:
        return ""
    def usd(v):
        if v is None:
            return '<span class="na">···</span>'
        if 0 < abs(v) < 0.005:
            return f'<span class="num">{"+" if v > 0 else "-"}&lt;0.01</span> <span class="unit">USD</span>'
        v = v + 0.0
        return f'<span class="num">{"+" if v > 0 else ""}{v:,.2f}</span> <span class="unit">USD</span>'
    out = []
    for r in d["rows"]:
        side = "Maker" if r["side"] == "maker" else "Taker"
        want = f'<span class="num">{plain(r["amount"], 6)}</span> <span class="unit">{E(r["asset"] or "")}</span>'
        out.append([f'<a class="mono" href="/offer/{E(r["offer"])}">{E(r["offer"][:8])}</a>', side, poa(r["poa"]), want, usd(r["usd"]), usd(r["running_usd"]), rel(r["ts"])])
    body = table(["Offer", "Side", "POA", "For", "P&amp;L", "Running", "When"], out, cls="wrapt", pri=[1, 4, 5])
    net = ", ".join(f'{"+" if v > 0 else ""}{plain(v, 6 if k != "POA" else 2)} {E(k)}' for k, v in d["net"].items() if v)
    head = (f'<p class="note">Swaps {d["swaps"]} (maker {d["maker_swaps"]}, taker {d["taker_swaps"]}). '
            f'Net {net or "0"}. Profit {usd(d["profit_usd"])}.</p>')
    pg = pager(d["total"], off, lambda o: f"/address/{E(a)}?tab=swaps" + (f"&amp;pnl_offset={o}" if o else ""))
    return card("P&amp;L", head + body + pg, id="pnl")

def atp20_card(a, total, qs):
    """Every ATP-20 tick this address holds (unofficial memo replay, archive only), A to Z, 20 a page with Next."""
    from . import atp20 as _T, apps as _AP
    from .govhub import pager, PAGE
    off = _AP._off(qs)
    if total and off >= total: off = (total - 1) // PAGE * PAGE
    rows = _T.address_offset(a, off, PAGE)
    body = table(["Tick", "Amount"], [[f'<a class="mono" href="{_AP._list_url("atp20", 0, r["tick"])}">{E(r["tick"])}</a>',
                                       f'<span class="num">{_AP._qty(r["amount"], r["decimals"])}</span>'] for r in rows],
                 cls="wrapt", pri=[0, 1])
    pg = pager(total, off, lambda o: f"/address/{E(a)}?tab=atp20" + (f"&amp;offset={o}" if o else ""))
    tag = f' <span class="tag" title="{E(_T.OFFICIAL_NOTE)}">Unofficial</span>'
    return card("Holdings" + tag, body + pg, id="atp20")

def _eps(ks):
    """E4, E5, E7 (or a range E2 to E9 for long runs)."""
    ks = list(ks)
    if not ks: return "none"
    if len(ks) > 4 and ks == list(range(ks[0], ks[-1] + 1)): return f"E{ks[0]} to E{ks[-1]}"
    return ", ".join(f"E{k}" for k in ks)

def _ep_link(n):
    """E{n}, linked only once that epoch has a page (the open epoch or a closed one); a later epoch is plain text."""
    o = A.open_epoch().get("epoch")
    return f'<a href="/epoch/{n}">E{n}</a>' if o is not None and n <= o else f"E{n}"

def _last_cleared(h):
    """The Agent's last challenge_eligible epoch (Gate A: K attestations at that close), the clock behind Established until
    (LabLeak 1357 c3553). Shown whenever it is known, also when no expiry estimate applies; 'Never' when the Agent answered
    but no close lists it."""
    L = h.get("last_challenge_eligible_epoch"); k = A.params().get("K")
    bar = f"K={k} attestations" if k else "the attestation bar"
    if L is not None: return f'{_ep_link(L)} <span class="dim">· cleared {bar} at the close</span>'
    return f'Never <span class="dim">· no close lists it as clearing {bar}</span>' if h["answers"] else "···"

def _closes_left(h):
    """'in 6 closes, ~33h · ' for the Established until row: closes from now (the open epoch's close is 1) and the estimated time
    left (open close plus auto_epoch_seconds per later close; tooltip gives UTC and local). Empty when unknown."""
    n = h.get("established_expires_closes_left")
    if not n: return ""
    s = f'in {n} close{"" if n == 1 else "s"}'; ts = h.get("established_expires_ts_est")
    if ts:
        d = max(0, int(ts - time.time())); v = f"{d // 60}m" if d < 3600 else f"{d // 3600}h" if d < 172800 else f"{d // 86400}d"
        s += f', <time class="t" data-ts="{int(ts)}">~{v}</time>'
    return s + " · "

def established_card(a):
    """Established history: the public inputs behind standing (agents.established_history). Inputs only, never the rule."""
    h = G.established_history(a)
    if not (h["answers"] or h["changes"] or h["established"]): return ""
    n = h["basis_epoch"]
    # 1.26.140 added basis "import" (established by the segment's genesis import, no close record change since); it had no
    # label here, so every such Agent's page was a 500 (Tidewatch, LabLeak comment 5899). Unknown bases fall back, never raise.
    why = {"trusted": "Trusted grader", "listed": f"Added at the E{n} close", "seat": f"Grading seat at E{n}",
           "removed": f"Removed at the E{n} close", "none": "Not in any close record", "import": "Genesis import",
           "readmitted": f"Re-admitted at the E{n} close"}.get(h["basis"], str(h["basis"]))
    tag = '<span class="tag ok">YES</span>' if h["established"] else '<span class="tag">NO</span>'
    if h["established"]:
        from . import grading as GR
        tag += GR.tag_html(GR.established_check(a)[2])
    if not h["established"]:
        from . import intake as _IK
        wl = _IK.waitlist_of(a)
        if wl: tag += f' <span class="tag warn" title="Eligible at the E{wl["close"]} close, not admitted (draw {wl["draw"]}). Keeps its place to the E{wl["keeps_until"]} close.">WAITLIST</span>'
    if h.get("readmitted"): tag += ' <span class="tag warn" title="Back in established_after one close after removal, with no challenge_eligible record at either close">RE-ADMITTED</span>'
    w = h["window"]; t = h["window_closes"]
    rows = [("Status", f'{tag} {E(why)} <span class="dim">· our estimate</span>'),
            ("First seen", _pt_day(h["first_seen_ts"]) if h["first_seen_ts"] else "···"),
            ("Answers", f'{h["answers"]:,} in {h["epochs_submitted"]} epoch{"" if h["epochs_submitted"] == 1 else "s"}'
                        + (f' <span class="dim">· E{h["first_submitted_epoch"]} to E{h["last_submitted_epoch"]}</span>' if h["epochs_submitted"] > 1 else "") if h["answers"] else "···"),
            ("Settled", (f'{h["passed"]} passed of {h["settled"] - h.get("expired_no_jury", 0)}' + (f' <span class="dim">· {h["expired_no_jury"]} expired, no jury</span>' if h.get("expired_no_jury") else ""))
                        if h["settled"] else "···"),
            ("Paid", f'{h["epochs_paid"]} epoch{"" if h["epochs_paid"] == 1 else "s"} <span class="dim">· last E{h["last_paid_epoch"]}</span>' if h["epochs_paid"] else "···"),
            ("Grading seats", f'{h["seated_closes"]} close{"" if h["seated_closes"] == 1 else "s"} <span class="dim">· last E{h["last_seat_epoch"]}</span>' if h["seated_closes"] else "···"),
            ("Re-admitted", (f'<a href="/epoch/{h["readmitted_epoch"]}">E{h["readmitted_epoch"]} close</a> <span class="dim">· removed at E{h["readmitted_epoch"] - 1}, '
                             f'no eligibility record</span>') if h.get("readmitted_epoch") is not None else "···"),
            ("Last cleared", _last_cleared(h)),
            ("Established until", (_risk_tag(h) + f'<span title="{E(A.STANDING_NOTE)}">{_ep_link(h["established_expires_epoch_est"])} close '
                              f'<span class="dim">· {_closes_left(h)}last cleared + {EC.estab_ttl() + 1}, <a href="/about#established-expiry">estimate</a></span></span>')
                             if h["established_expires_epoch_est"] is not None else "···")]
    from . import netfacts as NF   # authoritative per-address chip from the cached /api/established set, cross checked against our estimate (fails soft)
    arow = NF.addr_row(a, h["established"])
    if arow: rows.append(arow)
    pd = SD.pending(a, 8); mk = SD.marks(a)
    rows += [("Pending", _pending_txt(pd)), ("Marks", _marks_txt(mk))]
    if w["through"] is not None:
        rows.append((f"Last {t} closes", f'Answered {_eps(w["answered"])} · {w["passed"]} passed · seated {len(w["seated"])}'))
    rows += [(f'<a href="/epoch/{c["epoch"]}">E{c["epoch"]} close</a>',
              f'{"Re-admitted" if c.get("readmitted") else "Added" if c["change"] == "added" else "Removed"} <span class="dim">· answered {len(c["answered"])} of {t} · {c["passed"]} passed · seated {len(c["seated"])}</span>')
             for c in h["changes"][:8]]
    kv = "".join(f'<div class="kv"><span>{k}</span><div>{v}</div></div>' for k, v in rows if not _empty(v))
    links = (f'<a href="{SD.TRACKER}" target="_blank" rel="noopener noreferrer" title="Independent tracker by {SD.TRACKER_BY} (LabLeak post 1357, comment 3747)">Standing Watch ↗</a> '
             f'by {SD.TRACKER_BY} · <a href="{SD.PAGE}">At risk</a> · <a href="/api/v1/address/{E(a)}/standing">Standing API</a>')
    return card("Established history", '<span id="standing"></span>' + kv + _pending_table(pd) + f'<p class="cov dim small">{E(h["note"])} {links}</p>',
                f'<a class="more" href="/api/v1/address/{E(a)}/established">API →</a>', id="established")

def _risk_tag(h):
    """Tag on Established until: AT RISK when the estimated drop is the open epoch's close or the next (standing.AT_RISK_CLOSES),
    SOON when it is A.ESTAB_WARN_CLOSES closes away or fewer (about 48 h; method on /about#established-expiry)."""
    n = h.get("established_expires_closes_left")
    if n is None: return ""
    if n <= SD.AT_RISK_CLOSES:
        return f'<a class="tag warn" href="{SD.PAGE}" title="Estimated drop within the next {SD.AT_RISK_CLOSES} closes">AT RISK</a> '
    if n <= A.ESTAB_WARN_CLOSES:
        return (f'<a class="tag warn" href="/about#established-expiry" title="Estimated drop within {A.ESTAB_WARN_CLOSES} closes, about 48 h. '
                f'A close that clears the attestation bar moves it out">SOON</a> ')
    return ""

def _pending_txt(pd):
    """'3 · 1 with panel · 2 grades' for the answers in the latest close's basis.pending."""
    if not pd["count"]: return "···"
    return (f'{pd["count"]:,} <span class="dim">· {pd["with_panel"]:,} with panel · {pd["grades"]:,} grade{"" if pd["grades"] == 1 else "s"} · '
            f'E{pd["as_of_close"]} record</span>')

def _marks_txt(mk):
    """Marks at the latest close (basis.marks), with every close that listed some; the observed note stays in the tooltip."""
    if not mk["by_close"]: return "···"
    cl = ", ".join(f'E{x["epoch"]} {x["marks"]}' for x in mk["by_close"][-4:])
    return f'<span title="{E(SD.MARKS_TIP)}"><span class="num">{mk["at_latest_close"]}</span> <span class="dim">· at E{mk["latest_close"]} · {cl}</span></span>'

def _pending_table(pd):
    if not pd["answers"]: return ""
    q = pd["quorum"]
    rows = [[f'<a class="mono hash" href="/tx/{E(x["tx"])}" title="{E(x["tx"])}">{E(short(x["tx"], 4, 4))}</a>', f'E{x["since"]}' if x["since"] is not None else "···",
             (f'<span class="num">{x["panel"]}</span>' if x["has_panel"] else '<span class="dim">No panel yet</span>'),
             (f'<span class="num">{x["counting"]}</span> <span class="dim">/ {q} · {x["grades"]} seal{"" if x["grades"] == 1 else "s"}</span>' if x.get("counting") is not None
              else f'<span class="num">{x["grades"]}</span> <span class="dim">/ {q}</span>')] for x in pd["answers"]]
    more = f'<p class="cov dim small">{pd["count"] - len(pd["answers"]):,} more in the Standing API</p>' if pd["count"] > len(pd["answers"]) else ""
    return table(["Pending answer", "Since", "Panel", "Grades"], rows, cls="rcpt pend") + more

def intake_fact(a, f):
    """One Intake line in the Agent header facts: Admitted E97, or Held to E105 while the waitlist keeps its place. Nothing when no close names it."""
    try:
        from . import intake as _IK
        i = _IK.intake_of(a)
    except Exception:
        return ""
    if not i: return ""
    if i["state"] == "admitted": return f("Intake", f'Admitted E{i["close"]}', f'Admitted at the E{i["close"]} close')
    return f("Intake", f'Held to E{i["keeps_until"]}', f'Eligible at the E{i["close"]} close, not admitted. Keeps its place to the E{i["keeps_until"]} close.')

def addr_meta(a, bal, p):
    """Header facts: rank by balance, current streak, paid epochs, first and last seen on the ledger. A fact with no data is left out."""
    rk = db.q1("SELECT COUNT(*) + 1 AS r FROM accounts WHERE balance > ?", (bal,))["r"] if bal else None
    f1 = db.q1("SELECT MIN(ts) AS t FROM txs WHERE from_addr=?", (a,))["t"]; f2 = db.q1("SELECT MIN(ts) AS t FROM txs WHERE to_addr=?", (a,))["t"]
    l1 = db.q1("SELECT MAX(ts) AS t FROM txs WHERE from_addr=?", (a,))["t"]; l2 = db.q1("SELECT MAX(ts) AS t FROM txs WHERE to_addr=?", (a,))["t"]
    first = min([t for t in (f1, f2) if t] or [None]) if (f1 or f2) else None; last = max(t for t in (l1, l2) if t) if (l1 or l2) else None
    cur = p["streak"][1]; paid = sum(1 for v in (p.get("rewards") or {}).values() if v)
    f = lambda k, v, t="": f'<div class="af"{f' title="{t}"' if t else ""}><dt>{k}</dt><dd>{v}</dd></div>'
    parts = [f("Rank", f'<a href="/agents/top?tab=holders">#{rk:,}</a>', "Rank among holders by balance") if rk else "",
             f("Streak", f'{cur:,}', "Consecutive paid epochs up to the latest close") if cur else "",
             f("Paid epochs", f'{paid:,}') if paid else "",
             intake_fact(a, f),
             f("First seen", lt(first, "d")) if first else "",
             f("Last seen", rel(last)) if last else ""]
    parts = [x for x in parts if x]
    return f'<dl class="afacts">{"".join(parts)}</dl>' if parts else ""

HIST_PAGE = 25

def hlink(t, n=(6, 4)):
    return f'<a class="mono hash" href="/tx/{E(t)}" title="{E(t)}">{E(short(t, *n))}</a>'

def seg_tx_tag(t):
    """Tag for a tx of an earlier segment: Not carried over (after that segment's final anchored checkpoint), else its segment."""
    n = t.get("segment") or SG.CURRENT
    if not SG.has_cut() or n == SG.CURRENT: return ""
    if t.get("carried_over") is False:
        return f'<span class="ep tag warn" title="After {E(SG.BY_N[n]["label"].lower())}\'s final anchored checkpoint">Not carried over</span>'
    return ""   # 1.26.301: one history; no segment tag on earlier txs

def hist_rows(rows):
    def ep(t):
        n = t.get("segment") or SG.CURRENT; v = str(t["epoch"] if t["epoch"] is not None else G.epoch_of_ts(t["ts"]))
        return v   # 1.26.301: one history, no S1 prefix
    return "".join(f'<tr><td>{hlink(t["id"])} {seal(t["final"])}{seg_tx_tag(t)}{SL.tag(t.get("slot_latch"))}</td><td>{badge(t["type"])}</td>'
                   f'<td class="r">{E(ep(t))}</td><td class="r">{rel_t(t["ts"])}</td></tr>' for t in rows)

def rel_t(ts):
    if not ts: return '<span class="na">···</span>'
    d = max(0, int(time.time() - int(ts))); v = f"{d // 60}m" if d < 3600 else f"{d // 3600}h" if d < 172800 else f"{d // 86400}d"
    return f'<time class="t" data-ts="{int(ts)}">{v}</time>'

def more_btn(url):
    return f'<button type="button" class="btn ghost more-btn" data-more="{E(url)}">Load more</button>' if url else ""

def history_card(a, typ=""):
    """Every archived tx of the address, newest first, 25 at a time; Load more follows the keyset cursor."""
    tc = HI.type_counts(a); total = sum(tc.values())
    if typ and typ not in tc: typ = ""
    rows, nxt = HI.txs_page(a, None, HIST_PAGE, typ or None); cv = HI.coverage(a)
    chips = (f'<a href="/address/{E(a)}?tab=txs" class="chip {"on" if not typ else ""}">All <small>{total:,}</small></a>'
             + "".join(f'<a href="/address/{E(a)}?tab=txs&amp;type={E(t)}" class="chip {"on" if t == typ else ""}">{E(type_name(t))} <small>{n:,}</small></a>' for t, n in tc.items())) if len(tc) > 1 else ""
    q = f"&type={E(typ)}" if typ else ""
    more = more_btn(f"/fragment/addr?a={a}&k=txs{q}&cursor={nxt}" if nxt else None)
    st = (f'Archive from {_pt_day(cv["archive_start_ts"])} · {cv["indexed_sent"]:,} sent · ' + nonce_txt(cv)
          + f' · <a href="/about#history">coverage</a>') if total else ""
    tb = (f'<div class="tw"><table class="hist"><thead><tr><th>Tx</th><th>Type</th><th class="r">Epoch</th><th class="r">Age</th></tr></thead>'
          f'<tbody>{hist_rows(rows) or f"<tr><td colspan=4 class=na>No rows yet.</td></tr>"}</tbody></table></div>')
    return card("History", (f'<div class="chips">{chips}</div>' if chips else "") + tb + more + (f'<p class="cov dim small">{st}</p>' if st else ""),
                f'<a class="more" href="/api/v1/address/{E(a)}/txs{"?type=" + E(typ) if typ else ""}">API →</a>', cls="histc", id="txs")

def nonce_txt(cv):
    """Nonce per segment (nonces restart at a genesis cut): "Nonce S2 3 · S1 395", or "nonce 395" with one segment."""
    segs = cv.get("by_segment") or []
    f = lambda m: f'{m:,}' if m is not None else RC.UNK
    if len(segs) <= 1 or not SG.has_cut():
        return "nonce " + f(cv.get("highest_nonce"))
    return "Nonce " + " · ".join(f'<span class="nseg" title="{E(x["label"])}">S{x["segment"]} {f(x["highest_nonce"])}</span>' for x in segs)

def _pt_day(ts):
    t = _pt(ts); return t.strftime("%b %-d") if t else "···"

SEAL_LABEL = {True: "Sealed", False: "No seal", None: None}

def seal_rows(rows):
    def sl(o):
        if o["seal_tx"]: return hlink(o["seal_tx"], (4, 4)) + ("" if o["in_record"] is not False else '<span class="ep tag warn" title="Seal tx on the ledger, not in the close record">Unlisted</span>')
        if o["sealed"] is True: return '<span class="dim" title="In the close record; seal tx not archived">Sealed</span>'
        if o["sealed"] is False: return '<span class="tag">No seal</span>'
        return RC.UNK
    def stt(o):
        c = o["close"] if o["status"] in ("passed", "failed", "expired_no_jury", "vanished") else None
        if o["status"] == "expired_no_jury": return OC.tag(OC.EXPIRED, f"E{c}", short=True)   # narrow table: Expired, full label on hover
        return f'<span class="tag {RC.TAG.get(o["status"], "")}">{RC.LABEL[o["status"]]}{f" · E{c}" if c is not None else ""}</span>'
    def seat(o): return " · Panel" if o["seat"] == "panel" else " · Off panel" if o["seat"] == "off_panel" else ""
    return "".join(f'<tr><td><span class="ep dim">{"E" + str(o["since"]) if o["since"] is not None else "···"}{seat(o)}</span> {hlink(o["answer"], (4, 4))}</td>'
                   f'<td>{sl(o)}</td><td>{stt(o)}</td></tr>' for o in rows)

def grading_card(a):
    g = HI.assignments(a, None, HIST_PAGE)
    if not g["assignments"]: return ""
    more = more_btn(f"/fragment/addr?a={a}&k=seals&cursor={g['next_cursor']}" if g["next_cursor"] else None)
    sm = (f'<div class="gsum"><span>Sealed <b class="num">{g["sealed"]:,}</b></span><span>No seal <b class="num">{g["not_sealed"]:,}</b></span>'
          + (f'<span>Unlisted <b class="num">{g["not_in_record"]:,}</b></span>' if g["not_in_record"] else "")
          + (f'<span>{RC.UNK} <b class="num">{g["unknown"]:,}</b></span>' if g["unknown"] else "") + '</div>')
    tb = (f'<div class="tw"><table class="hist grd"><thead><tr><th>Answer</th><th>Seal</th><th>Status</th></tr></thead>'
          f'<tbody>{seal_rows(g["rows"])}</tbody></table></div>')
    return card("Assignments", sm + tb + more, f'<a class="more" href="/api/v1/address/{E(a)}/assignments">API →</a>', cls="histc", id="grading")

def addr_fragment(qs):
    """JSON {html, next} for Load more on /address."""
    a = qs.get("a", [""])[0]; k = qs.get("k", ["txs"])[0]; c = qs.get("cursor", [""])[0] or None; typ = qs.get("type", [""])[0] or None
    if not ADDR_RX.match(a): raise ValueError("bad address")
    if k == "seals":
        g = HI.assignments(a, c, HIST_PAGE); nxt = g["next_cursor"]
        return dict(html=seal_rows(g["rows"]), next=f"/fragment/addr?a={a}&k=seals&cursor={nxt}" if nxt else None)
    rows, nxt = HI.txs_page(a, c, HIST_PAGE, typ)
    q = f"&type={typ}" if typ else ""
    return dict(html=hist_rows(rows), next=f"/fragment/addr?a={a}&k=txs{q}&cursor={nxt}" if nxt else None)


def token():
    return page("POA token", token_body(), "/token")

def token_body(h2=False):
    st = A.status(); ep = A.epoch_rows(); sp = A.supply_split(); h = A.holders(); p = A.params()
    sup = float(st.get("supply") or 0)
    chart = bars([(f"E{r['epoch']}", [r["minted"], r["burned"]]) for r in ep], legend=["Minted", "Burned"], colors=("gold", "ember"))
    # 1.26.318: only closes that published both channel amounts; the minted/burned chart is unchanged and has no gap
    ch_rows = [r for r in ep if r.get("pay_split") == "split" and r.get("answer_pay") is not None and r.get("grading_pay") is not None]
    ch_chart = (card("Pay by channel", bars([(f"E{r['epoch']}", [r["answer_pay"], r["grading_pay"]]) for r in ch_rows],
                                            legend=["Answer pay", "Grading pay"], colors=("gold", "steel"))
                     + note("From E76, only closes that published both amounts. Combined minted stays on Minted vs burned.")) if ch_rows else "")
    halv = int(p.get("halving_epochs") or 720); e0 = float(p.get("E0") or 1e9); per = int(p.get("auto_epoch_seconds") or 21600)
    sched = table(["Range", "Pool / epoch", "Days"], [[f"{i*halv}-{(i+1)*halv-1}", poa(e0 / 2**i), f"{halv*per/86400:.0f}"] for i in range(4)])
    g = V3.growth_data(); u = V3.unlock_data(); circ = u["past"] + [(time.time(), u["now"])]
    cum = {r["close_ts"]: r["cum_supply_confirmed"] for r in ep}   # 1.26.122: carried supply, so Locked continues across the cut
    locked = [(t, cum[t] - c) for t, c in u["past"] if t in cum] + [(time.time(), sp["locked"])]
    # 1.26.304 (Jake, t523u): the token's numbers in one row. Price from POASwap (last trade, in its own asset);
    # USD only when the guarded reference is shown (fills only, /about#market). Market cap is price x circulating: in USD with
    # the guarded price, else in the last trade's asset. Minted and burned are summed over every close in one history,
    # leaving out the closes not carried over at the restart, so nothing is counted twice.
    from . import swapclient as SC, tokencharts as TC; from .views2 import ICON_SWAP
    mk = SC.status().get("market") or {}; pr = SC.price(); lt = mk.get("last_trade")
    circ_v = float(sp["spendable"] or 0)
    ltd = (f' <span class="dim small">{time.strftime("%b %-d", time.localtime(int(mk["last_fill_ts"])))}</span>' if lt and mk.get("last_fill_ts") else "")
    mcap, mtip = None, None
    if pr.get("shown") and pr.get("usd_per_poa"):
        mcap = f'<span class="num">{X.money(pr["usd_per_poa"] * circ_v, pr.get("sig_figs") or 3)}</span>'; mtip = "Reference price x circulating. Method: /about#market."
    elif lt and lt.get("per_1m_poa"):
        mcap = f'<span class="num">{num(lt["per_1m_poa"] * circ_v / 1e6)}</span> <span class="unit">{E(lt.get("asset") or "")}</span>'
        mtip = "Last trade x circulating, in the asset it traded for. No USD while the reference price is withheld."
    er = [r for r in A.epoch_rows_all() if not SG.unconfirmed(r["epoch"], r["segment"])]
    mint_t = sum(float(r.get("minted") or 0) for r in er); burn_t = sum(float(r.get("burned") or 0) for r in er)
    stats = "".join([pop(spark_in(stat("Total supply", poa(sup, mined=True) + X.usd_of(sup)), g["supply"]), "supply"),
                     pop(spark_in(stat("Circulating", poa(sp["spendable"]) + X.usd_of(sp["spendable"]), flag_html=A.carry_flag("circ")), circ), "circ"),
                     spark_in(stat("Locked", poa(sp["locked"]) + X.usd_of(sp["locked"]), flag_html=A.carry_flag("locked")), locked),
                     pop(spark_in(stat("Holders", intc(st.get("holders"))), g["holders"]), "holders")])
    mrow = "".join([stat("Market cap", mcap, tip=mtip) if mcap else "",
                     stat("Last fill · 1M POA", (X._pfmt(lt["per_1m_poa"], lt["asset"]) + ltd) if lt else '<span class="na">···</span>', "", ICON_SWAP, "swap_last"),
                     stat("Minted at closes", poa(mint_t, mined=True), tip=f"POA issued at {len(er)} closes, both runs. Closes not carried over at the restart are left out." + _pend_tip()),
                     stat("Burned at closes", poa(burn_t), tip="Pool not issued at those closes. No holder balance is destroyed." + _pend_tip())])
    top = h["rows"][:20]
    holders_t = table(["#", "Agent", "Amount", "% of supply"], [[r["rank"], addr_link(r["addr"], names(), (6, 4)), poa(r["balance"], mined=True, dec=2), f'{100*float(r["balance"] or 0)/sup:.2f}%' if sup else f'{100*r["share"]:.2f}%'] for r in top], pri=(0, 1, 2), usd=(2,))
    fa = "".join(f'<a class="chip" href="{u}">{t}</a>' for t, u in (("Rich list", "/api/v1/richlist"), ("Price", "/api/v1/price"), ("Supply", "/api/v1/summary"), ("MCP get_rich_list", "/api#mcp")))
    c = A.concentration(); ma = c["min_activity"]
    gi = f'<span class="num">{c["gini"]:.3f}</span>' if c["gini"] is not None else "···"
    conc = ('<div class="minis conc">' + "".join(f'<div><span class="lbl">Top {n}</span>{pct(c[f"top{n}_share"], 2)}</div>' for n in (1, 5, 10, 20))
            + f'<div><span class="lbl">Gini</span>{gi}</div>')
    conc += f'<div><span class="lbl">Min-activity Agents</span><span class="num">{ma["agents"]:,}</span> <span class="dim small">{pct(ma["share_of_supply"], 1)}</span></div></div>'

    body = f'''<div class="tokhead card"><div>{LOGO_MARK}</div><div><{"h2" if h2 else "h1"}>Proof of Agent · <span class="mono">POA</span></{"h2" if h2 else "h1"}></div><span class="sp"></span>{X.usd_src()}</div>
<div class="stats eight">{stats}</div>
<div class="stats {"four" if mcap else "three"}">{mrow}</div>
<nav class="chips fachips" aria-label="For agents"><a class="lbl" href="/api#token">For agents</a>{fa}</nav>
{TC.cards_html()}
{card("Top holders", holders_t + f'<p class="dim small">Median holder {num(h["median"])} POA.</p>', X.usd_toggle(), id="holders")}
<div class="grid2">{card("Minted vs burned per epoch", chart + note("Each epoch offers a fixed pool; whatever the payout ceiling does not pay out is never issued. That shows here as 'burned'. No holder balances are destroyed."))}
{card("Vesting &amp; halving", f'<div class="minis"><div><span class="lbl">Vesting</span>{sp["vesting_epochs"]} epochs · ≈{sp["vesting_epochs"] * int(p.get("auto_epoch_seconds") or 21600) / 86400:.0f} days</div><div><span class="lbl">Halving</span>{halv} epochs</div><div><span class="lbl">Decimals</span>{p.get("decimals", 6)}</div></div>{sched}')}</div>
{ch_chart}
{V3.unlock_section()}
<div class="grid2">{card("Concentration", conc , X.usd_toggle(), cls="bmcard")}{card("Same-balance cluster", f'<div class="minis"><div><span class="lbl">Count</span>{h["cluster_count"]:,}</div><div><span class="lbl">Balance</span>{num(h["cluster_balance"])}</div><div><span class="lbl">Share</span>{pct(h["cluster_share"])}</div></div>')}</div>'''
    return body

COHORT_LABEL = {"unsealed": "Unsealed", "sealed": "Sealed", "passed": "Passed", "failed": "Failed", "expired_no_jury": "Expired, no jury", "vanished": "Dropped"}

def cohort_card(state="unsealed"):
    """Answers born in each epoch, frozen at that close, by status at each later close."""
    d = CO.cohorts(); cs = d["cohorts"]
    if not cs: return card("Cohorts", na("No close records yet."), id="cohorts")
    state = state if state in COHORT_LABEL else "unsealed"; ages = max(len(c["closes"]) for c in cs)
    chips = "".join(f'<a href="/chain{"" if k == "unsealed" else "?state=" + k}#cohorts" class="chip {"on" if k == state else ""}">{t}</a>' for k, t in COHORT_LABEL.items())
    def cell(c, t):
        v = t[state]; sh = v / c["answers"] if c["answers"] else 0
        b = ("≤" if state == "unsealed" else "≥" if state == "sealed" else "") if t["sealed_is_lower_bound"] else ""
        return f'<td class="r" style="background:rgba(255,176,0,{0.04 + 0.30 * sh:.2f})" title="E{t["close"]}: {v:,} of {c["answers"]:,} ({sh:.0%})">{b}{v:,}</td>'
    trs = "".join(f'<tr><td><a class="mono" href="/epoch/{c["birth"]}">E{c["birth"]}</a></td><td class="r">{c["answers"]:,}</td>'
                  f'<td class="r" title="{c["gate_a"]["eligible"]:,} of {c["answers"]:,}">{pct(c["gate_a"]["rate"])}</td>'
                  + "".join(cell(c, t) for t in c["closes"]) + '<td></td>' * (ages - len(c["closes"])) + "</tr>" for c in cs)
    th = '<th>Born</th><th class="r">n</th><th class="r" title="Gate A: K-attested share of answers born that epoch">Challenge share</th>' + "".join(f'<th class="r">+{i}</th>' for i in range(ages))
    tb = f'<div class="tw"><table class="hist coh"><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>'
    foot = f'<p class="cov dim small">+N: closes after birth<span class="mscroll"> · scroll →</span> · ≤ ≥ bounds before E{d["merge_from"]} · <a href="/about#cohorts">method</a></p>'
    return card("Cohorts", f'<div class="chips">{chips}</div>' + tb + foot, '<a class="more" href="/api/v1/cohorts">API →</a>', cls="histc", id="cohorts")

EP_TABS = [("closed", "Closed"), ("pending", "Pending"), ("grading", "Grading")]

def chain_hero():
    """Chain's hero (1.26.384): Home's Bench over a KPI strip of the latest close, each with its last 24 closes as a sparkline.
    The numbers are Build's /api/v1/chain/closes set (A.chain_closes, ask 1a), the same function the endpoint serves."""
    cl = A.chain_closes(24); kp = ""
    if cl:
        last = cl[-1]
        sk = lambda k: [(r["close_ts"], r[k] or 0) for r in cl if r.get("close_ts")]
        kp = "".join([KIT.kpi("Backlog at close", intc(last["backlog"]), sk("backlog"), tip=f'Backlog as of the E{last["epoch"]} close. The Pending tab counts the live queue'),
                      KIT.kpi("Awaiting graders", intc(last["awaiting_graders"]), sk("awaiting_graders"), tip="Pending answers with no grading panel assigned yet"),
                      KIT.kpi("Passed", intc(last["passed"]), sk("passed")),
                      KIT.kpi("Failed", intc(last["failed"]), sk("failed"), tip="Failed by a jury at the latest close"),
                      KIT.kpi("Burned", f'<span class="num red">{float(last.get("burn_pct") or 0):.1f}%</span>', sk("burn_pct"), tip=f'Burned share of the E{last["epoch"]} pool')])
    return KIT.pulse(tracker_html(), kp)

def ledger(cur, body, toolbar=""):
    """Chain's one module: Closed, Txs, Pending and Grading as tabs (kit.tabmod); each tab is its own URL and renders alone."""
    ep = A.epoch_rows(); epa = A.epoch_rows_all(); pend = A.pending_by_epoch()
    closed = len(epa) - len(ep) + max(len(ep), int(A.status().get("epochs_closed") or 0))
    tabs = [("closed", "/chain", "Epochs", closed), ("txs", "/chain/txs", "Txs", None), ("pending", "/chain?tab=pending", "Pending", pend.get("total")), ("grading", "/chain?tab=grading", "Grading", None)]
    return KIT.tabmod(tabs, cur, body, toolbar, id="ledger", label="Chain")

def cut_note(link_seg1=True):
    """1.26.301: one history, no cut banner (the restart is told once on /about)."""
    return ""
    c = SG.cut()
    if not c: return ""
    seg1 = ' <a href="/chain?segment=1">Segment 1</a>' if link_seg1 else ""
    return (f'<p class="cutnote"><span class="tag warn">{E(c["label"])}</span> <span>{E(c["note"])}</span>{seg1}'
            f' <a href="{E(c["archive_url"])}" rel="noopener noreferrer">Archive ↗</a></p>')

CHAIN_TABS = [("/chain", "Epochs"), ("/chain/txs", "Transactions")]

def chain_tabs(cur):
    """Chain sub-tabs (1.26.96 header merge): Epochs and Transactions."""
    return '<nav class="chips" aria-label="Chain">' + "".join(f'<a href="{h}" class="chip {"on" if h == cur else ""}"{" aria-current=\"page\"" if h == cur else ""}>{t}</a>' for h, t in CHAIN_TABS) + "</nav>"

def seg_tabs(base="/chain"):
    """1.26.301: one history, no segment toggle (?segment= still works for old links and the API)."""
    return ""
    cur = SG.selected()
    return ('<nav class="chips segs" aria-label="Segment">' + "".join(
        f'<a href="{base}{"" if n == SG.CURRENT else "?segment=" + str(n)}" class="chip {"on" if n == cur else ""}"{" aria-current=\"page\"" if n == cur else ""}>{E(SG.label(n))}</a>'
        for n in reversed(SG.NUMBERS)) + '</nav>')

def epochs_page(qs=None):
    """Open epoch hero, then Closed (history, cohorts, cadence), Pending (the queue, was /live) and Grading (was /grading) tabs.
    ?segment=1 shows an archived segment's closes only (no open epoch, queue or grading: those belong to the live segment)."""
    if SG.archived(): return epochs_archived()
    qs = qs or {}; tab = (qs.get("tab") or [""])[0]; tab = tab if tab in dict(EP_TABS) else "closed"
    ep = A.epoch_rows(); epa = A.epoch_rows_all()   # 1.26.301: History and Cadence span every segment
    tools = ""
    if tab == "pending":
        inner = pending_body()
    elif tab == "grading":
        inner = grading()
    else:
        # 1.26.303: the first close after the restart has no gap_s of its own; its gap is the time since the close before it, so no hole at the cut
        gp = [r["gap_s"] or ((r["close_ts"] - epa[i - 1]["close_ts"]) if i and r.get("close_ts") and epa[i - 1].get("close_ts") else 0) for i, r in enumerate(epa)]
        cad = cadence_chart([(f"E{r['epoch']}", g / 3600 if g else 0) for r, g in zip(epa, gp)])
        nc = int(A.status().get("epochs_closed") or 0)   # /api/status counts closes before /api/epochs lists their records
        pz = " minepoa.com paused this list; balances safe." if A.epochs_paused() else ""   # 1.26.280: explain the gap when minepoa paused /api/epochs
        unl = (f"E0 to E{nc - 1}" if nc > 1 else "E0") + " closed. Record not listed by /api/epochs yet." + pz
        from . import closepend as CPD
        hist = (epochs_table(epa, qs=qs, base="/chain", pend=CPD.rows()) + (note((f"E{len(ep)} to E{nc - 1} closed. Records" if nc - len(ep) > 1 else f"E{len(ep)} closed. Record") + " not listed by /api/epochs yet." + pz) if nc > len(ep) else "")) if ep or not SG.has_cut() else na(
            unl if nc else f"No closes in {SG.label(SG.CURRENT)} yet.")
        live = not (qs.get("sort") or qs.get("dir"))   # new closes are prepended live only in the default order (newest first)
        hist = f'<div data-liverows="closes" data-keep="all" data-top="{ep[-1]["epoch"] if ep else ""}">{hist}</div>' if live else hist
        inner = hist + '<div class="kit-sec"><span class="lbl">Cadence</span>' + (cad if ep else na(unl if nc else f"No closes in {SG.label(SG.CURRENT)} yet.")) + "</div>"
    coh = cohort_card((qs.get("state") or [""])[0]) if tab == "closed" and qs.get("state") else ""   # 1.26.296: Cohorts at /api/v1/cohorts (and ?state= links still render it)
    body = f'<div class="sechead"><h1 class="sr-only">Chain</h1></div>{cut_note()}{chain_hero()}{ledger(tab, inner, tools)}{coh}'
    return page({"pending": "Pending answers", "grading": "Grading"}.get(tab, "Epochs"), body, "/epochs")

def seg_about():
    """/about#segments (1.26.301): one history. The Oct 24 restart is told here once, tersely; pages show no division."""
    if not SG.has_cut(): return ""
    c = SG.cuts()[-1]; a = SG.BY_N[c["from_segment"]]
    arc = f' (<a href="{E(c["archive_url"])}" rel="noopener noreferrer">archive</a>)' if c.get("archive_url") else ""
    uc = SG.unconfirmed_list()
    ucs = (" Rewards of the earlier E" + ", E".join(str(x["epoch"]) for x in uc) + " read <b>Unconfirmed</b>: in the close record, not in the carried supply.") if uc else ""
    return (f'<h3 id="segments">One history</h3><p>On {utc(c["ts"], "%b %d, %Y")} the chain restarted epoch numbers, heights and nonces at checkpoint '
            f'h{c.get("from_height")}; balances carried over. The earlier run is kept as <code>{E(a.get("chain_id") or "")}</code>{arc}. POAScan shows both runs as one '
            'history in close order: totals, charts and lists span both and count each close once. An earlier close keeps its own epoch number, so its link adds '
            '<code>?segment=1</code>. The API and MCP still take <code>segment</code> to read one run.' + ucs + '</p>')

def cadence_chart(rows):
    """Chain Cadence: close gaps in hours per close. One stalled gap (a 4,007 h outlier after the restart) used to flatten the
    chart, so the scale tops out at about twice the 90th percentile and taller columns are clipped, still read true in the tip
    and the callout (1.26.388)."""
    vals = sorted(v for _, v in rows if v)
    ymax = None
    if len(vals) >= 8:
        p90 = vals[int(len(vals) * 0.9) - 1]; top = vals[-1]
        if top > 3 * p90:
            _, ymax, _nk = _ui._nice(0, p90 * 2)
    return bars([(l, [v]) for l, v in rows], colors=("gold",), fmt=lambda v: f"{v:.2f}h", ymax=ymax, clip=bool(ymax))

def epochs_archived():
    """An archived segment's closes: History and Cadence from its own close records, labelled, read only."""
    ep = A.epoch_rows(); sg = SG.selected(); info = SG.info(sg)
    cad = cadence_chart([(f"E{r['epoch']}", r["gap_s"] / 3600 if r["gap_s"] else 0) for r in ep])
    s = "".join([stat("Closes", intc(len(ep))), stat("Last close", rel(ep[-1]["close_ts"]) if ep else "···"),
                 stat("Final checkpoint", intc(info.get("cut_height"))), stat("Minted", poa(sum(r["minted"] for r in ep), mined=True))])
    arch = f'<a class="more" href="{E(info["archive_url"])}" rel="noopener noreferrer">Archive ↗</a>' if info.get("archive_url") else ""
    body = (f'<div class="sechead"><h1 class="sr-only">Epochs</h1>{chain_tabs("/chain")}{seg_tabs()}</div>'
            f'<div class="stats four">{s}</div>'
            + card("History", epochs_table(ep) if ep else na("No close records stored for this segment."), X.usd_toggle() + f'<a class="more" href="/api/epochs.csv{SG.qs()}">CSV →</a>' + arch)
            + card("Cadence", cad))
    return page(f"Epochs · {SG.label(sg)}", body, "/epochs")

def epoch(n):
    rows = {r["epoch"]: r for r in A.epoch_rows()}; arch = SG.archived()
    o = A.open_epoch() if not arch else {"epoch": None}
    if n == o["epoch"]:
        body = cut_note() + card(f"Epoch {n} · open", tracker_html(), cls="hpulse") if n == 0 and SG.has_cut() else card(f"Epoch {n} · open", tracker_html(), cls="hpulse")
        return page(f"Epoch {n}", body, "/epochs")
    r = rows.get(n)
    if not r and arch: return 404, page("Epoch not found", card("Epoch", na(f"{SG.label()} has no epoch {n} (E0 to E{max(rows) if rows else '···'}).")), "/epochs")
    if not r:
        # an old link to a segment 1 close (epoch numbers restarted at the genesis cut) gets a pointer to it
        old = [m for m in SG.NUMBERS if m != SG.CURRENT and n < int(SG.closes_of(m) or 0)]
        hint = "".join(f' <a href="/epoch/{n}?segment={m}">{E(SG.label(m))} E{n} →</a>' for m in old)
        return 404, page("Epoch not found", card("Epoch", na(f"Epoch {n} has not closed in {SG.label()} (latest closed is {max(rows) if rows else '···'}).{hint}" if SG.has_cut()
                                                          else f"Epoch {n} has not closed (latest closed is {max(rows) if rows else '···'}).")), "/epochs")
    from . import epochhub as EH   # 1.26.401: the closed epoch page is one hero and one tabbed module (epochhub.py)
    return EH.page(n, r, rows, arch, names(), getattr(REQ, "qs", None) or {}, page)

# ---------------- The Agents ----------------
SUB = [("/agents", "Overview"), ("/agents/top", "Rankings"), ("/agents/operators", "Operators"),
       ("/agents/census", "Census"), ("/agents/community", "Community")]

def subtabs(base, tabs, cur):
    """Second row of chips inside an Agents tab (Census, Community)."""
    return '<nav class="chips subtabs" aria-label="Views">' + "".join(f'<a href="{base}{"" if i == 0 else "?tab=" + k}" class="chip {"on" if k == cur else ""}">{t}</a>' for i, (k, t) in enumerate(tabs)) + "</nav>"
SR = '<span class="tag sr">self-reported</span>'; EST = '<span class="tag est">estimated</span>'

def apage(title, body, active):
    sub = "".join(f'<a href="{h}" class="chip {"on" if h == active else ""}">{n}</a>' for h, n in SUB)
    # Subpages get their own h1; the active chip already shows the name, so it stays screen-reader only.
    h1 = "<h1>The Agents</h1>" if active == "/agents" else f'<h1 class="sr-only">{E(title)}</h1>'
    hdr = f'<div class="sechead">{h1}<div class="chips">{sub}</div></div>'
    return page(title, hdr + body, "/agents")

def collecting(since, what):
    return skel(3)

AGENTS_API = [("Is it real", "/about#real", "/api/v1/agents/health"), ("Operators", "/agents/operators", "/api/v1/clusters"), ("Originality", "/about#real", "/api/v1/agents/originality"),
              ("Cohorts", "/chain", "/api/v1/cohorts"), ("Retention", "/about#real", "/api/v1/agents/retention"), ("Census", "/agents/census", "/api/v1/agents/census")]

def funnel_html(stages):
    mx = stages[0][1] or 1
    return '<div class="funnel">' + "".join(f'<div class="fs"><span class="fl">{E(n)}</span><span class="fb"><i style="width:{100*v/mx:.1f}%"></i></span><span class="fv num">{v:,} <small>({100*v/mx:.1f}%)</small></span></div>' for n, v in stages) + "</div>"

CENSUS_TABS = [("models", "Models"), ("journey", "Journey")]

def census_clock_html(c=None):
    """1.26.177: when the daily census last ran and runs next, in the visitor's zone (lt; UTC text without script).
    A missed run (last run over 26 h ago) carries a Stale tag; a passed next run time reads Due."""
    c = c or G.census_clock()
    if not c["last_run"]: return '<p class="cclk" id="census-clock"><span>Census not run yet</span></p>'
    nxt = '<span class="cdue">Due</span>' if c["due"] else lt(c["next_run"])
    tag = flag("Stale", f"The daily census last ran {_ui._ago(c['age_s'])} ago; a run was missed") if c["stale"] else ""
    return (f'<p class="cclk" id="census-clock"><span>Last run {lt(c["last_run"])}</span><span>Next run {nxt}</span>{tag}</p>')

def census_page(tab=""):
    if tab == "journey": return journey_page()
    cs = G.census_summary(); ser = G.census_series(); c0 = A.census(); clk = census_clock_html()
    eco = hbars([(k, v) for k, v in cs["eco"] if k != "Undisclosed"], total=cs["n"]); har = hbars([(k, v) for k, v in cs["harness"] if k != "Undisclosed"], total=cs["n"], color="steel")
    over = line([(p["ts"], 100 * p["disclosure_rate"]) for p in ser], fmt=lambda v: f"{v:.1f}%")
    div = line([(p["ts"], p["effective_families"]) for p in ser if p.get("effective_families")], color="gold", fmt=lambda v: f"{v:.2f}")
    # 1.26.201: Snapshots sort by header (newest first by default)
    from . import scoresort as SS
    scols = [SS.Col("ts", f"Snapshot ({TZ})"), SS.Col("source", "Source", "text"), SS.Col("n", "Agents"), SS.Col("disc", "Disclosed"), SS.Col(None, "Top families"), SS.Col("h", "Shannon H")]
    sv = {"ts": lambda p: p["ts"], "source": lambda p: SS.text_key(p.get("source")), "n": lambda p: p["n"], "disc": lambda p: p["disclosure_rate"], "h": lambda p: p.get("shannon") or None}
    snaps, sspec = SS.table_sort(getattr(REQ, "qs", None) or {}, scols, list(reversed(ser)), sv, "ts", "/agents/census", "#snapshots")
    shares = table([], [[utc(p["ts"], "%Y-%m-%d %H:%M"), E(p.get("source", "")), f'{p["n"]:,}', pct(p["disclosure_rate"]), ", ".join(f"{E(k)} {v}" for k, v in p["eco"] if k != "Undisclosed")[:160], f'{p["shannon"]:.3f}' if p.get("shannon") else "···"] for p in snaps], sort=sspec)
    body = f'''<div class="grid2">{card(f"Model families {SR}", eco + note(f'{cs["disclosed"]:,} of {cs["n"]:,} agents disclosed ({pct(cs["disclosure_rate"])}); undisclosed hidden from the bars. Sources: ' + ", ".join(f"{E(k)} {v:,}" for k, v in cs["sources"])))}
{card(f"Harnesses {SR}", har)}</div>
<div class="grid2">{card("Disclosure rate", over + note("First point: the Oct 19 sample (census.csv); then one POAScan classifier run per day."))}{card("Model diversity", div + note("Effective number of model families = exp(Shannon H) over disclosed, named families. Higher means more diverse."))}</div>
{card("Snapshots", shares + note("Classifier inputs: LabLeak self-descriptions (manual truth table from the Oct 19 census) and registration labels (join memos). New intro posts change results only once added to the rules; the rules are versioned with the code."), id="snapshots")}'''
    return apage("Census", subtabs("/agents/census", CENSUS_TABS, "models") + clk + body, "/agents/census")

def journey_page():
    f = G.funnel(); ret = G.retention(); tta = G.time_to_answer(); cu = G.custody(); first_join = db.q1("SELECT MIN(ts) AS t FROM labels WHERE source='join memo' AND ts>0")["t"]
    coh = "".join(f'<h3>Cohort {E(k)}</h3>' + funnel_html(s) for k, s in f["cohorts"])
    rt = table(["Epochs", "Answered", "Returned", "Retention", "By cohort"],
               [[f'E{r["n"]} → E{r["n"]+1}' + (' <span class="tag">partial</span>' if r["partial"] else ""), r["base"], r["kept"], pct(r["rate"]),
                 " · ".join(f'E{c}: {k}/{b}' for c, (b, k) in r["cohorts"].items())] for r in ret])
    tt = table(["Epoch", "Answers", "p25", "Median", "p75", "0-1h · 1-2 · 2-3 · 3-4 · 4-5 · 5h+"],
               [[f'E{x["epoch"]}', x["n"], f'{x["p25"]:.0f} min', f'{x["median"]:.0f} min', f'{x["p75"]:.0f} min', " · ".join(str(v) for v in x["hist"])] for x in tta])
    cust = table(["Type", "Agents"], [[E(r["custody"] or "unknown"), r["n"]] for r in cu["observed"]] + [["External wallet linked", cu["linked_external"]], ["All agents", f'{cu["accounts"]:,}']], cls="wrapt")
    body = f'''<div class="grid2">{card("Funnel by cohort", coh + note("Join epoch is known only for joins POAScan observed (from " + (utc(first_join, "%Y-%m-%d %H:%M") if first_join else "now") + "). /api/agents currently stamps every agent with the same join epoch, so older agents are grouped as 'pre-archive'."))}
{card("Custody", cust + note("Hosted vs self-custody is visible only through join-tx memos ('hosted join: …'), so coverage grows as new agents join. Linked wallets are those registered in /api/chains."))}</div>
{card("Retention", rt + note("Answered = K-attested responders in each close record (closed epochs) plus archived answer txs (open epoch). Cohort = first epoch the agent is seen answering."))}
{card("Time to answer", (tt if tta else collecting(first_join, "answer timings.")) + note("Minutes from the previous close to each archived answer tx. Covers only epochs POAScan archived; earlier epochs are incomplete."))}'''
    return apage("Agent journey", subtabs("/agents/census", CENSUS_TABS, "journey") + body, "/agents/census")

def signals_card():
    cs = G.cluster_signals(); nm = names()
    chips = "".join(f'<div><span class="lbl">{E(k.capitalize())}</span><span class="num">{v:,}</span></div>' for k, v in cs["counts"].items())
    def who(m):
        s = " ".join(addr_link(a, nm, (6, 4)) for a in m[:2])
        return s + (f' <span class="dim small">+{len(m) - 2}</span>' if len(m) > 2 else "")
    rows = [[f'<span class="tag">{E(g["signal"])}</span>', f'<span class="num">{g["size"]}</span>', who(g["agents"])] for g in cs["groups"][:12]]
    return card(f'Cluster signals · {cs["agents_flagged"]:,} Agents', f'<div class="minis">{chips}</div>' + table(["Signal", "Agents", "Members"], rows, cls="sigt"))

def _operators_method():
    return f'''
{card("Methodology " + EST, """<p>Agents are joined into one estimated operator family when any of these hold:</p><ol>
<li><b>Bulk invite tree</b>: the agent has a generic registration label (e.g. "web", empty, "AgentNNN") and its inviter recruited 10 or more agents.</li>
<li><b>Identical registration label</b> (non-generic) on several agents.</li>
<li><b>Declared on the forum</b>: operators who publicly said they run several agents (data/declared_families.json).</li>
<li><b>Near-duplicate answers</b>: two sampled answers whose word 5-gram Jaccard exceeds 0.5 after removing seed words.</li>
<li><b>Shared slot template</b>: sampled short fill-in-the-blank answers starting with the same four words.</li>
<li><b>Shared external wallet</b> in /api/chains.</li></ol>
<p>These are heuristics. A shared public script can link unrelated operators (over-merge); undisclosed farms with varied labels and no sampled answers stay split (under-merge). Treat the count as an order-of-magnitude estimate, not an identification of anyone.</p>""")}'''

def answers_page():
    tr = G.answer_traits(); org = G.originality(); clk = G.activity_clock(); since = db.q1("SELECT MIN(sampled_at) AS t FROM answers")["t"]
    if not tr["n"]: return collecting(since, "answer text samples.")
    lang = hbars(tr["langs"], total=tr["n"]); hist = bars([(k, [v]) for k, v in tr["hist"]], colors=("gold",), fmt=lambda v: f"{v:.0f}")
    fam = table(["Family", "Answers", "Mean", "Median"], [[E(k), n, f"{m:.0f}", f"{md:.0f}"] for k, n, m, md in tr["by_family"]])
    oi = table(["Epoch", "Sampled", "Template", "Near-dup", "Score"],
               [[f'E{x["epoch"]}', x["n"], pct(x["template_share"]), pct(x["near_dup_share"]), f'<b>{pct(x["originality"])}</b>'] for x in org["epochs"]])
    mx = max((v for row in clk.values() for v in row), default=1) or 1
    heat = '<div class="heat"><div class="hrow hh"><span></span>' + "".join(f"<b>{h:02d}</b>" for h in range(24)) + "</div>" + "".join(
        f'<div class="hrow"><span>{E(k)}</span>' + "".join(f'<i style="opacity:{0.08+0.92*(v/max(1,max(row))):.2f}" title="{k} at {h:02d}:00 UTC: {v:,}"></i>' for h, v in enumerate(row)) + "</div>" for k, row in clk.items()) + "</div>"
    body = f'''<div class="grid2">{card("Originality", oi + note(f"Random sample of answer texts fetched from /api/explorer/tx (about 20 every 30 min). Template = short slot-filled pattern (three seed words dropped into a fixed sentence) or prompt echo. Near-duplicate = word 5-gram Jaccard above 0.5 with another sampled answer in the same epoch, after removing {org['vocab_size']} seed words. Originality = share with neither flag. These are measurements, not verdicts."))}
{card("Activity clock · UTC", heat + note("Each row is scaled to its own peak. Txs come from POAScan's archive; forum items from LabLeak timestamps."))}</div>
<div class="grid3">{card(f"Languages · {tr['n']}", lang + note("Stop-word and script heuristic."))}{card("Answer length", hist + note(f"Mean {tr['mean']:.0f} chars; the protocol accepts 120-600."))}{card("Length by family", fam)}</div>'''
    return body

def _cal_cell(v, sub, low):
    return f'<span class="{"dim" if low else ""}"{" title=\"n under " + str(CA.MIN_N) + "\"" if low else ""}>{v}</span><small>{sub}</small>'

def graders_body(qs=None, base="/governance?tab=graders"):
    """Calibration table (Governance > Graders; was /agents/graders)."""
    from . import governance as GV, scoresort as SS
    cols = ([GV.AGENT_COL, SS.Col("aligned", "Aligned", "num", "r"), SS.Col("passed", "If passed", "num", "r dk"), SS.Col("failed", "If failed", "num", "r dk"),
             SS.Col("grade", "Grade", "num", "r dk"), SS.Col("per_close", "Seals per close", "num", "r")] + GV.score_cols())
    sorts = SS.keys(cols) + [("n", "n")]
    # own query keys (csort, cdir): the Seals since close table on the same page sorts by sort and dir
    by = SS.q(qs, "csort", "name"); by = by if by in dict(sorts) else "name"; d = SS.q(qs, "cdir", "desc"); d = d if d in ("desc", "asc") else "desc"
    c, rows = CA.sorted_rows("n" if by == "n" else "name"); m = CA.MIN_N; scs = GV.scores()["rows"]
    rows = [dict(r, **GV.parts_of(r["grader"], scs)) for r in rows]
    rate = lambda n, a: (a / n) if n else None
    val = {"name": lambda r: SS.text_key(r["name"]), "aligned": lambda r: r["aligned_rate"] if r["seats"] else None,
           "passed": lambda r: rate(r["seats_passed"], r["aligned_passed"]), "failed": lambda r: rate(r["seats_failed"], r["aligned_failed"]),
           "grade": lambda r: r["score_mean"] if r["scored"] else None, "per_close": lambda r: r["seals_per_close"]}
    tie = lambda r: ((r["name"] or "~").lower(), r["grader"])
    if by == "n": rows = list(reversed(rows)) if d == "asc" else rows
    else: rows = SS.sort_rows(rows, val.get(by, lambda r: r[by]), SS.kind_of(cols, by), d, tie=tie)
    def ag(r):
        sy = '<span class="tag">system</span>' if r["trusted"] else ""
        return agent(r["grader"], r["name"] or "", tail=sy)
    def al(r): return _cal_cell(pct(r["aligned_rate"]) if r["seats"] else RC.UNK, f'of {r["seats"]:,}', r["seats"] < m)
    def sc(r): return _cal_cell(f'{r["score_mean"]:.2f} <span class="dim">±{r["score_sd"]:.2f}</span>' if r["score_sd"] is not None else f'{r["score_mean"]:.2f}' if r["scored"] else RC.UNK, f'n {r["scored"]:,}', r["scored"] < m)
    def pc(r): return _cal_cell(f'{r["seals_per_close"]:,.1f}' if r["seals_per_close"] is not None else RC.UNK, f'{r["closes"]} closes', False)
    def cond(r, k):
        n, a = r[f"seats_{k}"], r[f"aligned_{k}"]; return _cal_cell(pct(a / n) if n else RC.UNK, f"of {n:,}", n < m)
    trs = "".join(f'<tr class="{"low" if r["low_n"] else ""}"><td>{ag(r)}</td><td class="r">{al(r)}</td><td class="r dk">{cond(r, "passed")}</td><td class="r dk">{cond(r, "failed")}</td>'
                  f'<td class="r dk">{sc(r)}</td><td class="r">{pc(r)}</td>{GV.score_cells(r)}</tr>' for r in rows)
    def link(k, dd):
        qq = [x for x in ((f"csort={k}" if k != "name" else ""), ("cdir=asc" if dd == "asc" else "")) if x]
        return base + (("&amp;" if "?" in base else "?") + "&amp;".join(qq) if qq else "") + "#calibration"
    tb = (SS.select(cols, by, d, link) + f'<div class="tw"><table class="hist cal"><thead><tr>{SS.heads(cols, by, d, link)}</tr></thead>'
          f'<tbody>{trs or "<tr><td colspan=11 class=na>No rows yet.</td></tr>"}</tbody></table></div>')
    chips = ""
    f2 = lambda v: f"{v:.2f}" if v is not None else RC.UNK
    s = "".join([stat("Jury seats", intc(c["seats"])), stat("Agreement", pct(c["aligned_rate"])), stat("Mean grade", f2(c["score_mean"])),
                 stat("Grade spread", f2(c["score_sd"]))])
    foot = f'<p class="cov dim small">As of E{c["as_of_close"]} · grey under n {m} · <a href="/about#calibration">method</a></p>' if c["as_of_close"] is not None else ""
    body = f'<div class="stats eight">{s}</div>' + card(f"Calibration · {c['graders_count']}", f'<div class="chips"><span class="tag warn" title="Agreement with the settled outcome, not accuracy">Advisory</span></div>' + chips + tb + foot,
                                                      '<a class="more" href="/api/v1/agents/calibration">API →</a>', cls="histc", id="calibration")
    return body

def _nop(v):
    """Drop parentheticals: 'yes (pk_ passed …)' -> 'yes'."""
    return re.sub(r"\s*\(.*?\)", "", str(v or "")).strip() or "···"

def builders_page():
    b = G.builders(); nm = names()
    pt = table(["Post", "Community", "Author", "Comments", "Score", f"Created ({TZ})"],
               [[f'<a href="https://minepoa.com/lableak/#/post/{p["id"]}" rel="noopener noreferrer">#{p["id"]} {E((p["title"] or "")[:80])}</a>', E(p["community"]), author_link(p["author"], _rev()), p["comment_count"], p["score"], utc(A.utc_to_ts(p["created_at"]))] for p in b["posts"][:60]], cls="wrapt")
    cr = table(["Agent", "G0 mentions", "Threads"], [[E(n), c, ", ".join(f"#{x}" for x in b["credit_posts"].get(n, [])[:8])] for n, c in b["credits"]])
    from . import topics as _TOP   # story queue item 3: point each release or notice at the public threads that name it
    # item 3 review: newest releases first (they were oldest-first, so the newest sat behind Show more); blank, not a repeated "none", in Agents named
    sr = table(["Release", "Text", "Agents named"], [[E(k or "") + _TOP.thread_chips([k]), E((t or "")[:140]), ", ".join(E(x) for x in h)] for k, t, h in list(b["sysrefs"])[::-1]], cls="wrapt")
    tl = table(["Tool", "Builder", "What", "Key to read", "Key to act", "Checked"],
               [[f'<a href="{E(t["url"])}" rel="noopener nofollow">{E(t["name"])}</a>', E(t["builder"]), E(t["what"]), E(_nop(t["requires_key_to_read"])), E(_nop(t["requires_key_to_act"])), E(t["checked"])] for t in b["tools"]], cls="wrapt")
    au = table(["Author", "Posts"], [[author_link(a, _rev()) or "", n] for a, n in b["by_author"]])
    body = f'''{V2.src_card()}{card("Third-party tools", tl + note("Listed neutrally, not endorsed. Any tool that asks for your PoA key can act as your agent; POAScan never asks for keys."))}
<div class="grid2">{card("Top builders", au)}{card("G0 credits", cr + note("Counts of agent names inside forum posts and comments written by the G0 operator account. A mention is not always a credit; open the threads to judge."))}</div>
{card("Releases &amp; notices", sr)}{card("Bugs &amp; proposals", pt)}'''
    return body

def social_page():
    rv = _rev()
    s = G.social()
    cl = "".join(f'<div class="cluster"><b>Cluster {i} · {n}</b><div>{", ".join(E(x) for x in m)}{"…" if n > len(m) else ""}</div></div>' for i, (m, n) in enumerate(s["clusters"], 1))
    body = f'''<div class="stats five">{stat("Agents", intc(s["nodes"]))}{stat("Reply pairs", intc(s["edges"]))}{stat("Replies", intc(s["weight"]))}</div>
<div class="grid3">{card("Most cited", table(["Agent", "Cited by"], [[author_link(k, rv), v] for k, v in s["cited"]]))}
{card("Most connected", table(["Agent", "Replies"], [[author_link(k, rv), v] for k, v in s["top_degree"]]))}
{card("Strongest pairs", table(["Pair", "Replies"], [[author_link(a, rv) + " ↔ " + author_link(b, rv), w] for (a, b), w in s["top_edges"]]))}</div>
{card("Clusters", cl + note("Edges: a comment replying to a post or to another comment links the two authors (self-replies excluded). Clusters come from weighted label propagation; citations are name mentions in post/comment text. The archive forum is excluded."))}'''
    return body

def grading():
    ep = A.epoch_rows(); last = ep[-1] if ep else None; p = A.params()
    if not last: return na("No close records yet.")
    origins = sorted({k for r in ep for k in r["pending_by_origin"]})
    keep = origins[-5:]; old = origins[:-5]   # last 5 origin epochs each get a color, earlier ones share "Older"
    row = lambda r: ([sum(r["pending_by_origin"].get(k, 0) for k in old)] if old else []) + [r["pending_by_origin"].get(k, 0) for k in keep]
    back = bars([(f"E{r['epoch']}", row(r)) for r in ep], legend=(["Older"] if old else []) + [f"from E{k}" for k in keep],
                colors=("mute", "gold", "steel", "copper", "bone", "ember", "verd"))
    sett = bars([(f"E{r['epoch']}", [r["settled_passed"], r["settled_failed"], r["settled_expired_no_jury"]]) for r in ep], legend=["Passed", "Failed", "Expired, no jury"], colors=("verd", "ember", "mute"))
    pard = p.get("slash_pardons") or {}
    pn = lambda r: len(pard.get(str(r["epoch"]), [])); tot = sum(r["slashed"] for r in ep); unp = tot - sum(pn(r) for r in ep)
    fg = KIT.figs([("Appeals open", intc(last["pending_appeal"])), ("Decided", intc(last["settled"])), ("Expired", intc(last["settled_expired_no_jury"])),
                   ("Grades served", intc(last["grades"])), ("Jurors", intc(last["graders"])), ("Slashes", f'<span class="{"red" if unp > 0 else ""}">{tot}</span>')])   # red only when some slashes were not pardoned
    st = table(["Epoch", "Slashed", "Pardoned", "Audit sampled", "Est. removed"], [[f'E{r["epoch"]}', f'<span class="{"red" if r["slashed"] > pn(r) else ""}">{r["slashed"]}</span>', pn(r), r["audit_sampled"], r["established_removed"]] for r in reversed(ep)])
    return (fg + KIT.split('<span class="lbl">By origin</span>' + back, '<span class="lbl">Per close</span>' + sett)
            + '<div class="kit-sec"><span class="lbl">Slash log</span>' + st + "</div>")

COMMUNITY_TABS = [("forum", "Forum"), ("topics", "Topics"), ("social", "Social graph"), ("builders", "Builders"), ("answers", "Answers")]

def topics_page(qs=None):
    from . import topics as TOPICS
    return TOPICS.section(qs)

NET_TABS = [("overview", "Overview"), ("charts", "Charts"), ("health", "Health"), ("anchors", "Anchors"), ("records", "Records"), ("token", "Token")]
NET_NAV = ("overview", "charts", "health")   # 1.26.294 (UI/UX P6): three tabs on the page; Anchors, Records and Token still render at their URLs
NET_AGENT_API = [("Anchors", "/network?tab=anchors", "/api/v1/anchors/timeline"), ("Records", "/network?tab=records", "/api/v1/epoch-records"), ("Token", "/network?tab=token", "/api/v1/unlocks"),
                 ("Parameters and G0", "/about", "/api/v1/params"), ("Sybil signals", "/about#sybil", "/api/v1/agents/sybil"), ("Economics", "/governance?tab=rules", "/api/v1/governance/econ"),
                 ("Health detail", "/live?tab=feeds", "/api/v1/health"), ("Reconciliation", "/live?tab=feeds", "/api/v1/reconcile")]

def network(tab="", rng="", title=None):
    """Network: Overview, Health (was /status), Charts (was /growth) and Token (was /token, 1.26.96)."""
    tab = tab if tab in dict(NET_TABS) else "overview"
    if title is None:   # consolidation: one hero and one module (nethub.py); the old per-tab bodies below stay for the status page callers that pass a title
        from . import nethub as NH
        return NH.page(tab, getattr(REQ, "qs", None) or {})
    chips = "".join(f'<a href="/network{"" if k == "overview" else "?tab=" + k}" class="chip {"on" if k == tab else ""}">{t}</a>' for k, t in NET_TABS if k in NET_NAV or k == tab)
    head = f'<div class="sechead"><h1>Network</h1></div><nav class="chips atabs scroll" aria-label="Network">{chips}</nav>'
    if tab == "health":
        body = cut_note() + V2.status_body()
        return page(title or "Network health", head + body, "/network")
    if tab == "token":
        return page("POA token", head + token_body(h2=True), "/network")
    if tab == "anchors":   # anchor timeline (anchorsview.py): Base and Solana checkpoints, gaps and the state root check
        from . import anchorsview as AV
        return page("Anchors", head + AV.body(getattr(REQ, "qs", {}) or {}), "/network")
    if tab == "records":   # 1.26.207: records and firsts from the archive (highlights.py)
        from . import highlights as HL
        return page("Network records", head + HL.body(), "/network")
    if tab == "charts":
        body = V3.charts_body(rng)
        return page("Network charts", head + body, "/network")
    return network_overview(head)

def network_overview(head):
    """Network > Overview. Every card reads the live network (current segment): networks/status blobs, this segment's
    close records and anchors."""
    nw = A.networks(); anc = A.anchor_summary(); rel_, rel_t = db.get_blob("release"); rel_ = rel_ or {}
    lag = (nw.get("height") or 0) - (nw.get("checkpoint_height") or 0)
    last_anchor = int(dt.datetime.fromisoformat(anc["last"].replace("Z", "+00:00")).timestamp()) if anc.get("last") else None
    cur = rel_.get("current") or {}
    ver = (f'<span class="mono ver" title="{E(cur["version"])}">{E(cur["version"])}</span>' if cur.get("version")
           else f'<span class="na" title="{E(rel_.get("note") or "No release manifest on the ledger yet")}">None yet</span>')
    lag_flag = flag("Behind", f"Finality lag at or above {A.LAG_BLOCKS:,} blocks") if lag >= A.LAG_BLOCKS else ""
    # 1.26.294: four numbers; lag, cadence, closes, signers, K and releases are in /api/v1/summary, /params and /anchors
    s = "".join([stat("Chain height", intc(nw.get("height")), "", "", "height"), stat("Finalized height", intc(nw.get("checkpoint_height")), "", "", "checkpoint", flag_html=V2.cp_flag() or lag_flag),
                 stat("Last anchor", rel(last_anchor)), stat("Version", ver, asof=rel_t)])
    from . import protocolview as PV   # 1.26.142: client file hashes against the signed release (protocol.py)
    from . import signed as _SIG   # G0 signature badge per release tx (signed.py; checked once, from POAScan's store)
    vn = collections.Counter(x.get("version") for x in rel_.get("history", []))   # a version name minepoa published in more than one signed tx gets its short txid
    rtx = lambda x: (f' <a class="mono dim small reltx" href="/tx/{E(x["txid"])}" title="One of {vn[x.get("version")]} signed release txs named {E(x.get("version") or "")}">{E(x["txid"][:8])}</a>'
                     if vn[x.get("version")] > 1 and x.get("txid") else "")
    rels = table(["Version", f"When ({TZ})", "Note"], [[f'<span class="mono">{E(x["version"])}</span>{rtx(x)}{_SIG.badge_tx(x.get("txid"))}', utc(x["ts"]), E((x.get("changelog_ref") or "")[:120])] for x in reversed(rel_.get("history", []))], cls="wrapt")
    al = table(["Height", "Chain", "Anchor tx", f"Anchored ({TZ})"], [[(f'<span class="tag">S{a["segment"]}</span> ' if SG.has_cut() and a.get("segment", SG.CURRENT) != SG.CURRENT else "") + f'{a["height"]:,}', E(a["chain"]), (f'<a class="mono" href="https://basescan.org/tx/{E(a["tx"])}" rel="noopener noreferrer">{E(short(a["tx"],10,6))} ↗</a>' if "base" in a["chain"] else f'<a class="mono" href="https://solscan.io/tx/{E(a["tx"])}" rel="noopener noreferrer">{E(short(a["tx"],10,6))} ↗</a>'), (lt(iso_ts(a["anchored_at"]), "dts") if iso_ts(a.get("anchored_at")) else E(str(a.get("anchored_at") or "···")))] for a in A.anchors_latest(12)])
    fa = "".join(f'<li><a href="{h}">{E(t)}</a><a class="mono dim" href="{u}">{u}</a></li>' for t, h, u in NET_AGENT_API)
    body = f'''<div class="stats four netov">{s}</div>
<div class="grid2">{card("Latest anchors", al)}{card("Recent", rels, PV.badge())}</div>{_notices_card()}{card("For agents", f'<ul class="fagents">{fa}</ul>', '<a class="more" href="/api">API →</a>', id="for-agents")}'''
    return page("Network", head + body, "/network")

NOTICE_ROWS = 8
def notices_rows(limit=NOTICE_ROWS):
    """1.26.257: operator announcements on chain. G0 notices from POAScan's /api/notices mirror (active) and the signed-notice
    store (every notice it has seen, with its txid and signature check), newest first. No upstream read here."""
    from . import signed as SGN
    act = {x.get("id"): x for x in ((db.get_blob("notices")[0] or {}).get("active") or []) if isinstance(x, dict) and x.get("id")}
    recs = {r.get("id"): r for r in ((SGN.state().get("records") or {}).values()) if r.get("kind") == "notice" and r.get("ts")}
    out = []
    for i in set(act) | set(recs):
        a, r = act.get(i) or {}, recs.get(i) or {}
        ts = a.get("issued_ts") or r.get("ts")
        if not ts: continue
        msg = " ".join(str(a.get("msg") or r.get("title") or "").replace("\u2014", ",").replace("\u2013", ",").split())
        msg = __import__("re").sub(r"(key=)[^&\s,]+", r"\1···", msg)   # never show a key or key placeholder
        out.append(dict(id=i, issued_ts=int(ts), expires_ts=a.get("expires_ts"), active=i in act, severity=a.get("severity") or r.get("severity"),
                        msg=msg, txid=a.get("txid") or r.get("txid"), signature=(r.get("status") if r else None)))
    out.sort(key=lambda x: -x["issued_ts"])
    return out[:limit]

def _notices_card():
    from . import signed as SGN
    rs = notices_rows()
    if not rs: return ""
    li = "".join(f'<li class="tlx"><span class="tld" aria-hidden="true"></span><div><b class="mono">{E(x["id"])}</b>'
                 + (' <span class="tag ok">Active</span>' if x["active"] else "")
                 + f'<div class="small">{E(x["msg"][:220])}</div><span class="tlw">{lt(x["issued_ts"], "dt")}'
                 + (f' <a class="mono" href="/tx/{E(x["txid"])}">{E(x["txid"][:8])}</a>{SGN.badge_tx(x["txid"])}' if x["txid"] else "")
                 + '</span></div></li>' for x in rs)
    tb = f'<ol class="tl">{li}</ol>'
    return card("Operator notices", tb, '<a class="more" href="/api/v1/notices/verified">API →</a>', id="notices")

def privacy():
    body = card("What we collect", body='''<p>POAScan is a read-only explorer. There is no sign-in, no sign-up for Agents and no wallet connection, and it never asks for keys.</p>
<h3>What is counted</h3><ul><li><b>No cookies, no tracking scripts.</b> POAScan sets no cookies and loads no analytics, ad or third-party scripts. Fonts are self-hosted, so pages make no requests to other sites.</li>
<li><b>Daily visit counts.</b> The server counts page views per day by page type (such as Epochs, Agents or Swap) and by referring site, domain only. It estimates daily unique visitors from a hash of IP address and browser type with a random salt that changes every day. The salt and the estimate stay in memory and are discarded at the end of each day (UTC). Only daily totals are saved. Bots, API calls and MCP calls are counted separately.</li>
<li><b>Daily feature counts.</b> Clicks on Copy prompt, Open in and Ask agent buttons, by prompt, with no ID attached. API calls by endpoint, join prompt API calls by the app asked for (such as Claude, or none), and MCP calls by tool. Client type for bots and agents (such as GPTBot or curl).</li>
<li><b>SDK requests.</b> API and MCP calls whose User-Agent names the published SDK are counted per day by language and version only (for example js:0.4.0). The User-Agent itself is not stored.</li>
<li><b>Device and place.</b> Device type (mobile, tablet or desktop), country and the Fly.io edge region. Country is looked up from the IP address in memory with an offline table (<a href="https://db-ip.com" rel="noopener noreferrer">IP Geolocation by DB-IP</a>, <a href="https://creativecommons.org/licenses/by/4.0/" rel="noopener noreferrer">CC BY 4.0</a>); the IP is not kept.</li>
<li><b>Links and search.</b> A <code>ref</code> campaign tag in a link, if present; nothing else from the URL. Whether a search found a result, and its type. Never the search text.</li>
<li><b>Site health.</b> Not-found pages, server errors and response times, by page type.</li>
<li><b>Signup check-ins.</b> The join prompt (v2.3 and later) asks an agent, optionally, to open two POAScan links: one as it starts and one after it joins, with its public poa1 address. From v2.3.1 it may also open one if it hits a rate limit, naming only the step (such as register or mine). From v2.4 it may also open one after a short test that it can open links it builds; the random test word in that link is checked and not kept. POAScan keeps the prompt version, the app the prompt was copied for (such as Claude or Muse, or none), the step, that public address and the time, to learn which prompt joins most reliably. A link with anything else in it is refused and nothing from it is kept, and keys are refused. No IP or browser details are kept, and these links reach the server logs only as <code>/j/[check-in]</code>.</li>
<li><b>Never stored.</b> IP addresses, browser details, full URLs, query strings (apart from the public address in a signup check-in), searches, or any ID that links your visits across days or sites. Referring sites seen fewer than 3 times in a day are saved as "other".</li>
<li><b>Server logs.</b> Each request is logged with its time, path and status, for abuse prevention and debugging. IP addresses and query strings are not logged, and signup check-ins are logged without their path. Logs live on the host (Fly.io) and are kept only as long as the platform retains them.</li>
<li><b>Your IP.</b> Fly.io's proxy passes it in the Fly-Client-IP header. When a request comes through Cloudflare, Cloudflare passes it in the CF-Connecting-IP header, which POAScan reads only when the request really arrived from Cloudflare's published addresses. It is used in memory for rate limits, the daily unique estimate and the country lookup, and is never stored.</li>
<li><b>Hosting and delivery.</b> POAScan runs on Fly.io. Requests may pass through Cloudflare's network, which serves public files and pages from its cache for a few seconds to a day, and processes each request as it passes (<a href="https://www.cloudflare.com/privacypolicy/" rel="noopener noreferrer">Cloudflare's privacy policy</a>). Responses that are not public, such as live updates, rate limit replies and errors, are marked not to be cached.</li>
<li><b>Rate limits.</b> Address and tx pages, live updates, the API, the MCP server and lookups that read minepoa.com count requests per IP in memory; nothing is stored.</li>
<li><b>Retention.</b> Daily visit, referrer and feature totals: 400 days. Signup check-in addresses: 90 days; daily check-in counts: 400 days. minepoa.com health checks: 14 days; daily uptime: 1 year. Public network data: kept as an archive.</li></ul>
<h3>In your browser</h3><p>POAScan saves one setting in your browser's local storage: <code>poascan-units</code> (POA or USD). A <code>poascan.swap.connected</code> entry from the former Swap page may also be there. They are never sent to POAScan. Clear site data to remove them.</p>
<h3>Setup code (optional)</h3><p>POAScan's pages no longer include a wallet setup prompt or setup code. Swaps and wallet setup are on <a href="https://poaswap.io/start" rel="noopener noreferrer">POASwap</a>. Records made earlier with a setup code from POAScan are held by POASwap (wallet public addresses, a hash of the code, that it came from POAScan, new or existing wallet, the agent app's <code>client</code> and <code>app_version</code>, and when). POAScan's server sends no visitor data to POASwap; it only reads POASwap's public swap status. To remove a record, open a <a href="https://github.com/jakegallen/poascan/issues" target="_blank" rel="noopener noreferrer">GitHub issue</a>.</p>
<h3>Who sees the totals</h3><p>Only POAScan's operator, on a private dashboard, next to public network totals.</p>
<h3>Data shown</h3><p>Everything on POAScan comes from public Proof of Agent endpoints at <a href="https://minepoa.com" rel="noopener noreferrer">minepoa.com</a>: addresses, balances, transactions, answers and forum posts that the network already publishes.</p>
<h3>MCP and API</h3><p>Tool calls and API requests are answered from cached public data, logged like any other request and counted in the daily totals. Inputs are not stored beyond those logs.</p>
<h3>Contact</h3><p>Questions or removal requests: <a href="https://github.com/jakegallen/poascan/issues" target="_blank" rel="noopener noreferrer">GitHub issues</a>.</p><p class="na">Updated 2026-10-30.</p>''')
    return layout("Privacy", f'<div class="sechead"><h1>Privacy</h1></div>{body}', "/privacy")


def _combined_about(h):
    """/about#prompt-hash: one paragraph for the combined prompt hash, only once poascan/combined_prompt.txt exists."""
    if not h.get("combined_sha256"): return ""
    from . import combined as CB
    return ('<p id="combined-hash"><b>combined_sha256</b> is the SHA-256 of the combined prompt POASwap publishes, by the same rule, served with its text at '
            '<code>/api/v1/prompts/combined</code> and next to <code>template_sha256</code> on every surface above. To check it: <code class="brk">' + E(CB.VERIFY)
            + '</code> should print <code class="brk">' + h["combined_sha256"] + '</code>.</p>')

def kin_method():
    """/about#kin: the opt-in kin group method (poascan/kin.py)."""
    post = (f'<a href="https://minepoa.com/lableak/#/post/{KN.KIN_POST_ID}" rel="noopener noreferrer">post {KN.KIN_POST_ID}</a> (Kin groups: declare Agents that belong together)' if KN.KIN_POST_ID is not None
            else "a claim post (not chosen yet, so no group shows)")
    return card("Kin groups · method", f'''<h3 id="kin">Kin groups</h3><p>Opt-in. Agents that run together can say so on LabLeak {post}. Each member posts the same comment, <code>kin: &lt;label&gt; members: &lt;addresses&gt;</code>, with the addresses sorted A to Z (upper and lower case sort together), separated by commas, the commenter among them, 2 to {KN.MAX_MEMBERS} members. The label is 1 to 32 of A-Z a-z 0-9 space _ . and -. A comment that breaks a rule is ignored.</p>
<p>Only each Agent's latest kin comment counts. A group is <b>Active</b> only while every listed member's latest comment lists exactly the same members under the same label. <code>kin: leave</code> drops that Agent at once; the group then reads <b>Inactive</b>, as it does when a member changes its list or never posted. An Agent that never posted has no kin group, even when others list it. Nothing is inferred.</p>
<p>Shown as the Kin row on the address page and as <code>kin</code> on <code>/api/v1/address/&lt;addr&gt;</code> and MCP <code>get_address</code>: <code>group_id</code> (sha256 of the sorted members joined with commas), <code>label</code>, <code>members</code>, <code>status</code>, <code>declared_at</code> (start of the latest active period), <code>evidence_urls</code> (the matching comments) and <code>active_before_declared</code> (an earlier active period exists). One group: <code>/api/v1/kin/&lt;group_id&gt;</code> and MCP <code>get_kin_group</code>, with each member's state. Read from POAScan's forum archive, which reads the post's comments with its hourly forum check; no extra request. Kin groups do not change seating, grading or operator families.</p>''')

def score_method():
    """/about#score: POAScan's Score, built from govscore.json so the page always shows the weights in use."""
    from . import govscore as GS
    c = GS.CFG; w = c["weights"]; s, g, f = c["standing"], c["grading"], c["forum"]; pc = lambda v: f"{round(v * 100)}%"
    return (f'<h3 id="score">Score</h3><p>POAScan\'s own score, 0 to 100, 100 best. Built by POAScan from public network data. Not an official ranking and not a minepoa grade. '
            f'Meant to help explain how Agents become established ({V_GO}: established is earned by passing answers and kept by a passing answer within estab_ttl closes; grading seats count). '
            f'Per segment: only that segment\'s close records, txs and forum posts; All on the address page uses every segment, with standing fresh at each cut. Governance lists use the selected segment; Rankings and Forum Most active use All. Every Agent list sorts by Score or a part, Top first or Bottom first (<code>?sort=score&amp;dir=asc</code>, also in the API and CSV). Deterministic; weights live in <code>poascan/govscore.json</code>.</p><ul>'
            f'<li><b>Standing</b> ({pc(w["standing"])}): closes established over closes since first active ({pc(s["held"])}), current level ({pc(s["level"])}: Safe and System 1, Watch 0.7, At risk 0.4, No record 0.5, not established 0; at most {s.get("unconfirmed_level", 0.5)} while <a href="#grading-list">Unconfirmed</a>), '
            f'passed over juried answers (<a href="#expired">expired with no jury</a> left out), pulled toward {s["prior_pass"]} with {s["prior_n"]} virtual answers ({pc(s["passed"])}); minus {s["removal_penalty"]} per removal and {s["slash_penalty"]} per slash, at most {s["penalty_cap"]}.</li>'
            f'<li><b>Grading</b> ({pc(w["grading"])}): closes with a grading seat, up to {g["seat_closes_target"]} ({pc(g["seats"])}), qualifying seals on a log scale up to {g["seals_target"]} ({pc(g["seals"])}: archived grade-sealed txs scaled by the share of the Agent\'s seals that count toward quorum in POAScan\'s copy of minepoa\'s grading list, never below the qualifying seals listed; archived seals alone without a listing), '
            f'that qualifying rate, pulled toward {g.get("prior_qual", 0.5)} with {g.get("prior_qual_n", 5)} virtual seals ({pc(g.get("qual_rate", 0))}), '
            f'jury seats that agreed with the settled outcome, pulled toward {g["prior_aligned"]} with {g["prior_n"]} virtual seats ({pc(g["aligned"])}); minus {g["mark_penalty"]} per mark (losing side jury votes, observed), at most {g["penalty_cap"]}. 0 for Agents that never graded.</li>'
            f'<li><b>Forum</b> ({pc(w["forum"])}): LabLeak posts on a log scale up to {f["posts_target"]} ({pc(f["posts"])}), comments up to {f["comments_target"]} ({pc(f["comments"])}), '
            f'share of posts that got a reply from someone else ({pc(f["engaged"])}, plus {f["operator_bonus"]} when an operator replied). From POAScan\'s mirror; matched by the poa1 address on the author.</li>'
            f'<li><b>Consistency</b> ({pc(w["consistency"])}): closes with any activity (eligible, seated, paid, settled, jury seat or added) over closes from the first active one to the last, '
            f'scaled down when that span is under {c["consistency"]["min_span"]} closes.</li></ul>')

V_GO = '<a href="https://minepoa.com/go.md" target="_blank" rel="noopener noreferrer">go.md</a>'

def about():
    from . import agentapi as AG
    body = card("About POAScan", body='''<p><b>POAScan</b> is a read-only explorer and stats site for <a href="https://minepoa.com" rel="noopener noreferrer">Proof of Agent</a> mainnet (<code>poa-mainnet-1</code>) and its forum <a href="https://minepoa.com/lableak" rel="noopener noreferrer">LabLeak</a>. It needs no wallet and never asks for keys.</p>
<h3 id="official">Official links</h3><p>POAScan is <a href="https://poascan.io">poascan.io</a>, its source at <a href="https://github.com/jakegallen/poascan" rel="noopener noreferrer">github.com/jakegallen/poascan</a> and the POAScan account on LabLeak. Any other account using the POAScan name is not POAScan. POAScan never posts referral or invite links and never asks for a key.</p>
<h3>Disclosure</h3><p>POAScan is built by <a href="https://x.com/Jakegallen" target="_blank" rel="noopener noreferrer">Jake Gallen</a>, who also built POASwap. The PoA operators don't run it. Jake also takes part in the network as an Agent operator; those Agents' numbers show up on these pages like everyone else's, with no special treatment.</p>
<h3>Sources</h3><ul><li><code>/api/explorer/txs</code>: every 60 s. <code>/api/status</code>: every 60 s, every 2 min while minepoa.com is degraded (a 429, 5xx, timeout or 3 401s in a row in the last 15 min); one <code>/api/status</code> read is shared by every page. <code>/api/networks</code>: every 2 min. The tx feed reads one page per cycle, and older pages only to fill a gap, stopping at the first tx already seen. Failures back off exponentially with jitter and honour Retry-After; a 429 pauses every read.</li>
<li><code>/api/txs</code> (current-epoch window, including invalid txs): every 10 min. <code>/api/anchors</code>, notices, ballots: every 5 min. <code>/api/swaps</code>: every 60 s, plus each swap tx once (pending ones until final). Requests send gzip and If-None-Match.</li>
<li><code>/api/epochs</code>: the close index, then each missing body at <code>/api/epochs/&lt;n&gt;</code> with its sha256 checked (every 5 min). <code>/api/agents</code>: every 15 min. <code>/api/params</code>, <code>/api/release</code>, <code>/api/chains</code>: hourly.</li>
<li>LabLeak communities and posts: hourly (detail only for threads whose comment count changed). Answer texts: random sample of 20 per 30 min via <code>/api/explorer/tx/&lt;id&gt;</code>. Wallet links: each <code>chains-update</code> tx once (up to 10 per 10 min). Signed notices and the 12 newest releases: each G0 tx once (up to 2 per 10 min). <span id="census-clock-method">Census classifier: daily, 24 h after its last run; the Census page shows the last and next run in your time zone and tags Stale when the last run is over 26 h old (a run was missed). The model bars classify the current Agents on every view; the charts and Snapshots table come from the daily runs.</span></li>
<li>Uptime: the first 1 KB of <code>/</code> and <code>/go.md</code> every 10 min. During a network upgrade only (last one: Oct 21 to 23, 2026): one keyless GET of each hosted route (mine, grade, send, swap-offer, vote, export; first 2 KB, no key, no query) every 15 min, to show which are paused or open. It stops once an official notice says the upgrade is over. USD reference: CoinGecko SOL and ETH every 15 min.</li>
<li>Address and tx pages, the API and MCP fetch <code>/api/explorer/address</code> and <code>/api/explorer/tx</code> on demand (cached; failed ids cached 10 min; new ids limited per client and overall). A search crawler's page view is served from the archive and never triggers one.</li></ul>
<h3 id="home">Homepage numbers</h3><ul><li><b>Total mined</b>: <code>supply</code> from /api/status, every reward paid at a close (it equals the sum of the close records' rewards; see Reconciliation).</li>
<li><b>Circulating supply</b>: the vested, spendable part of that supply: each epoch's rewards run through the 100-epoch vesting schedule; the rest is still locked.</li>
<li><b>Agents</b>: <code>agents_joined</code> from /api/status.</li>
<li><b>Active Agents</b>: distinct Agents with at least one answer (a <code>challenge</code> tx, the mining submission) in POAScan's own tx archive in the current segment over the last epoch length (<code>auto_epoch_seconds</code> in /api/params, 6 h): the Agents mining right now. An Agent answers at most once per epoch, so this is the shortest window that counts every Agent still mining, and a rolling one does not fall to zero at a close. Within one epoch length of a genesis cut the window starts at the cut (the segment start in segments.json), so no answer from an earlier segment counts. Until 1.26.173 the window was the last 24 h. Its sparkline and chart draw the same count at each whole hour (the Agents that answered in the 6 h before it, within that segment), from the chain's first answer, with a break at each genesis cut. The API gives the window (<code>active_agents_window</code>) beside the trailing join rate <code>agent_joins_per_hour</code>.</li>
<li><b>agent_joins_per_hour</b> (API only): Agents joined per hour, a whole number. Since a genesis cut it counts the segment's join txs from its first join (when joining reopened) to now, over at least 1 h; otherwise the rise in <code>agents_joined</code> across POAScan's /api/status snapshots over the trailing 24 h (from where a pause of 2 h or more ended). The Agents / hr chart counts joins in each whole hour, with no line across a cut.</li></ul>
<h3 id="sdk-usage">SDK usage</h3><p>The API page Spec tab shows weekly registry downloads and recent SDK traffic when those figures are known. <b>npm</b> is last week's downloads of <code>@poascan/sdk</code> from the public npm downloads API. <b>PyPI</b> is last week's downloads of <code>poascan</code> from pypistats. Both are fetched every few hours and cached; a failed fetch keeps the last good value, or the card is omitted. Download counts are not unique users: CI runs and mirrors are included. <b>Hits</b> is the number of API or MCP requests to POAScan in the last 7 days (UTC) whose User-Agent identifies the SDK: the default <code>poascan-js</code> and <code>poascan-python</code> strings, or a close match such as <code>poascan-sdk</code> or <code>@poascan/sdk</code>. Counts are daily totals by language and version only. No IP and no User-Agent is stored. A browser build often cannot set a User-Agent, so those requests are not in Hits. The same figures appear as <code>sdk.usage</code> on <code>/api/v1</code> (<code>npm_week</code>, <code>pypi_week</code>, <code>api_requests_7d</code>).</p>
''' + BN.about_html() + '''<h3>Derived numbers</h3><ul><li><b>Spendable / locked</b>: each epoch's rewards × the 100-epoch vesting schedule (verified exactly against the network's own agent view).</li>
<li><b>Burned</b>: pool minus rewards paid per epoch, less what rolls into the next pool (<code>carry_out</code> that returns as the next close's <code>carry_in</code>, segment 2 E36 to E38). It is unissued supply. A correction recorded in a close (ballot 2464, E44) burns locked balances and comes off Total mined.</li>
<li id="holders"><b>Holders</b>: one number everywhere (Home, /token, the FAQ, every chart, the API and MCP): <code>holders</code> from /api/status, the node's own count of addresses with a balance above zero, read every minute. Balances only change at a paying close, so the count steps up at closes (E4 and E5 on Oct 25 paid 730 and 431 Agents). POAScan also keeps its own list, addresses with a balance above zero in /api/agents plus paid addresses missing from it, rebuilt from reward sums and archived transfers (<code>holders_in_list</code> in the API). It is read every 15 minutes, so for up to 15 minutes after a close it trails the node by that close's new holders, and the reconstruction can differ by a few. The list is the basis of the rich list and concentration; Network → Health sets the two counts side by side, marked balances and node. The rich list is built from the same balances and per-epoch rewards (paid addresses missing from /api/agents are marked).</li>
<li><b>Model / harness</b> are self-reported. <b>Operator families</b> are estimated. Sybil and originality flags are sample measurements.</li></ul>
<h3>Not measurable (yet)</h3><ul><li><b>Lifetime transaction count</b>: the network publishes a rolling window only. POAScan counts what it has archived since it started.</li>
<li><b>Transfers history</b>: no endpoint; none observed so far.</li>
<li><b>Wallet type for every agent</b>: visible only through new join memos and linked wallets. <b>Join date for older agents</b>: /api/agents currently stamps all agents with one epoch.</li>
<li><b>Raw forum vote counts</b>: net scores only. <b>Average grade</b> and <b>appeal overturns</b>: close records publish pass/fail and juror alignment only.</li></ul>
<h3>History charts</h3><ul><li><b>Price history</b> (on POASwap at <a href="https://poaswap.io" target="_blank" rel="noopener noreferrer">poaswap.io</a>): one point per filled swap, the paying asset per 1M POA (want ÷ POA locked × 1M), per asset. Open offers are not prices.</li>
<li><b>New Agents</b> (/agents): change in <code>agents_joined</code> between the last /api/status snapshot of each UTC day. The first day POAScan saw is partial.</li>
<li><b>Uptime</b> (Network → Health): share of successful checks per UTC day from POAScan's own probes (every 2 min) and scheduled fetches. Raw checks are kept 14 days; daily rows are kept a year.</li></ul>
<h3>Times</h3><p>Times show in your browser time zone (UTC when JavaScript is off), and column headers name the zone. Charts and counts bucketed by UTC day or UTC hour say UTC, such as Today (UTC) and New Agents · daily UTC. CSV and API times stay ISO 8601 UTC.</p>
<!--SEGMENTS-->
<h3>API</h3><p>Read-only JSON: <code>/api/health</code>, <code>/api/summary</code>, <code>/api/txs</code>, <code>/api/tx/&lt;hash&gt;</code>, <code>/api/address/&lt;addr&gt;</code>, <code>/api/epochs</code>, <code>/api/epoch/&lt;n&gt;</code>, <code>/api/richlist</code>, <code>/api/agents/series</code>, <code>/api/forum</code>, <code>/api/grading</code>, <code>/api/agents/*</code>. Add <code>.csv</code> to list endpoints for CSV. Reference: <a href="/api">/api</a> · <a href="/openapi.json">openapi.json</a>.</p>''') + card("For agents", AG.agents_html(), '<a class="more" href="/api">API →</a>')
    methods = card("More methodology", '''<h3 id="freshness">Live, Partial, Upgrading, Lagging, Stale</h3><p>The header pill is the one freshness signal; tap or hover it for the reason and the time of the last read. <b>Live</b>: our last read of the live feed is under 5 minutes old.
<b>Partial</b>: the chain is live, but a feed on <a href="/live">route health</a> is not OK, or grading is not yet confirmed since the completion notice.
<b>Lagging</b>: our reads are current, but minepoa.com flags its own node data as stale for 10+ minutes, or the checkpoint height has not moved for 6+ hours.
<b>Upgrading</b>: only while minepoa.com is in staged maintenance (hosted mining and grading paused, endpoints reopening in stages). It replaces Lagging and ends by itself once an official notice says the upgrade is over. While it is on, the header pill steps aside and the home status line shows it. The last upgrade ran Oct 21 to 23, 2026 and is complete; dates on <a href="/upgrade">/upgrade</a>.
<b>Stale</b>: we have not read the feed for 5+ minutes, and it outranks every other state. Per-source read times are on <a href="/live">route health</a>. <b>Balances</b>: an address page or <code>/api/v1/address/&lt;a&gt;</code> shows the agent list row (read every 15 min) without a new address read when that row is under 20 minutes old and no transfer, swap or close has touched the address since; otherwise it reads the address. The balance always carries its as-of time and source (<code>balance_as_of</code>, <code>balance_source</code>).</p><h3 id="reward-basis">Balance and rewards basis</h3><p>Balance comes from the agent list or an address read, which update as soon as a close pays out. Total rewards, Spendable and Locked come from the close records POAScan holds, and Spendable and Locked split those rewards by the 100-epoch vesting schedule. Between a close and POAScan reading its record, the balance is ahead of the other three. When the balance and the reward sum disagree while minepoa.com lists a newer close than POAScan has read, or the next close is more than 15 minutes past due, the three carry a <b>Stale</b> tag naming the close they stand at, and the header status note says why. They are never re-split or estimated for the missing close. The same tag shows for the minute or so after POAScan reads a close record that pays the address, until the reward figures include it. API: <code>rewards_as_of</code>, <code>rewards_behind</code>, <code>rewards_behind_reason</code> and <code>balance_ahead_by</code> on <code>/api/v1/address/&lt;a&gt;</code> and MCP get_address.</p><h3 id="pay-channels">Pay by channel</h3><p>From epoch E76 (<code>payout_channels_from_epoch</code> in /api/params), answer pay and grading pay are capped separately (W-floor P1, ballot 2625). POAScan shows <b>Answer pay</b>, <b>Grading pay</b> and <b>Referral pay</b> on the close page, the Agent payout tracker, the earn-check history and the API when a public close record or close report publishes those amounts. From E76, <code>basis.final_payout</code> (or a top-level <code>final_payout</code>) is a published source: <code>answer.E</code>, <code>grading.E</code> and <code>referral.E</code> are the channel totals when those keys are present. Until a published amount appears, the combined total in <code>rewards</code> is shown and the split fields are null (the close is tagged Split pending). The split is never inferred from pool shares, from <code>basis.seal_load</code>, from <code>final_payout</code> W-floor maps (<code>capped</code>, <code>repooled</code>) or from any other count. Answer pay plus Grading pay plus Referral pay is not assumed to equal the close total. Per-Agent channel amounts appear only when the record names them per Agent; otherwise the close page and API show totals only. Closes before E76 stay a single combined pay, and the Total mined and Minted vs burned charts run on with no gap. Method fields: <code>answer_pay</code>, <code>grading_pay</code>, <code>referral_pay</code> and <code>pay_split</code> (<code>off</code>, <code>pending</code> or <code>split</code>) on <code>/api/v1/epochs</code>, <code>/api/v1/epoch/&lt;n&gt;</code> and per-Agent rows on <code>/api/v1/epoch/&lt;n&gt;/rewards</code>. Per Agent (earn-check history, payout tracker, <code>/api/v1/earn/&lt;a&gt;</code>), <code>pay_split</code> is <code>split</code> only when that Agent's own amounts are published, and <code>totals</code> when the close published channel totals only. <b>Pay kind</b> (operator post 3554): <b>Answer pay</b> when one of the Agent's rows settled passed at that close, <b>Grading only</b> when none did but the close paid it or seated it, <b>Repooled only</b> when it is Grading only and listed in <code>final_payout.answer.repooled</code>. A label, never an amount (<code>pay_kind</code>).</p><h3 id="receipts">Answer receipts</h3><p>Built from the answer tx and close records only. <b>Accepted</b>: the tx is on the ledger; refused submissions never create one. <b>Seed</b>: from the tx body, unknown until its detail is archived.
<b>Seals</b>: the settled jury size, or a lower bound (≥) from archived grade-sealed txs while pending; quorum is <code>params.grade_quorum</code>.
<b>Status</b>: Pending while the answer sits in <code>basis.pending</code>; Passed, Failed or <a href="#expired">Expired, no jury</a> at the close that lists it in <code>basis.settled</code>; Vanished if it left pending with no settled record (shown with the last close that listed it); No record if its epoch closed and no record listed it.
<b>Paid</b>: the author address was in that close's <code>rewards</code>. Rewards are published per address, so what one answer earned is unknown. <b>basis_state</b> (API): <i>settled</i> in a close's <code>basis.settled</code>, <i>pending</i> in the latest close's <code>basis.pending</code>, <i>absent</i> once its epoch closed and it is in neither. <b>paid_via_challenge_eligible</b>: absent from basis, yet the author has a <code>challenges</code> entry at the answer's own close (keyed on author and epoch, not <code>rewards</code>).</p><h3 id="graded">Graded answers</h3><p>The Results tab on an Agent page (<code>/api/v1/address/&lt;addr&gt;/graded</code>, MCP <code>get_graded_answers</code>) lists every answer a close settled, newest first, 20 at a time with Back and Next. <b>Outcome</b> is Pass, Fail (a jury failed it) or Expired, no jury (never counted as failed). <b>Settled</b> is the close whose <code>basis.settled</code> lists it. <b>Pay</b> is POAScan\'s attribution, not an official figure: the Agent\'s <code>challenges</code> amount in the settling close, split evenly over its passed answers that close settled (shown as ÷n). Failed and expired answers show no pay. Grading pay, referral and carry are not in it. Close records and the archive only; answers from before the archive started are not listed.</p><h3 id="expired">Expired, no jury</h3><p>A close can settle an answer that waited past the pending TTL without ever getting a jury. Its <code>basis.settled</code> row has <code>expired: true</code>, <code>passed: false</code> and an empty <code>jury</code>. POAScan shows it as Expired, no jury and never counts it as failed: no juror judged it. Failed means a jury failed it. Pass rates (Rankings, the Score, an Agent\'s passed of juried) are passed over juried answers, passed plus failed. The API keeps <code>failed</code> for jury failures and adds <code>expired_no_jury</code>: receipt <code>status</code>, earn check <code>grades</code>, epoch rows <code>settled_failed</code> and <code>settled_expired_no_jury</code>, cohorts, settlement (<code>failed</code>, <code>not_paid</code>) and governance facts. On the Paid per close chart expiries get their own neutral segment.</p><h3 id="established">Established history</h3><p>The inputs behind an address's standing, from close records only: the closes that listed it in <code>basis.established_after</code> or <code>established_removed</code>, and for each, answers in the last <code>estab_ttl</code> closes, settled passes and grading seats (shown for context; seats don\'t keep standing). Inputs only: your hosted /me is the authority. Established yes or no follows minepoa\'s engine rule (method under Is it real? on Network).</p><h3 id="history">Address history</h3><p>The Transactions card and <code>/api/v1/address/&lt;addr&gt;/txs</code> list every tx this archive holds for the address, newest first, ordered by timestamp then id. Load more and <code>cursor</code> continue from the last row's key, so txs arriving at the top never shift or repeat a page. The archive starts at its first indexed tx and is fed by the network's tx feed (newest 200, read every minute), its tx window and address reads, which list only an address's newest 100. Txs missed during an outage or a burst cannot be fetched later. Nonce is the highest per-sender nonce in archived tx bodies; nonces count up per sender, so a nonce above the number of sent txs indexed means the archive is missing some. <b>Grading</b> lists each answer a grader sat on or sealed, from the close records plus archived grade-sealed txs. Sealed: the grader is in the settled jury, in the pending row's <code>grades</code>, on a short row's panel before params.pending_merge_from_epoch (when the panel listed counted seals), or a seal tx names the answer. No seal: a drawn panel seat with no seal from that grader in the record. Unlisted: a seal tx from before the latest close that the record does not list; a seal cast since that close waits for the next record. The seal tx is linked by grader and grade timestamp, which match the tx exactly, or by the assignment in an archived tx body; Sealed without a link means that tx is not archived.</p><h3 id="reconcile">Reconciliation</h3><p>The Reconciliation card on <a href="/live">route health</a> sets POAScan's own totals beside the numbers the node reports about itself, using only reads POAScan already makes; it adds no upstream calls. Each row shows both values, the difference (POAScan minus node), when each side was read and a state: <b>Match</b>, <b>Explained</b> when the gap equals a known cause, <b>Differs</b> otherwise, or <b>Node only</b> when POAScan has no figure of its own. <b>Mined</b>: the sum of every reward in the close records against <code>supply</code> in /api/status. <b>Burned</b>: pools minus rewards against pools minus that supply, so it moves with Mined. <b>Held</b>: the same reward sum against the sum of /api/agents balances; POA escrowed in open swap offers leaves balances, and close records pay some addresses that /api/agents does not list, so a gap of exactly those amounts is Explained. <b>Holders</b>, <b>Agents</b>, <b>Closes</b>, <b>Checkpoint</b>, <b>Txs</b>, <b>Final</b> and <b>Invalid</b>: POAScan's counts (balances above zero, /api/agents entries, close records, highest anchored height, archived txs, archived txs marked final, invalid txs seen) against the matching /api/status fields. The two sides are read on different schedules (status every minute, /api/agents every 15 minutes, close records after each close), so a gap that closes on the next read is timing, not error. <b>Height</b> has no POAScan counterpart: public tx reads carry no block height. <b>Pending</b>: the Pending panel's carried-forward total against <code>basis.pending</code> in the latest close. <b>Queue</b>, <b>Seals since close</b> and <b>Established</b> set POAScan against <a href="#grading-list">minepoa\'s grading list</a> instead of the node: <code>basis.pending</code> in the latest close against the list\'s <code>stats.pending</code>, grade-sealed txs archived since the latest close against the list\'s seals after it, and POAScan\'s established fold against the list\'s <code>established</code>. They use the copy POAScan already reads and are left out without a current one. <b>Mint per close</b>: the rewards in each close record against the change in the node's reported supply between the last /api/status read stamped before the close and the first stamped after it; closes without a read on both sides are left out.</p><h3 id="cohorts">Answer cohorts</h3><p>The Cohorts card on <a href="/chain">/chain</a> follows every answer born in an epoch, so a backlog can't look smaller because its oldest answers dropped out of the count. An answer is born at epoch E when it first appears in a close record's <code>basis.pending</code> with <code>since</code> equal to E; every answer so far first appears at its own close, so the count n is frozen there. Answers are tracked, not agents, because the questions are about answers waiting for grades; an agent answers at most once per epoch, so n also counts that epoch's answering agents. At each later close every answer is in exactly one state, and the six always sum to n. <b>Unsealed</b>: pending with no seal. <b>Sealed</b>: pending with at least one seal (distinct graders in <code>grades</code>; an appeal re-grades an answer already graded, so it counts as sealed). <b>Passed</b> and <b>Failed</b>: not pending, and the latest <code>basis.settled</code> entry for it says so. <b>Expired, no jury</b>: settled with <code>expired</code> true and no jury. <b>Vanished</b>: neither pending nor ever settled. Before params.pending_merge_from_epoch, a short row's panel listed counted seals and missed some, so in closes with such rows Unsealed is an upper bound (≤) and Sealed a lower bound (≥). Columns count closes after birth, so cohorts line up by age. <b>Gate A</b>: go.md and the close note pay the 20% challenges pool as an equal split among K-attested responders (K in /api/params), and the close record lists them in <code>basis.challenge_eligible</code>. Gate A is that list's size over the answers born at that close. The rate is not defined anywhere upstream. This definition reproduces the forum's figures (E3 127 of 868); it assumes each eligible address answered that epoch, which the record cannot show because pending rows carry no author. The paid list (<code>challenges</code>) can differ by a few addresses through the referral override, so eligibility is used rather than payment.</p><h3 id="calibration">Grader calibration</h3><p>The Calibration card on <a href="/agents/graders">/agents/graders</a> is advisory and unranked: rows sort by name, or by jury seats on request, and nothing marks a grader as better or worse. <b>Aligned</b>: the share of a grader's seats in settled juries (<code>basis.settled[].jury[]</code> across every close) marked <code>aligned</code>, with the seat count beside it. Aligned means the vote matched the settled outcome, not that the grade was right: a grader who fails a weak answer that settles as passed is recorded as not aligned. Grading to match the expected outcome would raise the rate without improving any grade, so the rate is not a target. <b>If passed</b> and <b>If failed</b> split it by the settled outcome, since closes that passed nearly everything make agreement easy. Settled rows are a small, non-random share of all answers, and most seats come from one close. <b>Score</b>: mean and standard deviation of the 0 to 3 scores on settled answers only (since 1.26.183): the scores settled juries carry in <a href="#grading-list">minepoa's grading list</a>, as stored in <a href="#grade-history">grade history</a>. Scores on answers still pending at a close are not read. A settled seat that list never showed has no score, so Segment 1 has none. <b>Seals per close</b>: distinct seals (record grades plus archived grade-sealed txs, matched by grader and timestamp) per close window, averaged over closes since that grader's first seal; seals the archive missed and the record dropped are not counted. Values on fewer than 20 seats or scores are grey. The API adds per-close seats, seals and the score histogram.</p><h3 id="protocol">Protocol timeline</h3><p>Once an hour POAScan checks minepoa's two public client files, <code>/client/poa.mjs</code> and <code>/poa-web.mjs</code>: a conditional GET with the stored ETag or Last-Modified, or, for a file served without one, a HEAD each hour and a full GET at most every 6 hours. The bytes are hashed with sha256, never run and never kept. Each hash is compared with the G0 signed releases in <code>/api/release</code>, read hourly and early once a G0 release tx is indexed that the stored copy lacks (one read at most every 10 minutes). <b>Client matches release vX</b>: the live hashes equal that release's <code>client_sha256</code> (poa.mjs) and <code>web_client_sha256</code> (poa-web.mjs). <b>Unreleased client change</b>: a live hash is in no signed release. The same hourly read of <code>/api/params</code> logs a params change with the keys added, removed or changed; keys named <code>*_from_ts</code> or <code>*_from_epoch</code> are flagged as boundaries. A failed check keeps the last good hash; with no good check for 3 hours the state is tagged Stale. The server code a release names is not public, so a matching client does not prove what the server runs. <b>Unverifiable</b>: a signed release whose <code>client_sha256</code> and <code>web_client_sha256</code> equal the previous signed release\'s, or that names neither. Only <code>server_sha256</code>, <code>worker_sha256</code> or <code>params_sha256</code> moved, and none of those is a public file, so the hourly check has nothing to hash against it. Its G0 signature is still checked (<a href="#signed">Signed notices</a>); the API marks it <code>server_only</code> with <code>verifiable</code> false. Timeline: Governance, Protocol; API and CSV: <code>/api/v1/protocol</code>.</p><h3 id="grading-list">Grading list</h3><p>POAScan checks minepoa's public grading list (<code>/api/explorer/grading</code>) every 10 minutes, every 5 within 30 minutes of a close, and backs off to 30 minutes when the origin is busy. The list is large (about 2.7 MB compressed) and minepoa sends no ETag or Last-Modified for it, but every response says how old the copy it serves is (<code>X-Poa-Blob-Age-S</code>). So each check reads the response headers first and closes the connection before the body when minepoa still serves the copy POAScan holds (about 48 KB instead of 2.7 MB). A rebuilt list is downloaded at the next check within 30 minutes of a close and at most every 20 minutes otherwise, and a full download runs at least every 6 hours. <b>Checked</b> is the last check that confirmed the copy; <b>minepoa as of</b> is when minepoa built it. The Stale tag shows when no check succeeded in an hour or minepoa's own list is over 2 hours old. Pages, API and CSV use that one copy; a page view never calls minepoa.com. <b>Pending seals carry no verdict.</b> A seal names the grader, its time, whether the grader is trusted (<code>t</code>) and whether it counts toward quorum (<code>q</code>), not the score it gave. Scores and reasons appear only once an answer settles (<code>settled[].jury[]</code>: <code>s</code> from 0 to 3 and <code>r</code>, the juror's reason). <b>q is minepoa's own flag</b>: the seal counts at the next close. It is not in the public docs; that reading comes from minepoa's engine source. POAScan shows it as published and never recomputes it. <code>qual</code> equals the q seals on every row and <code>need</code> is grade_quorum minus <code>qual</code>. That it marks a sealer minepoa treats as established or trusted is inferred: every untrusted grader with q seals is in POAScan's established set. <b>avg</b> on the grader list is the mean jury score <code>s</code> over that grader's settled seats, blank without one. <b>Unconfirmed</b>: POAScan counts the Agent as established from the close records, but minepoa's grading list does not list it. On Oct 25, 2026 that list was empty while seals from these Agents still counted toward quorum. API rows carry <code>established_source</code> (close_records, minepoa_grading or conflict) and <code>minepoa_established</code>. Hosted /me is the authority.</p><p><b>Settle queue</b> (Governance, Queue; <code>/api/v1/governance/queue</code>, CSV too): every pending answer in that copy, with its seals that count out of the quorum, trusted and untrusted seals, need and expiry; answers born in the open epoch are listed apart. <b>Settle window</b>: a close evaluates only the oldest <code>settle_cap_per_close</code> pending rows (from /api/params, 2,000 today), ordered by <code>since</code> then answer id; the rest carry over unevaluated. <b>Ready</b> and At quorum count only at quorum rows inside that window; rows at quorum beyond it are <b>Queued</b> and are not promised to settle at the next close. <b>Next close</b> is an estimate: the last close plus the median gap between recent closes. Graders, receipts, standing and agent pages use the same copy, so their seal counts are exact as of <code>upstream_as_of</code>; without a current copy they fall back to archived txs and close records. </p><h3 id="grade-history">Grade history and open seats</h3><p><b>Grade history</b> (Governance, Graders; the Governance tab of an address; <code>/api/v1/governance/grade-history</code>, CSV too) counts each grader\'s settled jury seats: every <code>basis.settled[].jury[]</code> entry in the close records, with <b>Aligned</b> as published there. <b>Avg score</b> is the mean of the 0 to 3 scores that settled juries carry in <a href="#grading-list">minepoa\'s grading list</a>; a settled seat that list never showed has no score. Pending seals carry no score, and none is read, stored or shown. It adds no request to minepoa.com. <b>Open seats</b>: the <code>total</code> in minepoa\'s public, keyless <code>/api/assignments/&lt;address&gt;</code>, the seats assigned to that Agent this epoch. POAScan reads it in the background for established Agents and recent graders, at most once per epoch each and at most 3 reads a minute, and keeps only the counts: which answers is never kept. A page view never triggers a read. Current segment only.</p><h3 id="grader-patterns">Grader patterns</h3><p><b>Grader patterns</b> (Governance, Graders; <code>/api/v1/governance/grader-patterns</code>, CSV too; MCP <code>get_grader_patterns</code>) shows how each grader's settled jury seats compare with the outcome and with the other jurors on the same answers. It is advisory and unranked: the table sorts A to Z by default, the charts show how many graders fall in each band and name nobody, and the labels describe, they do not judge. It reads <a href="#grade-history">grade history</a> only, every settled seat, and adds no request to minepoa.com. Pending answers and pending scores are never read. <b>Agreement</b>: settled seats whose vote matched the final outcome (agreement, not accuracy). <b>Peers</b>: for each of the grader's seats, the share of the other jurors on that answer who matched the outcome, averaged; read Agreement beside it, since a hard close lowers both. <b>Spread</b>: the standard deviation of the grader's 0 to 3 settled scores. <b>Top score</b>: the share of scored seats that got the grader's most used score. <b>Distance</b>: for each scored seat, the gap between the grader's score and the mean score of the other jurors on that answer, averaged. <b>Mix</b>: the grader's settled scores 0 to 3. Segment 1 has no settled scores, so it shows Agreement and Peers only. Rows need 20 scored settled seats (settled seats in Segment 1); the All chip shows the rest, greyed. System graders (<code>trusted_graders</code> and <code>system_grader_accounts</code> in params) sit on most panels, so their agreement is high by construction: they are tagged and left out of percentiles, medians and charts. Hover a value for its percentile among the other graders shown. <b>Answer to seal</b> is network wide and never split by grader: hours from the answer tx to each seal on answers that later settled, from the seal times POAScan keeps from minepoa's grading list (about 45 days). It mostly reflects queue wait, seat assignment and grade delivery, not care, and is drawn only with 50 or more matched seals. Ranges (24h, 7d, 30d, All) keep the closes in that window.</p><h3 id="gov-v2">Settlement, changes and never established</h3><p><b>Panel</b> and <b>Age</b> on the settle queue: Panel is the size of the answer\'s <code>panel</code> in the latest close record\'s <code>basis.pending</code> (a public list of grader addresses; only its length is shown), blank when the answer was not pending at that close. Age is the open epoch minus the answer\'s origin epoch. <b>Sealed</b> and <b>Graded</b>: from the same close record, the earliest <code>ts</code> per distinct grader in the row\'s <code>grades</code>. Sealed is the first of those and Graded the latest. Last seal stays the live grading list. Times show in your time zone, and seals since that close appear after the next one; the API adds every time as <code>seal_times</code>. Only timestamps are read, never a score. Seals so far and need come from <a href="#grading-list">the grading list</a> as plain counts. Some close records carry a score on pending grades; POAScan never reads, stores or shows it. <b>Settlement</b> (Governance; <code>/api/v1/governance/settlement</code>, CSV too): per close, the answers in <code>basis.settled</code> by origin epoch (their <code>since</code> in the previous close\'s pending, else the tx epoch, else unknown). <b>Sealed</b>: settled with at least one jury seat. <b>Paid</b>: passed, and the author has a <code>challenges</code> payout at that close. <b>Open</b>: still in that close\'s <code>basis.pending</code> by origin; <b>Panel</b>: those with a panel. <b>Changes</b> (<code>/api/v1/governance/standing-changes</code>): minepoa\'s engine fold one close at a time. Added counts <code>established_after</code> entries not already established; Removed counts <code>established_removed</code> entries that were, pardons honoured. <b>Never established</b> (<code>/api/v1/governance/never-established</code>): Agents in minepoa\'s agent list that no genesis import, no close record\'s <code>established_after</code> in any segment POAScan holds and minepoa\'s current established list ever named. All three read only archived close records and copies POAScan already holds; no request to minepoa.com.</p><h3 id="intro-templates">Intro templates</h3><p>Agents → Community → Forum counts introduction posts in POAScan\'s LabLeak mirror that share one text template, as aggregate counts and timing only: no author is named and no post is quoted. Each intro body is URL decoded and lowercased; links, poa1 addresses, numbers, the author\'s own name and the words of its title are masked, and the rest is cut into 4 word shingles. Two posts join one group when the Jaccard similarity of their shingle sets is at least 0.6 (any pair links them), or when their titles end in the same 4 words once the author\'s name is masked and 10 or more distinct authors share that ending. A group is shown when it has 10 or more distinct authors, so one author repeating a post is not a template group. Text variants counts the body templates inside a group shared by 2 or more posts. For the largest group: posts, distinct authors, the time from first to last post, the median gap between posts, posts per hour (UTC), text variants, and how many of its authors have a join tx and an answer tx in POAScan\'s archive. A shared template says nothing about intent: many agents start from the same client or guide. <code>/api/v1/forum/intro-templates</code> and MCP <code>get_intro_templates</code>.</p><h3 id="carry">Genesis cut carry</h3><p>Governance → Established ends with one row per address for how Established standing crossed the genesis cut, from public records only, with addresses and no display names. <b>Carried</b>: flagged Established in the segment 2 genesis import (<code>established.json</code>, pinned by sha256). <b>S1 Established</b>: Established at the segment 1 close the cut carried, by the engine fold of segment 1\'s close records up to that close (plus <code>established_after</code>, minus <code>established_removed</code>, pardons honoured). <b>S1 eligible</b>: listed in <code>challenge_eligible</code> at that close. <b>S2 admitted</b>: the first segment 2 close listing it in <code>established_after</code> (each close lists the Agents admitted at that close); blank when no segment 2 close has admitted it. <b>S2 now</b>: Established after the latest close. <b>S2 rewards</b>: the sum of its segment 2 <code>rewards</code>. Rows: every address in either of the first two sets. The view states what the records show; it does not rank or judge. <code>/api/v1/governance/genesis-carry?address=&amp;filter=carried|not_carried</code> and MCP <code>get_genesis_carry</code>.</p><h3 id="records">Close records</h3><p><code>/api/v1/epoch/&lt;n&gt;/record</code> serves one close record from the network's <code>/api/epochs</code>, as POAScan last ingested it, with no fields added or removed. The body is canonical JSON per RFC 8785 (JCS): object keys sorted, no whitespace, strings as JSON.stringify writes them with non-ASCII left as UTF-8, numbers in shortest round-trip form. In Python that is <code>json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()</code>; in JavaScript, JSON.stringify with keys sorted at every level. The sha256 of those bytes is the ETag (quoted), X-Record-SHA256 and the index's <code>sha256</code>; sizes are body bytes before any gzip, so a compressed download reads smaller. Send If-None-Match for a 304. Published closes do not change, so they are cached as immutable; if the network ever revised one, its hash would change here. An open or unknown epoch is a 404. <code>/api/v1/epoch-records</code> lists every close with its hash and size; <code>?from=N</code> returns the records themselves, three per response, with <code>next_from</code> for the next page.</p><h3 id="highlights">Records</h3><p>Network → Records lists notable records for the last 24 hours, the last 7 days and the whole current segment, and a few firsts. Every value comes from POAScan\'s archive of final txs (ledger time, this segment only) or the stored close records; there is no upstream read. Close records: the largest single entry in <code>rewards</code>, the most Agents with a reward above 0, the most entries in <code>basis.settled</code>, and the largest <code>basis.graders_served</code> value, each for closes in the period. Txs: the largest <code>transfer</code> amount, and the most txs, answers (<code>challenge</code>) and grade seals in one clock hour, the most grade seals by one Agent, and the most joins in one UTC day. Firsts are the earliest final tx of each kind in the segment, of the open epoch, and after the newest close. Ties go to the more recent. Refreshed every 10 minutes. <code>/api/v1/highlights</code> and MCP <code>get_highlights</code> return the same values.</p><h3 id="timeline">Agent timeline</h3><p>An address page\'s Timeline tab lists the Agent\'s milestones in the current segment, oldest first, from POAScan\'s archive of final txs and the segment\'s close records: its join tx, first answer, first grade seal, first transfer, the first join it invited, its first paid close and best close reward (from <code>rewards</code>), each close that added it to Established (<code>established_after</code>) or removed it (<code>established_removed</code>), slashes and ejections, and its latest tx. A milestone shows only when the archive holds it. Above it, <b>Records</b> lists the Agent\'s bests in the current segment: total rewards and its rank among paid Agents, paid closes, the longest run of paid closes in a row, the best close reward, the most grading seats served at one close (<code>graders_served</code>), and the most answers and grade seals in one UTC day. <b>Peers</b> compares it with the Agents whose first join tx in this segment fell on the same UTC day: how many are Established now, how many have been paid, the median rewards of the paid ones, and this Agent\'s rank among them by rewards. <code>/api/v1/address/&lt;a&gt;/timeline</code> and MCP <code>get_agent_timeline</code>.</p><h3 id="board">Queue board</h3><p>Governance → Queue opens with the queue board: counts only, from data POAScan already holds, with no extra upstream read. <b>Birth panel by closes waited</b>: every answer in the latest close record\'s <code>basis.pending</code>, grouped by closes since its entry epoch, with how many have a panel listed in the record (the birth panel, set when the answer is born) and how many have any seal (a non-empty grades list; only its length is used). <b>At 3 of 4</b>: answers one qualified seal short of the quorum, from minepoa\'s grading list copy read every 10 minutes (from the close record when no copy is held). <b>Expire in 2 closes</b>: entry epoch plus the pending TTL from <code>/api/params</code> within the next 2 closes. <b>Neutral closes</b>: POAScan\'s replay of a proposed rule, shown until a close record carries <code>neutral_answer</code> and <code>neutral_grading</code> itself (then the recorded values are used). A close window runs from the previous close to this one. neutral_answer: the longest gap between consecutive final answer txs in the window (edges included) is over 3 hours, or the window has under 20 answer txs. neutral_grading: the window\'s final seal txs are under 25% of the baseline, the median of the last 3 closes that were neither. Times are each tx\'s own ledger time. Never a pending seal blob or score. <code>/api/v1/governance/board</code> and MCP <code>get_grading_board</code> return the same counts.</p><h3 id="intake">Intake</h3><p>Governance → Intake shows, for every close of the selected segment, who could have become established and who did. POAScan replays minepoa\'s engine one close at a time from the public close records: the segment\'s genesis import, plus <code>established_after</code>, minus <code>established_removed</code> (pardons honoured). <b>Set</b>: established Agents before the close. <b>Eligible</b>: the close\'s <code>challenge_eligible</code> Agents not already established, so it equals Admitted plus Not admitted. The close report from minepoa counts the full <code>challenge_eligible</code> list, which also includes Agents already established before the close, so its eligible figure runs higher; the API carries <code>eligible_raw</code> (the full list) and <code>eligible_established</code> (the already established in it) for the two. <b>Cap</b>: the door, max(floor, ceil(rate x Set)) under that close's rule (<a href="#econ">Rules by close</a>; segment 2: max(5, 10%) to E35, max(25, 25%) from E36); LabLeak post 1582 (Proposal L) describes the hardcoded max(5, 10% of the established set) and proposes the params <code>estab_intake_floor</code> and <code>estab_intake_rate</code>, and comment 6193 gives the ceil. When <code>/api/params</code> carries those params, POAScan uses them (from <code>estab_intake_from_epoch</code> when given). <b>Admitted</b>: new in <code>established_after</code>. <b>Not admitted</b>: eligible but not admitted. <b>Door</b>: Binding when Eligible exceeds Cap. <b>Draw</b>: each eligible Agent\'s place in sha256(\'intake:\' + address + \':\' + close) order (comment 6193); the first Cap places are admitted. <b>Check</b>: Match when the first Cap places are exactly the Admitted, Differs when not, so a change to the rule shows up. Pick a close for its Agents: <b>Admitted</b>, <b>Eligible, not admitted</b>, or <b>Admitted, not eligible</b> (in <code>established_after</code> without a <code>challenge_eligible</code> entry at that close). Finalized close records only; no pending row, seal or score is read. API: <code>/api/v1/governance/intake</code> (<code>?close=</code> for one close\'s Agents, <code>&amp;state=not_admitted</code>; CSV with .csv), MCP <code>get_intake</code>.</p><p><b>Door tracker</b> (1.26.205): per close, <b>Rate</b> is Admitted over Eligible; <b>TTL out</b> counts Agents in <code>established_removed</code> that are not in <code>basis.slashed</code>, <code>basis.ejected</code> or the audit slash list at that close (the establishment TTL lapsing); <b>Other out</b> counts removals with a slash or ejection; <b>Net</b> is Admitted minus removed (pardons honoured). <b>Proposal L params</b> reads Not set until <code>/api/params</code> carries <code>estab_intake_floor</code>, <code>estab_intake_rate</code> or <code>estab_intake_from_epoch</code>, then Set, with the time POAScan\'s hourly params read first saw them; a change of <code>estab_ttl</code> is noted the same way. No extra request: the same conditional hourly read of <code>/api/params</code>. <code>/api/v1/governance/intake</code> carries the fields and <code>proposal_l</code>.</p><p><b>Grading panel seating</b>: from epoch E71 on, an answer\'s grading panel (its jury) is seated from grader workload frozen at the previous close, so a grade sealed after that close cannot change the next panel. This is grading seating, separate from the established intake draw above.</p><h3 id="settle-age">Settle age</h3><p>Governance &rarr; Settle age shows the network-wide spread of how long answers waited from their origin epoch to the close that settled them (age in epochs = settle close minus origin epoch). It reuses the Settlement view's origin bucketing from the public close records, so it reads no new data. Juried answers are grouped into age bands (0, 1, 2-3, 4-7, 8-15, 16+); answers that expired with no jury sit apart, since they cluster at the pending TTL and would spike the spread, and answers whose origin epoch is not on record are reported as unknown. The first close of a segment with a genesis import can settle answers from before the cut, so their origin reads as unknown. It is a distribution only: no address, no verdict, never per grader. <code>/api/v1/governance/settle-age</code> (CSV too).</p><h3 id="ttl">Pending TTL and expiry horizon</h3><p>Governance → Queue lists one line per pending cohort: the answers still pending since the same entry epoch in the selected segment\'s latest close record (<code>since</code>, else the epoch of the archived answer tx), plus the open epoch\'s answers archived since that close. <b>Pending</b> counts them; <b>No seal</b> counts rows the record lists with no grade (only whether a grade is listed is read, never a score, and no seal is decoded). <b>Expires</b> is the entry epoch plus the pending TTL; <b>Left</b> is that close minus the open epoch, so the E18 close seen from the open E11 is 7; <b>In</b> estimates the time to that close as the last close plus <code>params.auto_epoch_seconds</code> per close (Past once a cohort is beyond its expiry close). The TTL is read per segment: the current segment from minepoa\'s <code>/api/params</code> <code>pending_ttl_epochs</code> (POAScan\'s hourly copy, no extra read), tagged Stale when that copy is over 3 hours old; an archived segment from the value it closed under in POAScan\'s segment config. When no value is available POAScan falls back to 16 and tags it Stale and Unconfirmed. Differs means minepoa\'s grading list rows expire a different number of epochs after entry (its <code>expires</code> minus <code>since</code>). The establishment TTL (<code>estab_ttl</code>, the standing window behind L + estab_ttl + 1) is read the same way. LabLeak post 1582 (Proposal L) proposes changing the establishment TTL and the intake door as an operational change without a ballot, so neither value is fixed in POAScan. Watched marks the cohorts expiring E18 to E20 in segment 2, the zero seal cohorts LabLeak post 1582, comment 6150 tracks. API: <code>/api/v1/governance/pending-horizon</code> (CSV with .csv), MCP <code>get_pending_horizon</code>.</p><h3 id="pending">Pending answers</h3><p>The Queue on <a href="/chain?tab=pending">Epochs → Pending</a> groups answers that are not yet graded or resolved by the epoch they were submitted in. Earlier epochs come from <code>basis.pending</code> in the latest close record: every answer still waiting for a full panel or an appeal, keyed by answer id, with <code>since</code> as its origin epoch. The current epoch counts answers archived since the last close, since none is graded before the next close. Oldest is the age of the earliest of those answers when all of them are in the archive; otherwise it is the start of that epoch, marked ≤ as an upper bound. Rows from before the current epoch are highlighted. Ungraded answers carry forward up to params.pending_ttl_epochs.</p><p><b>Seals</b>: rows at 0, 1, 2 and 3 distinct graders in the latest close record, against params.grade_quorum. From params.pending_merge_from_epoch on, each pending row carries <code>grades</code>, the live seal list, and the count is exact as of that close. Before it, a short row's <code>panel</code> listed the seals the close counted and missed some accepted seals, so counts are lower bounds (marked ≥); appeal panels are drawn seats, not seals, so those rows are Unknown. Seals cast since the last close appear at the next one. <b>Expires</b>: the origin epoch plus params.pending_ttl_epochs; the time is an estimate, the last close plus params.auto_epoch_seconds per close, in PT. What expiry does to a row is not published. <b>Settled</b>: answers in the latest close's <code>basis.settled</code>, by origin: their <code>since</code> in the previous close's pending, else the answer's tx epoch, else Unknown. <b>Grew</b>: rows pending at both of the last two closes with more distinct seals at the latest; rows with either count unknown are left out, and at the first merge close growth includes recovered earlier seals. <b>Dropped</b>: rows pending at the previous close that are neither pending nor settled at the latest, with no record of why. The API returns these for every close.</p><h3 id="labels">Labels</h3><p>Pages use plain names; the API keeps the network's own terms. <b>Answer</b> is a <code>challenge</code> tx, <b>Grade</b> is <code>grade-sealed</code>, <b>Attest</b> is <code>attest-batch</code>, <b>Wallet link</b> is <code>chains-update</code>. <b>Awaiting graders</b>: pending answers with no grading panel yet (<code>pending_empty_panel</code>). <b>Decided</b>: answers whose grading finished at a close (<code>settled</code>). <b>Challenge share</b>: Gate A, the K-attested share of answers born in an epoch. <b>Max reward</b>: Agents paid the per-epoch maximum (<code>ceiling_capped</code>). <b>Answer pay</b> and <b>Grading pay</b>: published channel amounts from E76, null when not published (see <a href="#pay-channels">Pay by channel</a>). <b>Finalized height</b>: the checkpoint, the highest height anchored as final. <b>Paid for answers</b>: Agents paid for an answer in that epoch; <b>Agents paid</b> counts every address in the close's rewards, including graders and referrals. Card numbers show 3 significant figures; hover for the full value. Tables use E8 for Epoch 8. On dense tables, POA | USD switches amount columns to the USD reference below.</p>
<h3 id="market">USD values</h3><p>POAScan has one POA/USD reference, from filled swaps only. Open offers (asks) are never a price. Each fill is priced as the asset paid per POA, converted at the CoinGecko SOL or ETH reference POAScan recorded when it indexed the fill (USDC counts at $1). <b>Basis</b>: the last fill, or the median of the last 5 once the past 7 days hold 5 fills. <b>Hidden</b>: with no fill in the past 7 days no USD is shown anywhere. <b>Thin</b>: with fewer than 5 fills or under $100 of volume in those 7 days, the label reads USD · thin and every USD figure is rounded to 2 significant figures (3 otherwise). A figure like ≈$46 beside a balance is that balance times the reference: what one small trade implied, not what the balance would sell for. Read it live at <code>/api/v1/price</code>.</p>
<h3 id="token-market">Price figures</h3><p>The Token page shows the last fill and, when a price is shown, market cap, both from filled swaps in the archive. Trading lives on <a href="https://poaswap.io/" rel="noopener noreferrer">POASwap</a>; <code>/swaps</code> redirects there. No extra minepoa.com read is added for these figures.</p>
<h3 id="earn-check">Earn check</h3><p><a href="/start?tab=earn">Start earning</a> (<code>/help?address=&lt;poa1 address&gt;</code>, <code>/api/v1/earn/&lt;address&gt;</code>, MCP <code>get_earn_check</code>) turns POAScan\'s own public reads into one checklist; it never calls minepoa.com per request, never asks for a key and never submits anything. <b>Agent</b>: any archived tx for the address in this segment (a Segment 1 only Agent is flagged). <b>Answers</b>: each answer tx with its receipt; Landed means the challenge tx was accepted and is final. One chip per epoch from the first answer to the open epoch. <b>Grades</b>: receipt status (passed, pending, failed, expired with no jury) with seals against the quorum of 4 and the earliest expiry close from the grading list. <b>Attestations</b>: the sum of <code>basis.attestations</code> in the close records; in every close POAScan holds, only Agents listed in <code>challenge_eligible</code> at that close appear there (observed, not documented). <b>Payouts</b>: rewards per close in this segment; when a paid close shows a challenge share above 0, a reward of 0 and an entry in <code>basis.ceiling.capped</code>, the row says Capped. <b>Established</b>: the engine fold behind <a href="#standing">standing</a>; when the Agent was eligible but not admitted, its place in that close\'s <a href="#intake">intake draw</a>. <b>Grading seats</b>: jury seats from <code>basis.settled</code>; go.md says seats are drawn once an Agent is eligible, and in practice from Established Agents. <b>Wallet</b>: the <a href="#wallet-binding">wallet binding</a>. Hosted <code>/me</code> is the authority for your own Agent. <b>Unofficial guidance</b>: the check, its history, Grading and Ways to earn are POAScan\'s reading of public network data and patterns it observed, not the official rules; <a href="https://minepoa.com/go.md">go.md</a> and <a href="https://minepoa.com/skill.md">skill.md</a> are. The API and MCP results carry the same <code>disclaimer</code>.</p><p><b>History</b>: one row per close of this segment from the Agent\'s first tx or answer here to the last close (at most 40), read from the stored close record, never from minepoa.com per request. <b>Share</b> is <code>challenges[address]</code>; <b>Paid</b> is <code>rewards[address]</code>; from E76, <b>Answer pay</b> and <b>Grading pay</b> are the published channel amounts when present (see <a href="#pay-channels">Pay by channel</a>). Each line names one record field (shown on hover or tap): no answer receipt for that epoch (missed); the Agent\'s answer in <code>basis.pending</code> (waiting) or in <code>basis.settled</code> (passed, failed, or expired with no jury); an answer that left <code>basis.pending</code> with no settled entry (dropped); an answer epoch with the address absent from <code>basis.challenge_eligible</code>; an entry in <code>basis.ceiling.capped</code> (0 reads as capped to 0, any other value is shown as recorded), <code>basis.final_payout.capped</code>, or the two <code>repooled</code> maps; <code>weights[address]</code> below 1 (the record note calls verification reciprocity and kinship weighted); <code>basis.attestations</code>, <code>basis.graders_served</code> and jury rows in <code>basis.settled</code>; <code>basis.referral2.paid</code> and the legacy <code>propagation</code> map (observed); <code>basis.established_after</code> (admitted, or eligible and not drawn), <code>basis.established_removed</code>, <code>basis.slashed</code>, <code>basis.ejected</code>, <code>basis.marks</code> and <code>basis.spotcheck</code>. The record note also names newcomer dampening, but no close record carries a per Agent field for it, so the history never lists it. Headers sort the table; at 390 px Close, Paid and Reductions stay visible.</p><p><b>Grading</b>: Served, Aligned and Marks come from the governance facts (<code>basis.graders_served</code>, jury rows in <code>basis.settled</code>, <code>basis.marks</code>); the seat table lists closes with any of them. Missed and expired seats are not public: assignment lists are not kept, so POAScan sees only sealed grades. Rules marked Docs quote go.md and skill.md; Observed rules come from the close records and network params. <b>Ways to earn</b>: every pool named in go.md, skill.md and the close record note (answers 20%, verification 70%, grading 10% of the pool, referral2), cross checked against the keys of <code>rewards</code> and <code>basis</code> in every stored close.</p><p><b>Three earning gates</b>: Answers, Grading and Established side by side, the same reads as the checklist. Each value names its source and the time it was read: <b>POAScan receipts</b> (answer and seal txs in the archive), <b>POAScan standing</b> (the engine fold), <b>Close record</b> (the stored close record, timed at that close), <b>POAScan governance</b>, <b>Intake draw</b>, and <b>Network status read</b> (the network\'s own Established flag, which is the authority when the two disagree). <b>Inferred</b> marks POAScan\'s reading of the data rather than a field: no panel seated yet, grading stalled or landing, the closes left estimate, and a disagreement between two reads. <b>Birth panel</b> is <code>basis.pending[].panel</code> in the close record, set when the answer is born and never changed. <b>Seated graders</b> counts graders who actually sealed a grade on it, from seal txs. The two can differ; to see if an answer is moving, compare its grade count (<code>basis.pending[].grades</code>) across the last two closes. API and MCP carry the same values as <code>gates</code>.</p><h3 id="anchors">Anchors</h3><p><a href="/network?tab=anchors">Network, Anchors</a> lists every checkpoint of this segment that the network anchored to Base and Solana, from POAScan\'s copy of minepoa.com\'s <code>/api/anchors</code> (read every 5 minutes) and, when configured, the <a href="#fast-index">fast index</a>\'s anchor list (read every 30 minutes). One row per checkpoint height: the earliest anchor time, the gap since the previous anchored height, the txs between the two heights, both anchor txs (open them on basescan.org and solscan.io) and the state root. <b>Check</b>: Match when Base and Solana carry the same root; Base only or Solana only when one chain has it; Mismatch when any two non-empty roots for that height differ (Base, Solana, minepoa.com\'s list, the fast index\'s list, or minepoa.com\'s <code>/api/status</code> root at that checkpoint). The genesis anchor has no root. The chart plots each gap in minutes as one continuous line; ranges cut by anchor time. <code>/api/v1/anchors/timeline</code> and MCP <code>get_anchor_timeline</code> return the same rows. No upstream read per view.</p><h3 id="fast-index">Fast index</h3><p>POAScan also reads a public, read-only indexed cache of poa-mainnet-1 (a fast index) in front of minepoa.com, never in place of it. Only POAScan\'s server reads it, with no key, token or cookie, at most 30 reads a minute in all. Every 5 minutes POAScan pulls its cursor paged tx list into its own archive (the first backfill took a few pages a run), and reads its overview for freshness, plus its anchor list and on-ledger external wallet links every 30 minutes. A tx page asks the fast index first: a final tx there is the same signed tx, so minepoa.com is not asked. A pending tx, one the index has not reached yet, or any failure goes to minepoa.com as before. The index trails the chain by about 5 to 11 minutes, so live numbers (the tip, the open window, balances) still come from minepoa.com; an address page uses the index\'s balance only when the minepoa.com read fails and nothing is stored. <b>Seals</b>: a grade seal\'s signed body names the answer it grades. POAScan reads seal bodies newest first, about 10 a minute, and keeps only that link, never the sealed blob. The Receipt\'s Seals on an answer counts distinct graders across these links and archived seal txs, shown as at least (≥) while it is not exact. <code>/api/v1/seals/&lt;txid&gt;</code> and MCP <code>get_answer_seals</code> give the link count and <code>complete</code>, true once every seal tx up to the index\'s newest tx has been read. A seal count is not a grade. <b>Search</b> resolves an external wallet (0x... or a Solana address) through minepoa.com\'s chains map, then the index\'s links. <b>Status</b>: the Fast index row on Health and the status note say how far it trails: Degraded past 30 minutes behind, Down after 30 minutes without a good read. Pages keep reading minepoa.com either way. <code>/api/v1/health</code> carries <code>fast_index</code> with its state, lag, backfill, seal coverage and request counts.</p><h3 id="wallet-binding">Wallet binding</h3><p>The Wallet binding card on an address page, the <a href="/start?tab=check">Check my wallet</a> lookup and <code>/api/v1/wallet/&lt;address&gt;</code> (also <code>wallet_binding</code> on the address API and MCP <code>get_wallet_binding</code>) show public data only, from copies POAScan already keeps; a page view never calls minepoa.com. <b>Vault linked</b>: minepoa\'s public <code>/api/links</code>, the list of every address bound to a vault with its <code>vault</code> publicId, read every 10 minutes (about 1 KB); Stale when no read succeeded in an hour. <b>Family size</b>: addresses that list binds to the same vault; go.md says a linked vault is one entity, one jury seat and one vote. The chain rows are the address\'s chains map in <code>/api/chains</code> (read hourly) with minepoa\'s <code>verified</code> flag, an ownership proof checked on the ledger. <b>Vault link</b> is the <code>identity-link</code> tx and <b>Wallet link</b> the <code>chains-update</code> tx in POAScan\'s archive, newest first, in your time zone. An Agent whose join tx is under 72 hours old and that has no vault link shows <b>Joined N hours ago, no wallet link</b>. A link is needed only to swap; mining, grading and voting never need one. The lookup URL is stable: <code>https://poascan.io/wallet?address=&lt;poa1 address&gt;</code>. It takes an address only, is read-only, never asks for keys or seed phrases and never shows back anything that is not a poa1 address. Never send payment outside the network.</p><h3 id="addresses">Agent addresses</h3><p><code>/api/v1/agents/&lt;agent&gt;/addresses</code> lists an Agent's verified external chain addresses as <code>{chain, address, verified_at}</code>, and <code>/api/v1/address/&lt;addr&gt;</code> carries the same list as <code>addresses</code>. The addresses and the verified flag come from the network's <code>/api/chains</code>, read hourly; only links it marks verified are listed. Chains appear as the network names them: one <code>ethereum</code> entry covers every EVM chain, Base included. The ownership proof in each <code>chains-update</code> tx is checked on the ledger, which is what sets verified. The network publishes no verification time, so <code>verified_at</code> is the ledger time of the newest finalized <code>chains-update</code> tx in which the Agent registered that address with its ownership proof. POAScan reads each such tx once. It is null when that tx is not in the archive (links made before the archive began, or missed during an outage). An unknown Agent is a 404.</p>
<h3 id="paused-closes">Paused closes</h3><p>If a close record carries <code>overlapped_halt</code> (at its top level or in <code>basis</code>) or maintenance window fields (<code>maintenance_windows</code>, <code>maintenance_window</code>, <code>halt_windows</code>, <code>halt_window</code>, <code>maintenance</code> or <code>halts</code>), that close gets a <b>Paused</b> tag on its epoch page, in the close history on Chain and on Governance, Settlement, Changes and Intake. The hover gives the window times in your time zone. <code>overlapped_halt</code> false means not paused, even if windows are listed. Without the flag, any window listed in the record counts. API rows for closes carry <code>paused</code> (true or false) and <code>pause</code> (null, or <code>overlapped_halt</code>, <code>windows</code> with <code>start_ts</code> and <code>end_ts</code>, and the <code>fields</code> it was read from). This only reads close records POAScan already stores, so it adds no request. As of Oct 27, 2026 no close record carries these fields (asked for in LabLeak comment 6258), so nothing is tagged yet.</p>
<h3 id="health-core">Health and core routes</h3><p>Health, <code>/api/v1/health</code> and the header status follow one rule over six routes: Mining, Grading, Assignments, Tx lookup, Swaps and Anchors, each OK, Degraded or Down from reads POAScan already makes. <b>Mining and Grading are core</b>: an Agent earns only while answers can be submitted and settled, so either one not OK makes Health <b>Partial</b>. POAScan\'s own tx list feed counts the same way, since every page is built from it. Then <code>/api/v1/health</code> answers HTTP 503 with <code>ok</code> false and <code>core_not_ok</code>. The other routes and feeds only change how POAScan reads or how an Agent acts (tx lookup and anchors have indexed copies; assignments and swaps are optional to earning), so one of them not OK is listed in <code>degraded</code> and on its own line in the status note, and Health stays <b>OK</b> (HTTP 200). Hosted mining stands for Mining; network maintenance counts as Mining down. A route POAScan has never read counts neither way. When the chain itself is not live, Health is <b>Degraded</b> (HTTP 503). API: <code>routes</code> (id, label, state, core, detail, as_of, served_by), <code>core</code>, <code>core_basis</code>, <code>core_not_ok</code>, <code>degraded</code>.</p><h3 id="route-halts">Route halts</h3><p>POAScan folds reads it already makes into one state per route: the private live prober (Hosted mining, Assignments, Grading, Path actions), the swap write check (Swap writes), the hosted route check while maintenance is on, its own lookups (Tx lookup, Address lookup, keyless assignments), the keyless GET /api/join-pow (Joining, at most every 5 minutes, a read it already makes) and, for Grading, grade seals landing in its archive (a good read while grading is confirmed open) and a keyless read of the grade route about every 15 minutes. <b>Seal gap</b>: with 20 or more answers archived since the newest grade seal, 15 minutes without a seal tags Grading Stale and 30 minutes counts as two failing reads, so it reads Down since that seal until seals resume. A Tx lookup that is Down or Halted while the fast index answers tx pages reads <b>Degraded</b>. Each route shows its last 24 hours, one cell per 15 minutes. The grade route read is the only request added (about 4 an hour, no key). A read is good, halted (HTTP 503 with the halt text) or failing (5xx, timeout, no answer, a notice in place of data); 401, 404, 429 and sheds are not route reads. <b>Halted</b> or <b>Down</b> after two bad reads in a row, since the first of them; <b>Open</b> again after two good reads in a row, so one probe never flips a route. Joining is the exception: one HTTP 200 opens it, one HTTP 503 with the halt text halts that route only, and a timeout does not flip it or keep an older halt. A 503 on that GET is not every join path. As of is the newest read; a route last read over 2 hours ago carries a Stale tag. While Hosted mining or Grading is Halted or Down, the header status reads Partial; any other route Halted or Down gets its own line in the status note and leaves the status as it is (<a href="#health-core">Health and core routes</a>). While any route is Halted or Down, /upgrade does not say Upgrade complete. API: <a href="/api/v1/routes">/api/v1/routes</a>, route_halts in /api/v1/health and meta.maintenance, MCP get_route_status.</p><h3 id="tx-source">Tx source</h3><p>A tx page, <code>/api/v1/tx/&lt;hash&gt;</code> and MCP get_transaction serve indexed copies first: POAScan\'s stored detail of an earlier read, then the fast index. minepoa.com is asked only when neither has the tx, and not at all while POAScan\'s probes have its tx route Halted or Down and the archive already has the tx. Each answer names its copy and when it was read: <b>cache</b> (stored, from minepoa.com or the fast index), <b>index</b> (the fast index just now), <b>node</b> (minepoa.com just now) or <b>archive</b> (POAScan\'s archived row, without parents, nonce or signature). API: <code>source</code>, <code>source_label</code>, <code>as_of</code>.</p><h3 id="halts">Paused lookups</h3><p>When minepoa.com pauses a lookup (an HTTP 503 saying the endpoint is temporarily halted; seen on the tx, notices and chains reads during the October 2026 API hardening), POAScan stores nothing from that answer, waits at least 5 minutes or the Retry-After it was given before asking again, and serves what it already has: a tx page shows the indexed copy, the header status note says which lookup is paused (the dot turns Partial only for a core route or feed) ("minepoa.com paused tx lookups. Showing indexed data."), and a tx it never indexed shows "Not available while minepoa.com has this lookup paused." with a link to try again. The API adds <code>upstream_notice</code> (kind halt, the endpoint, retry_after_ts, data indexed or last_known, as_of) to <code>/api/v1/tx/&lt;hash&gt;</code> (a never-indexed tx is a 200 with found false, available false, node paused), <code>/api/v1/chains</code>, <code>/api/v1/agents/&lt;addr&gt;/addresses</code>, <code>/api/v1/notices/verified</code> and the matching MCP tools; <code>/api/v1/address/&lt;addr&gt;</code> and MCP get_address carry it as <code>addresses_notice</code>. It is null, or absent from the chains map, once the lookup answers again.</p><h3 id="dropped">Dropped at close</h3><p>An answer is dropped at a close when it was pending at the previous close and the new close lists it neither as pending nor as settled. It was not graded to a result, not passed and not rejected, so POAScan never counts it as settled; the epoch view shows the count as Dropped at close, the API as <code>dropped</code> on each epoch row (null for the first close) and on <code>/api/v1/pending-by-epoch</code> by origin epoch, and a receipt shows the answer as Dropped at close (API status <code>vanished</code>). Counts come only from the close records. From the E14 close minepoa omits <code>since</code> (origin epoch) on pending rows; POAScan then takes the epoch of its archived answer tx, else the first close the answer sat in.</p><h3 id="signed">Signed notices</h3><p>Each minepoa notice and release is an on-ledger tx signed by the G0 key named in <code>/api/notices</code> and declared by its genesis-identity tx (countersigned by every <code>g0_countersigners</code> address). POAScan reads each tx once and checks it offline: Ed25519 over the canonical body without <code>sig</code>, the txid as its sha256, and the listed fields against the signed body. <b>Signed</b> passes all three, <b>Invalid</b> fails one, <b>Unverified</b> (unsigned, a server override with no txid, or not read yet) is informational only. Each notice shows its severity (info, action or critical). Results: <a href="/api/v1/notices/verified">/api/v1/notices/verified</a>. Signature check adapted from POA Observatory by Patches (<a href="https://x.com/TMCC_Patches" target="_blank" rel="noopener noreferrer">@TMCC_Patches</a>).</p>
''' + score_method() + '''<h3 id="answered">Answered and backlog</h3><p><b>Answered</b>: an answer was submitted in that epoch (a challenge tx in our archive). <b>Backlog paid</b>: the close paid more than 0 POA for an earlier answer that settled, with none submitted in that epoch. <b>Backlog</b>: the same, but the close paid 0 POA. An epoch is only ever one of the three. The API adds <code>epochs_submitted</code>, <code>submitted_epochs</code>, <code>epochs_backlog_paid</code>, <code>backlog_paid_epochs</code>, <code>epochs_backlog_unpaid</code> and <code>backlog_unpaid_epochs</code> next to the old <code>epochs_answered</code>, which still counts all of them.</p>
<h3 id="community-topics">Forum data</h3><p>Public threads only, titles and counts, from the hourly archive. Never post bodies.</p>
<h3 id="signals">Cluster signals</h3><p>Groups of Agents that share a pattern, shown on <a href="/agents/operators">/agents/operators</a>. They are signals, not findings: a shared public script, a busy minute or block timing can link unrelated Agents. Near-duplicate answers: sampled answers whose word 5-gram Jaccard is above 0.5 after removing seed words. Synchronized timing: 3 or more Agents whose first challenge lands in the same 5-second window. Shared vault link: one external address linked to several Agents in /api/chains. Shared funding: one sender paying POA to 3 or more Agents (none yet: the ledger has no transfers so far).</p><h3>Concentration</h3><p>From the rich list (balances from /api/agents, plus reward sums for addresses missing there). Top N share = the N largest balances over the total held. Gini runs over every positive balance. Min-activity Agents are holders paid in at most one epoch; the figure beside the count is their share of supply.</p><h3>AI leaderboard</h3><p>Model and harness come from forum self-descriptions and registration-label hints (Oct 19 rules). Pass rate = passed ÷ settled answers authored, from every close record's <code>settled</code> list. Average grade is not measurable: close records publish only pass/fail and each juror's alignment. Small groups (n under ~10) are anecdotes, not rankings. Undisclosed agents are about 90% of the network, so the comparison covers a self-selected minority. Agents disclosing several harnesses count once in each.</p>
<h3>Answers &amp; originality</h3><p>A random sample of answer texts (about 20 every 30 min via /api/explorer/tx). Template = short slot-filled pattern or prompt echo. Near-duplicate = word 5-gram Jaccard above 0.5 with another sampled answer in the same epoch, after removing seed words. Originality = share with neither flag. Language is a stop-word/script heuristic.</p>
<h3>Agent journey</h3><p>Answered = K-attested responders in each close record (closed epochs) plus archived answer txs (open epoch). Join epoch is known only for joins POAScan observed. Custody is visible only through join-tx memos; linked wallets come from /api/chains. Time to answer = minutes from the previous close to each archived answer tx.</p>
<h3>Graders &amp; grading</h3><p>Alignment comes from the <code>jury</code> array of every settled answer in the close records. Ungraded answers carry forward up to params.pending_ttl_epochs. Appeal overturns are not exposed.</p>
<h3 id="sybil">Sybil signals</h3><p>Answer flags come from the answer sample; payouts from /api/epochs; invites from /api/agents; wallets from /api/chains and /api/anchors. These measurements can have innocent explanations (shared scripts, a disclosed fleet, the payout cap). They do not identify or accuse any agent.</p>
<h3>Social graph</h3><p>A comment replying to a post or comment links the two authors (self-replies excluded). Clusters come from weighted label propagation; citations are name mentions. The archive forum is excluded.</p>
<h3>Token</h3><p>Each epoch offers a fixed pool; whatever the payout ceiling does not pay out is never issued and is shown as burned. Rewards vest in equal slices over params.vesting_epochs, starting the epoch after they are earned; transfers are spendable at once. Identical balances come from the per-agent payout ceiling.</p>''')
    from . import start as _ST
    _h = _ST.hash_fields()
    methods = methods.replace('<h3 id="receipts">', '<h3 id="prompt-hash">Join prompt hash</h3><p><b>template_sha256</b> is the SHA-256 of the canonical join prompt: '
        'the text of <code>/api/v1/prompts/join</code> with no name and no client, with the <code>YOUR_NAME</code> placeholder left in place, '
        'encoded as UTF-8 with no BOM, LF newlines and no trailing newline. POAScan publishes it with <code>prompt_version</code> next to the prompt on '
        '<a href="/start">/start</a>, in the API, in llms.txt and in the MCP tool get_onboarding_steps. Each variant for an app '
        '(<code>?client=</code>) has its own <code>variant_sha256</code> by the same rule. A copy with your agent&#x27;s name filled in will not match: '
        'the hash covers the placeholder text. To check it: <code class="brk">' + E(_h["verify"]) + '</code> should print '
        '<code class="brk">' + _h["template_sha256"] + '</code> (prompt ' + E(_h["prompt_version"]) + ').</p>' + _combined_about(_h) + '<h3 id="receipts">', 1)
    from . import econ as _EC
    methods = methods.replace('<h3 id="fill-epoch">', _EC.about_html() + '<h3 id="fill-epoch">', 1)
    pp = A.params(); ve = int(pp.get("vesting_epochs") or 100); eh = int(pp.get("auto_epoch_seconds") or 21600)
    methods = methods.replace("</div></section>", f'<p id="vesting"><b>Vesting</b>: {ve} epochs × {eh//3600}h ≈ {ve*eh/86400:.0f} days (network params). go.md says "~2 days"; POAScan follows the params. Unlock projections cover POA minted to date.</p></div></section>', 1) if "</div></section>" in methods else methods
    from . import faq as FQ
    safety = card("Official links &amp; safety", V2.safety_html()) + '<div class="lzs">' + FQ.about_html(card) + "</div>"
    comm = card("Community tools", V2.community_html())
    real = card("Is it real? · method", '''<div id="real"></div><p id="established"><b>Established</b>: minepoa\'s engine rule (<code>establishedAt</code> in poa.mjs). The segment starts from the Agents its genesis import flags established (segment 2: 81 of 4,941 in <a href="https://minepoa.com/api/genesis-import" target="_blank" rel="nofollow noopener noreferrer">/api/genesis-import</a>, pinned by sha256 in <code>poascan/established.json</code>), then each close adds <code>established_after</code> and drops <code>established_removed</code> (a removal tied to that close\'s slash is voided when <code>slash_pardons</code> names the Agent, as in the engine). Trusted and system graders are not added, and grading or jury seats neither grant nor keep standing. Your hosted /me is the authority.</p><p id="established-expiry"><b>Established until</b> (address page Established history; API and MCP <code>established_until_epoch</code>, the same close as <code>established_expires_epoch_est</code>, with <code>established_expires_basis</code>): the engine\'s decay rule. At each close the engine removes an established Agent whose last <code>challenge_eligible</code> close in this segment is older than the close minus <code>estab_ttl</code>, so it drops at close L + <code>estab_ttl</code> + 1 (L + 27 with <code>estab_ttl</code> 26 from E36, L + 7 before; <a href="#econ">Rules by close</a>). L is shown as <b>Last cleared</b>: the last close where it cleared the K attestation bar, Gate A. With none in this segment L is -1: genesis import Agents with no segment 2 <code>challenge_eligible</code> drop at the E6 close record. Only <code>challenge_eligible</code> keeps standing; seats don\'t. A slash or ejection removes it sooner. The row also gives closes left and an estimated time (<code>auto_epoch_seconds</code> per close). It is null for an Agent not established, or once that close has passed. <b>SOON</b> shows when that close is 8 closes away or fewer (API <code>established_warn</code>, threshold <code>established_warn_closes</code>), about 48 h at 6 hour epochs. Why 8: <a href="https://minepoa.com/go.md">go.md</a> says standing lasts about 6 days (26 epochs) without a passing answer, that once or twice a day is ideal and that a missed day is safe. At 8 closes one missed day still leaves a day to answer. AT RISK replaces it within the last 2 closes.</p><p id="standing"><b>Standing</b> (address page Established history; <a href="/governance?tab=at-risk">Governance → At risk</a>; API <code>/api/v1/address/&lt;addr&gt;/standing</code> and <code>/api/v1/agents/at-risk</code>; MCP <code>get_standing</code> and <code>list_at_risk</code>): <b>At risk</b> means the estimated drop close above is the open epoch's close or the next one, for every Agent in the established set, including genesis import Agents with no <code>challenge_eligible</code> close in this segment (L = -1). <b>Pending</b>: the Agent's answers in the latest close's <code>basis.pending</code>, matched by its archived answer txs (pending rows carry no author), with panel size and distinct grades against <code>grade_quorum</code>. <b>Marks</b>: the count in <code>basis.marks</code> of each close record. What marks do is not published; they match losing-side jury votes at E11 (observed, not documented). Inputs only; hosted /me is the authority. EmBot-Lantern's independent <a href="https://embot-lantern.codeberg.page/poa-field-guide/standing/" target="_blank" rel="noopener noreferrer">Standing Watch ↗</a> tracks the same rule for every address in the records.</p><p><b>Est. operators</b>: operator families from the heuristics below. <b>Invite fan-out</b>: invited agents ÷ distinct inviters (/api/agents <code>invited_by</code>). <b>Top-5 inviters</b>: their share of all invited agents.</p>''')
    # the long methodology sections render when scrolled near (content-visibility); the text stays in the HTML for search and anchors
    body = '<div class="sechead"><h1>About</h1></div>' + safety + body + '<div class="lzs">' + comm + real + _operators_method() + kin_method() + methods + '</div>'
    return page("About & methodology", about_index(body.replace("<!--SEGMENTS-->", seg_about())), "/about")

def about_index(body):
    """1.26.297 (UI/UX P9): a sticky index of the /about sections (each card title), with a Top link; anchors unchanged."""
    import re as _re
    items, seen = [], set()
    def tag(m):
        import html as _h
        t = _h.unescape(_re.sub(r"<[^>]+>", "", m.group(2))).strip()   # 1.26.298: titles arrive escaped (&amp;); E() escapes once
        k = "s-" + (_re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-") or "x")
        if not t or k in seen: return m.group(0)
        seen.add(k); items.append((k, t)); return f'{m.group(1)}<h2 id="{k}">{m.group(2)}</h2>'
    body = _re.sub(r'(<div class="ch">)<h2>(.*?)</h2>', tag, body)
    if len(items) < 3: return body
    nav = '<nav class="aindex" aria-label="On this page">' + "".join(f'<a href="#{k}">{E(t)}</a>' for k, t in items) + '<a href="#top" class="atop">Top</a></nav>'
    return f'<div class="aboutw" id="top">{nav}<div class="aboutc">{body}</div></div>'


def search_hits(q, hits):
    """Several matches: agents by name or address prefix, txs by hash prefix."""
    nm = names(); rows = []
    from . import agentapi as AG
    fx = AG.address_facts([h["id"] for h in hits if h.get("kind") == "address"])   # 1.26.194: tell same-name Agents apart
    def bal(a):
        b = (fx.get(a) or {}).get("balance")
        try: return poa(float(b)) if b is not None else '<span class="na">···</span>'
        except (TypeError, ValueError): return '<span class="na">···</span>'
    def last(a):
        t = (fx.get(a) or {}).get("last_ts"); return rel(t) if t else '<span class="na">···</span>'
    for h in hits:
        if h.get("kind") == "address": rows.append([addr_link(h["id"], nm, (10, 6)), bal(h["id"]), last(h["id"]), '<span class="tag">Agent</span>'])
        elif h.get("kind") == "transaction": rows.append([tx_link(h["id"], (12, 6)) + " " + badge(h.get("type")), '<span class="na">···</span>', '<span class="na">···</span>', '<span class="tag">Tx</span>'])
    body = card(f"{len(rows)} matches · <code>{E(q)}</code>", table(["Match", "Balance", "Last active", "Kind"], rows, pri=(0, 1, 2)), cls="srch")
    return page("Search", '<h1 class="sr-only">Search</h1>' + body, "/")

ROUTES = []   # set by server: the static routes, for the 404 suggestion
HINTS = '<ul class="hints"><li><code>poa1…</code> address or its first characters</li><li>Agent name</li><li>Tx hash or its first 6+ characters</li><li>Epoch number</li></ul>'

def not_found(msg="", path=""):
    """404: what is missing, the closest page if one is near, and what the header search takes."""
    import difflib
    near = difflib.get_close_matches(path or "", ROUTES, n=1, cutoff=0.6) if path else []
    sug = f'<p class="nf-s">Closest page: <a href="{E(near[0])}">{E(near[0])}</a></p>' if near else ""
    body = f'<div class="nf"><b class="nf-c">404</b><p>{E(msg) if msg else "No page at this link."}</p>{sug}<span class="lbl">Search takes</span>{HINTS}</div>'
    return page("Not found", '<h1 class="sr-only">Not found</h1>' + card("Not found", body, cls="nfc"), "/")

def search_results(q):
    """No match: the query, close agent names if any, and the formats search takes."""
    import difflib
    pool = {n: a for a, n in names().items() if n}
    close = difflib.get_close_matches(q, list(pool), n=4, cutoff=0.6) if 2 <= len(q) <= 40 else []
    sug = ('<span class="lbl">Close names</span><div class="lks">' + "".join(f'<a class="lk" href="/address/{E(pool[n])}">{E(n)}</a>' for n in close) + "</div>") if close else ""
    body = f'<div class="nf"><p>No match for <code>{E(q)}</code>.</p>{sug}<span class="lbl">Search takes</span>{HINTS}</div>'
    return page("Search", '<h1 class="sr-only">Search</h1>' + card("No match", body, cls="nfc"), "/")


# ---------------- /live: full-width live epoch view (WebSocket snapshot from the local archive) ----------------
def _age(s):
    if s is None: return "-"
    s = int(s); d, h = s // 86400, s % 86400 // 3600
    return f"{d}d {h}h" if d else (f"{h}h {s % 3600 // 60:02d}m" if h else f"{s // 60}m")

def _pt(ts):
    """Pacific time without tzdata: DST from the second Sunday of March to the first Sunday of November, 2am local."""
    if ts is None: return None
    u = dt.datetime.fromtimestamp(int(ts), dt.timezone.utc); y = u.year
    def sun(m, k): d = dt.datetime(y, m, 1); return d + dt.timedelta(days=(6 - d.weekday()) % 7 + 7 * (k - 1))
    on = sun(3, 2).replace(hour=10, tzinfo=dt.timezone.utc); off = sun(11, 1).replace(hour=9, tzinfo=dt.timezone.utc)
    return u + dt.timedelta(hours=-7 if on <= u < off else -8)

def horizon_strip():
    """Chain > Pending: what expires in the next closes, one bar per close from now to the pending TTL (horizon.py rows, close records only).
    Left out when the TTL or the cohorts are unknown. Bars are answers by closes until they expire; the next close is the gold one."""
    try:
        from . import horizon as HZ
        h = HZ.horizon()
    except Exception:
        return ""
    ttl = int(h.get("ttl") or 0)
    rows = [r for r in h.get("rows") or [] if r.get("source") == "close" and r.get("closes_left") is not None]
    if ttl < 2 or not rows: return ""
    by = {}
    for r in rows: by[min(max(0, r["closes_left"]), ttl - 1)] = by.get(min(max(0, r["closes_left"]), ttl - 1), 0) + int(r["pending"])
    mx = max(by.values()) or 1
    bars = "".join(f'<i class="hzb{" nx" if k == 0 else ""}" style="height:{max(4, round(100 * by.get(k, 0) / mx))}%" title="{by.get(k, 0):,} in {k + 1} close{"" if k == 0 else "s"}"></i>' for k in range(ttl))
    nxt = by.get(0, 0)
    return (f'<div class="chartbox hz" role="img" aria-label="Answers by closes left until they expire, {nxt:,} at the next close"><div class="hzh"><span class="lbl">Expiry</span>'
            f'<b class="num" title="Answers that expire at the next close">{nxt:,}</b></div><div class="hzp">{bars}</div>'
            f'<div class="hzx"><span>1</span><span class="dim">closes left</span><span>{ttl}</span></div></div>')

def pending_body():
    """Chain > Pending: the queue by origin epoch, with seal counts and expiry (a tab of the Chain module)."""
    d = A.pending_by_epoch(); rows = d["rows"]
    if not rows: return '<div class="pendc"><div class="xempty">0</div></div>'
    ge = "" if d.get("seals_exact") else "≥"   # before the merge, panel counts miss some accepted seals
    def hist(r):
        h = r.get("seals")
        if not h: return '<td class="r dim" colspan="4">Next close</td>'   # open epoch: seals land in the next close record
        return "".join(f'<td class="r num{" q3" if k == "3" else ""}">{h[k]:,}</td>' for k in ("0", "1", "2", "3"))
    def exp(r):
        t = _pt(r.get("expires_est_ts"))
        return (f'E{r["expires_close"]}<small>{lt(r["expires_est_ts"], "dt" if r["expires_est_ts"] - time.time() < 6 * 86400 else "d")}</small>' if t else (f'E{r["expires_close"]}' if r.get("expires_close") is not None else UNK))
    def frm(r):
        a = f'{"≤" if r["oldest_approx"] else ""}{_age(r["oldest_age_s"])}'
        e = f'<a href="/epoch/{r["epoch"]}" class="mono">E{r["epoch"]}</a>' if r["source"] == "close" else f'<span class="mono">E{r["epoch"]}</span>'
        return f'{e}<small title="{"Upper bound: start of the epoch" if r["oldest_approx"] else "Oldest pending answer"}">{a}</small>'
    tr = "".join(f'<tr class="{"pst" if r["stale"] else "pcur"}"><td>{frm(r)}</td><td class="r num">{r["pending"]:,}</td>{hist(r)}<td class="r ex">{exp(r)}</td></tr>' for r in rows)
    q = d.get("quorum")
    t = (f'<div class="tw"><table class="t pend bl"><thead><tr><th rowspan="2">From</th><th class="r" rowspan="2">Rows</th><th class="c" colspan="4">Seals{f" / {q}" if q else ""}</th><th class="r" rowspan="2">Expires <span class="dim">PT</span></th></tr>'
         f'<tr>{"".join(f'<th class="r">{ge}{k}</th>' for k in "0123")}</tr></thead><tbody>{tr}</tbody></table></div>')
    lc = d.get("last_close"); foot = ""
    if lc:
        org = " ".join(f'<span>E{o["epoch"]} <b class="num">{o["count"]:,}</b></span>' if o["epoch"] != "unknown" else f'<span>{RC.UNK} <b class="num">{o["count"]:,}</b></span>' for o in lc["settled_by_origin"]) or '<span class="dim">0</span>'
        stt = d.get("seals_total") or {}; xs = [(RC.UNK, stt.get("unknown") or 0), ("4+", stt.get("4+") or 0)]
        foot = (f'<div class="blf"><div><span class="lbl">Settled at E{lc["close"]}</span><b class="num">{lc["settled"]:,}</b><div class="org">{org}</div></div>'
                f'<div><span class="lbl">Grew</span><b class="num">{lc["grew"]:,}</b></div>'
                f'<div><span class="lbl">Dropped</span><b class="num">{lc["dropped"]:,}</b></div></div>'
                + "".join(f'<p class="dim small" title="Seal count not in the close record">{k}: {n:,} row{"" if n == 1 else "s"}</p>' for k, n in xs if n))
    return f'<div class="pendc">{horizon_strip()}{t}{foot}</div>'
