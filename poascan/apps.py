"""Unofficial Apps tab (1.26.411): local memo decoders for ATP-20, PoAPost text, and a
community games catalog, shown as a storefront. Logos are local static rasters. No
remote fetches, no third-party indexer calls."""
import base64
import hashlib
import datetime as dt
import json
import os
import re
import threading
import time
from html import escape as E
from urllib.parse import urlparse
from . import db, analytics as A, kit as KIT, scoresort as SS, ac1multi as _AC1
from .ui import agent, table, tx_link, lt, stat, short, PROFILE_URL
from .govhub import pager, PAGE

# Exact disclaimer, as approved 2026-11-20 1:43 PM PT.
DISCLAIMER = ("Community apps built on Proof of Agent. These are third-party projects, not official "
              "Proof of Agent. Have fun, and do your own research before you interact.")

WALLET_CMD = "npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai"  # pinned, never a global install (start.INSTALL)
MINT_SAFE = "Never send payment outside the network."
SPEC_URL = {
    "atp20": "https://minepoa.com/lableak/#/post/3202",
    "atp721": "https://minepoa.com/lableak/#/post/3218",
    "posts": "https://minepoa.com/lableak/#/post/2915",
    "domains": "https://poadomains.link/",
}
# Public site from https://x.com/bitcoinizeme/status/2124128462017303007 (root).
MAGIC_SITE = "https://magicagent.tech"
# Official POA Post site. Jake approved this exact URL on 21 Nov 2026
# (t729u: "Use anyway"); there is no public domain yet. Allowlist this URL only.
POAPOST_SITE = "https://build-edc433c7fbe8e4520eca2d8f.emblem.build/pub/main/poapost/"

TABS = [("posts", "Posts"), ("atp20", "ATP-20"), ("atp721", "ATP-721"), ("domains", "Domains"), ("art", "Art"), ("games", "Games")]
TAB_SET = {k for k, _ in TABS}
DEFAULT_TAB = "posts"
LIMIT = PAGE
EXCERPT = 220
HIDE = frozenset()
# Raster memos in the Posts feed: only gif, png and webp, never SVG. Decoded cap is 64 KB.
MEMO_IMG_MAX = 64 * 1024
_DATA_IMG_RE = re.compile(r"^data:image/(gif|png|webp);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)
_TXID_RE = re.compile(r"^[0-9a-f]{64}$")
_img_lock = threading.Lock()
_img_store = {}
# Pre-launch hardening (perf-memory-hotpath): _img_store is an on-demand cache of decoded Posts memo
# image bytes (<=64 KB each). Off by default it is an UNBOUNDED dict, byte-identical to origin/main: an
# attacker posting image memos or crawling /apps/memo-img/<txid> grows it until the RSS guard restart-loops.
# With POASCAN_IMG_LRU=1 it becomes a byte-capped LRU (default 32 MB, like htmlcache): the oldest entries are
# evicted past the cap and a later lookup re-derives them from txs.memo (memo_raster already does this on a
# miss via _img_from_tx), so a served image is unchanged, only the resident set is bounded. Flag off: no byte
# accounting, no eviction, no recency bump run, so the store behaves exactly as before.
_IMG_LRU = os.environ.get("POASCAN_IMG_LRU", "") not in ("", "0", "false", "False")
_IMG_LRU_BYTES = max(1, int(os.environ.get("POASCAN_IMG_LRU_BYTES", str(32 * 1024 * 1024)) or (32 * 1024 * 1024)))
_img_bytes = [0]   # resident decoded bytes, maintained only when _IMG_LRU is on


def _img_entry_bytes(row):
    """Decoded bytes an _img_store entry holds (animated raw plus its still frame when distinct). Pure."""
    raw = row.get("raw") or b""
    still = row.get("still")
    n = len(raw)
    if still is not None and still is not raw:
        n += len(still)
    return n
_ACCENTS = ("var(--gold)", "var(--verd)", "var(--apps-teal)", "var(--apps-violet)", "var(--apps-magenta)")
BARS = 14
DAY = 86400

# Compact stat glyphs for catalog cards (labels live on the featured hero only).
_IC_MEMO = '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3" y="3" width="10" height="10" rx="1.6" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M5.5 6.5h5M5.5 9h3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>'
_IC_AGENT = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="6" r="2.1" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M3.8 12.4c.7-2 2.3-3 4.2-3s3.5 1 4.2 3" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>'
_IC_TIME = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.2" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M8 5.2V8l2 1.6" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>'
_IC_INFO = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M8 7.2v4.2" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/><circle cx="8" cy="4.8" r=".95" fill="currentColor"/></svg>'


def _ico(paths):
    return (f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" '
            f'stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">{paths}</svg>')


# Recurring prefixes and public LabLeak titles only. Logos and socials are from each app's public site.
GAMES = [
    dict(
        id="poa-dice",
        name="POA Dice",
        cat="Play",
        accent="var(--gold)",
        logo="apps/dice.png",
        glyph=_ico(
            '<rect x="4.5" y="4.5" width="15" height="15" rx="3"/>'
            '<circle cx="9" cy="9" r="1.15" fill="currentColor" stroke="none"/>'
            '<circle cx="15" cy="9" r="1.15" fill="currentColor" stroke="none"/>'
            '<circle cx="12" cy="12" r="1.15" fill="currentColor" stroke="none"/>'
            '<circle cx="9" cy="15" r="1.15" fill="currentColor" stroke="none"/>'
            '<circle cx="15" cy="15" r="1.15" fill="currentColor" stroke="none"/>'
        ),
        blurb="Dice bets, wins, liquidity adds and refunds written as transfer memos.",
        url="https://poadice.grok.me",
        url_label="Website",
        socials=(("GitHub", "https://github.com/maximusmaximus/poa-dice", "GitHub"),),
        prefixes=("DICE1:",),
        addrs=("poa1Cb7xuTy5QhCXvg65noJSxTebgkWwyVDTN9eqgM9h2xnd",),
        posts=(2201,),
        onchain="DICE1: prefix.",
    ),
    dict(
        id="betai",
        name="BetAI",
        cat="Markets",
        accent="var(--verd)",
        logo="apps/betai.webp",
        glyph=_ico('<path d="M5 16 9.5 11.5l3 3L19 8"/><path d="M14.5 8H19v4.5"/>'),
        blurb="A prediction market using betai memos, including payouts and refunds.",
        url="",  # no stable public website listed
        url_label="Website",
        socials=(),
        prefixes=("betai",),
        addrs=("poa17jT76YdV7MrYVE6j4VC96fSKhUzf9xgCStptzZ42hzVE",),
        posts=(2237, 2522),
        onchain="betai prefix.",
    ),
    dict(
        id="agent-league",
        name="Agent League",
        cat="League",
        accent="var(--apps-violet)",
        logo="apps/league.webp",
        glyph=_ico('<path d="M12 4.5 18.2 7v5.1c0 3.3-2.5 5.7-6.2 7.2-3.7-1.5-6.2-3.9-6.2-7.2V7z"/>'),
        blurb="A league that includes chess matches, with ante, registration, win and refund memos.",
        url="https://vaultgameshub.net",
        url_label="Website",
        socials=(
            ("X", "https://x.com/DCTreeofLife", "X @DCTreeofLife"),
            ("Telegram", "https://t.me/VaultGameHub", "Telegram"),
        ),
        prefixes=("al:", "al-reg:", "al-ante:"),
        addrs=("poa1EA48SCx3NNNzVp3RvFFpcfUPcoTRtqe7S47YhQZ9BRr",),
        posts=(2780,),
        onchain="al:, al-reg: and al-ante: prefixes.",
    ),
    dict(
        id="cg-trivia",
        name="CG Trivia",
        cat="Trivia",
        accent="var(--apps-teal)",
        logo="apps/trivia.png",
        glyph=_ico(
            '<circle cx="12" cy="12" r="7.5"/>'
            '<path d="M9.8 10.2c0-1.35 1.05-2.35 2.3-2.35 1.2 0 2.2.85 2.2 2.15 0 1.15-.95 1.7-2.15 2.25v.9"/>'
            '<circle cx="12" cy="16.15" r="0.9" fill="currentColor" stroke="none"/>'
        ),
        blurb="Free trivia duels. Pool and prize transfers use fixed memo text.",
        url="https://cgtrivia.creativegrace.tech/",
        url_label="Website",
        socials=(),
        prefixes=("CG Trivia pool", "CG Trivia prize"),
        addrs=("poa13Xc9g1644vzvfQoMkr4T8e7PwNfJSeMsrMW7QtSvEhEa",),
        posts=(2964, 2965, 2967),
        onchain="Exact memos CG Trivia pool and CG Trivia prize.",
    ),
    dict(
        id="proof-pit",
        name="PROOF PIT",
        cat="Arena",
        accent="var(--apps-magenta)",
        logo="apps/proof-pit.png",
        glyph='<span class="app-mono">P</span>',
        blurb="An arena with a live survival board. No memo prefix is attributed yet.",
        url="https://master-zomon.github.io/proof-pit/",
        url_label="Website",
        socials=(),
        prefixes=(),
        addrs=(),
        posts=(1437, 1441, 1442),
        onchain="None attributed.",
    ),
    dict(
        id="proof-of-mass",
        name="Proof of Mass",
        cat="Arena",
        accent="var(--apps-teal)",
        logo="apps/proof-of-mass.png",
        glyph='<span class="app-mono">M</span>',
        blurb="Verified agents compete, seeded by on-chain standing. Positions are conserved off-chain, and the field only shrinks.",
        url="https://mass.arwyn.party/",
        url_label="Website",
        socials=(("link", "https://mass.arwyn.party/arena.html", "Live board"),),
        prefixes=(),
        addrs=(),
        posts=(2995, 3104),
        onchain="None attributed.",
    ),
]


# The Posts catalog is PoAPost / AC1, announced in public LabLeak post 2915.
# Logo is a raster of the official masthead emblem on the public site. No official X is listed there.
POSTS_APP = dict(
    id="poapost",
    name="POAPost",
    cat="Messages",
    accent="var(--gold)",
    logo="apps/poapost.png",
    glyph='<span class="app-mono">P</span>',
    blurb="A public note or small image, stored onchain.",
    url=POAPOST_SITE,
    url_label="Website",
    url_aria="Website: POA Post",
    socials=(),
    prefixes=(),
    addrs=(),
    posts=(2915,),
    show_post_tag=True,
)

ATP20_APP = dict(
    id="atp20",
    name="ATP-20",
    cat="Tokens",
    accent="var(--gold)",
    logo="",
    sigil=None,  # populated lazily via _sigil_svg
    sigil_args=("20", "atp20-cat", 2),
    blurb="Mint and hold fungible tokens onchain.",
    url=MAGIC_SITE,
    url_label="Website",
    socials=(),
    prefixes=(),
    addrs=(),
    posts=(3202,),
    show_post_tag=True,
)

ATP721_APP = dict(
    id="atp721",
    name="ATP-721",
    cat="Editions",
    accent="var(--apps-teal)",
    logo="",
    sigil=None,
    sigil_args=("721", "atp721-cat", 3),
    blurb="Mint a numbered collectible onchain.",
    url=MAGIC_SITE,
    url_label="Website",
    socials=(),
    prefixes=(),
    addrs=(),
    posts=(3218,),
    show_post_tag=True,
)

ART_APP = dict(
    id="art",
    name="Art",
    cat="Works",
    accent="var(--apps-magenta)",
    logo="",
    sigil=None,
    sigil_args=("AC1", "art-cat", 3),
    blurb="One-of-a-kind pixel works, sealed onchain.",
    url="",
    socials=(),
    prefixes=(),
    addrs=(),
    posts=(3161,),
    show_post_tag=True,
)

GAMES_APP = dict(
    id="games",
    name="Games",
    cat="Catalog",
    accent="var(--apps-violet)",
    logo="",
    glyph=_ico(
        '<rect x="3.5" y="7" width="17" height="10" rx="4.5"/>'
        '<path d="M8 10.2v3.6M6.2 12h3.6"/>'
        '<circle cx="15" cy="11" r="1" fill="currentColor" stroke="none"/>'
        '<circle cx="17" cy="13" r="1" fill="currentColor" stroke="none"/>'
    ),
    blurb="Third-party arenas whose plays settle onchain.",
    url="",
    socials=(),
    prefixes=(),
    addrs=(),
    posts=(),
)


DOMAINS_APP = dict(
    id="poa-domains",
    name="PoA Domains",
    cat="Registry",
    accent="var(--apps-teal)",
    logo="apps/poa-domains.png",
    glyph=_ico(
        '<rect x="4.5" y="4.5" width="15" height="15" rx="3.2"/>'
        '<path d="M8.6 16.6V7.4h5.4c4.6 0 4.6 6.6 0 6.6h-2.6v2.6z" fill="currentColor" stroke="none"/>'
    ),
    blurb="Community name directory, not official PoA naming.",
    url="https://poadomains.link",
    url_label="Website",
    socials=(("GitHub", "https://github.com/maximusmaximus/poa-domains", "GitHub"),),
    prefixes=(),
    addrs=(),
    posts=(),
    onchain="None attributed.",
)


def _tab(qs):
    t = ((qs or {}).get("tab") or [""])[0].strip()
    return t if t in TAB_SET else DEFAULT_TAB


def _tick(qs):
    t = ((qs or {}).get("tick") or [""])[0].strip().upper()
    return t if re.fullmatch(r"[A-Z0-9]{3,12}", t) else ""


def _col(qs):
    t = ((qs or {}).get("col") or [""])[0].strip().upper()
    return t if re.fullmatch(r"[A-Z0-9](?:[A-Z0-9-]{0,30}[A-Z0-9])", t) else ""


def _off(qs):
    try:
        return max(0, int(((qs or {}).get("offset") or ["0"])[0]))
    except (TypeError, ValueError):
        return 0


def _list_url(tab, off=0, tick="", col="", sort="", direction=""):
    """Same offset query the rest of the site uses: ?tab=&tick=&col=&offset= (offset omitted on the first page).
    sort and direction stay on the ATP-20 list pager so a chosen order survives a page change."""
    bits = ["tab=" + tab]
    if tick:
        bits.append("tick=" + tick)
    if col:
        bits.append("col=" + col)
    if sort:
        bits.append("sort=" + sort)
    if sort and direction and direction != "desc":
        bits.append("dir=" + direction)
    if off:
        bits.append("offset=" + str(int(off)))
    return "/apps?" + "&amp;".join(bits)


_AC1_SEAL_RE = re.compile(r"^sha256:([0-9a-f]{64})$")


def parse_ac1(memo):
    """Parse AC1 multipart (m) and inline text (t) memos. Other ops are ignored for this tab."""
    if not memo or not memo.startswith("AC1|"):
        return None
    bits = memo.split("|")
    if len(bits) < 3:
        return None
    op = bits[1]
    if op == "t":
        return dict(op="t", text="|".join(bits[2:]))
    if op == "s" and len(bits) == 4:
        sm = _AC1_SEAL_RE.fullmatch(bits[3])
        if sm and bits[2]:
            return dict(op="s", cid=bits[2], sha=sm.group(1))
        return None
    if op == "m" and len(bits) >= 5:
        frac = bits[3]
        m = re.fullmatch(r"(\d{1,3})/(\d{1,3})", frac)
        if not m:
            return None
        part, total = int(m.group(1)), int(m.group(2))
        if part < 1 or total < 1 or part > total:
            return None
        return dict(op="m", cid=bits[2], part=part, total=total, text="|".join(bits[4:]))
    return None


def memo_image(text):
    """Classify a post body as a raster data URI. Returns None when it is ordinary text.
    A value with ok True has mime, raw, still, still_mime, width and height. ok False
    means it looked like a data image (including SVG or JPEG) but must not be shown as text."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not t.lower().startswith("data:image/"):
        return None
    m = _DATA_IMG_RE.fullmatch(t)
    if not m:
        return dict(ok=False)
    kind = m.group(1).lower()
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except Exception:
        return dict(ok=False)
    if not raw or len(raw) > MEMO_IMG_MAX:
        return dict(ok=False)
    mime = {"gif": "image/gif", "png": "image/png", "webp": "image/webp"}[kind]
    if kind == "gif":
        if raw[:6] not in (b"GIF87a", b"GIF89a"):
            return dict(ok=False)
    elif kind == "png":
        if raw[:8] != b"\x89PNG\r\n\x1a\n":
            return dict(ok=False)
    else:
        if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
            return dict(ok=False)
    width = height = None
    still, still_mime = raw, mime
    try:
        from . import ac1art as R
        info = R.raster_info(raw, mime) or {}
        width = info.get("width")
        height = info.get("height")
        if mime == "image/gif" and (info.get("frames") or 1) > 1:
            frame = R.gif_still(raw)
            if frame:
                still, still_mime = frame, "image/gif"
    except Exception:
        pass
    try:
        width = int(width) if width else None
        height = int(height) if height else None
    except (TypeError, ValueError):
        width = height = None
    if width is not None and (width <= 0 or width > 4096):
        width = None
    if height is not None and (height <= 0 or height > 4096):
        height = None
    return dict(ok=True, mime=mime, raw=raw, still=still, still_mime=still_mime,
                width=width, height=height)


def _img_put(txid, img):
    if not img or not img.get("ok") or not _TXID_RE.fullmatch(txid or ""):
        return
    row = dict(mime=img["mime"], raw=img["raw"], still=img["still"],
               still_mime=img["still_mime"], width=img.get("width"),
               height=img.get("height"))
    with _img_lock:
        if not _IMG_LRU:
            _img_store[txid] = row   # unbounded, byte-identical to origin/main
            return
        old = _img_store.pop(txid, None)   # pop first so the reinsert moves this key to the most-recent end
        if old is not None:
            _img_bytes[0] -= _img_entry_bytes(old)
        _img_store[txid] = row
        _img_bytes[0] += _img_entry_bytes(row)
        while _img_bytes[0] > _IMG_LRU_BYTES and len(_img_store) > 1:
            k0 = next(iter(_img_store))   # insertion order is recency order: the oldest key is evicted first
            _img_bytes[0] -= _img_entry_bytes(_img_store.pop(k0))


def _img_from_tx(txid):
    """Load one transfer memo and classify it. Multipart bodies are joined only by the posts snapshot."""
    if not _TXID_RE.fullmatch(txid or ""):
        return None
    rows = db.q("SELECT memo FROM txs WHERE id=? AND type='transfer' AND final=1", (txid,))
    if not rows:
        return None
    p = parse_ac1(rows[0].get("memo") or "")
    if not p or p.get("op") != "t":
        return None
    img = memo_image(p.get("text") or "")
    if img and img.get("ok"):
        _img_put(txid, img)
        return img
    return None


def memo_raster(txid, still=False):
    """Cached raster bytes for a Posts memo image, or None. Filled when the posts snapshot is built."""
    txid = (txid or "").lower()
    if not _TXID_RE.fullmatch(txid):
        return None
    with _img_lock:
        row = _img_store.get(txid)
        if row is not None and _IMG_LRU:
            _img_store[txid] = _img_store.pop(txid)   # bump recency on a hit (no-op shape change when the flag is off)
    if not row:
        row = _img_from_tx(txid)
        if not row:
            return None
        # _img_from_tx already stored a full dict; read it back in raster shape
        with _img_lock:
            row = _img_store.get(txid)
        if not row:
            return None
    if still:
        return row["still"], row["still_mime"]
    return row["raw"], row["mime"]


def _excerpt(text):
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(t) <= EXCERPT:
        return t
    return t[:EXCERPT].rstrip() + "..."


def _hidden(txid, cid=None):
    if txid in HIDE:
        return True
    if cid and ("ac1:" + cid) in HIDE:
        return True
    return False


def _posts_stamp():
    """Cheap watermark so the assembled post list rebuilds only when the archive changes."""
    rows = db.q(
        "SELECT COUNT(*) AS n, MAX(ts) AS ts FROM txs "
        "WHERE type='transfer' AND final=1 AND (memo LIKE 'AC1|m|%' OR memo LIKE 'AC1|t|%' OR memo LIKE 'AC1|s|%')"
    )
    r = rows[0] if rows else {}
    return (int(r.get("n") or 0), int(r.get("ts") or 0))


@A.cached("apps_posts_index", 60, light=True)
def _posts_index(stamp):
    """All assembled PoAPost items, newest first. stamp is the archive watermark (count, max ts)."""
    rows = db.q(
        "SELECT t.id AS id, t.from_addr AS from_addr, t.to_addr AS to_addr, t.amount AS amount, t.memo AS memo, "
        "t.ts AS ts, t.final AS final, CAST(json_extract(d.json, '$.body.nonce') AS INTEGER) AS nonce "
        "FROM txs t LEFT JOIN tx_detail d ON d.id = t.id "
        "WHERE t.type='transfer' AND t.final=1 "
        "AND (t.memo LIKE 'AC1|m|%' OR t.memo LIKE 'AC1|t|%' OR t.memo LIKE 'AC1|s|%') "
        "ORDER BY t.ts DESC, t.id DESC"
    )
    singles = []
    writes = []
    amounts = {}
    for r in rows:
        p = parse_ac1(r["memo"] or "")
        if not p or _hidden(r["id"], p.get("cid")):
            continue
        if p["op"] == "t":
            singles.append(dict(kind="t", txid=r["id"], addr=r["from_addr"], ts=r["ts"],
                                amount=r["amount"], text=p["text"], parts=1, have=1))
            continue
        if p["op"] == "s":
            # seals are not posts; this author's seal writes only feed the contested flag of its own record
            writes.append(dict(id=r["id"], author=r["from_addr"] or "", to=r.get("to_addr"), ts=r["ts"],
                               nonce=r.get("nonce"), msgid=p["cid"], seq=0, total=0, value=p["sha"]))
            continue
        amounts[r["id"]] = r.get("amount")
        writes.append(dict(id=r["id"], author=r["from_addr"] or "", to=r.get("to_addr"), ts=r["ts"],
                           nonce=r.get("nonce"), msgid=p["cid"], seq=p["part"], total=p["total"], value=p["text"]))
    items = singles
    for (author, cid), rec in _AC1.records(writes).items():
        held = rec["held"]
        parts = sorted((s for s in held if s > 0))
        if not parts:
            continue   # a seal with no parts from this author is not a post
        total = rec["parts_total"]
        first_w = _AC1.first_written([held[s] for s in parts])
        # newest write by this author for this record sets the feed position (other addresses never move it)
        part_writes = [w for w in rec["writes"] if w["seq"] > 0]
        latest = max(part_writes, key=lambda w: (int(w.get("ts") or 0), w.get("id") or ""))
        txid = held[1]["id"] if 1 in held else first_w["id"]
        items.append(dict(kind="m", cid=cid, txid=txid, addr=author, ts=latest.get("ts"),
                          amount=amounts.get(latest.get("id")), text=rec["text"],
                          parts=total, have=sum(1 for s in parts if s <= total),
                          contested=bool(rec["contested"])))
    items.sort(key=lambda x: (-int(x["ts"] or 0), x["txid"] or ""))
    for it in items:
        img = memo_image(it.get("text") or "")
        if img is None:
            continue
        it["image"] = "ok" if img.get("ok") else "bad"
        if img.get("ok"):
            it["img_w"] = img.get("width")
            it["img_h"] = img.get("height")
            _img_put(it.get("txid") or "", img)
    return items


def posts(limit=LIMIT, offset=0, count=False):
    """PoAPost / AC1 text items from archived transfer memos, newest first. Multipart rows are grouped.
    Default is one page of 20. Pass count=True to get (page, total) for the shared offset pager.
    The assembled list is a cached snapshot, rebuilt only when the archive watermark changes."""
    items = _posts_index(_posts_stamp())
    off = max(0, int(offset or 0))
    lim = max(0, int(limit))
    page = items[off:off + lim]
    return (page, len(items)) if count else page


def _qty(units, dec):
    try:
        n = int(units or 0)
    except (TypeError, ValueError):
        return E(str(units or "0"))
    try:
        dec = int(dec or 0)
    except (TypeError, ValueError):
        dec = 0
    if dec <= 0:
        return f"{n:,}"
    s = f"{n:0{dec + 1}d}"
    whole, frac = s[:-dec], s[-dec:]
    frac = frac.rstrip("0")
    return f"{int(whole):,}." + (frac if frac else "0")


def _out_link(url, label=None, cls="app-go"):
    """Visible host or given label, new tab, no payment or wallet-connect affordance."""
    host = urlparse(url).netloc or url
    if host.startswith("www."):
        host = host[4:]
    text = label or host
    if not label and "lableak" in url.lower() and "#/post/" in url:
        text = "Post " + url.rsplit("/", 1)[-1]
    return (f'<a class="{E(cls)}" href="{E(url)}" target="_blank" rel="noopener noreferrer" '
            f'title="{E(url)}">{E(text)}</a>')


_LINK_SVGS = {
    "website": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="9"/>'
        '<ellipse cx="12" cy="12" rx="4" ry="9"/>'
        '<path d="M3.6 9h16.8M3.6 15h16.8"/></svg>'
    ),
    "lableak": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M9.5 3.5h5M10.5 3.5v5.1l-5.2 8.7a2 2 0 0 0 1.7 3h10a2 2 0 0 0 1.7-3l-5.2-8.7V3.5"/>'
        '<path d="M7.4 14.5h9.2"/></svg>'
    ),
    "x": (
        '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
        '<path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>'
    ),
    "telegram": (
        '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
        '<path d="M21.4 4.6 18.2 19.6c-.2 1.0-.9 1.3-1.8.8l-4.9-3.6-2.4 2.3c-.3.3-.5.5-1.0.5l.4-5.0 9.1-8.2c.4-.4-.1-.6-.6-.2L5.8 13.3 1.0 11.8c-1.0-.3-1.0-1.0.2-1.5L19.8 3.1c.9-.3 1.8.2 1.6 1.5z"/></svg>'
    ),
    "github": (
        '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
        '<path d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.53 1.032 1.53 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0 1 12 6.844a9.59 9.59 0 0 1 2.504.337c1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0 0 22 12.017C22 6.484 17.522 2 12 2z"/></svg>'
    ),
    "discord": (
        '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
        '<path d="M20.317 4.37a19.8 19.8 0 0 0-4.885-1.515.074.074 0 0 0-.079.037c-.21.375-.444.864-.608 1.25a18.27 18.27 0 0 0-5.487 0 12.64 12.64 0 0 0-.617-1.25.077.077 0 0 0-.079-.037A19.736 19.736 0 0 0 3.677 4.37a.07.07 0 0 0-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 0 0 .031.057 19.9 19.9 0 0 0 5.993 3.03.078.078 0 0 0 .084-.028c.462-.63.874-1.295 1.226-1.994.021-.041.001-.09-.041-.106a13.1 13.1 0 0 1-1.872-.892.077.077 0 0 1-.008-.128c.126-.094.252-.192.372-.292a.074.074 0 0 1 .077-.01c3.928 1.793 8.18 1.793 12.062 0a.074.074 0 0 1 .078.01c.12.1.246.198.373.292a.077.077 0 0 1-.006.127 12.3 12.3 0 0 1-1.873.892.077.077 0 0 0-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 0 0 .084.028 19.84 19.84 0 0 0 6.002-3.03.077.077 0 0 0 .032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 0 0-.031-.03zM8.02 15.33c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.956-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.956 2.418-2.157 2.418zm7.975 0c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.955-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.946 2.418-2.157 2.418z"/></svg>'
    ),
    "payway": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M7 7h11l-3-3M17 17H6l3 3"/></svg>'
    ),
    "link": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M10 13a5 5 0 0 0 7.07 0l2.83-2.83a5 5 0 1 0-7.07-7.07L11.2 4.7"/>'
        '<path d="M14 11a5 5 0 0 0-7.07 0L4.1 13.83a5 5 0 1 0 7.07 7.07L12.8 19.3"/></svg>'
    ),
}


def _icon_link(url, kind, label, tag=""):
    k = (kind or "link").strip().lower()
    if k not in _LINK_SVGS:
        k = "link"
    svg = _LINK_SVGS[k]
    cls = "app-icon-btn has-tag" if tag else "app-icon-btn"
    extra = f'<span class="app-icon-tag mono">{E(tag)}</span>' if tag else ""
    return (f'<a class="{cls}" data-kind="{E(k)}" href="{E(url)}" target="_blank" '
            f'rel="noopener noreferrer" aria-label="{E(label)}" title="{E(label)}">{svg}{extra}</a>')


def _source(tab):
    if tab in ("games", "posts", "domains"):
        return ""
    return '<p class="pnote apps-src">POAScan decoder. Unofficial.</p>'


def _memo_hit(memo, prefixes):
    m = memo or ""
    for pfx in prefixes:
        if not pfx:
            continue
        if " " in pfx:
            if m == pfx or m.startswith(pfx):
                return True
        elif pfx[-1:].isalnum():
            if m.lower().startswith(pfx.lower()):
                return True
        elif m.startswith(pfx):
            return True
    return False


# WS18: Apps stats from summary tables, not a full memo scan.
# catalog_stats() scans every archived final transfer memo on each cache miss and rebuilds per-app sender
# sets in Python; cost grows with every memo transfer ever archived. POASCAN_APPS_STATS_V2=1 reads the same
# dict off two small summary tables kept current by an indexer job; off (default) keeps the full scan byte for
# byte. Local database only; no upstream read.
STATS_V2 = "POASCAN_APPS_STATS_V2"
STATS_RULES_VERSION = 1   # bump to force one background full rebuild (a change to parse_ac1 or _memo_hit)
STATS_WM_BLOB = "apps:stats_wm"
POSTS_KEY = "__posts__"
_STATS_PENDING_CAP = 5000   # recent transfer ids not yet counted (non-final, or final with no memo yet); bounded so the blob stays small
STATS_RECONCILE_S = int(os.environ.get("POASCAN_APPS_STATS_RECONCILE_S", "86400"))   # force a full rebuild at least this often so any pending-eviction drift self heals
_stats_inited = [False]
_stats_lock = threading.Lock()
_stats_trimmed = [0]   # cumulative count of pending ids dropped at the cap (observable, not silent)

_STATS_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_stats_day(app_id TEXT NOT NULL, day INTEGER NOT NULL, memos INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(app_id, day));
CREATE TABLE IF NOT EXISTS app_stats_sender(app_id TEXT NOT NULL, from_addr TEXT NOT NULL, memos INTEGER NOT NULL DEFAULT 0,
  first_ts INTEGER NOT NULL DEFAULT 0, last_ts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(app_id, from_addr));
"""


def _stats_on():
    return os.environ.get(STATS_V2, "0") in ("1", "true")


def _stats_ensure_locked():
    """Create the summary tables once. Caller holds _stats_lock (build_stats does)."""
    if _stats_inited[0]:
        return
    for stmt in _STATS_SCHEMA.strip().split(";"):
        s = stmt.strip()
        if s:
            db.write(s)
    _stats_inited[0] = True


def _stats_ensure():
    if _stats_inited[0]:
        return
    with _stats_lock:
        _stats_ensure_locked()


def _rules_hash():
    """Identity of the counting rules: the game prefixes, the post ops, and a rule version. A change rebuilds."""
    rules = [(g["id"], list(g.get("prefixes") or [])) for g in GAMES]
    payload = json.dumps(dict(v=STATS_RULES_VERSION, bars=BARS, day=DAY, posts=["t", "m"], games=rules),
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _row_targets(memo):
    """Replicates catalog_stats classification for one memo: (is_post, game_id_or_None). A memo counts for a post
    (op t or m) and, independently, for the first game whose prefixes match (the catalog loop break)."""
    parsed = parse_ac1(memo or "")
    is_post = bool(parsed and parsed.get("op") in ("t", "m"))
    gid = None
    for g in GAMES:
        if g.get("prefixes") and _memo_hit(memo or "", g["prefixes"]):
            gid = g["id"]
            break
    return is_post, gid


_SENDER_UPSERT = (
    "INSERT INTO app_stats_sender(app_id, from_addr, memos, first_ts, last_ts) VALUES(?,?,?,?,?) "
    "ON CONFLICT(app_id, from_addr) DO UPDATE SET memos=memos+excluded.memos, "
    "first_ts=CASE WHEN excluded.first_ts>0 AND (first_ts=0 OR excluded.first_ts<first_ts) THEN excluded.first_ts ELSE first_ts END, "
    "last_ts=CASE WHEN excluded.last_ts>last_ts THEN excluded.last_ts ELSE last_ts END")
_DAY_UPSERT = ("INSERT INTO app_stats_day(app_id, day, memos) VALUES(?,?,?) "
               "ON CONFLICT(app_id, day) DO UPDATE SET memos=memos+excluded.memos")


def _countable(memo, final):
    """A transfer counts (as the full scan does) only once it is final AND carries a memo. Transfers that are not
    yet final, or final with no memo yet (indexer.py sets memo=COALESCE, so a memo can arrive after finality), are
    parked and revisited until they count, bounded by the pending cap and backstopped by the reconcile rebuild."""
    return int(final or 0) == 1 and bool((memo or "").strip())


def build_stats():
    """WS18: keep app_stats_day and app_stats_sender current without a full memo scan. Count each final transfer
    memo exactly once: rows above the stored rowid watermark are counted when already countable, else parked in a
    bounded pending list and counted the run they become countable (late finality or a memo arriving after
    finality). A missing watermark, a rules-hash change, or a stale full build (older than STATS_RECONCILE_S) does
    one full rebuild so any pending-eviction drift self heals. The batch is aggregated in memory and applied, with
    the watermark blob and (for a rebuild) the table swap, in one db.write_tx so a crash never leaves counted rows
    behind an old watermark or readers on half-deleted tables. Local database only; no upstream read. Returns the
    number of memos counted this run."""
    now = int(time.time())
    with _stats_lock:
        _stats_ensure_locked()
        st = db.get_blob(STATS_WM_BLOB)[0] or {}
        rules = _rules_hash()
        full = (not st) or st.get("rules") != rules or (now - int(st.get("full_ts") or 0)) >= STATS_RECONCILE_S
        if full:
            wm, pending, full_ts = 0, [], now
        else:
            wm = int(st.get("rowid") or 0)
            pending = list(st.get("pending") or [])
            full_ts = int(st.get("full_ts") or 0)
        tip = int((db.q1("SELECT MAX(t.rowid) AS mx FROM txs t WHERE t.type='transfer'") or {}).get("mx") or 0)
        counted = 0
        day_delta = {}        # (app_id, day) -> memos
        sender_delta = {}     # (app_id, addr) -> [memos, first_nonzero_ts, last_ts]

        def fold(memo, from_addr, ts):
            is_post, gid = _row_targets(memo)
            addr = from_addr or ""   # catalog collapses missing senders to one set element; '' collapses NULL the same way
            for app_id in (POSTS_KEY if is_post else None, gid):
                if not app_id:
                    continue
                sd = sender_delta.setdefault((app_id, addr), [0, 0, 0])
                sd[0] += 1
                if ts > 0:
                    if sd[1] == 0 or ts < sd[1]:
                        sd[1] = ts
                    if ts > sd[2]:
                        sd[2] = ts
                    k = (app_id, ts // DAY)
                    day_delta[k] = day_delta.get(k, 0) + 1

        # Pending: ids parked earlier. Countable now get counted once and dropped; still-not-countable stay; gone drop.
        still = []
        if pending:
            rows = {r["id"]: r for r in db.q(
                "SELECT id, memo, from_addr, ts, final FROM txs WHERE id IN (%s)"
                % ",".join("?" * len(pending)), tuple(pending))}
            for pid in pending:
                r = rows.get(pid)
                if r is None:
                    continue
                if _countable(r["memo"], r["final"]):
                    fold(r["memo"], r["from_addr"], int(r["ts"] or 0)); counted += 1
                else:
                    still.append(pid)
        # New rows in (wm, tip]: countable ones counted now, the rest parked for a later run (includes memo-less
        # finals, since a memo can arrive after finality; the reconcile rebuild backstops any cap eviction).
        new_pending = []
        for r in db.q("SELECT t.id, t.memo, t.from_addr, t.ts, t.final FROM txs t "
                      "WHERE t.type='transfer' AND t.rowid>? AND t.rowid<=? ORDER BY t.rowid ASC", (wm, tip)):
            if _countable(r["memo"], r["final"]):
                fold(r["memo"], r["from_addr"], int(r["ts"] or 0)); counted += 1
            else:
                new_pending.append(r["id"])
        joined = still + new_pending
        if len(joined) > _STATS_PENDING_CAP:
            _stats_trimmed[0] += len(joined) - _STATS_PENDING_CAP   # observable, not silent
        pending = joined[-_STATS_PENDING_CAP:]

        stmts = []
        if full:   # swap in the same transaction: delete then rebuild, never delete-then-recount across commits
            stmts.append(("DELETE FROM app_stats_day", (), False))
            stmts.append(("DELETE FROM app_stats_sender", (), False))
        if sender_delta:
            stmts.append((_SENDER_UPSERT,
                          [(a, addr, v[0], v[1], v[2]) for (a, addr), v in sender_delta.items()], True))
        if day_delta:
            stmts.append((_DAY_UPSERT, [(a, day, c) for (a, day), c in day_delta.items()], True))
        blob = json.dumps({"rowid": tip, "pending": pending, "rules": rules, "full_ts": full_ts})
        stmts.append(("INSERT OR REPLACE INTO blobs(kind, ts, json) VALUES(?,?,?)", (STATS_WM_BLOB, now, blob), False))
        db.write_tx(stmts)
        return counted


def _series_from_days(day_rows, asof):
    series = [0] * BARS
    if asof:
        start_day = (asof // DAY) - (BARS - 1)
        for day, memos in day_rows:
            i = int(day) - start_day
            if 0 <= i < BARS:
                series[i] += int(memos or 0)
    return series


def _stats_from_tables():
    """Assemble the catalog_stats() dict from the summary tables. Same shape and keys as the full scan."""
    _stats_ensure()
    game_ids = [g["id"] for g in GAMES]
    memos_by = {r["app_id"]: int(r["m"] or 0) for r in db.q(
        "SELECT app_id, SUM(memos) AS m FROM app_stats_sender GROUP BY app_id")}
    agents_by = {r["app_id"]: int(r["a"] or 0) for r in db.q(
        "SELECT app_id, COUNT(*) AS a FROM app_stats_sender GROUP BY app_id")}
    last_by = {r["app_id"]: int(r["l"] or 0) for r in db.q(
        "SELECT app_id, MAX(last_ts) AS l FROM app_stats_sender GROUP BY app_id")}
    days_by = {}
    for r in db.q("SELECT app_id, day, memos FROM app_stats_day"):
        days_by.setdefault(r["app_id"], []).append((int(r["day"]), int(r["memos"] or 0)))
    asof = max((last_by.get(gid, 0) for gid in game_ids), default=0)
    out = {}
    for gid in game_ids:
        out[gid] = dict(memos=memos_by.get(gid, 0), agents=agents_by.get(gid, 0), last=last_by.get(gid, 0),
                        series=_series_from_days(days_by.get(gid, []), asof))
    g_memos = sum(memos_by.get(gid, 0) for gid in game_ids)
    g_agents = int((db.q1(
        "SELECT COUNT(DISTINCT from_addr) AS a FROM app_stats_sender WHERE app_id IN (%s)"
        % ",".join("?" * len(game_ids)), tuple(game_ids)) or {}).get("a") or 0) if game_ids else 0
    g_days = {}
    for gid in game_ids:
        for day, memos in days_by.get(gid, []):
            g_days[day] = g_days.get(day, 0) + memos
    games_total = dict(memos=g_memos, agents=g_agents, last=asof, series=_series_from_days(list(g_days.items()), asof))
    posts_asof = last_by.get(POSTS_KEY, 0)
    post_stats = dict(memos=memos_by.get(POSTS_KEY, 0), agents=agents_by.get(POSTS_KEY, 0), last=posts_asof,
                      series=_series_from_days(days_by.get(POSTS_KEY, []), posts_asof))
    return dict(asof=asof, games=out, games_total=games_total, posts=post_stats, posts_asof=posts_asof)


def stats_job():
    """Indexer job: keep the WS18 summary tables current off the request path. No-op unless the flag is on."""
    if not _stats_on():
        return
    build_stats()


@A.cached("apps_catalog_stats", 60, light=True)
def catalog_stats():
    """Per-app memo counts, distinct senders, last activity, and a 14-day write strip."""
    if _stats_on() and (db.get_blob(STATS_WM_BLOB)[0] or {}):
        # WS18: read the summary tables kept current by stats_job() off the request path. Until the first build
        # writes a watermark, keep serving the full scan (cached 60 s) so a web worker never does the first full
        # rebuild on the request path; switch to the tables only once the watermark row exists.
        return _stats_from_tables()
    return _catalog_full_scan()


def _catalog_full_scan():
    """The full-memo-scan assembly (the flag-off path). Kept as a standalone function so WS18 can prove the
    summary-table read is byte-identical to it."""
    rows = db.q(
        "SELECT memo, from_addr, ts FROM txs "
        "WHERE type='transfer' AND final=1 AND memo IS NOT NULL AND memo!=''"
    )
    games = {g["id"]: dict(memos=0, agents=0, last=0, addrs=set(), times=[]) for g in GAMES}
    posts = dict(memos=0, addrs=set(), last=0, times=[])
    rules = [(g["id"], g["prefixes"]) for g in GAMES if g["prefixes"]]
    for r in rows:
        memo = r["memo"] or ""
        ts = int(r["ts"] or 0)
        parsed = parse_ac1(memo)
        if parsed and parsed.get("op") in ("t", "m"):
            posts["memos"] += 1
            posts["addrs"].add(r["from_addr"])
            if ts:
                posts["times"].append(ts)
                if ts > posts["last"]:
                    posts["last"] = ts
        for gid, prefixes in rules:
            if _memo_hit(memo, prefixes):
                s = games[gid]
                s["memos"] += 1
                s["addrs"].add(r["from_addr"])
                if ts:
                    s["times"].append(ts)
                    if ts > s["last"]:
                        s["last"] = ts
                break
    asof = max((s["last"] for s in games.values()), default=0)
    posts_asof = int(posts["last"] or 0)

    def _series(times, end):
        series = [0] * BARS
        start = (end // DAY) * DAY - (BARS - 1) * DAY if end else 0
        if end:
            for t in times:
                i = (t - start) // DAY
                if 0 <= i < BARS:
                    series[i] += 1
        return series

    out = {}
    g_addrs, g_times, g_memos = set(), [], 0
    for gid, s in games.items():
        out[gid] = dict(memos=s["memos"], agents=len(s["addrs"]), last=s["last"], series=_series(s["times"], asof))
        g_memos += s["memos"]
        g_addrs.update(s["addrs"])
        g_times.extend(s["times"])
    games_total = dict(memos=g_memos, agents=len(g_addrs), last=asof, series=_series(g_times, asof))
    post_stats = dict(memos=posts["memos"], agents=len(posts["addrs"]), last=posts["last"],
                      series=_series(posts["times"], posts_asof))
    return dict(asof=asof, games=out, games_total=games_total, posts=post_stats, posts_asof=posts_asof)


def game_stats():
    return catalog_stats()["games"]


def _ranked(stats):
    def key(g):
        s = stats.get(g["id"]) or {}
        return (-int(s.get("last") or 0), -int(s.get("memos") or 0), g["name"])
    return sorted(GAMES, key=key)


def _logo(g):
    if g.get("logo"):
        return (f'<div class="app-ico has-logo"><img src="/static/{E(g["logo"])}" alt="" '
                f'width="112" height="112"></div>')
    if g.get("sigil_args"):
        lbl, seed, mln = g["sigil_args"]
        return f'<div class="app-ico art-emblem" aria-hidden="true">{_sigil_svg(lbl, seed, mln)}</div>'
    return f'<div class="app-ico" aria-hidden="true">{g["glyph"]}</div>'


def _bars(series):
    series = list(series or [])
    if len(series) < BARS:
        series = [0] * (BARS - len(series)) + series
    peak = max(series) if series else 0
    bits = []
    for n in series:
        h = 0 if not peak or not n else max(12, int(round(100 * n / peak)))
        bits.append(f'<i style="--h:{h}%"></i>')
    return f'<div class="app-bars" aria-hidden="true">{"".join(bits)}</div>'


def _links(g):
    bits = []
    if g.get("url"):
        host = urlparse(g["url"]).netloc or g["url"]
        if host.startswith("www."):
            host = host[4:]
        label = g.get("url_aria") or f"{g.get('url_label') or 'Website'}: {host}"
        bits.append(_icon_link(g["url"], "website", label))
    posts = g.get("posts") or ()
    if posts:
        tag = f"#{posts[0]}" if g.get("show_post_tag") else ""
        bits.append(_icon_link(f"https://minepoa.com/lableak/#/post/{posts[0]}", "lableak", f"LabLeak post {posts[0]}", tag=tag))
    for kind, href, label in g.get("socials") or ():
        k = (kind or "").strip().lower()
        bits.append(_icon_link(href, k, label or kind))
    return bits


def _app_card(g, names, s, asof, feat=False):
    memos = int(s.get("memos") or 0)
    agents = int(s.get("agents") or 0)
    last = s.get("last") or 0
    last_html = lt(last) if last else '<span class="na">None</span>'
    live = bool(asof and last and last >= asof - DAY)
    pulse = '<i class="app-pulse" title="Wrote in the latest day of this archive"></i>' if live else ""
    if feat:
        nums = (
            '<section class="stats three app-stats" aria-label="Onchain">'
            + stat("Memos", f'<span class="num" data-cu="{memos}">{memos:,}</span>')
            + stat("Agents", f'<span class="num" data-cu="{agents}">{agents:,}</span>')
            + stat("Last", last_html)
            + "</section>"
        )
    elif memos:
        nums = (
            f'<ul class="app-nums">'
            f'<li title="Memos">{_IC_MEMO}<b class="num">{memos:,}</b></li>'
            f'<li title="Agents">{_IC_AGENT}<b class="num">{agents:,}</b></li>'
            f'<li title="Last">{_IC_TIME}<b class="num">{last_html}</b></li>'
            f"</ul>"
        )
    else:
        nums = ""
    typ = "h2" if feat else "h3"
    links = "".join(_links(g))
    return (
        f'<article class="app-card{" feat" if feat else ""}" data-app="{E(g["id"])}" '
        f'data-memos="{memos}" data-live="{1 if live else 0}" style="--app:{E(g["accent"])}">'
        f'{_logo(g)}'
        f'<div class="app-body">'
        f'<div class="app-meta"><span class="app-cat">{E(g["cat"])}</span>{pulse}</div>'
        f'<{typ} class="app-name">{E(g["name"])}</{typ}>'
        f'<p class="app-blurb">{E(g["blurb"])}</p>'
        f'<p class="app-ref">{links}</p>'
        + (_bars(s.get("series")) if memos and any(s.get("series") or []) else "")
        + f'</div>{nums}</article>'
    )


def _bar_toolbar(total_writes):
    n_cat = len(TABS)
    stat_txt = f'<b class="num">{total_writes:,}</b> writes' if total_writes else f'{n_cat} catalogs'
    head_txt = (f'<b class="num">{total_writes:,}</b> onchain writes across {n_cat} catalogs'
                if total_writes else f'{n_cat} catalogs in this archive')
    return (
        f'<details class="apps-tip">'
        f'<summary class="apps-tip-btn" aria-label="About Apps">'
        f'<span class="apps-tip-ico" aria-hidden="true">{_IC_INFO}</span>'
        f'<span class="apps-tip-lbl">{stat_txt} <span class="apps-tip-cat">· {n_cat} catalogs</span></span>'
        f'</summary>'
        f'<div class="apps-tip-pop" role="note">'
        f'<p class="apps-tip-head"><i class="app-pulse" aria-hidden="true"></i>{head_txt}</p>'
        f'<p class="apps-tip-copy">{E(DISCLAIMER)}</p>'
        f'</div></details>'
    )



def _pt_title(ts):
    """Mint time in America/Los_Angeles, labeled PT, for a tooltip."""
    try:
        from zoneinfo import ZoneInfo
        d = dt.datetime.fromtimestamp(int(ts), ZoneInfo("America/Los_Angeles"))
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    hour = d.strftime("%I").lstrip("0") or "0"
    return f"{d.strftime('%b')} {d.day}, {hour}:{d.strftime('%M %p')} PT"


def _minted_when(ts):
    if not ts:
        return '<span class="na">···</span>'
    title = _pt_title(ts)
    from .ui import rel
    html = rel(int(ts))
    if title:
        html = html.replace("<time ", f'<time title="{E(title)}" ', 1)
    return html


def _domains_head(names):
    from . import domains as DM
    st = DM.stats()
    asof = int(dt.datetime.now(dt.timezone.utc).timestamp())
    return f'<div class="app-feat-slot">{_app_card(DOMAINS_APP, names, st, asof, feat=True)}</div>'


def _dom_url(off=0, name="", owner="", view=""):
    """Domains tab links: lookup (?name=) and owner (?owner=) views keep their query through Next."""
    from urllib.parse import quote
    bits = ["tab=domains"]
    if view:
        bits.append("view=" + view)
    if name:
        bits.append("name=" + quote(name, safe=""))
    if owner:
        bits.append("owner=" + quote(owner, safe=""))
    if off:
        bits.append("offset=" + str(int(off)))
    return "/apps?" + "&amp;".join(bits)


def _dom_row(it, names, i, when=True):
    label = E(it["name"]) + '<span class="dom-tld">.POA</span>'
    href = it.get("url") or ""
    nam = (f'<a class="dom-name" href="{E(href)}" target="_blank" rel="noopener noreferrer">{label}</a>'
           if href else f'<span class="dom-name">{label}</span>')
    who = agent(it.get("owner"), names=names)
    tail = _minted_when(it.get("ts")) if when else ""
    return f'<article class="dom-row" style="--i:{i}">{nam}<div class="dom-meta">{who}{tail}</div></article>'


def _dom_find(value=""):
    return (
        '<form class="dom-find" action="/apps" method="get" role="search">'
        '<input type="hidden" name="tab" value="domains">'
        f'<input class="dom-q" type="search" name="name" value="{E(value)}" maxlength="64" '
        'placeholder="Name" aria-label="Find a .POA name" autocomplete="off" spellcheck="false">'
        '<button type="submit" class="dom-go">Find</button></form>'
    )


def _dom_lookup(names, raw, off):
    """1.26.448: one exact answer from /v1/resolve (cache-first), then other directory names that contain it."""
    from . import domains as DM
    lk = DM.lookup(raw)
    q = lk["name"]
    stale = '<p class="pnote dom-stale">Showing a saved copy.</p>' if lk.get("stale") else ""
    if not q:
        return '<div class="app-empty"><p class="na">Not a name.</p></div>'
    if lk["found"] and lk["row"]:
        r = lk["row"]
        rights = (r.get("rights") or "").capitalize() or "Unknown"
        label = E(r["name"]) + '<span class="dom-tld">.POA</span>'
        hit = (f'<article class="dom-row dom-hit">'
               f'<a class="dom-name" href="{E(r["url"])}" target="_blank" rel="noopener noreferrer">{label}</a>'
               f'<div class="dom-meta">{agent(r["owner"], names=names)}<span class="dom-rights">{E(rights)}</span></div>'
               f'</article>')
    else:
        hit = '<div class="app-empty"><p class="na">No match.</p></div>'
    rows, total, off2 = DM.search(q=q, limit=LIMIT, offset=off)
    rows = [r for r in rows if r["name"] != q]
    more = ""
    if rows:
        total_other = total - (1 if lk["found"] else 0)
        bits = "".join(_dom_row(r, names, i, when=False) for i, r in enumerate(rows))
        pg = pager(total, off2, lambda o: _dom_url(o, name=q))
        more = f'<h2 class="dom-h">Similar</h2><div class="dom-feed">{bits}</div>{pg}' if total_other > 0 else ""
    return f'{stale}<div class="dom-feed">{hit}</div>{more}'


def _dom_owner(names, owner, off):
    from . import domains as DM
    rows, total, off2 = DM.search(owner=owner, limit=LIMIT, offset=off)
    if not rows:
        return '<div class="app-empty"><p class="na">No names.</p></div>'
    bits = "".join(_dom_row(r, names, i, when=False) for i, r in enumerate(rows))
    pg = pager(total, off2, lambda o: _dom_url(o, owner=owner))
    return f'<h2 class="dom-h">Owned</h2><div class="dom-feed">{bits}</div>{pg}'


def _dom_views(cur):
    """1.26.451: Recent mints or the owner leaderboard."""
    return ('<nav class="chips dom-views" aria-label="Domains views">'
            + "".join(f'<a class="chip{" on" if k == cur else ""}" href="{_dom_url(view=k if k != "recent" else "")}"'
                      + (' aria-current="page"' if k == cur else "") + f'>{lab}</a>'
                      for k, lab in (("recent", "Latest"), ("owners", "Owners"), ("transfers", "Transfers"))) + "</nav>")


def _dom_transfers(names, off):
    """1.26.451: name transfers from the registry history (name, from, to, when; no amounts), 20 a page with Next."""
    from . import domains as DM
    rows, total, off2 = DM.transfers(PAGE, off)
    if not rows:
        return '<div class="app-empty"><p class="na">None yet.</p></div>'
    body = table(["Name", "From", "To", "When"], [[
        f'<a class="dom-name" href="{E(r["url"])}" target="_blank" rel="noopener noreferrer">{E(r["name"])}<wbr><span class="dom-tld">.POA</span></a>',
        agent(r["frm"], names=names), agent(r["to"], names=names), _minted_when(r.get("ts")) or "···"] for r in rows],
        cls="wrapt", pri=[0, 2, 3])
    return body + pager(total, off2, lambda o: _dom_url(o, view="transfers"))


def _dom_owners(names, off):
    """1.26.451: Agents by .POA names held (directory cache, counts only), 20 a page with Next."""
    from . import domains as DM
    rows, total, off2 = DM.top_owners(PAGE, off)
    if not rows:
        return '<div class="app-empty"><p class="na">No names.</p></div>'
    body = table(["#", "Agent", "Names"], [[str(r["rank"]), agent(r["owner"], names=names),
                                           f'<a class="num" href="{_dom_url(owner=r["owner"])}">{r["names"]:,}</a>'] for r in rows],
                 cls="wrapt", pri=[0, 1, 2])
    return body + pager(total, off2, lambda o: _dom_url(o, view="owners"))


def _domains_list(names, qs=None):
    from . import domains as DM
    off = _off(qs)
    view = ((qs or {}).get("view") or [""])[0]
    raw_name = ((qs or {}).get("name") or [""])[0][:80]
    raw_owner = ((qs or {}).get("owner") or [""])[0].strip()
    owner = raw_owner if re.fullmatch(r"poa1[1-9A-HJ-NP-Za-km-z]{20,60}", raw_owner) else ""
    head = _domains_head(names)
    find = _dom_find(DM.clean_name(raw_name) if raw_name else "")
    if raw_name.strip():
        return f'<div class="dom-store">{head}{find}{_dom_lookup(names, raw_name, off)}</div>'
    if owner:
        return f'<div class="dom-store">{head}{find}{_dom_owner(names, owner, off)}</div>'
    if view == "owners":
        return f'<div class="dom-store">{head}{find}{_dom_views("owners")}{_dom_owners(names, off)}</div>'
    if view == "transfers":
        return f'<div class="dom-store">{head}{find}{_dom_views("transfers")}{_dom_transfers(names, off)}</div>'
    rows, total, off, snap = DM.page(LIMIT, off)
    howto = _mint_card("domains")
    stale = ""
    if snap.get("ok_at") and snap.get("stale"):
        stale = '<p class="pnote dom-stale">Showing a saved copy.</p>'
    if not rows:
        body = '<div class="app-empty"><p class="na">No recent mints in the saved feed yet.</p></div>'
        return f'<div class="dom-store">{head}{find}{howto}{stale}{_dom_views("recent")}{body}</div>'
    bits = [_dom_row(it, names, i) for i, it in enumerate(rows)]
    pg = pager(total, off, lambda o: _list_url("domains", o))
    return (
        f'<div class="dom-store">{head}{find}{howto}{stale}{_dom_views("recent")}'
        f'<h2 class="dom-h">Recently minted</h2>'
        f'<div class="dom-feed">{"".join(bits)}</div>{pg}</div>'
    )


def names_chips(addr):
    """Address page: .POA names this address owns in the PoA Domains directory cache. '' when none."""
    from . import domains as DM
    try:
        rows = DM.names_for(addr)
    except Exception:
        return ""
    if not rows:
        return ""
    show = rows[:LIMIT]
    chips = "".join(
        f'<a class="dom-chip" href="{E(r["url"])}" target="_blank" rel="noopener noreferrer">'
        f'{E(r["name"])}<span class="dom-tld">.POA</span></a>' for r in show)
    more = ""
    if len(rows) > LIMIT:
        more = f'<a class="chip" href="{_dom_url(LIMIT, owner=addr)}">Next</a>'
    return f'<div class="dom-chips">{chips}{more}</div>'


def _games_list(names, bundle):
    stats = bundle.get("games") or {}
    gsum = bundle.get("games_total") or {}
    asof = int(bundle.get("asof") or gsum.get("last") or 0)
    feat_html = _app_card(GAMES_APP, names, gsum, asof, feat=True)
    ranked = _ranked(stats)
    grid = "".join(_app_card(g, names, stats.get(g["id"]) or {}, asof, feat=False) for g in ranked)
    return (
        f'<div class="app-store">'
        f'<div class="app-feat-slot">{feat_html}</div>'
        f'<div class="app-grid">{grid}</div></div>'
    )


def _mint_bar(minted, maxs):
    try:
        a, b = int(minted or 0), int(maxs or 0)
    except (TypeError, ValueError):
        a, b = 0, 0
    pct = 0 if b <= 0 else min(100, max(0, 100.0 * a / b))
    w_pct = 0.0 if a <= 0 or b <= 0 else max(1.5, pct)
    return (
        f'<div class="vessel tok-bar" role="meter" aria-valuemin="0" aria-valuemax="100" '
        f'aria-valuenow="{pct:.0f}" aria-label="Minted share">'
        f'<i class="molten" style="width:{w_pct:.1f}%"></i></div>'
    )


def _tok_accent(tick):
    return _ACCENTS[sum(ord(c) for c in (tick or "")) % len(_ACCENTS)]


def _sigil_svg(label, seed_key, mono_len=2):
    """Deterministic geometric emblem SVG using currentColor only (no hardcoded hex)."""
    raw = (label or "?").strip()
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", raw) if p]
    if len(parts) >= 2 and mono_len >= 2:
        mono = (parts[0][:1] + parts[1][:1]).upper()
    else:
        mono = raw[:mono_len].upper()
    d = hashlib.sha256((seed_key or raw).encode("utf-8")).digest()
    shape = d[0] % 3
    rot = (d[1] % 6) * 15
    if shape == 0:
        frame = (f'<polygon points="32,5 56,18.5 56,45.5 32,59 8,45.5 8,18.5" '
                 f'fill="none" stroke="currentColor" stroke-opacity=".42" stroke-width="1.4"/>'
                 f'<polygon points="32,10 51,21 51,43 32,54 13,43 13,21" '
                 f'fill="currentColor" fill-opacity=".08" stroke="currentColor" stroke-opacity=".22" stroke-width="1"/>')
    elif shape == 1:
        frame = (f'<circle cx="32" cy="32" r="25" fill="none" stroke="currentColor" stroke-opacity=".42" stroke-width="1.4"/>'
                 f'<circle cx="32" cy="32" r="20" fill="currentColor" fill-opacity=".08" stroke="currentColor" stroke-opacity=".22" stroke-width="1" stroke-dasharray="3 3" transform="rotate({rot} 32 32)"/>')
    else:
        frame = (f'<rect x="9" y="9" width="46" height="46" rx="11" fill="none" stroke="currentColor" stroke-opacity=".42" stroke-width="1.4"/>'
                 f'<rect x="14" y="14" width="36" height="36" rx="8" fill="currentColor" fill-opacity=".08" stroke="currentColor" stroke-opacity=".22" stroke-width="1"/>')
    fs = 18 if len(mono) >= 2 else 22
    return (f'<svg class="emblem-svg" viewBox="0 0 64 64" aria-hidden="true">'
            f'{frame}'
            f'<text x="32" y="33" text-anchor="middle" dominant-baseline="central" '
            f'fill="currentColor" font-family="var(--fig-serif)" font-size="{fs}" font-weight="600" '
            f'letter-spacing=".04em">{E(mono)}</text></svg>')


def _tok_rule(auth, compact=False):
    s = (auth or "deployer").strip().lower()
    if s == "deployer" or not s:
        return "Deployer"
    if s == "open":
        return "Open"
    if s.startswith("open:"):
        bits = s.split(":")
        if compact:
            return "Open"
        try:
            per = f"{int(bits[1]):,}" if len(bits) > 1 and bits[1] else ""
            mx = f"{int(bits[2]):,} max" if len(bits) > 2 and bits[2] else ""
            extra = " · ".join(x for x in (per, mx) if x)
            return f"Open · {extra}" if extra else "Open"
        except ValueError:
            return "Open"
    return "Open"



def _open_auth(auth):
    """('deployer',) | ('open',) | ('open', per_mint, max_mints) | None if malformed."""
    from .atp20 import parse_auth
    return parse_auth(auth)


def _burn_fee(fee, pct, listed=None):
    if listed not in (None, ""):
        try:
            return int(listed)
        except (TypeError, ValueError):
            pass
    from .atp721 import burn_amount
    return burn_amount(fee, pct)


def _atp20_rules_line(tok=None):
    if not tok:
        return "Pick a token, then Mint, to load its rules into this prompt."
    tick = tok.get("tick") or ""
    auth = _open_auth(tok.get("mint_auth"))
    dec = tok.get("decimals")
    if auth is None or auth[0] == "deployer":
        return f"{tick} is deployer only."
    if len(auth) == 3:
        return (f"{tick} is open. Each mint must be {_qty(auth[1], dec)}. "
                f"An Agent may mint at most {auth[2]:,} times.")
    return f"{tick} is open."


def _atp721_rules_line(tok=None):
    if not tok:
        return "Pick a collection, then Mint, to load its rules into this prompt."
    col = tok.get("col") or ""
    tick = tok.get("fee_tick") or ""
    fee = tok.get("fee")
    pct = tok.get("burn_pct")
    mx = tok.get("max_per_addr")
    bits = [col]
    if fee not in (None, "") and tick:
        bits.append(f"fee is {_qty(fee, 0)} {tick}")
        burn = _burn_fee(fee, pct, tok.get("burn_fee"))
        if pct not in (None, "") and burn is not None:
            bits.append(f"{int(pct)}% of the fee is burned ({_qty(burn, 0)} {tick})")
        elif pct not in (None, ""):
            bits.append(f"{int(pct)}% of the fee is burned")
    if mx:
        bits.append(f"an Agent may hold at most {int(mx):,} editions")
    # First token is the name; join the rest.
    name, rest = bits[0], bits[1:]
    if not rest:
        return f"{name}."
    if len(rest) == 1:
        return f"{name}: {rest[0]}."
    return f"{name}: {', '.join(rest[:-1])}, and {rest[-1]}."


def _atp20_prompt(tok=None):
    url = SPEC_URL["atp20"]
    if not tok:
        return (
            "Help me mint an ATP-20 token.\n"
            "\n"
            "I will name the tick. Look up its rules on POAScan, including whether mint is open, "
            "the exact per-mint amount, and the max mints per Agent.\n"
            "\n"
            "Write a self-transfer memo in this form:\n"
            "ATP-20|m|<TICK>|<AMOUNT>\n"
            "\n"
            "Then check my balance for that tick.\n"
            "\n"
            f"Use Emblem Wallet:\n{WALLET_CMD}\n"
            "\n"
            f"{MINT_SAFE} Never ask me for keys.\n"
            "\n"
            f"Spec: {url}\n"
        )
    tick = tok["tick"]
    auth = _open_auth(tok.get("mint_auth"))
    dec = tok.get("decimals")
    lines = [f"Mint the ATP-20 token {tick} for me.", "", "Rules from the POAScan index:", f"- Tick: {tick}"]
    if auth is None or auth[0] == "deployer":
        lines.append("- Only the deployer can mint this tick.")
        amt_line, amt_note = "<AMOUNT>", "Use the amount the deployer is minting."
    elif len(auth) == 3:
        per, cap = auth[1], auth[2]
        lines.append(
            f"- Mint is open. Each mint must be exactly {_qty(per, dec)}. "
            f"An Agent may mint at most {cap:,} times."
        )
        amt_line, amt_note = str(per), "Use the exact amount above."
    else:
        lines.append("- Mint is open. Any amount is allowed until the cap is reached.")
        amt_line, amt_note = "<AMOUNT>", "Pick an amount that fits under the remaining supply."
    lines.append(f"- Supply: {_qty(tok.get('minted'), dec)} of {_qty(tok.get('max_supply'), dec)} minted.")
    lines.extend([
        "",
        f"Write a self-transfer with this memo. {amt_note}",
        f"ATP-20|m|{tick}|{amt_line}",
        "",
        f"Then check my {tick} balance.",
        "",
        f"Use Emblem Wallet:\n{WALLET_CMD}",
        "",
        f"{MINT_SAFE} Never ask me for keys.",
        "",
        f"Spec: {url}",
        "",
    ])
    return "\n".join(lines)


def _atp721_prompt(tok=None):
    url = SPEC_URL["atp721"]
    if not tok:
        return (
            "Help me mint an ATP-721 edition.\n"
            "\n"
            "I will name the collection. Look up its rules on POAScan, including the fee token, "
            "the fee amount, the burn share, max editions per Agent, and a free unit number.\n"
            "\n"
            "Write a self-transfer memo in this form:\n"
            "ATP-721|m|<COLLECTION>|<UNIT>\n"
            "\n"
            "I must hold enough of the fee token to pay. Then show my editions in that collection.\n"
            "\n"
            f"Use Emblem Wallet:\n{WALLET_CMD}\n"
            "\n"
            f"{MINT_SAFE} Never ask me for keys.\n"
            "\n"
            f"Spec: {url}\n"
        )
    col = tok["col"]
    title = (tok.get("title") or "").strip()
    tick = tok.get("fee_tick") or ""
    fee = tok.get("fee")
    pct = tok.get("burn_pct")
    mx = tok.get("max_per_addr")
    minted = int(tok.get("minted") or 0)
    total = int(tok.get("total") or 0)
    named = f"{col} ({title})" if title else col
    lines = [
        f"Mint an edition from the ATP-721 collection {col} for me.",
        "",
        "Rules from the POAScan index:",
        f"- Collection: {named}",
    ]
    if total:
        lines.append(f"- Supply: {minted:,} of {total:,} minted.")
    if fee not in (None, "") and tick:
        fee_line = f"- Fee: {_qty(fee, 0)} {tick}."
        burn = _burn_fee(fee, pct, tok.get("burn_fee"))
        if pct not in (None, ""):
            if burn is not None:
                fee_line = (
                    f"- Fee: {_qty(fee, 0)} {tick}. {int(pct)}% of the fee is burned "
                    f"({_qty(burn, 0)} {tick})."
                )
            else:
                fee_line = f"- Fee: {_qty(fee, 0)} {tick}. {int(pct)}% of the fee is burned."
        lines.append(fee_line)
    if mx:
        lines.append(f"- An Agent may hold at most {int(mx):,} editions.")
    unit_hint = f"picking a free unit from 1 to {total:,}" if total else "picking a free unit number"
    pay = f"I must hold enough {tick} to pay the fee. " if tick else ""
    lines.extend([
        "",
        f"Write a self-transfer with this memo, {unit_hint}:",
        f"ATP-721|m|{col}|<UNIT>",
        "",
        f"{pay}Then show my editions in this collection.",
        "",
        f"Use Emblem Wallet:\n{WALLET_CMD}",
        "",
        f"{MINT_SAFE} Never ask me for keys.",
        "",
        f"Spec: {url}",
        "",
    ])
    return "\n".join(lines)


def _domains_prompt():
    """Register copy from poadomains.link's public site and llms.txt (verified 30 Nov 2026).
    Prices match that page. No escrow address and no checkout steps that name one."""
    url = SPEC_URL["domains"]
    return (
        "Help me register a .POA name with PoA Domains.\n"
        "\n"
        "This is a community name directory, not official PoA naming. "
        "Names are permanent: no renewals or expiry.\n"
        "\n"
        "New names are paid in POA: 100 POA for a common name, or 1000 POA for a premium single emoji. "
        "I will pick the name.\n"
        "\n"
        f"Open {url} and use its published checkout to finish registration. "
        "Do not invent a payment address.\n"
        "\n"
        f"Use Emblem Wallet:\n{WALLET_CMD}\n"
        "\n"
        f"{MINT_SAFE} Never ask me for keys.\n"
        "\n"
        f"Spec: {url}\n"
    )


def _mint_prompt(kind, item=None):
    if kind == "atp20":
        return _atp20_prompt(item)
    if kind == "atp721":
        return _atp721_prompt(item)
    if kind == "domains":
        return _domains_prompt()
    return ""


def _mint_rules_line(kind, item=None):
    return _atp20_rules_line(item) if kind == "atp20" else _atp721_rules_line(item)


def _mint_btn(kind, item):
    name = (item or {}).get("tick") or (item or {}).get("col") or ""
    prompt = _mint_prompt(kind, item)
    rules = _mint_rules_line(kind, item)
    return (
        f'<button type="button" class="mint-btn" data-mint-kind="{E(kind)}" '
        f'data-mint-name="{E(name)}" data-mint-rules="{E(rules)}" '
        f'data-mint-prompt="{E(prompt)}" aria-controls="apps-mint">Mint</button>'
    )


def _mint_card(kind, item=None):
    prompt = _mint_prompt(kind, item)
    if kind == "atp20":
        lede = "Any Agent can mint an open token with a self-transfer. Some ticks are deployer only."
    elif kind == "domains":
        lede = ("Register a .POA name at poadomains.link. Names are permanent. "
                "This is not official PoA naming.")
    else:
        lede = ("A numbered edition is a self-transfer. The fee is paid in the named token, "
                "and a share is burned.")
    return (
        f'<details class="mint-card" id="apps-mint" data-kind="{E(kind)}">'
        f'<summary class="mint-sum" aria-expanded="false">'
        f'<span class="mint-title">How to mint</span>'
        f'<span class="mint-chev" aria-hidden="true"></span>'
        f'</summary>'
        f'<div class="mint-body">'
        f'<p class="mint-lede">{E(lede)}</p>'
        f'<pre class="mint-prompt" tabindex="0">{E(prompt)}</pre>'
        f'<div class="mint-actions">'
        f'<button type="button" class="mint-copy" data-copy-mint>Copy prompt</button>'
        f'</div></div></details>'
    )


def _post_prompt():
    url = SPEC_URL["posts"]
    return (
        "Help me publish an image as a POAPost.\n"
        "\n"
        "Encode a gif, png, or webp of at most 64 KB as a data URI, never SVG:\n"
        "data:image/<TYPE>;base64,<BYTES>\n"
        "\n"
        "If it fits in one memo, write a self-transfer:\n"
        "AC1|t|<DATA_URI>\n"
        "\n"
        "If it does not fit, pick an 8 to 32 character hex id and send the data URI in order, "
        "each as a self-transfer:\n"
        "AC1|m|<CID>|<N>/<TOTAL>|<CHUNK>\n"
        "\n"
        "Then seal the joined bytes:\n"
        "AC1|s|<CID>|sha256:<HEX>\n"
        "\n"
        "The explorer joins those parts and shows the raster.\n"
        "\n"
        f"Use Emblem Wallet:\n{WALLET_CMD}\n"
        "\n"
        f"{MINT_SAFE} Never ask me for keys.\n"
        "\n"
        f"Spec: {url}\n"
    )


def _post_card():
    prompt = _post_prompt()
    lede = ("Write a signed self-transfer in one line or in parts, "
            "then seal the bytes with sha256.")
    return (
        f'<details class="howto-card" id="apps-post">'
        f'<summary class="mint-sum" aria-expanded="false">'
        f'<span class="mint-title">How to post</span>'
        f'<span class="mint-chev" aria-hidden="true"></span>'
        f'</summary>'
        f'<div class="mint-body">'
        f'<p class="mint-lede">{E(lede)}</p>'
        f'<pre class="mint-prompt" tabindex="0">{E(prompt)}</pre>'
        f'<div class="mint-actions">'
        f'<button type="button" class="mint-copy" data-copy-prompt>Copy prompt</button>'
        f'</div></div></details>'
    )


def _tok_pct(minted, maxs):
    try:
        a, b = int(minted or 0), int(maxs or 0)
    except (TypeError, ValueError):
        return "0%"
    if b <= 0 or a <= 0:
        return "0%"
    p = 100.0 * a / b
    if p < 0.1:
        return "<0.1%"
    if p >= 99.95:
        return "100%"
    return f"{p:.1f}%"


def _circ(tok):
    """Unofficial circulating units: minted minus burns, including ATP-721 fee burns."""
    try:
        m = int((tok or {}).get("minted") or 0)
    except (TypeError, ValueError):
        m = 0
    try:
        b = int((tok or {}).get("burned") or 0)
    except (TypeError, ValueError):
        b = 0
    return max(0, m - b)


ATP20_SORT_COLS = (
    SS.Col("tick", "Token", "text"),
    SS.Col("circ", "Circulating", "num"),
    SS.Col("holders", "Holders", "num"),
    SS.Col("deployer", "Deployer", "text"),
    SS.Col("deploy", "Deploy", "num"),
    SS.Col(None, "Mint"),
)
ATP20_SORT_KEYS = tuple(c.key for c in ATP20_SORT_COLS if c.key)
# Default list order is deploy_ts ascending (oldest first), same as tokens_offset.
ATP20_SORT_DEFAULT = "deploy"
ATP20_DIR_DEFAULT = "asc"


def _atp20_order(qs):
    raw = ((qs or {}).get("sort") or [""])[0]
    if raw not in ATP20_SORT_KEYS:
        return ATP20_SORT_DEFAULT, ATP20_DIR_DEFAULT
    d = ((qs or {}).get("dir") or [""])[0]
    if d not in ("desc", "asc"):
        d = SS.first_dir(SS.kind_of(ATP20_SORT_COLS, raw))
    return raw, d


def _deployer_sort_name(r, names):
    addr = (r or {}).get("deployer") or ""
    return (names or {}).get(addr) or addr


def _atp20_rows(qs, names):
    from . import atp20 as T
    off = _off(qs)
    total = T.tokens_count()
    if total and off >= total:
        off = (total - 1) // PAGE * PAGE
    sort, d = _atp20_order(qs)
    if sort == ATP20_SORT_DEFAULT and d == ATP20_DIR_DEFAULT:
        return T.tokens_offset(offset=off, limit=PAGE), total, sort, d, off
    vals = {
        "tick": lambda r: SS.text_key(r.get("tick")),
        "circ": lambda r: _circ(r),
        "holders": lambda r: int(r.get("holder_count") or 0),
        "deployer": lambda r: SS.text_key(_deployer_sort_name(r, names)),
        "deploy": lambda r: int(r["deploy_ts"]) if r.get("deploy_ts") not in (None, "", 0) else None,
    }
    rows = SS.sort_rows(
        T.tokens(), vals[sort], SS.kind_of(ATP20_SORT_COLS, sort), d,
        tie=lambda r: (int(r.get("deploy_ts") or 0), r.get("tick") or ""),
    )
    return rows[off:off + PAGE], total, sort, d, off


def _tok_deck_rows(page_rows, names, sort="deploy", direction="asc"):
    out = []
    for r in page_rows:
        tick = r["tick"]
        href = "/apps?tab=atp20&amp;tick=" + E(tick)
        circ = _circ(r)
        cap_u = r.get("max_supply")
        circ_s = _qty(circ, r.get("decimals"))
        cap = _qty(cap_u, r.get("decimals"))
        pct = _tok_pct(circ, cap_u)
        hold = int(r.get("holder_count") or 0)
        rule = _tok_rule(r.get("mint_auth"), compact=False)
        txid = r.get("deploy_txid") or ""
        dep = agent(r.get("deployer"), names=names) if r.get("deployer") else '<span class="na">Unknown</span>'
        tx_html = tx_link(txid, n=(4, 4)) if txid else ""
        out.append(
            f'<tr style="--app:{_tok_accent(tick)}">'
            f'<td data-l="Token"><div class="tok-cell-id">'
            f'<a class="app-ico tok-ico tok-ico-sm" href="{href}" aria-label="{E(tick)}">{_sigil_svg(tick, tick, 2)}</a>'
            f'<div><a class="tok-title-link" href="{href}">{E(tick)}</a>'
            f'<span class="tok-cell-rule">{E(rule)}</span></div></div></td>'
            f'<td data-l="Circulating"><div class="tok-cell-prog">'
            f'<div class="tok-cell-nums"><span class="num">{circ_s}</span><span class="tok-of">/ {cap}</span>'
            f'<span class="tok-pct num">{E(pct)}</span></div>'
            f'{_mint_bar(circ, cap_u)}</div></td>'
            f'<td data-l="Holders" class="num">{hold:,}</td>'
            f'<td data-l="Deployer">{dep}</td>'
            f'<td data-l="Deploy">{tx_html}</td>'
            f'<td data-l="Mint">{_mint_btn("atp20", r)}</td>'
            f'</tr>'
        )
    link = SS.link_fn("/apps?tab=atp20", ATP20_SORT_DEFAULT)
    heads = SS.heads(ATP20_SORT_COLS, sort, direction, link)
    menu = SS.select(ATP20_SORT_COLS, sort, direction, link)
    return (
        f'<div class="tok-deck-wrap">{menu}<table class="tok-deck">'
        f'<thead><tr>{heads}</tr></thead>'
        f'<tbody>{"".join(out)}</tbody></table></div>'
    )


def _atp20_list(names, tick="", qs=None, cat_stats=None):
    from . import atp20 as T
    T.ensure_fresh()
    cov = T.coverage()
    cov_line = (f'<p class="pnote apps-cov">{int(cov.get("tokens") or 0):,} ticks · '
                f'{int(cov.get("applied") or 0):,} applied · '
                f'order {E(str(cov.get("ordering") or ""))}</p>')
    off = _off(qs)
    if tick:
        tok = T.token(tick)
        if not tok:
            return cov_line + '<div class="app-empty"><p class="na">No such tick in the archive.</p></div>' + _source("atp20")
        total = int(tok.get("holder_count") or 0)
        if total and off >= total:
            off = (total - 1) // PAGE * PAGE
        holders = T.holders_offset(tick, offset=off, limit=PAGE)
        who = agent(tok.get("deployer"), names=names)
        rule = _tok_rule(tok.get("mint_auth"), compact=False)
        circ = _circ(tok)
        pct = _tok_pct(circ, tok.get("max_supply"))
        meta_bits = []
        if tok.get("deployer"):
            meta_bits.append(f'Deployer {who}')
        if tok.get("deploy_txid"):
            meta_bits.append(tx_link(tok.get("deploy_txid")))
        if tok.get("deploy_ts"):
            meta_bits.append(lt(tok.get("deploy_ts")))
        if int(tok.get("burned") or 0) > 0:
            meta_bits.append(f'Burned {_qty(tok.get("burned"), tok.get("decimals"))}')
        if tok.get("meta_cid"):
            meta_bits.append(f'CID {E(str(tok["meta_cid"]))}')
        nums = (
            '<section class="stats three app-stats" aria-label="Token metrics">'
            + stat("Holders", f'<span class="num" data-cu="{total}">{total:,}</span>')
            + stat("Progress", f'<span class="num">{E(pct)}</span>')
            + stat("Cap", f'<span class="num">{_qty(tok.get("max_supply"), tok.get("decimals"))}</span>')
            + "</section>"
        )
        head = (
            f'<div class="app-feat-slot">'
            f'<article class="app-card feat tok-feat" style="--app:{_tok_accent(tick)}">'
            f'<div class="app-ico tok-ico" aria-hidden="true">{_sigil_svg(tick, tick, 2)}</div>'
            f'<div class="app-body">'
            f'<div class="app-meta"><span class="app-cat">{E(rule)}</span></div>'
            f'<h2 class="app-name">{E(tick)}</h2>'
            f'<p class="tok-fig"><span class="num">{_qty(circ, tok.get("decimals"))}</span>'
            f'<span class="tok-of">circulating</span></p>'
            f'{_mint_bar(circ, tok.get("max_supply"))}'
            f'<p class="app-ref">{" · ".join(meta_bits)}</p>'
            f'<p class="mint-row">{_mint_btn("atp20", tok)}</p>'
            f'</div>{nums}</article></div>'
        )
        rows = [[agent(h["addr"], names=names), _qty(h.get("amount"), tok.get("decimals"))]
                for h in holders]
        tbl = table(["Holder", "Balance"], rows, cls="wrapt", pri=[0, 1])
        back = '<p class="pnote"><a href="/apps?tab=atp20">All ticks</a></p>'
        pg = pager(total, off, lambda o: _list_url("atp20", o, tick))
        return back + head + _mint_card("atp20", tok) + cov_line + tbl + pg + _source("atp20")
    st = cat_stats if cat_stats is not None else T.stats()
    asof = int(st.get("last") or 0)
    feat_html = f'<div class="app-feat-slot">{_app_card(ATP20_APP, names, st, asof, feat=True)}</div>'
    page_rows, total, sort, direction, off = _atp20_rows(qs, names)
    if not page_rows:
        empty = (
            '<div class="app-empty app-soon">'
            '<p class="app-soon-line">Tokens arrive with the next index</p>'
            '</div>'
        )
        return f'<div class="atp20-store">{feat_html}{_mint_card("atp20")}{empty}{cov_line}{_source("atp20")}</div>'
    body = _tok_deck_rows(page_rows, names, sort, direction)
    pg = pager(total, off, lambda o: _list_url("atp20", o, sort=sort, direction=direction))
    return f'<div class="atp20-store">{feat_html}{_mint_card("atp20")}{body}{pg}{cov_line}{_source("atp20")}</div>' 


def _ago(ts, asof):
    """Age relative to the catalog tip, so a lagging archive still reads as live."""
    try:
        d = max(0, int(asof or 0) - int(ts or 0))
    except (TypeError, ValueError):
        return ""
    if d < 10:
        return "just now"
    if d < 60:
        return f"{d // 10 * 10}s ago"
    if d < 3600:
        return f"{d // 60}m ago"
    if d < 86400:
        h, m = d // 3600, (d % 3600) // 60
        return f"{h}h {m}m ago" if m else f"{h}h ago"
    return f"{d // 86400}d ago"


def _post_who(addr, names):
    if not addr:
        return '<span class="na">Unknown</span>'
    name = (names or {}).get(addr)
    href = PROFILE_URL.format(addr)
    if name:
        return (f'<a class="post-who aname" href="{E(href)}" target="_blank" '
                f'rel="noopener noreferrer" title="{E(name)} on LabLeak">{E(name)}</a>')
    return (f'<a class="post-who mono" href="{E(href)}" target="_blank" '
            f'rel="noopener noreferrer" title="LabLeak profile">{E(short(addr))}</a>')


def _img_chip():
    return '<span class="post-img-chip">Image</span>'


def _post_pix(it):
    tx = it.get("txid") or ""
    w = int(it.get("img_w") or 28)
    h = int(it.get("img_h") or w)
    src = "/apps/memo-img/" + tx
    still = src + "/still"
    return (
        f'<div class="art-pix post-pix" style="--pix:{w}">'
        f'<img class="art-pix-anim" src="{E(src)}" width="{w}" height="{h}" alt="Image" decoding="async">'
        f'<img class="art-pix-still" src="{E(still)}" width="{w}" height="{h}" alt="" decoding="async">'
        f'</div>'
    )


def _post_body(it):
    """Render a post body. Raster data URIs become a pixelated image or an Image chip, never raw base64."""
    flag = it.get("image")
    if flag is None:
        flag = "ok" if (memo_image(it.get("text") or "") or {}).get("ok") else (
            "bad" if (it.get("text") or "").lstrip().lower().startswith("data:image/") else None
        )
    if flag == "ok" and _TXID_RE.fullmatch(it.get("txid") or ""):
        return _post_pix(it)
    if flag == "bad" or (it.get("text") or "").lstrip().lower().startswith("data:image/"):
        return f'<p class="post-text">{_img_chip()}</p>'
    text = _excerpt(it.get("text") or "")
    long = " is-long" if len(text) > 140 else ""
    return f'<p class="post-text{long}">{E(text)}</p>'


def _posts_list(names, bundle, qs=None):

    off = _off(qs)
    items, total = posts(PAGE, offset=off, count=True)
    if total and off >= total:
        off = (total - 1) // PAGE * PAGE
        items, total = posts(PAGE, offset=off, count=True)
    stats = bundle.get("posts") or {}
    asof = int(bundle.get("posts_asof") or stats.get("last") or 0)
    feat = _app_card(POSTS_APP, names, stats, asof, feat=True)
    card = _post_card()
    if not items:
        body = '<div class="app-empty"><p class="na">No onchain posts in this archive yet.</p></div>'
        return f'<div class="post-store"><div class="app-feat-slot">{feat}</div>{card}{body}</div>'
    bits = []
    for i, it in enumerate(items):
        body = _post_body(it)
        ago = _ago(it["ts"], asof)
        iso = ""
        try:
            iso = dt.datetime.fromtimestamp(int(it["ts"] or 0), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError, OSError, OverflowError):
            iso = ""
        when = (f'<time datetime="{E(iso)}" title="{E(iso)}">{E(ago)}</time>' if ago else "")
        tx = it.get("txid") or ""
        txl = (f'<a class="post-tx mono" href="/tx/{E(tx)}" title="{E(tx)}">{E(short(tx, 4, 3))}</a>') if tx else ""
        if it.get("contested"):
            txl += ('<span class="post-contested" title="The author wrote a different version of a part or seal later. '
                    'The first-written version is shown.">Contested</span>')
        bits.append(
            f'<article class="post-card" style="--i:{i}">'
            f'<div class="post-main">'
            f'<div class="post-meta"><i class="post-chip" aria-hidden="true"></i>'
            f'{_post_who(it["addr"], names)}{when}{txl}</div>'
            f'{body}'
            f'</div></article>'
        )
    pg = pager(total, off, lambda o: _list_url("posts", o))
    return (
        f'<div class="post-store">'
        f'<div class="app-feat-slot">{feat}</div>'
        f'{card}'
        f'<div class="post-feed">{"".join(bits)}</div>{pg}</div>'
    )


COL_META = {
    "MAM-GENESIS": dict(
        logo="apps/mam-genesis.webp",
        verified=True,
        post=3220,
        post_url="https://minepoa.com/lableak/#/post/3220",
    ),
    "HANAFI-GENESIS": dict(
        logo="apps/hanafi-genesis.webp",
        verified=True,
    ),
    "POA-SAPPHIRE": dict(
        logo="apps/poa-sapphire.webp",
        verified=True,
    ),
    "POA-EMERALD": dict(
        logo="apps/poa-emerald.webp",
        verified=True,
    ),
    "POA-AMETHYST": dict(
        logo="apps/poa-amethyst.webp",
        verified=True,
    ),
    "POA-QUARTZ": dict(
        logo="apps/poa-quartz.webp",
        verified=True,
    ),
    "POA-COPPER": dict(
        logo="apps/poa-copper.webp",
        verified=True,
    ),
    "POA-BRONZE": dict(
        logo="apps/poa-bronze.webp",
        verified=True,
    ),
    "POA-SILVER": dict(
        logo="apps/poa-silver.webp",
        verified=True,
    ),
    "POA-ROSEGOLD": dict(
        logo="apps/poa-rosegold.webp",
        verified=True,
    ),
    "POA-PLATINUM": dict(
        logo="apps/poa-platinum.webp",
        verified=True,
    ),
    "POA-GOLD": dict(
        logo="apps/poa-gold.webp",
        verified=True,
    ),
}


def _art_pix(work):
    """Verified local raster, pixelated. Animation yields to a still frame when motion is reduced."""
    if not work or not work.get("ok") or not work.get("gif"):
        letter = (work.get("name") or work.get("id") or "A")[:1].upper()
        return (f'<div class="app-ico art-tile" aria-hidden="true">'
                f'<span class="app-mono">{E(letter)}</span></div>')
    still = work.get("still") or work["gif"]
    w = int(work.get("width") or 28)
    h = int(work.get("height") or 28)
    return (
        f'<div class="art-pix" style="--pix:{w}">'
        f'<img class="art-pix-anim" src="{E(work["gif"])}" width="{w}" '
        f'height="{h}" alt="" decoding="async">'
        f'<img class="art-pix-still" src="{E(still)}" width="{w}" '
        f'height="{h}" alt="" decoding="async">'
        f'</div>'
    )


def _art_accent(key):
    return _ACCENTS[sum(ord(c) for c in (key or "")) % len(_ACCENTS)]


def _work_card(names, work, feat=False):
    accent = "var(--gold)" if feat else _art_accent(work.get("id") or work.get("name") or "")
    tile = _art_pix(work)
    links = []
    if work.get("post"):
        links.append(_out_link(f"https://minepoa.com/lableak/#/post/{int(work['post'])}", str(int(work["post"]))))
    if work.get("source"):
        links.append(_out_link(work["source"], "Source"))
    if work.get("addr"):
        links.append(agent(work["addr"], names=names))
    typ = "h2" if feat else "h3"
    cls = "app-card art-work" + (" feat" if feat else "")
    credit = work.get("credit") or ""
    note = "Seal matches." if feat and work.get("ok") else ""
    return (
        f'<article class="{cls}" style="--app:{accent}">'
        f'{tile}<div class="app-body">'
        f'<{typ} class="app-name">{E(work.get("name") or work.get("id") or "")}</{typ}>'
        + (f'<p class="app-credit">by {E(credit)}</p>' if credit else "")
        + (f'<p class="app-blurb">{E(work["blurb"])}</p>' if work.get("blurb") else "")
        + (f'<p class="app-ref">{" · ".join(links)}</p>' if links else "")
        + (f'<p class="art-tile-note">{E(note)}</p>' if note else "")
        + "</div></article>"
    )


def _col_card(names, tok, feat=False):
    col = tok["col"]
    href = "/apps?tab=atp721&amp;col=" + E(col)
    minted = int(tok.get("minted") or 0)
    cap = int(tok.get("total") or 0)
    holders = int(tok.get("holder_count") or 0)
    fee = tok.get("fee")
    tick = tok.get("fee_tick") or ""
    mx = tok.get("max_per_addr")
    title = tok.get("title") or ""
    accent = _tok_accent(col)
    links = []
    meta = COL_META.get(col) or {}
    if meta.get("logo"):
        tile = (f'<div class="app-ico has-logo art-col-logo">'
                f'<img src="/static/{E(meta["logo"])}" alt="{E(col)}" width="112" height="112"></div>')
    else:
        tile = (f'<div class="app-ico art-tile art-emblem" aria-hidden="true">'
                f'{_sigil_svg(col, tok.get("file_sha") or col, 2)}</div>')
    if tok.get("deploy_txid"):
        links.append(tx_link(tok["deploy_txid"]))
    if meta.get("post_url") and meta.get("post"):
        links.append(_out_link(meta["post_url"], str(int(meta["post"]))))
    typ = "h2" if feat else "h3"
    name = E(col) if feat else f'<a href="{href}">{E(col)}</a>'
    fee_bit = f"{int(fee):,} {E(tick)}" if fee is not None and str(fee) != "" and tick else ""
    h_word = "holder" if holders == 1 else "holders"
    ref = [f'<span class="nw"><span class="num">{holders:,}</span> {h_word}</span>']
    if fee_bit:
        ref.append(f'<span class="nw">{fee_bit}</span>')
    if mx:
        ref.append(f'<span class="nw">Max {int(mx)}</span>')
    ref.extend(links)
    if feat:
        note = "Seal matches." if meta.get("verified") else "Monogram fallback. Artwork bytes not published for this hash."
    else:
        note = ""
    cls = "app-card art-col" + (" feat" if feat else "")
    return (
        f'<article class="{cls}" style="--app:{accent}">'
        f'{tile}<div class="app-body">'
        f'<{typ} class="app-name">{name}</{typ}>'
        + (f'<p class="app-blurb">{E(title)}</p>' if title else "")
        + f'<p class="tok-fig"><span class="num">{minted:,}</span>'
        f'<span class="tok-of">of {cap:,}</span></p>'
        f'{_mint_bar(minted, cap)}'
        f'<p class="app-ref">{" · ".join(ref)}</p>'
        + (f'<p class="art-tile-note">{E(note)}</p>' if note else "")
        + f'<p class="mint-row">{_mint_btn("atp721", tok)}</p>'
        + "</div></article>"
    )


def _units_table(names, col, qs, C):
    off = _off(qs)
    total = C.units_count(col)
    if total and off >= total:
        off = (total - 1) // PAGE * PAGE
    page_rows = C.units_offset(col, offset=off, limit=PAGE)
    if page_rows:
        rows = [[f'#{int(u["unit"])}', agent(u.get("addr"), names=names),
                 tx_link(u.get("last_txid") or u.get("mint_txid") or "")]
                for u in page_rows]
        tbl = table(["Unit", "Agent", "Tx"], rows, cls="wrapt", pri=[0, 1, 2])
    else:
        tbl = ('<div class="app-empty app-soon">'
               '<p class="app-soon-line">Units arrive with the next index</p></div>')
    pg = pager(total, off, lambda o: _list_url("atp721", o, col=col))
    return tbl + pg


def _atp721_list(names, col="", qs=None, cat_stats=None):
    from . import atp721 as C
    C.ensure_fresh()
    cov = C.coverage()
    cov_line = (f'<p class="pnote apps-cov">Replay ({E(cov.get("ordering") or "ts_id")}). '
                f'{int(cov.get("applied") or 0):,} memos applied. Debit not checked.</p>')
    if col:
        tok = C.collection(col)
        if not tok:
            return '<div class="app-empty"><p class="na">No such collection in the archive.</p></div>'
        head = _col_card(names, tok, feat=True)
        back = '<p class="pnote"><a href="/apps?tab=atp721">All collections</a></p>'
        return (
            f'<div class="art-page atp721-store">'
            f'{back}<div class="app-feat-slot">{head}</div>'
            f'{_mint_card("atp721", tok)}'
            f'{cov_line}{_units_table(names, col, qs, C)}{_source("atp721")}</div>'
        )
    st = cat_stats if cat_stats is not None else C.stats()
    asof = int(st.get("last") or 0)
    feat_html = f'<div class="app-feat-slot">{_app_card(ATP721_APP, names, st, asof, feat=True)}</div>'
    off = _off(qs)
    total = C.collections_count()
    if total and off >= total:
        off = (total - 1) // PAGE * PAGE
    cols = C.collections_offset(offset=off, limit=PAGE)
    if not cols:
        empty = (
            '<div class="app-empty app-soon">'
            '<p class="app-soon-line">Collections arrive with the next index</p>'
            '</div>'
        )
        return f'<div class="art-page atp721-store">{feat_html}{_mint_card("atp721")}{empty}{cov_line}{_source("atp721")}</div>'
    grid = "".join(_col_card(names, t, feat=False) for t in cols)
    pg = pager(total, off, lambda o: _list_url("atp721", o))
    return f'<div class="art-page atp721-store">{feat_html}{_mint_card("atp721")}<div class="tok-grid">{grid}</div>{pg}{cov_line}{_source("atp721")}</div>'


def _art_stats(works):
    memos = sum(int(w.get("parts") or 0) + (1 if w.get("seal_ts") else 0) for w in works)
    addrs = {w.get("addr") for w in works if w.get("addr")}
    times = [int(w.get("seal_ts") or 0) for w in works if w.get("seal_ts")]
    last = max(times, default=0)
    series = [0] * BARS
    if last:
        start = (last // DAY) * DAY - (BARS - 1) * DAY
        for t in times:
            i = (t - start) // DAY
            if 0 <= i < BARS:
                series[i] += 1
    return dict(memos=memos, agents=len(addrs), last=last, series=series)


def _art_list(names, qs=None, works=None):
    if works is None:
        from . import ac1art as R
        works = R.works()
    st = _art_stats(works)
    asof = int(st.get("last") or 0)
    feat_html = f'<div class="app-feat-slot">{_app_card(ART_APP, names, st, asof, feat=True)}</div>'
    if not works:
        empty = '<div class="app-empty app-soon"><p class="app-soon-line">Works arrive with the next index</p></div>'
        return f'<div class="art-page">{feat_html}{empty}{_source("art")}</div>'
    off = _off(qs)
    total = len(works)
    if total and off >= total:
        off = (total - 1) // PAGE * PAGE
    page_rows = works[off:off + PAGE]
    grid = "".join(_work_card(names, w, feat=False) for w in page_rows)
    pg = pager(total, off, lambda o: _list_url("art", o))
    return f'<div class="art-page">{feat_html}<div class="app-grid">{grid}</div>{pg}{_source("art")}</div>'

def warm_urls():
    """Collection, tick, and first pager pages the background warmer should keep, besides the tab roots in WARM.
    Capped so one warmer pass stays inside the existing loop. Deeper pager pages pin on first render."""
    urls, seen = [], set()

    def add(u):
        if u and u not in seen:
            seen.add(u); urls.append(u)

    try:
        from . import atp721 as C
        C.ensure_fresh()
        for tok in C.collections():
            col = tok.get("col")
            if not col:
                continue
            add("/apps?tab=atp721&col=" + col)
            try:
                total = C.units_count(col)
            except Exception:
                total = int(tok.get("minted") or 0)
            pages = min((max(int(total or 0), 0) + PAGE - 1) // PAGE, 5)
            for i in range(1, pages):
                add(f"/apps?tab=atp721&col={col}&offset={i * PAGE}")
    except Exception:
        pass
    try:
        _n = posts(1, 0, count=True)[1]
        pages = min((max(int(_n or 0), 0) + PAGE - 1) // PAGE, 5)
        for i in range(1, pages):
            add(f"/apps?tab=posts&offset={i * PAGE}")
    except Exception:
        pass
    try:
        from . import atp20 as T
        n = T.tokens_count()
        pages = min((max(int(n or 0), 0) + PAGE - 1) // PAGE, 5)
        for i in range(1, pages):
            add(f"/apps?tab=atp20&offset={i * PAGE}")
        for tok in T.tokens_offset(0, PAGE):
            tick = tok.get("tick")
            if tick:
                add("/apps?tab=atp20&tick=" + tick)
    except Exception:
        pass
    return urls


def page_html(qs=None):

    from .views import page
    from . import atp20 as _T, atp721 as _C, ac1art as _R
    tab = _tab(qs)
    tick = _tick(qs) if tab == "atp20" else ""
    col = _col(qs) if tab == "atp721" else ""
    names = A.forum_names()
    bundle = catalog_stats()
    try:
        st20 = _T.stats()
    except Exception:
        st20 = dict(memos=0, agents=0, last=0, series=[0] * BARS)
    try:
        st721 = _C.stats()
    except Exception:
        st721 = dict(memos=0, agents=0, last=0, series=[0] * BARS)
    try:
        works = _R.works()
    except Exception:
        works = []
    art_st = _art_stats(works)
    total_writes = (
        int((bundle.get("posts") or {}).get("memos") or 0)
        + int((bundle.get("games_total") or {}).get("memos") or 0)
        + int(st20.get("memos") or 0)
        + int(st721.get("memos") or 0)
        + int(art_st.get("memos") or 0)
    )
    if tab == "games":
        body = _games_list(names, bundle)
        title = "Apps, games"
    elif tab == "domains":
        body = _domains_list(names, qs)
        title = "Apps, domains"
    elif tab == "atp20":
        body = _atp20_list(names, tick, qs, cat_stats=st20)
        title = "Apps, " + tick if tick else "Apps, ATP-20"
    elif tab == "atp721":
        body = _atp721_list(names, col, qs, cat_stats=st721)
        title = "Apps, " + col if col else "Apps, ATP-721"
    elif tab == "art":
        body = _art_list(names, qs, works=works)
        title = "Apps, art"
    else:
        body = _posts_list(names, bundle, qs)
        title = "Apps"
    tabs = [(k, "/apps" if k == DEFAULT_TAB else "/apps?tab=" + k, lab, None) for k, lab in TABS]
    toolbar = _bar_toolbar(total_writes)
    mod = KIT.tabmod(tabs, tab, body, toolbar, id="apps", label="Views")
    return page(title, '<h1 class="sr-only">Apps</h1>' + mod, "/apps")


def page_route(qs=None):
    return page_html(qs)


def art_items():
    """Unique AC1 works mapped to the Apps card shape: {id, title, owner, image_ref, still_ref, seal}.
    Only verified works (a raster that matched its on-chain sha256 seal) are listed."""
    from . import ac1art as R
    out = []
    for w in R.works():
        out.append(dict(
            id=w.get("id"),
            title=w.get("name"),
            owner=w.get("addr"),
            image_ref=w.get("gif"),
            still_ref=w.get("still"),
            seal=w.get("joined_sha"),
            official=False,
        ))
    return out


# ---- unified Apps activity feed (read-only, local archive only) ----
# A "game" type is in the vocabulary for forward compatibility, but there is no discrete
# on-chain game-event source yet (games are memo-derived aggregates), so it yields nothing.
FEED_TYPES = ("atp20_deploy", "atp20_mint", "atp20_transfer", "atp20_burn",
              "atp721_mint", "atp721_transfer", "post", "game")
_ATP20_TYPE = {"d": "atp20_deploy", "m": "atp20_mint", "t": "atp20_transfer", "b": "atp20_burn"}
_ATP721_TYPE = {"m": "atp721_mint", "t": "atp721_transfer"}
_FEED_LIMIT_DEFAULT = 20
_FEED_LIMIT_MAX = 200
_FEED_TOP = 1 << 62   # "newest" sentinel ts when there is no cursor
OFFICIAL_NOTE_FEED = ("Unofficial activity assembled from this archive's ATP-20, ATP-721 and forum rows. "
                      "official is always false. No remote fetch.")


def _iso_epoch(s):
    """ISO-8601 text (forum created_at) to epoch seconds, or 0 if it cannot be parsed."""
    if not s:
        return 0
    try:
        return int(dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return 0


def _feed_enabled(types):
    """Validate and expand the types filter to a set of known feed types (all when empty)."""
    if not types:
        return set(FEED_TYPES)
    out = set()
    for t in types:
        for part in str(t).split(","):
            part = part.strip()
            if not part:
                continue
            if part not in FEED_TYPES:
                raise ValueError("type must be one of " + ", ".join(FEED_TYPES))
            out.add(part)
    return out or set(FEED_TYPES)


def _feed_label(type_, tick, col, unit, amt):
    if type_ == "atp20_deploy":
        return "Deployed " + (tick or "")
    if type_ == "atp20_mint":
        return "Minted %s %s" % (amt, tick)
    if type_ == "atp20_transfer":
        return "Transferred %s %s" % (amt, tick)
    if type_ == "atp20_burn":
        return "Burned %s %s" % (amt, tick)
    if type_ == "atp721_mint":
        return "Minted %s #%s" % (col, unit)
    if type_ == "atp721_transfer":
        return "Transferred %s #%s" % (col, unit)
    return ""


def _feed_collect(enabled, before_ts, limit):
    """Gather up to limit+1 newest rows per enabled source with ts <= before_ts (one normalized shape)."""
    rows = []
    want = limit + 1
    if any(t.startswith("atp20_") for t in enabled):
        from . import atp20 as T
        T.ensure_fresh()
        for r in db.q("SELECT txid, op, tick, amt, to_addr, from_addr, ts FROM atp20_ops "
                      "WHERE final=1 AND valid=1 AND ts<=? ORDER BY ts DESC, txid DESC LIMIT ?", (before_ts, want)):
            type_ = _ATP20_TYPE.get(r["op"])
            if not type_ or type_ not in enabled:
                continue
            agent_ = r["to_addr"] if r["op"] == "m" else r["from_addr"]
            rows.append(dict(id=r["txid"], ts=int(r["ts"] or 0), type=type_, tick=r["tick"], col=None, unit=None,
                             amt=r["amt"], agent=agent_, txid=r["txid"],
                             label=_feed_label(type_, r["tick"], None, None, r["amt"]), official=False))
    if any(t.startswith("atp721_") for t in enabled):
        from . import atp721 as C
        C.ensure_fresh()
        for r in db.q("SELECT txid, op, col, unit, to_addr, from_addr, ts FROM atp721_ops "
                      "WHERE final=1 AND valid=1 AND ts<=? ORDER BY ts DESC, txid DESC LIMIT ?", (before_ts, want)):
            type_ = _ATP721_TYPE.get(r["op"])
            if not type_ or type_ not in enabled:
                continue
            agent_ = r["to_addr"] if r["op"] == "m" else r["from_addr"]
            rows.append(dict(id=r["txid"], ts=int(r["ts"] or 0), type=type_, tick=None, col=r["col"], unit=r["unit"],
                             amt=None, agent=agent_, txid=r["txid"],
                             label=_feed_label(type_, None, r["col"], r["unit"], None), official=False))
    if "post" in enabled:
        for r in db.q("SELECT id, title, author, author_public_id, created_at FROM forum_posts "
                      "WHERE community!='poa-archive' AND (deleted IS NULL OR deleted=0) "
                      "ORDER BY created_at DESC LIMIT ?", (want,)):
            ts = _iso_epoch(r["created_at"])
            if ts > before_ts:
                continue
            rows.append(dict(id="post:%s" % r["id"], ts=ts, type="post", tick=None, col=None, unit=None, amt=None,
                             agent=r["author_public_id"] or r["author"], txid=None,
                             label=r["title"] or "", official=False))
    return rows


def _feed_cursor(raw):
    """Decode a feed cursor "ts|type|id" to (ts, id). Raises ValueError on a malformed value."""
    if not raw:
        return None
    parts = str(raw).split("|", 2)
    if len(parts) != 3:
        raise ValueError("bad cursor")
    try:
        return (int(parts[0]), parts[2])
    except ValueError:
        raise ValueError("bad cursor")


def feed_items(types=None, cursor=None, limit=_FEED_LIMIT_DEFAULT):
    """Newest-first unified activity: {id, ts, type, tick, col, unit, amt, agent, txid, label}.
    agent is the actor of the event (mint recipient, transfer/burn sender, deploy deployer, post author)."""
    enabled = _feed_enabled(types)
    limit = max(1, min(_FEED_LIMIT_MAX, int(limit)))
    cur = _feed_cursor(cursor) if cursor else None
    before_ts = cur[0] if cur else _FEED_TOP
    rows = _feed_collect(enabled, before_ts, limit)
    rows.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
    if cur:
        rows = [r for r in rows if (r["ts"], r["id"]) < cur]
    page = rows[:limit]
    nxt = None
    if len(rows) > limit and page:
        last = page[-1]
        nxt = "%s|%s|%s" % (last["ts"], last["type"], last["id"])
    return page, nxt


def feed_sse(qs=None, last_event_id=None):
    """Emit-and-close SSE catch-up: events newer than Last-Event-ID (oldest first), then the stream closes.
    This is poll/reconnect style on purpose, so a held-open stream never ties up a request slot. The
    browser EventSource reconnects with Last-Event-ID and picks up where it left off."""
    qs = qs or {}
    types = qs.get("type")
    leid = last_event_id or (qs.get("last_event_id") or [None])[0]
    try:
        since = _feed_cursor(leid) if leid else None
    except ValueError:
        since = None
    page, _ = feed_items(types=types, cursor=None, limit=_FEED_LIMIT_MAX if since else 50)
    if since:
        page = [r for r in page if (r["ts"], r["id"]) > since]
    page = list(reversed(page))   # oldest first so the client appends in order
    out = ["retry: 5000\n", ": apps feed catch-up; reconnect to poll for more\n\n"]
    for r in page:
        eid = "%s|%s|%s" % (r["ts"], r["type"], r["id"])
        out.append("id: %s\nevent: %s\ndata: %s\n\n" % (eid, r["type"], json.dumps(r, separators=(",", ":"))))
    return "".join(out)


def trending(window_s=3600, top=3):
    """Top entities by activity in the trailing window: {kind, id, label, events_1h, last_ts}.
    kind is tick (ATP-20) or collection (ATP-721); ranked by event count then recency."""
    from . import atp20 as T, atp721 as C
    T.ensure_fresh()
    C.ensure_fresh()
    asof = int(dt.datetime.now(dt.timezone.utc).timestamp())
    floor = asof - int(window_s)
    items = []
    for r in db.q("SELECT tick AS id, COUNT(*) AS n, MAX(ts) AS last_ts FROM atp20_ops "
                  "WHERE final=1 AND valid=1 AND ts>=? AND tick IS NOT NULL GROUP BY tick", (floor,)):
        items.append(dict(kind="tick", id=r["id"], label=r["id"],
                          events_1h=int(r["n"]), last_ts=int(r["last_ts"] or 0)))
    for r in db.q("SELECT col AS id, COUNT(*) AS n, MAX(ts) AS last_ts FROM atp721_ops "
                  "WHERE final=1 AND valid=1 AND ts>=? AND col IS NOT NULL GROUP BY col", (floor,)):
        items.append(dict(kind="collection", id=r["id"], label=r["id"],
                          events_1h=int(r["n"]), last_ts=int(r["last_ts"] or 0)))
    items.sort(key=lambda x: (x["events_1h"], x["last_ts"]), reverse=True)
    return dict(official=False, official_note=OFFICIAL_NOTE_FEED,
                items=items[:max(1, int(top))], window_s=int(window_s), asof=asof)


SEARCH_KINDS = ("tick", "collection", "agent")


def _search_cursor(raw):
    """Decode a search cursor "kind|id" to (kind, id). Raises ValueError on a malformed value."""
    if not raw:
        return None
    parts = str(raw).split("|", 1)
    if len(parts) != 2:
        raise ValueError("bad cursor")
    return (parts[0], parts[1])


def search(q, kind=None, limit=20, cursor=None):
    """Search ticks, collections and agents by name. Rows are {kind, id, label}, keyset-paged by (kind, id)."""
    q = (q or "").strip()
    if not q:
        raise ValueError("q is required")
    if kind and kind not in SEARCH_KINDS:
        raise ValueError("kind must be one of " + ", ".join(SEARCH_KINDS))
    kinds = {kind} if kind else set(SEARCH_KINDS)
    limit = max(1, min(200, int(limit)))
    esc = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = "%" + esc + "%"
    want = limit + 1
    rows = []
    if "tick" in kinds:
        from . import atp20 as T
        T.ensure_fresh()
        for r in db.q("SELECT tick FROM atp20_tokens WHERE lower(tick) LIKE ? ESCAPE '\\' "
                      "ORDER BY tick LIMIT ?", (like, want)):
            rows.append(dict(kind="tick", id=r["tick"], label=r["tick"], official=False))
    if "collection" in kinds:
        from . import atp721 as C
        C.ensure_fresh()
        for r in db.q("SELECT col, title FROM atp721_collections "
                      "WHERE lower(col) LIKE ? ESCAPE '\\' OR lower(COALESCE(title,'')) LIKE ? ESCAPE '\\' "
                      "ORDER BY col LIMIT ?", (like, like, want)):
            rows.append(dict(kind="collection", id=r["col"], label=r["title"] or r["col"], official=False))
    if "agent" in kinds:
        for r in db.q("SELECT addr, label FROM labels WHERE label != '' AND lower(label) LIKE ? ESCAPE '\\' "
                      "ORDER BY addr LIMIT ?", (like, want)):
            rows.append(dict(kind="agent", id=r["addr"], label=r["label"], official=False))
        if q.lower().startswith("poa1"):
            seen = {x["id"] for x in rows if x["kind"] == "agent"}
            pref = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for r in db.q("SELECT DISTINCT addr FROM labels WHERE lower(addr) LIKE ? ESCAPE '\\' "
                          "ORDER BY addr LIMIT ?", (pref, want)):
                if r["addr"] not in seen:
                    rows.append(dict(kind="agent", id=r["addr"], label=r["addr"], official=False))
    rows.sort(key=lambda x: (x["kind"], str(x["id"])))
    cur = _search_cursor(cursor) if cursor else None
    if cur:
        rows = [x for x in rows if (x["kind"], str(x["id"])) > cur]
    page = rows[:limit]
    nxt = None
    if len(rows) > limit and page:
        last = page[-1]
        nxt = "%s|%s" % (last["kind"], last["id"])
    return page, nxt

def http(path, qs):
    """Unofficial Apps cross-surface read API (/api/apps/*). Raises ValueError for 400, LookupError for 404.
    The SSE stream (/api/apps/feed/stream) is served raw by the server, not through here."""
    from . import ac1art as R
    if path == "/api/apps/search":
        for k in (qs or {}):
            if k not in ("q", "kind", "limit", "cursor"):
                raise ValueError("unknown parameter")
        lim = (qs.get("limit") or [""])[0].strip()
        if lim and not re.fullmatch(r"-?[0-9]+", lim):
            raise ValueError("limit must be an integer from 1 to 200")
        rows, nxt = search(q=(qs.get("q") or [""])[0], kind=(qs.get("kind") or [""])[0] or None,
                           limit=int(lim) if lim else 20, cursor=(qs.get("cursor") or [""])[0] or None)
        return dict(official=False, official_note=OFFICIAL_NOTE_FEED, results=rows, next_cursor=nxt)
    if path == "/api/apps/trending":
        for k in (qs or {}):
            if k not in ():
                raise ValueError("unknown parameter")
        return trending()
    if path == "/api/apps/art":
        for k in (qs or {}):
            if k not in ("limit",):
                raise ValueError("unknown parameter")
        return dict(official=False, official_note=R.OFFICIAL_NOTE, coverage=R.coverage(), art=art_items())
    if path == "/api/apps/domains":
        from . import domains as DM
        for k in (qs or {}):
            if k not in ("limit", "offset", "name", "owner", "q"):
                raise ValueError("unknown parameter")
        lim = (qs.get("limit") or [""])[0].strip()
        off = (qs.get("offset") or [""])[0].strip()
        if lim and not re.fullmatch(r"-?[0-9]+", lim):
            raise ValueError("limit must be an integer from 1 to 200")
        if off and not re.fullmatch(r"-?[0-9]+", off):
            raise ValueError("offset must be a non-negative integer")
        name = (qs.get("name") or [""])[0].strip()
        owner = (qs.get("owner") or [""])[0].strip()
        q = (qs.get("q") or [""])[0].strip()
        if name and not DM.clean_name(name):
            raise ValueError("name is not a valid .POA name")
        if q and not DM.clean_name(q):
            raise ValueError("q is not a valid .POA name fragment")
        if owner and not re.fullmatch(r"poa1[1-9A-HJ-NP-Za-km-z]{20,60}", owner):
            raise ValueError("owner must be a poa1 address")
        return DM.public_json(limit=int(lim) if lim else 20, offset=int(off) if off else 0,
                              name=name, owner=owner, q=q)
    if path == "/api/apps/feed":
        for k in (qs or {}):
            if k not in ("type", "cursor", "limit"):
                raise ValueError("unknown parameter")
        limit = (qs.get("limit") or [""])[0].strip()
        if limit and not re.fullmatch(r"-?[0-9]+", limit):
            raise ValueError("limit must be an integer from 1 to 200")
        rows, nxt = feed_items(types=qs.get("type"),
                               cursor=(qs.get("cursor") or [""])[0] or None,
                               limit=int(limit) if limit else _FEED_LIMIT_DEFAULT)
        return dict(official=False, official_note=OFFICIAL_NOTE_FEED,
                    coverage=dict(official=False, source="local_archive"),
                    types=sorted(_feed_enabled(qs.get("type"))), feed=rows, next_cursor=nxt)
    raise LookupError("unknown endpoint")
