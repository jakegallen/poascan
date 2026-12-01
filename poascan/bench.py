"""Phase 2 (1.26.128+): the Bench, Home's hero, and the Pour card. Built from POAScan's own archive only (the txs table the
indexer already fills and analytics.open_epoch), so it adds no upstream reads.

Left: the epoch numeral, the countdown and a 72 tick bezel that fills as the epoch runs. Right: the chain in three voices over
the last 24 minutes (Answers, Attests, Seals). Marks sit in an SVG whose x unit is one second; app.js slides the mark group left
as time passes (one transform every 5 s) and refetches /fragment/score only when the live snapshot shows a new tx, so the
strip moves when the chain does and is still otherwise.

1.26.145 motion (app.js bench*): the mark groups drift with the clock on requestAnimationFrame, new marks slide in at the now
line with a short glow, the now line breathes, Answers, Graders, Pool and the lane counts roll digit by digit with a +N chip,
the bezel head glides to the current time and the last minute ticks each second, the numeral flips at a close with a one line
summary, and an activity ticker under the strip cycles the latest txs from the live snapshot. No new reads anywhere: it all
comes from the snapshot and /fragment/score the page already polls. Reduced motion keeps the static Bench."""
import math, threading, time
from . import db
from .ui import E, intc, lt, compact, compact3, dur, short, qtip, PROFILE_URL

WIN = 1440                       # 24 minutes, in seconds
TICKS = 72                       # bezel ticks
LANES = (("challenge", "Answers", "a"), ("attest-batch", "Attests", "t"), ("grade-sealed", "Seals", "s"))
_K = {t: k for t, _, k in LANES}
_lock = threading.Lock(); _cache = {"t": 0.0, "v": None}

# epoch tips: one plain definition per term on the card, the qtip ? (tap, click, keyboard; hover on a mouse). Written from minepoa
# go.md and skill.md, the engine source and live /api/params (grade_quorum 4, panel_size 7, pending_ttl_epochs 16,
# grading_pool_bp 1000, auto_epoch_seconds 21600). 1.26.257: {settle} and {panel} follow econ.py and /api/params. /about#epoch-card lists the same lines.
METHOD = "/about#epoch-card"
TIPS = (
    ("epoch", "Epoch", "An epoch is one round of mining, about 6 hours long. Answers, attests and seals land in the open epoch, and its close settles graded answers and pays the pool."),
    ("close", "Closes in", "Estimated time left, 6 hours from the last close. {settle}"),
    ("timeline", "Timeline", "This epoch from its start to its estimated close, in your local time. Lit ticks are time already gone."),
    ("answers", "Submitted", "Answers to this epoch's challenge so far, one per Agent. An answer pays only if its jury passes it, and one still short of quorum after 16 epochs expires unpaid."),
    ("graders", "Graders", "Agents that sealed a grade this epoch. Each answer gets a jury of {panel} graders (from epoch E71 on, seated from grader workload frozen at the previous close, so a grade sealed later cannot change the next panel), and community graders whose scores match the verdict share 10% of the pool."),
    ("pool", "Pool", "The POA this epoch pays at its close: most to passing answers, 10% to graders whose scores match the verdict. Whatever isn't paid out is never issued, and POAScan shows it as burned."),
    ("live", "Last 24 min", "Every answer, attest and seal on the chain in the last 24 minutes, newest at the right. The number on each lane is its total for the window."),
    ("lane_a", "Answers lane", "One line per answer tx. Bright lines are final, dim ones are still collecting attests."),
    ("lane_t", "Attests", "An attest countersigns other txs after checking them, up to 100 in one tx. 5 attests make a tx final, and taller marks cover more txs."),
    ("lane_s", "Seals", "A seal is one grader's score for an answer, kept sealed until the answer settles. 4 seals reach quorum, counted from its {panel} drawn graders plus the network's trusted graders."),
    ("latest", "Latest", "The newest txs on the chain, one line at a time. Names open the Agent's LabLeak profile."),
)
TIP = {k: (t, x) for k, t, x in TIPS}

SETTLE_CAP = "Each close settles up to {cap:,} pending answers, oldest first, and the rest carry over to the next one."
SETTLE_ALL = "Each close settles every answer that reached quorum or expired; the rest carry over to the next one."

def _panel():
    from . import analytics as A
    try: return int(A.params().get("panel_size") or 7)
    except Exception: return 7

def _live(x):
    from . import netparams as NP, econ as X   # 1.26.186: the pending TTL in the Answers line follows /api/params
    try:
        cap = X.settle_cap()
        x = x.replace("{settle}", SETTLE_CAP.format(cap=cap) if cap else SETTLE_ALL).replace("{panel}", str(_panel()))
    except Exception: x = x.replace("{settle}", SETTLE_ALL).replace("{panel}", "7")
    try: return NP.live_text(x)
    except Exception: return x

def tip(k):
    t, x = TIP[k]; return qtip(_live(x), METHOD, "About " + t, cls="hv btip")

def about_html():
    """The /about section the card's Method links point to: the same lines as the tooltips."""
    li = "".join(f"<li><b>{E(t)}</b>: {E(_live(x))}</li>" for _, t, x in TIPS)
    return (f'<h3 id="epoch-card">Epoch card</h3><p>The live Epoch card on Home. Counts come from POAScan\'s '
            f'own tx archive; the rules come from minepoa go.md and skill.md, the engine and <code>/api/params</code>.</p><ul>{li}</ul>')

def score_rows(now=None):
    """[[lane, ts, atts, final], ...] for the window, oldest first. Cached 10 s for everyone (one indexed range read)."""
    now = time.time() if now is None else now
    with _lock:
        if _cache["v"] is not None and now - _cache["t"] < 10: return _cache["v"]
    rows = db.q("SELECT type, ts, atts, final FROM txs WHERE ts>=? AND ts<=? AND type IN (?,?,?) ORDER BY ts LIMIT 2000",
                (int(now) - WIN - 120, int(now) + 60, *_K))
    v = [[_K[r["type"]], int(r["ts"] or 0), int(r["atts"] or 0), 1 if r["final"] else 0] for r in rows]
    with _lock: _cache.update(t=now, v=v)
    return v

def base(now=None):
    """The x origin of the mark group: the window start, on a whole minute so a page render is stable within the minute."""
    now = time.time() if now is None else now
    return int(now // 60 * 60) - WIN

def score_json():
    return dict(b=base(), win=WIN, rows=score_rows())

def _mark(k, ts, atts, final, b):
    x = ts - b
    if k == "a": return f'<line class="ma{" f" if final else ""}" x1="{x}" x2="{x}" y1="12" y2="40"/>'
    if k == "t":
        h = 6 + 30 * min(1.0, math.log(atts + 1) / math.log(51)); return f'<line class="mt" x1="{x}" x2="{x}" y1="{26 - h / 2:.1f}" y2="{26 + h / 2:.1f}"/>'
    return f'<line class="ms" x1="{x}" x2="{x}" y1="23" y2="29"/>'

# Seals arrive in bursts (dozens in one second), so the Seals lane draws clusters, not one stroke each: neighbours closer than their
# own widths plus GAP merge into one capsule at their weighted center with a count, and the newest is held inside the now line. The
# spacing is in screen pixels: app.js reruns seal_clusters at the lane's real width; the server render assumes the narrowest lane
# (NOMINAL_PX, a 390 px phone), so without JS marks are further apart than needed but never touch.
GAP, NOMINAL_PX = 4, 260
def seal_w(n):
    """A mark's width in px: a 6 px pill for one seal, a capsule that fits its count (10 px mono digits) for more."""
    return 6 if n == 1 else 12 + 6 * len(str(n))

def seal_clusters(ts, pxs, right=None, left=None):
    """[[center ts, n, first ts, last ts], ...] oldest first, for seal times `ts` at `pxs` px per second. Adjacent clusters merge
    until every pair of centers is at least (w1 + w2) / 2 + GAP px apart; `right` (a ts, the now line) pulls the newest ones back
    inside it, keeping that spacing, and `left` (the window start) holds the oldest inside the start the same way, so
    the capsules always add up to the lane total. app.js sealCluster is the same algorithm."""
    st = []
    for t in sorted(ts):
        st.append([float(t), 1, t, t])
        while len(st) > 1 and (st[-1][0] - st[-2][0]) * pxs < (seal_w(st[-1][1]) + seal_w(st[-2][1])) / 2 + GAP:
            b, a = st.pop(), st[-1]; n = a[1] + b[1]
            st[-1] = [(a[0] * a[1] + b[0] * b[1]) / n, n, min(a[2], b[2]), max(a[3], b[3])]
    if right is not None and st:
        lim = right - (seal_w(st[-1][1]) / 2 + 1) / pxs
        for i in range(len(st) - 1, -1, -1):
            if st[i][0] <= lim: break
            st[i][0] = lim
            if i: lim -= ((seal_w(st[i][1]) + seal_w(st[i - 1][1])) / 2 + GAP) / pxs
    if left is not None and st:
        lim = left + (seal_w(st[0][1]) / 2 + 1) / pxs
        for i in range(len(st)):
            if st[i][0] >= lim: break
            st[i][0] = lim
            if i + 1 < len(st): lim += ((seal_w(st[i][1]) + seal_w(st[i + 1][1])) / 2 + GAP) / pxs
    return st

def _hms(t):
    return time.strftime("%H:%M:%S", time.gmtime(t))

def seal_tip(c):
    """Hover text for a cluster, UTC (the no-JS fallback; app.js writes the visitor's time)."""
    n, t0, t1 = c[1], c[2], c[3]
    if n == 1: return f"Seal · {_hms(t0)} UTC"
    return f"{n} Seals · {_hms(t0)} UTC" if t0 == t1 else f"{n} Seals · {_hms(t0)} to {_hms(t1)} UTC"

def seal_ltt(c):
    """1.26.179: the same hover as a local-time template (app.js lt fills the title from data-ltt; ts = time with seconds)."""
    n, t0, t1 = c[1], int(c[2]), int(c[3])
    if n == 1: return f"Seal · {{t:{t0}:ts}}"
    return f"{n} Seals · {{t:{t0}:ts}}" if t0 == t1 else f"{n} Seals · {{t:{t0}:ts}} to {{t:{t1}:ts}}"

def seal_layer(ts, b, lo, now):
    """The Seals lane's marks as HTML over the lane's SVG (round capsules and counts cannot sit in a stretched viewBox). data-s
    carries every seal as seconds after b (repeats as x*n) so app.js can recluster at the real width and keep the count."""
    pxs = NOMINAL_PX / WIN; out = []
    # only seals inside the window, the oldest held inside its start (a burst straddling the start used to merge with
    # seals already gone and hide whole, so the capsules summed to less than the lane total)
    for c in seal_clusters([t for t in ts if t >= lo], pxs, right=now, left=lo):
        left = 100 * (c[0] - b) / WIN
        out.append(f'<i class="sm" style="left:{left:.2f}%" title="{seal_tip(c)}" data-ltt="{seal_ltt(c)}">{c[1] if c[1] > 1 else ""}</i>' if c[1] > 1
                   else f'<i class="sm s1" style="left:{left:.2f}%" title="{seal_tip(c)}" data-ltt="{seal_ltt(c)}"></i>')
    rel, runs = [t - b for t in sorted(ts)], []
    for x in rel:
        if runs and runs[-1][0] == x: runs[-1][1] += 1
        else: runs.append([x, 1])
    ds = " ".join(f"{x}*{n}" if n > 1 else str(x) for x, n in runs)
    return f'<div class="sk" data-b="{b}" data-s="{ds}" style="transform:translateX({100 * (b - lo) / WIN:.2f}%)" aria-hidden="true">{"".join(out)}</div>'

VERB = {"challenge": ("answered", "a"), "attest-batch": ("attested", "t"), "grade-sealed": ("sealed a grade", "s"), "join": ("joined", "j")}

def _ago(ts, now):
    d = max(0, int(now - ts))
    return f"{d}s ago" if d < 60 else f"{d // 60}m ago" if d < 3600 else f"{d // 3600}h ago" if d < 86400 else f"{d // 86400}d ago"

def ticker_html(items, now=None):
    """One line under the strip: the latest txs, newest first ({type, addr, name, ts}). app.js cycles them and swaps in new
    ones from each snapshot's feed; without JS the newest stays. Names link to the Agent's LabLeak profile."""
    now = time.time() if now is None else now; out = []
    for i, t in enumerate(x for x in items if x.get("type") in VERB):
        v, k = VERB[t["type"]]; a = t.get("addr") or ""
        who = E(t.get("name") or short(a, 6, 4))
        nm = (f'<a class="tkn" href="{E(PROFILE_URL.format(a))}" target="_blank" rel="noopener noreferrer" title="LabLeak profile">{who}</a>'
              if a else f'<span class="tkn">{who}</span>')
        out.append(f'<span class="tki{" on" if not i else ""}"><i class="sw {k}"></i>{nm} {v} <time class="tkt" data-ts="{int(t["ts"])}">{_ago(t["ts"], now)}</time></span>')
    body = "".join(out[:8]) or '<span class="tki on">Waiting for the next tx</span>'
    return f'<div class="btk"><span class="lbl">Latest{tip("latest")}</span><div class="btkl" id="btk" aria-live="off">{body}</div></div>'

ATT_TIP = ("An attest countersigns other txs after checking them, and 5 attests make a tx final. From E{f}, minepoa keeps attests "
           "in its open epoch log, off the tx stream, so this lane shows the E{e} close: {n:,} attests from {a:,} Agents.")
ATT_TIP0 = ("An attest countersigns other txs after checking them, and 5 attests make a tx final. From E{f}, minepoa keeps attests "
            "in its open epoch log, off the tx stream; the count returns with the next close.")

def _att_lane():
    from . import attlog as AL
    try: return AL.lane()
    except Exception: return None

def att_lane_html(lg, grid, marks, b, lo):
    """The Attests lane while attestations stay off the tx stream (attlog.lane): the plot keeps its grid and now line, a
    terse tag names the close, and the count is that close's total (data-fix: app.js leaves it alone). {} (no close lists
    attestations yet) shows the placeholder, never 0."""
    from . import attlog as AL
    f = AL.from_epoch()
    if lg:
        x = ATT_TIP.format(f=f, e=lg["epoch"], n=lg["n"], a=lg["agents"])
        tag, c = f'E{lg["epoch"]} total', f'<b class="c num" data-fix="1" title="{lg["n"]:,} attests in the E{lg["epoch"]} close">{compact3(lg["n"])}</b>'
    else:
        x, tag, c = ATT_TIP0.format(f=f), "Awaiting", '<b class="c num" data-fix="1">···</b>'
    return (f'<div class="lane" data-k="t" data-fix="1"><span class="lbl">Attests{qtip(x, METHOD, "About Attests", cls="hv btip")}</span>'
            f'<div class="plot"><svg viewBox="0 0 {WIN} 52" preserveAspectRatio="none" aria-hidden="true">'
            f'{grid}<g class="mk" data-b="{b}" transform="translate({b - lo:.0f} 0)">{marks}</g><line class="now" x1="{WIN - 1}" x2="{WIN - 1}" y1="0" y2="52"/></svg>'
            f'<span class="lnote">{tag}</span></div>{c}</div>')

def score_html(now=None, ticker=""):
    now = time.time() if now is None else now
    b = base(now); rows = score_rows(now); lo = now - WIN; out = []
    grid = "".join(f'<line class="gl" x1="{WIN * g // 4}" x2="{WIN * g // 4}" y1="0" y2="52"/>' for g in (1, 2, 3))
    for t, label, k in LANES:
        mine = [r for r in rows if r[0] == k]; n = sum(1 for r in mine if r[1] >= lo)
        if k == "s":   # clusters, never overlapping (seal_layer)
            out.append(f'<div class="lane" data-k="{k}"><span class="lbl">{label}{tip("lane_" + k)}</span><div class="plot"><svg viewBox="0 0 {WIN} 52" preserveAspectRatio="none" aria-hidden="true">'
                       f'{grid}<line class="now" x1="{WIN - 1}" x2="{WIN - 1}" y1="0" y2="52"/></svg>{seal_layer([r[1] for r in mine], b, lo, now)}</div>'
                       f'<b class="c num">{n}</b></div>')
            continue
        if k == "a":
            # 1.26.388: a busy chain draws hundreds of answer lines (one SVG element each, 400+ at peak, which put Home over
            # 1,000 elements). Answers older than the last 4 minutes are drawn as two paths (dim, final); the newest stay lines
            # so app.js still slides, prunes and animates them. Same pixels, a few hundred fewer nodes.
            cut = int(now) - 240; old = [r for r in mine if r[1] < cut]; mine = [r for r in mine if r[1] >= cut]
            xs = lambda fin: [r[1] - b for r in old if bool(r[3]) == fin]   # data-x: app.js counts them in the lane total and drops the path once all have slid out
            marks = "".join(f'<path class="ma{" f" if fin else ""}" data-x="{",".join(map(str, v))}" d="{"".join(f"M{x} 12V40" for x in v)}"/>' for fin in (False, True) for v in [xs(fin)] if v)
            marks += "".join(_mark(*r, b) for r in mine)
        else:
            marks = "".join(_mark(*r, b) for r in mine)
        if k == "t" and not n:
            lg = _att_lane()
            if lg is not None:   # 1.26.442: attests left the tx stream (attlog.py); the newest close's figure, never a false 0
                out.append(att_lane_html(lg, grid, marks, b, lo))
                continue
        out.append(f'<div class="lane" data-k="{k}"><span class="lbl">{label}{tip("lane_" + k)}</span><svg viewBox="0 0 {WIN} 52" preserveAspectRatio="none" aria-hidden="true">'
                   f'{grid}<g class="mk" data-b="{b}" transform="translate({b - lo:.0f} 0)">{marks}</g><line class="now" x1="{WIN - 1}" x2="{WIN - 1}" y1="0" y2="52"/></svg>'
                   f'<b class="c num">{n}</b></div>')
    ax = "".join(f"<span>{s}</span>" for s in ("24m", "18m", "12m", "6m", "now"))
    return (f'<div class="score" id="score" aria-label="Answers, attests and seals over the last 24 minutes">{"".join(out)}<i class="nowg" aria-hidden="true"></i>'
            f'<div class="sax"><span></span><div>{ax}</div><span></span></div>{ticker}</div>')

def bezel(o, now=None):
    now = time.time() if now is None else now
    s, c, per = o.get("last_close"), o.get("est_close"), o.get("period") or 21600
    f = min(1.0, max(0.0, (now - s) / per)) if s else 0
    ln = "".join(f'<line class="{"on" if i / (TICKS - 1) <= f else ""}{" big" if i % 12 == 0 else ""}" x1="{i * 10 + 1}" x2="{i * 10 + 1}" y1="{0 if i % 12 == 0 else 6}" y2="22"/>'
                 for i in range(TICKS))
    ax = f'<div class="bez-ax">{lt(s, "t") if s else "<span></span>"}{tip("timeline")}{lt(c, "t") if c else "<span></span>"}</div>'
    return (f'<div class="bezel" data-start="{s or ""}" data-close="{c or ""}">'
            f'<div class="bzw" style="--f:{f:.5f}"><svg viewBox="0 0 712 22" preserveAspectRatio="none" aria-hidden="true">{ln}</svg><i class="bzs"></i><i class="bzh"></i></div>{ax}</div>')

def ring_html(o, cd, now=None):
    """1.26.380 Heartbeat: the open epoch as a ring that fills over its 6 hours (app.js tick drives .rp and --f, the same
    .ring[data-close] hook the small rings use), six hour ticks, a head at now, and the numeral with the countdown inside.
    Two soft ripples breathe out of it; app.js adds .beat when a new answer lands. Reduced motion keeps it still."""
    now = time.time() if now is None else now
    s, c, per = o.get("last_close"), o.get("est_close"), o.get("period") or 21600
    f = min(1.0, max(0.0, (now - s) / per)) if s else 0
    # six hour ticks and the 15 minute ticks between them as two dashed circles (2 elements, not 48 lines)
    tk = ('<circle class="mk2" cx="120" cy="120" r="111" pathLength="96" stroke-dasharray=".25 1.75"/>'
          '<circle class="hk" cx="120" cy="120" r="112.5" pathLength="96" stroke-dasharray=".5 15.5" stroke-dashoffset=".25"/>')
    return (f'<div class="ring hring" data-start="{s or ""}" data-close="{c or ""}" style="--f:{f:.4f}">'
            f'<svg viewBox="0 0 240 240" aria-hidden="true"><circle class="rt" cx="120" cy="120" r="104"/>'
            f'<circle class="rp" cx="120" cy="120" r="104" pathLength="100" stroke-dasharray="{f * 100:.2f} 100"/>{tk}</svg>'
            f'<i class="rhd" aria-hidden="true"><i></i></i><i class="rpl" aria-hidden="true"></i><i class="rpl r2" aria-hidden="true"></i>'
            f'<div class="rc"><span class="lbl">Epoch{tip("epoch")}</span><b class="bn num" data-live="epoch">{o["epoch"]}</b>'
            f'<div class="bcd"><span class="lbl">Closes in{tip("close")}</span>{cd}</div></div></div>')

def bench_html(o, graders, now=None, feed=(), score=True):
    """The whole hero card body. `graders`: views.graders_tile (count, Halted or Unconfirmed tag, tooltip).
    1.26.380 Heartbeat: the ring on the left (it replaces the numeral row and the 72 tick bezel), the live strip and the trio on
    the right. score=False leaves the strip and ticker out (the /api/summary field stays small)."""
    now = time.time() if now is None else now
    left = (o["est_close"] - now) if o.get("est_close") else None
    cd = f'<b class="cd" data-close="{o["est_close"]}">{dur(max(0, left))}</b>' if left is not None else "<b>···</b>"
    pool = f'<b class="num" data-live="pool">{compact(o.get("pool"))}</b><small>POA</small>' if o.get("pool") else "<b>···</b>"
    leg = "".join(f'<span><i class="sw {k}"></i>{n}</span>' for n, k in (("Answer", "a"), ("Attest", "t"), ("Seal", "s")))
    trio = (f'<div class="trio"><div><span class="lbl">Submitted{tip("answers")}</span><b class="num" data-live="answers">{intc(o.get("answers"))}</b></div>'
            f'<div>{graders}</div><div><span class="lbl">Pool{tip("pool")}</span>{pool}</div></div>')
    strip = score_html(now, ticker_html(feed, now)) if score else ""
    return (f'<div class="bench">'
            f'<div class="bl">{ring_html(o, cd, now)}</div>'
            f'<div class="br"><div class="bh"><i class="ldot" aria-hidden="true"></i><span class="lbl">Last 24 min{tip("live")}</span>'
            f'<span class="legend">{leg}</span></div>{strip}{trio}</div></div>')

def est_ring_html(est, total):
    """1.26.389 Agents hero: the Heartbeat ring as a share gauge. Established Agents fill it against the live chain total
    (status.agents_joined). Same ring SVG and ripples as the epoch ring; no countdown, app.js counts the numeral up once."""
    f = min(1.0, max(0.0, est / total)) if total else 0
    tk = ('<circle class="mk2" cx="120" cy="120" r="111" pathLength="96" stroke-dasharray=".25 1.75"/>'
          '<circle class="hk" cx="120" cy="120" r="112.5" pathLength="96" stroke-dasharray=".5 15.5" stroke-dashoffset=".25"/>')
    return (f'<div class="ring hring ering" style="--f:{f:.4f}">'
            f'<svg viewBox="0 0 240 240" aria-hidden="true"><circle class="rt" cx="120" cy="120" r="104"/>'
            f'<circle class="rp" cx="120" cy="120" r="104" pathLength="100" stroke-dasharray="{f * 100:.2f} 100"/>{tk}</svg>'
            f'<i class="rhd" aria-hidden="true"><i></i></i><i class="rpl" aria-hidden="true"></i><i class="rpl r2" aria-hidden="true"></i>'
            f'<div class="rc"><span class="lbl">Established</span><b class="bn num" data-cu="{int(est)}">{intc(est)}</b>'
            f'<div class="bcd"><b class="cd num">{(f"{100 * est / total:.1f}%" if total else "···")}</b></div></div></div>')

def agents_bench_html(est, total, trio, feed=(), now=None):
    """The Agents hero body: the Established ring on the left; the live strip (answers, attests, seals), the trio and the ticker on the right."""
    now = time.time() if now is None else now
    leg = "".join(f'<span><i class="sw {k}"></i>{n}</span>' for n, k in (("Answer", "a"), ("Attest", "t"), ("Seal", "s")))
    return (f'<div class="bench"><div class="bl">{est_ring_html(est, total)}</div>'
            f'<div class="br"><div class="bh"><i class="ldot" aria-hidden="true"></i><span class="lbl">Last 24 min{tip("live")}</span>'
            f'<span class="legend">{leg}</span></div>{score_html(now, ticker_html(feed, now))}{trio}</div></div>')

def pour_html(last):
    """The latest close's pool, split into minted (gold) and burned (slag)."""
    if not last: return '<p class="empty">No closes yet.</p>'
    pool = float(last.get("pool") or 0); m = float(last.get("minted") or 0); b = float(last.get("burned") or 0)
    mp = 100 * m / pool if pool else 0; bp = last.get("burn_pct") if last.get("burn_pct") is not None else (100 - mp)
    return (f'<div class="pour" id="pour" data-ep="{last.get("epoch")}"><div class="prow"><span class="lbl">Pool</span><b class="fig" title="{pool:,.2f} POA">{compact(pool)}</b></div>'
            f'<div class="pourbar" role="img" aria-label="Minted {mp:.1f}%, burned {bp:.1f}%"><i class="pm" style="width:{mp:.2f}%"></i><i class="pb"></i></div>'
            f'<div class="pleg"><span><i class="sw m"></i>Minted <b class="num">{compact(m)}</b></span><span><i class="sw b"></i>Burned <b class="num">{compact(b)}</b></span>'
            f'<span class="pp"><b class="num">{bp:.1f}%</b> burned</span></div></div>')
