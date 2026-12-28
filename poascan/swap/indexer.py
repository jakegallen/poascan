"""Swap jobs for the host scheduler: the open-offer book (/api/swaps, 60 s), swap tx details (once each) and the
SOL/ETH USD reference (CoinGecko, 15 min). Upstream reads go through the host's rate-limited client."""
import json, re, time, logging, urllib.request, datetime, math, os
from . import host as H, config as C

log = logging.getLogger("poascan.swap")

REF_KEYS = ("ref", "ext_ref", "external_ref", "proof_ref", "tx_ref", "payment_ref", "broadcast_sig", "ext_sig")
def _ref(b):
    """External payment ref of a swap-fill body: top level or under proof (minepoa puts it at proof.ref)."""
    for src in (b, b.get("proof") if isinstance(b.get("proof"), dict) else {}):
        r = next((src[k] for k in REF_KEYS if isinstance(src.get(k), str) and src[k]), None)
        if r: return r
    return None


def _ref_from_stored(txid, event_body):
    """External payment ref already held locally: the swap-fill event body, or the stored tx_detail of that fill.
    No upstream read. fill_usd is not inferred here."""
    for raw in (event_body,):
        try:
            d = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            d = None
        if isinstance(d, dict):
            r = _ref(d)
            if r: return r
    if not txid: return None
    try:
        row = H.q1("SELECT json FROM tx_detail WHERE id=?", (txid,))
    except Exception:
        return None
    if not row or not row["json"]: return None
    try:
        d = json.loads(row["json"])
    except Exception:
        return None
    body = d.get("body") if isinstance(d, dict) and isinstance(d.get("body"), dict) else d
    return _ref(body) if isinstance(body, dict) else None

def _f(x):
    try: return float(x)
    except Exception: return None

# ---- offer state rules ----
# Book (SC-006, SC-021): an offer the upstream book lists is 'open' until its expires_ts, then 'expired', whether or not
# the book still lists it. An open offer missing from the book is 'delisted' (before expiry) or 'expired' only after
# MISS_RUNS reads in a row without it, so one empty or partial book (maintenance) never flips every offer.
# Settlement (SC-005): a swap-fill or swap-cancel tx changes an offer only once the ledger marks it final. Among an
# offer's final fills and cancels, the earliest by ledger ts wins (ties: the lower txid); later ones are ignored. A
# non-final swap tx stays pending in swap_events (final=0), is read again every RECHECK_S (RECHECK_SLOW_S once it is a
# day old) until it is final, and never counts in status, fills, price, volume or market cap until then. A pending tx
# the node no longer knows (HTTP 404) is marked dropped and never applies.
MISS_RUNS = 2
DROP_AFTER_S = 3600   # a pending swap tx the node does not know is dropped only once it is this old
RECHECK_S, RECHECK_SLOW_S, SLOW_AFTER_S = 600, 3600, 86400
NEW_PER_RUN, RECHECK_PER_RUN = 20, 5
# Swap body recovery (POASCAN_SWAP_RECOVERY, default off). swap_tx_ids() is oldest first, so a backlog of body-less old
# offers (a tx whose detail read keeps coming back empty) can spend the whole NEW_PER_RUN budget before a fresh live
# offer is ever read. With the flag on, ids not yet archived in swap_events are taken newest first, so a new offer is
# not starved by the backlog; known pending ids keep their order for the rechecks. Flag off: the scan order is unchanged.
RECOVERY = os.environ.get("POASCAN_SWAP_RECOVERY", "") in ("1", "true")
_miss = {}   # offer_id -> consecutive book reads without it (memory only)
_all = [False]   # first run after start: every settled offer is resolved once under these rules

def _book_status(exp, now, state=None):
    """1.26.429: an upstream state=expired listing is expired, even if expires_ts is still in the future. 1.26.448: a
    held listing is 'held' (a fill is waiting on the external payment; the maker's escrow is locked), never open or
    expired. A missing or open state follows expires_ts, so a listed open offer past expiry is expired."""
    if state == "expired": return "expired"
    if state == "held": return "held"
    return "expired" if exp is not None and _f(exp) is not None and _f(exp) <= now else "open"

# ---- node state per offer (1.26.448) ----
# GET /api/swaps/<offer_id> is the authority for held (pending: the external payment has not been confirmed, escrow
# locked) and filled (released). The public book omits both, so known in-flight offers (a swap-fill tx, a filled or held
# row) are read here, cache-first: NODE_PER_RUN a run, each at most every NODE_RECHECK_S, none after the node says
# filled. Held offers at or near quorum (payment_attestations >= NODE_NEAR_QUORUM) are rechecked every
# NODE_RECHECK_NEAR_QUORUM_S so a release at the 5th attestation is not hidden for 10 minutes, both before
# activation (still waiting on the next re-derive) and after (the attest-batch that reaches 5 releases immediately).
# Attest-batch txs are not ingested here: the node per-offer read is the authority for counts and state.
# Nothing special-cases f3_batch_fill (minepoa refuses those batches only until the Saturday Dec 5 2026 change).
# A failed read (503 while tx lookup is degraded) keeps the last good node_state; readers tag it stale.
NODE_EP = "/api/swaps/:id"
NODE_STATES = ("open", "held", "filled", "expired", "cancelled", "refunded")
NODE_PER_RUN, NODE_RECHECK_S, NODE_RECHECK_NEAR_QUORUM_S = 3, 600, 60
NODE_NEAR_QUORUM = 4
NODE_STALE_S = 1800
NODE_V2_SCAN_MAX = 300   # POASCAN_SWAP_V2 only: cap on in-flight rows pulled into the per-row v2 cadence pass (flag off: unused)
NODE_V2_LEFTBOOK_PER_RUN = 3     # WS33 item 4 (Round 12): extra open/delisted v2 offers that left the book, per run
NODE_V2_LEFTBOOK_MIN_S = 180     # "left the book" = last seen open at least this long ago (matches the delisted heuristic)
NODE_V2_LEFTBOOK_WINDOW_DEFAULT_S = 3600   # lookback when settle_grace + attest_window are not published
R15_INFLIGHT_RECHECK_S = 30   # WS35 item 1: in-flight v2 fills recheck against GET /api/swaps/<id> every 30 s, not 600 s
R15_INFLIGHT_PER_RUN = 6      # WS35 item 1: bounded per-run cap for the fast in-flight recheck (flag off: 0, unused)

def _r15_ix():
    """WS35: whether the Round 15 fill-indexing fixes are on, via the host hook (a host without it reads off, so the
    indexer stays byte-identical to 87447980)."""
    f = getattr(H, "swap_r15_mm_on", None)
    return bool(f()) if f else False

def _r16_ix():
    """WS36: whether the Round 16 fill-indexing / ext_ref fixes are on, via the host hook (a host without it reads off,
    so the indexer stays byte-identical to 708afa43)."""
    f = getattr(H, "swap_r16_fixes_on", None)
    return bool(f()) if f else False

def _r16_item2():
    """WS36 Addendum 1 (Item 2 Part 2): whether the monotonic fill projection and node-fill durability are on, via the
    host hook (a host without it reads off, so the indexer stays byte-identical to origin/main)."""
    f = getattr(H, "swap_r16_item2_fills_on", None)
    return bool(f()) if f else False

def _r17_ix():
    """WS37: whether the Round 17 fixes are on, via the host hook (a host without it reads off, so the indexer stays
    byte-identical to origin/main 8fe804c1)."""
    f = getattr(H, "swap_r17_fixes_on", None)
    return bool(f()) if f else False

def _ws38_ix():
    """WS38: whether the Round 18 fixes are on, via the host hook (a host without it reads off, so the indexer stays
    byte-identical to origin/main 816b8dd6)."""
    f = getattr(H, "swap_ws38_r18_fixes_on", None)
    return bool(f()) if f else False

def _fast_index_frozen():
    """WS36 Addendum 1 (Item 2 Part 2): True when the Fast index frozen guard reports the external index frozen. Only the
    bounded fill reconciliation consults it, and only under the Addendum 1 flag, so a host without the hook reads off."""
    f = getattr(H, "swap_fast_index_frozen", None)
    try:
        return bool(f()) if f else False
    except Exception:
        return False

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58_ALPHABET)}

def _b58_byte_len(s):
    """The decoded byte length of a base58 string, or None when it is not valid base58. Leading '1's are leading zero
    bytes (Solana signatures are 64 bytes; a valid signature base58-encodes with no leading zero padding in practice).
    Pure; no decode of the payload is kept, only its length is measured."""
    if not isinstance(s, str) or not s:
        return None
    n = 0
    for ch in s:
        v = _B58_INDEX.get(ch)
        if v is None:
            return None
        n = n * 58 + v
    nbytes = (n.bit_length() + 7) // 8
    pad = len(s) - len(s.lstrip("1"))
    return pad + nbytes

def _unwrap_fill_body(raw):
    """A swap-fill body as a dict, unwrapping a JSON-encoded string, a `body` wrapper (dict or JSON string) and a
    JSON-encoded proof string. None when it is not a usable object. Never raises."""
    d = raw
    if isinstance(d, (str, bytes, bytearray)):
        try: d = json.loads(d)
        except Exception: return None
    if not isinstance(d, dict):
        return None
    b = d.get("body")
    if isinstance(b, (str, bytes, bytearray)):
        try: b = json.loads(b)
        except Exception: b = None
    if isinstance(b, dict):
        d = b
    if isinstance(d.get("proof"), (str, bytes, bytearray)):
        try:
            p = json.loads(d["proof"])
            if isinstance(p, dict): d = dict(d, proof=p)
        except Exception:
            pass
    return d

def _ext_ref_candidates(d):
    """The REF_KEYS values at the top level and then under proof, in order. proof.ref therefore wins when both a top
    level ref and a proof.ref exist only if the top level one is itself valid; otherwise the proof one is tried next.
    Never pulls proof.raw (not a REF_KEY) or the memo field."""
    out = []
    for src in (d, d.get("proof") if isinstance(d.get("proof"), dict) else None):
        if not isinstance(src, dict):
            continue
        for k in REF_KEYS:
            v = src.get(k)
            if isinstance(v, str) and v:
                out.append(v)
    return out

def ext_ref_v2(body, offer_chain, txid=None, on_conflict=None):
    """WS36 item 2 (pure): the external payment ref for a v2 swap-fill, used by resolve(), the backfill and (via the host)
    the read projection. Prefers proof.ref, also accepts the REF_KEYS at the top level and under proof, unwraps a `body`
    wrapper and JSON-encoded body or proof objects. If proof.chain is present and differs from the offer chain the ref is
    rejected and on_conflict (a callable) is invoked (no raw payment data). For Solana the ref must be a base58 signature
    that decodes to 64 bytes, case preserved. Never returns the POA fill txid, the fee-memo marker, or proof.raw. None
    when no valid ref is present. Never raises."""
    d = _unwrap_fill_body(body)
    if not isinstance(d, dict):
        return None
    p = d.get("proof") if isinstance(d.get("proof"), dict) else None
    pc = p.get("chain").strip().lower() if p and isinstance(p.get("chain"), str) else None
    oc = (offer_chain or "").strip().lower()
    if pc and oc and pc != oc:
        if callable(on_conflict):
            try: on_conflict(oc, pc)
            except Exception: pass
        return None
    want_sol = (oc == "solana") or (pc == "solana")
    txid_l = (txid or "").lower()
    for cand in _ext_ref_candidates(d):
        c = cand.strip()
        if not c or (txid_l and c.lower() == txid_l) or c.startswith(C.FEE_MEMO_PREFIX):
            continue   # never the POA fill txid or the fee memo marker
        if want_sol:
            if _b58_byte_len(c) == 64:
                return c   # a 64-byte base58 signature, case preserved
            continue
        return c
    return None

def ext_ref_v2_stored(txid, event_body, offer_chain, on_conflict=None):
    """WS36 item 2 (local only, no upstream read): ext_ref_v2 of the swap-fill event body first, then of the stored
    tx_detail for the same fill txid. Mirrors _ref_from_stored but with the WS36 validation and chain check."""
    r = ext_ref_v2(event_body, offer_chain, txid=txid, on_conflict=on_conflict)
    if r:
        return r
    if not txid:
        return None
    try:
        row = H.q1("SELECT json FROM tx_detail WHERE id=?", (txid,))
    except Exception:
        return None
    if not row or not row["json"]:
        return None
    return ext_ref_v2(row["json"], offer_chain, txid=txid, on_conflict=on_conflict)

def _log_ref_conflict(offer_chain, proof_chain):
    """Record an ext_ref chain conflict without any raw payment data (chain labels only)."""
    log.warning("swap ext_ref chain conflict: offer=%s proof=%s", offer_chain, proof_chain)
LANDED_KEYS = ("payment_landed",)
# New names first. attestation_count and attestations_count are earlier aliases. qualified_attestations is the dropped name, used only when payment_attestations is absent.
ATTS_KEYS = ("payment_attestations", "attestation_count", "attestations_count")
QUAL_KEYS = ("qualified_attestations",)
FILL_KEYS = ("fill_attestations",)
PHASES = ("awaiting-landing", "landed-awaiting-quorum")

def _as_int(v):
    """A published count: a real int, 0 or more. Bools, floats, strings and negatives are unknown."""
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        return None
    return v


def _parse_landed(v):
    """(landed, landed_at): bool and optional unix time. Accepts a bool, an ISO time, or an epoch in the
    plausible unix range (1e9 to 4e9). Missing or garbage is (None, None), never inferred (a missing
    payment_landed is never false). Integer 0 or 1 is not a timestamp and not a bool. String true/false
    (and yes/no) are bools. Never raises."""
    if v is None or isinstance(v, bool):
        return (v, None) if isinstance(v, bool) else (None, None)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            if isinstance(v, float) and not math.isfinite(v):
                return None, None
            x = float(v)
        except (TypeError, ValueError, OverflowError):
            return None, None
        if 1_000_000_000 <= x <= 4_000_000_000:
            return True, int(x)
        return None, None
    if not isinstance(v, str):
        return None, None
    t = v.strip()
    if not t:
        return None, None
    low = t.lower()
    if low in ("true", "yes"):
        return True, None
    if low in ("false", "no"):
        return False, None
    if t.isdigit() or (t[0] in "+-" and t[1:].isdigit()):
        try:
            return _parse_landed(int(t))
        except (TypeError, ValueError, OverflowError):
            return None, None
    try:
        d = datetime.datetime.fromisoformat(t.replace("Z", "+00:00").replace(" ", "T"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        ts = int(d.timestamp())
        if 1_000_000_000 <= ts <= 4_000_000_000:
            return True, ts
    except (TypeError, ValueError, OverflowError, OSError):
        return None, None
    return None, None

def _landed_pair(o):
    """payment_landed on a book or per-offer object (or its offer wrapper)."""
    if not isinstance(o, dict):
        return None, None
    src = o.get("offer") if isinstance(o.get("offer"), dict) and "payment_landed" in o.get("offer") else o
    if not isinstance(src, dict) or "payment_landed" not in src:
        return None, None
    return _parse_landed(src.get("payment_landed"))

def _phase(v):
    """Only the two earlier node phases, kept as a fallback. Any other value is unknown, never coerced."""
    if not isinstance(v, str):
        return None
    p = v.strip().lower()
    return p if p in PHASES else None

def _fill_atts(v):
    """Published fill_attestations: a non-negative int, or a list of counts or objects with id and/or
    payment_attestations. Missing or garbage is unknown. A list is not reduced to a count."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int) and v >= 0:
        return v
    if not isinstance(v, list):
        return None
    out = []
    for item in v:
        if isinstance(item, bool):
            return None
        if isinstance(item, int) and item >= 0:
            out.append(item); continue
        if not isinstance(item, dict):
            return None
        rec = {}
        if "id" in item and isinstance(item["id"], (str, int)) and not isinstance(item["id"], bool):
            rec["id"] = item["id"]
        if "payment_attestations" in item:
            n = _as_int(item["payment_attestations"])
            if n is None and item["payment_attestations"] is not None:
                return None
            if n is not None:
                rec["payment_attestations"] = n
        if not rec:
            return None
        out.append(rec)
    return out

def _fill_store(v):
    """SQLite form of fill_attestations: an int as text, a list as JSON, else NULL."""
    if v is None:
        return None
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    return json.dumps(v, separators=(",", ":"))

def _fill_load(v):
    """Inverse of _fill_store. Unknown or garbage is None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if not isinstance(v, str) or not v:
        return None
    if v.isdigit():
        return int(v)
    try:
        d = json.loads(v)
    except Exception:
        return None
    return _fill_atts(d) if not isinstance(d, int) else (_as_int(d))

def _node_doc(d):
    """(state, payment_landed, payment_attestations, fill_attestations, phase, qualified_attestations)
    from a book or per-offer body. New names first, then the dropped phase and qualified_attestations
    if still present. Only valid types; missing or garbage is unknown, never inferred (a missing
    payment_landed is never false)."""
    if not isinstance(d, dict): return None, None, None, None, None, None
    o = d.get("offer") if isinstance(d.get("offer"), dict) else d
    st = o.get("state") if isinstance(o.get("state"), str) else d.get("state")
    st = st.strip().lower() if isinstance(st, str) else None
    if st not in NODE_STATES: st = None
    landed, _landed_at = _landed_pair(o)
    atts = next((_as_int(o[k]) for k in ATTS_KEYS if _as_int(o.get(k)) is not None), None)
    fatts = next((x for k in FILL_KEYS if (x := _fill_atts(o.get(k))) is not None), None)
    phase = _phase(o.get("phase"))
    qatts = next((_as_int(o[k]) for k in QUAL_KEYS if _as_int(o.get(k)) is not None), None)
    if atts is None:
        atts = qatts
    return st, landed, atts, fatts, phase, qatts

TAKE_KEYS = ("registered", "released", "lapsed_unsigned", "other", "pending")
TAKE_PATHS = ("hosted", "node", "self_custody")

def _take_ts(v):
    """last_take_ts as unix seconds: an int or float in the plausible range, or an ISO time. Anything else is None."""
    if isinstance(v, bool) or v is None: return None
    if isinstance(v, (int, float)):
        return int(v) if math.isfinite(v) and 1_000_000_000 <= v <= 4_000_000_000 else None
    if isinstance(v, str) and v.strip():
        try:
            d = datetime.datetime.fromisoformat(v.strip().replace("Z", "+00:00").replace(" ", "T"))
            if d.tzinfo is None: d = d.replace(tzinfo=datetime.timezone.utc)
            return int(d.timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return None

def _takes_doc(d):
    """(takes, take_path) from a book or per-offer body (minepoa, Dec 9 2026): takes is {registered, released, lapsed_unsigned,
    other, pending, last_take_ts}, counts are real ints of 0 or more, last_take_ts is unix seconds or None. take_path is
    hosted, node or self_custody. A missing or malformed field is None, never 0, so a thinner row never clears a richer one."""
    if not isinstance(d, dict): return None, None
    o = d.get("offer") if isinstance(d.get("offer"), dict) else d
    t = o.get("takes")
    takes = None
    if isinstance(t, dict):
        takes = {k: _as_int(t.get(k)) for k in TAKE_KEYS}
        takes["last_take_ts"] = _take_ts(t.get("last_take_ts"))
        if all(v is None for v in takes.values()): takes = None
    tp = o.get("take_path")
    tp = tp.strip().lower() if isinstance(tp, str) else None
    return takes, (tp if tp in TAKE_PATHS else None)

def _write_takes(offer, d, now):
    """Store takes and take_path from one body, only the parts it carries."""
    takes, tp = _takes_doc(d)
    if takes is not None: H.write("UPDATE swaps SET takes_json=? WHERE offer_id=?", (json.dumps(takes, separators=(",", ":")), offer))
    if tp is not None: H.write("UPDATE swaps SET take_path=? WHERE offer_id=?", (tp, offer))

def apply_node(offer, d, now):
    """Store one good per-offer read. Returns the node state or None when the body has none.
    payment_landed, payment_attestations, fill_attestations, and the older phase and
    qualified_attestations, are written from this body only (None when missing)."""
    st, landed, atts, fatts, phase, qatts = _node_doc(d)
    _, landed_at = _landed_pair(d)
    _write_takes(offer, d, now)
    if not st:
        H.write("UPDATE swaps SET node_checked=?, node_err=? WHERE offer_id=?", (now, "no state", offer)); return None
    if _r15_ix() and st != "filled":
        # WS35 item 1 monotonic (flag off: unchanged): never overwrite a stored node_state 'filled' with a non-filled
        # state. A lagging node or replica answering 'held' after 'filled' must not regress the row. Only the attempt
        # markers are refreshed; the node_state and the fill fields stand. A linked cancel or published refund still
        # moves the row through its own paths.
        cur = H.q1("SELECT node_state FROM swaps WHERE offer_id=?", (offer,))
        if cur and cur.get("node_state") == "filled":
            H.write("UPDATE swaps SET node_checked=?, node_err=NULL, updated=? WHERE offer_id=?", (now, now, offer))
            return "filled"
    H.write("UPDATE swaps SET node_state=?, node_state_ts=?, node_checked=?, node_err=NULL, payment_landed=?, payment_landed_at=?, node_atts=?, node_fill_atts=?, node_phase=?, qualified_atts=?, updated=? WHERE offer_id=?",
            (st, now, now, None if landed is None else (1 if landed else 0), landed_at, atts, _fill_store(fatts), phase, qatts, now, offer))
    return st

# WS36 Addendum 1 (Item 2 Part 2): node fill discovery and the bounded frozen-index reconciliation. When the external
# Fast index lags, a filled offer can carry node_state 'filled' with no archived swap-fill event, so resolve() cannot
# set fill_txid / taker / fill_ts / ext_ref and a stored-row or last-good fallback shows a null fill that flickers back
# to open. These discover the fill txid straight from the node per-offer body already read in job_node_states, populate
# the stored row monotonically (only where null, never a regress), and record a durable node-fill once an ext_ref is
# known, feeding the one shared read projection. Everything here is reached ONLY under the Addendum 1 flag; off it is
# never called, so the indexer is byte-identical to origin/main.
RECONCILE_PER_RUN = 3                     # strict per-run cap on offers completed/recovered per maintenance pass (local + already-cached reads only, no tight polling)
RECONCILE_WINDOW = RECONCILE_PER_RUN * 4  # rows fetched per run; the rotating cursor (below) advances past them so successive runs reach the rest
RECONCILE_RETRY_S = 180                   # a shed/failing row is not retried within this window, so one bad upstream row does not spin the run
_RECON_ATTEMPT = {}                       # offer_id -> last attempt second (in-memory, resets on restart): the retry backoff for failing rows
_RECON_ATTEMPT_MAX = 4096
# Round 3 fix A: a TRUE rotating cursor. The old fixed newest-N window only ever looked at the newest RECONCILE_WINDOW
# rows, so in a backlog larger than the window the rest were NEVER tried (starvation). Each pass now keeps a last-seen
# offer_id cursor and fetches offer_id > cursor ORDER BY offer_id, advancing across runs and wrapping to the start at the
# end, so every stuck row is eventually reached while the strict per-run budget (RECONCILE_PER_RUN) still holds.
_RECON_CURSOR = {}                        # pass name -> last offer_id examined (in-memory, resets to the start on restart)

def _recon_prune(now):
    """Bound the in-memory attempt map: drop entries past the retry window when it grows large. Caller is the job thread."""
    if len(_RECON_ATTEMPT) > _RECON_ATTEMPT_MAX:
        for k in [k for k, t in list(_RECON_ATTEMPT.items()) if now - t >= RECONCILE_RETRY_S]:
            _RECON_ATTEMPT.pop(k, None)

def _recon_due(oid, now):
    """True when offer oid has not been attempted within RECONCILE_RETRY_S, so a row whose upstream read shed last run is
    backed off instead of retried immediately. Starvation is handled by the rotating cursor, not by this backoff."""
    t = _RECON_ATTEMPT.get(oid)
    return t is None or (now - t) >= RECONCILE_RETRY_S

def _recon_cursor(name):
    """The rotating cursor (last offer_id examined) for pass `name`; '' means start from the beginning of the sweep."""
    return _RECON_CURSOR.get(name, "")

def _recon_commit(name, last, budget, nrows, limit):
    """Round 3 fix A: advance pass `name`'s rotating cursor after a run. `last` is the offer_id of the last row examined
    this run, `budget` whether the run stopped early on the per-run cap, `nrows` the slice size and `limit` the fetch
    limit. When the whole slice was examined and it was short (the end of the stuck set was reached), wrap to the start so
    the next run restarts the sweep; otherwise resume past `last`. This guarantees every stuck row is reached across
    successive runs and none starve, while the per-run budget is unchanged."""
    if not budget and nrows < limit:
        _RECON_CURSOR[name] = ""
    else:
        _RECON_CURSOR[name] = last or ""

def _local_fill_ts(txid):
    """A real ledger second for a fill txid from LOCAL data: the core txs row, then the stored swap_events row (txid is a
    PRIMARY KEY, so one unambiguous row). None when nothing local names one (the row's fill_ts then stays null until the
    real fill time is known). Round 2 note: the node per-offer body ts and takes.last_take_ts are the OFFER's times, not
    the fill transaction's, so they are deliberately NOT used as a fill_ts here. No upstream read; never raises."""
    for q in ("SELECT ts FROM txs WHERE id=?", "SELECT ts FROM swap_events WHERE txid=?"):
        try:
            row = H.q1(q, (txid,))
        except Exception:
            row = None
        if row and row.get("ts"):
            return int(row["ts"])
    return None

def _local_taker(txid):
    """Round 2 fix 5: the taker is the fill transaction's from_addr; the node per-offer body carries none. Read it from
    LOCAL data only: the archived swap-fill event's addr, then the core txs row's from_addr. None when nothing local
    names one. No upstream read; never raises."""
    for q in ("SELECT addr FROM swap_events WHERE txid=? AND kind='swap-fill' AND dropped=0 ORDER BY final DESC, ts DESC LIMIT 1",
              "SELECT from_addr AS addr FROM txs WHERE id=?"):
        try:
            row = H.q1(q, (txid,))
        except Exception:
            row = None
        if row and row.get("addr"):
            return row["addr"]
    return None

def _local_ext_ref(txid, chain):
    """A validated ext_ref already held locally for a fill txid: the archived swap-fill event body (ext_ref_v2_stored
    with the chain check and Solana validation). None when the fill tx is not archived yet. No upstream read."""
    try:
        row = H.q1("SELECT json FROM swap_events WHERE txid=? AND kind='swap-fill' AND dropped=0 ORDER BY final DESC, ts DESC LIMIT 1", (txid,))
    except Exception:
        return None
    if not row or not row.get("json"):
        return None
    try:
        return ext_ref_v2_stored(txid, row["json"], chain, on_conflict=_log_ref_conflict)
    except Exception:
        return None

def _discover_node_fill(offer, d, now):
    """Deliverable 4 (plus Round 2 fixes 5 and notes): the node per-offer body d (already fetched by job_node_states)
    says filled and names a fill txid. Tie every durable field to ONE transaction (note: the stored fill txid if the row
    already has one, else the discovered one), populate the stored row's fill_txid, taker and fill_ts monotonically
    (COALESCE(NULLIF(...,''), ?), only where null/empty, never a regress) and read status 'filled', derive the taker from
    the fill tx's from_addr in LOCAL data (fix 5: the node body has none), and anchor the durable node-fill now (a valid
    txid alone), completed as the other fields become known. No upstream read here. Returns the effective 64-hex fill
    txid, or None. Never raises."""
    fn = getattr(H, "swap_v2_node_settlement", None)
    if fn is None:
        return None
    try:
        ns = fn(d)
    except Exception:
        ns = None
    if not isinstance(ns, dict) or ns.get("state") != "filled":
        return None
    disc = ns.get("fill_txid")
    if not (isinstance(disc, str) and re.fullmatch(r"[0-9a-f]{64}", disc.lower())):
        return None
    disc = disc.lower()
    from . import store as S
    row = H.q1("SELECT status, fill_txid, taker, fill_ts, ext_ref, chain FROM swaps WHERE offer_id=?", (offer,)) or {}
    if row.get("status") in ("cancelled", "refunded"):
        return None
    txid = (row.get("fill_txid") or disc).lower()   # note 4: all durable fields follow the txid that ends up on the row (the stored one wins, never a mix)
    taker = row.get("taker") or ns.get("taker") or _local_taker(txid)   # fix 5: the node body carries no taker; derive it from the fill tx locally
    fill_ts = row.get("fill_ts") or _local_fill_ts(txid)
    ext = row.get("ext_ref") or _local_ext_ref(txid, row.get("chain"))
    if _r17_ix():
        # WS37 item 3/11 (flag off: skipped, the swaps row ext_ref stays null here exactly as origin/main): persist ext_ref
        # on the swaps row too (not only in durable evidence), so the write that FIRST marks this node-filled row filled
        # never leaves a filled row served with ext_ref null when a local ext_ref is known. Monotonic (COALESCE, only where
        # null/empty, never a regress); no upstream read.
        H.write("UPDATE swaps SET status='filled', fill_txid=COALESCE(NULLIF(fill_txid,''), ?), taker=COALESCE(NULLIF(taker,''), ?), "
                "fill_ts=COALESCE(fill_ts, ?), ext_ref=COALESCE(NULLIF(ext_ref,''), ?), updated=? WHERE offer_id=? AND COALESCE(status,'') NOT IN ('cancelled','refunded')",
                (txid, taker, fill_ts, ext, now, offer))
    else:
        H.write("UPDATE swaps SET status='filled', fill_txid=COALESCE(NULLIF(fill_txid,''), ?), taker=COALESCE(NULLIF(taker,''), ?), "
                "fill_ts=COALESCE(fill_ts, ?), updated=? WHERE offer_id=? AND COALESCE(status,'') NOT IN ('cancelled','refunded')",
                (txid, taker, fill_ts, now, offer))
    S.record_node_fill(offer, txid, taker, fill_ts, ext, source="node", now=now)   # fix 4: anchor the fill now (partial ok); completed on a later pass
    return txid

def _mirror_fills(now):
    """Round 2 fix 4 + Round 3 fix B: mirror swaps rows that carry a fill (status filled with a valid fill_txid) into
    durable swap_node_fills evidence, so a row completed by the PR 425 backfill or resolve() (which reconciliation skips
    once its ext_ref is set) is protected against a later stale/last-good copy. The valid fill_txid is the anchor: PARTIAL
    evidence is mirrored now even when taker, fill_ts or ext_ref is still unknown (fix B: a filled row with a fill_txid
    but no fill_ts was previously never written here). A row is also re-selected when the durable row is missing a field
    the swaps row has since learned, so record_node_fill's per-field COALESCE upsert backfills it on a later run without
    dropping the record. Local only, rotating cursor (fix A) so a backlog larger than the window is still fully reached,
    whether or not the Fast index is frozen. Returns the number mirrored."""
    from . import store as S
    rows = H.q("SELECT s.offer_id, s.fill_txid, s.taker, s.fill_ts, s.ext_ref FROM swaps s "
               "LEFT JOIN swap_node_fills f ON f.offer_id=s.offer_id "
               "WHERE s.status='filled' AND s.fill_txid IS NOT NULL AND s.fill_txid<>'' "
               "AND (f.offer_id IS NULL "
               "     OR (f.taker IS NULL AND s.taker IS NOT NULL AND s.taker<>'') "
               "     OR (f.fill_ts IS NULL AND s.fill_ts IS NOT NULL) "
               "     OR (f.ext_ref IS NULL AND s.ext_ref IS NOT NULL AND s.ext_ref<>'')) "
               "AND s.offer_id > ? ORDER BY s.offer_id LIMIT ?", (_recon_cursor("mirror"), RECONCILE_WINDOW))
    n = 0; last = ""
    for r in rows:
        last = r["offer_id"]
        if S.record_node_fill(r["offer_id"], r.get("fill_txid"), r.get("taker"), r.get("fill_ts"), r.get("ext_ref"), source="mirror", now=now):
            n += 1
    _recon_commit("mirror", last, False, len(rows), RECONCILE_WINDOW)
    return n

def _recover_node_fills(now):
    """Round 2 fix 6: the bounded recovery pass for the Round 16 case: an offer the node already marked filled
    (node_state='filled') whose fill fields are ALL null, so resolve() never ran and it is excluded from both
    node_candidates and the reconcile pass (each needs a fill_txid). Find the fill txid and taker/ts/ext_ref from LOCAL
    data (the archived swap-fill event) first, write them to the row monotonically and anchor the durable evidence. Local
    only, strict per-run budget (RECONCILE_PER_RUN), rotating by the offer_id cursor (Round 3 fix A) so a backlog larger
    than the window is still fully reached and none starve, whether or not the Fast index is frozen. Returns the number
    recovered."""
    from . import store as S
    rows = H.q("SELECT offer_id, chain FROM swaps WHERE node_state='filled' AND (fill_txid IS NULL OR fill_txid='') "
               "AND COALESCE(status,'') NOT IN ('cancelled','refunded') "
               "AND offer_id > ? ORDER BY offer_id LIMIT ?", (_recon_cursor("recover"), RECONCILE_WINDOW))
    n = 0; last = ""; budget = False
    for r in rows:
        if n >= RECONCILE_PER_RUN:
            budget = True
            break
        oid = r["offer_id"]; last = oid
        if not _recon_due(oid, now):
            continue
        _RECON_ATTEMPT[oid] = now
        ev = H.q1("SELECT txid, addr, ts FROM swap_events WHERE offer_id=? AND kind='swap-fill' AND dropped=0 ORDER BY final DESC, ts DESC LIMIT 1", (oid,))
        txid = (ev.get("txid") or "").lower() if ev else ""
        if not re.fullmatch(r"[0-9a-f]{64}", txid):
            continue
        taker = (ev.get("addr") if ev else None) or _local_taker(txid)
        fill_ts = _local_fill_ts(txid) or (int(ev["ts"]) if (ev and ev.get("ts")) else None)
        ext = _local_ext_ref(txid, r.get("chain"))
        H.write("UPDATE swaps SET status='filled', fill_txid=COALESCE(NULLIF(fill_txid,''), ?), taker=COALESCE(NULLIF(taker,''), ?), "
                "fill_ts=COALESCE(fill_ts, ?), ext_ref=COALESCE(NULLIF(ext_ref,''), ?), updated=? "
                "WHERE offer_id=? AND COALESCE(status,'') NOT IN ('cancelled','refunded')",
                (txid, taker, fill_ts, ext, now, oid))
        if S.record_node_fill(oid, txid, taker, fill_ts, ext, source="recover", now=now):
            n += 1
    _recon_commit("recover", last, budget, len(rows), RECONCILE_WINDOW)
    _recon_prune(now)
    return n

def _reconcile_frozen_fills(now):
    """Deliverable 3 (plus Round 2 fixes 5, 7 and Round 3 fix A): while the Fast index frozen guard is active, complete
    the ext_ref (and the durable node-fill) for a bounded number of node-verified fills whose fill tx is not archived yet.
    NON-BLOCKING (fix 7): reads LOCAL data and ALREADY-cached explorer entries only (swap_explorer_tx_local, a pure cache
    peek, never a synchronous minepoa fetch), stops at the first upstream shed/busy. Rotates across ALL unresolved rows by
    the offer_id cursor (fix A), not just the newest window, so a backlog larger than the window is still fully reached
    and none starve; a shed row is backed off (fix retry window) instead of hammered. Strict per-run budget
    (RECONCILE_PER_RUN). No-op when not frozen. Returns the number reconciled."""
    if not _fast_index_frozen():
        return 0
    from . import store as S
    rd = getattr(H, "swap_explorer_tx_local", None)   # cache-only peek; None on a host without the hook (then local-only)
    rows = H.q("SELECT offer_id, fill_txid, taker, fill_ts, chain FROM swaps WHERE node_state='filled' "
               "AND fill_txid IS NOT NULL AND fill_txid<>'' AND (ext_ref IS NULL OR ext_ref='') "
               "AND COALESCE(status,'') NOT IN ('cancelled','refunded') "
               "AND offer_id > ? ORDER BY offer_id LIMIT ?", (_recon_cursor("reconcile"), RECONCILE_WINDOW))
    n = 0; last = ""; budget = False; aborted = False
    for r in rows:
        if n >= RECONCILE_PER_RUN:
            budget = True
            break
        oid = r["offer_id"]; last = oid
        if not _recon_due(oid, now):
            continue
        txid = (r.get("fill_txid") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", txid):
            continue
        _RECON_ATTEMPT[oid] = now
        ref = _local_ext_ref(txid, r.get("chain"))   # the archived event first: no read at all
        taker = r.get("taker") or _local_taker(txid)
        fill_ts = r.get("fill_ts") or _local_fill_ts(txid)
        if not ref and rd is not None:
            try:
                tx = rd(txid)   # already-cached explorer body only; None on a miss. Raises only on an upstream shed/busy signal.
            except Exception:
                aborted = True
                break           # fix 7: stop this run at the first upstream shed, never hammer minepoa; cursor held so the sweep resumes here
            if isinstance(tx, dict):
                body = tx.get("body") if isinstance(tx.get("body"), dict) else tx
                try:
                    ref = ext_ref_v2(body, r.get("chain"), txid=txid, on_conflict=_log_ref_conflict) if _r16_ix() else _ref(body)
                except Exception:
                    ref = None
                taker = taker or body.get("from_addr")   # fix 5: the cached fill tx's from_addr is the taker
                bts = body.get("ts")
                if fill_ts is None and isinstance(bts, (int, float)) and not isinstance(bts, bool) and bts > 0:
                    fill_ts = int(bts)   # the explorer tx IS the fill tx, so its ts is the real fill time
        if not ref:
            continue
        H.write("UPDATE swaps SET ext_ref=COALESCE(NULLIF(ext_ref,''), ?), taker=COALESCE(NULLIF(taker,''), ?), fill_ts=COALESCE(fill_ts, ?), updated=? "
                "WHERE offer_id=? AND (ext_ref IS NULL OR ext_ref='')",
                (ref, taker, fill_ts, now, oid))
        S.record_node_fill(oid, txid, taker, fill_ts, ref, source="node", now=now)
        n += 1
    if not aborted:   # on a shed abort the cursor is held so the next run resumes at the same slice (shed row backed off)
        _recon_commit("reconcile", last, budget, len(rows), RECONCILE_WINDOW)
    _recon_prune(now)
    return n

def _node_due(now, is_v2, count, params, node_checked):
    """Whether an in-flight offer is due for a node recheck now. A row near quorum rechecks on the fast cadence
    (NODE_RECHECK_NEAR_QUORUM_S), the rest on the slow one (NODE_RECHECK_S). swapv2.near_quorum_fast decides
    near-quorum: a v1 row at NODE_NEAR_QUORUM, a v2 row at external_final_k from /api/params and no speed-up at all
    when that param is absent or invalid (never v1's fixed 4). A never-checked row (node_checked None) is always due.
    Pure: no database, no upstream read."""
    if node_checked is None:
        return True
    fast = H.swap_v2_near_quorum_fast(is_v2, count, params, NODE_NEAR_QUORUM)
    return node_checked <= now - (NODE_RECHECK_NEAR_QUORUM_S if fast else NODE_RECHECK_S)


def _leftbook_v2_candidates(now, exclude):
    """WS33 item 4 (Round 12 only): up to NODE_V2_LEFTBOOK_PER_RUN open/delisted v2 offers that LEFT the book (last seen
    open at least NODE_V2_LEFTBOOK_MIN_S ago) within the settle grace + attest window, so a fill or cancel that promptly
    removed an offer from the book is picked up by the node job too, not only on a detail read. The node has not said
    filled yet and the last attempt is older than NODE_RECHECK_S. Bounded and v2-only (version detected from the
    archived swap-offer body, read only and local, no upstream read). Returns [] when the Round 12 flag is off
    (byte-identical to 639fd3e6), there is no host hook, or nothing qualifies."""
    r12 = getattr(H, "swap_v2_round12_on", None)
    if not (r12 and r12()):
        return []
    params = H.params() or {}
    win = getattr(H, "swap_v2_settle_attest_window_s", None)
    window = win(params) if win else NODE_V2_LEFTBOOK_WINDOW_DEFAULT_S
    rows = H.q(
        "SELECT offer_id FROM swaps WHERE status IN ('open','delisted') AND COALESCE(node_state,'') <> 'filled' "
        "AND last_open_seen IS NOT NULL AND last_open_seen <= ? AND last_open_seen >= ? "
        "AND (node_checked IS NULL OR node_checked <= ?) "
        "ORDER BY COALESCE(node_checked, 0), offer_id LIMIT ?",
        (now - NODE_V2_LEFTBOOK_MIN_S, now - window, now - NODE_RECHECK_S, NODE_V2_LEFTBOOK_PER_RUN * 4))
    if not rows:
        return []
    from . import store as S
    bodies = S.offer_bodies([r["offer_id"] for r in rows])
    out = []
    for r in rows:
        oid = r["offer_id"]
        if oid in exclude:
            continue
        if H.swap_v2_version(bodies.get(oid))[0] != 2:
            continue
        out.append(oid)
        if len(out) >= NODE_V2_LEFTBOOK_PER_RUN:
            break
    return out


def _r15_inflight_candidates(now, exclude):
    """WS35 item 1 (flag off: []): up to R15_INFLIGHT_PER_RUN in-flight v2 fills rechecked against GET /api/swaps/<id> on
    the fast 30 s cadence (not the 600 s slow one), oldest attempt first, so a ledger-final fill and a node release show
    within 60 s instead of 11 to 12 min. An offer qualifies when the node has not said filled yet and it is in flight: a
    held node_state, a stored filled/held row, or a stored not-dropped swap-fill event, inside the settle grace + attest
    window (so only genuinely in-flight offers keep minepoa load light). A row stops as soon as the node says filled
    (the COALESCE guard). v2-only (version from the archived swap-offer body, read only and local, no upstream read).
    Returns [] with the flag off, no host hook, or nothing qualifying, so node_candidates is byte-identical to 87447980."""
    r15 = getattr(H, "swap_r15_mm_on", None)
    if not (r15 and r15()):
        return []
    params = H.params() or {}
    win = getattr(H, "swap_v2_settle_attest_window_s", None)
    window = win(params) if win else NODE_V2_LEFTBOOK_WINDOW_DEFAULT_S
    rows = H.q(
        "SELECT offer_id FROM swaps WHERE COALESCE(node_state,'') <> 'filled' "
        "AND (node_state='held' OR status IN ('held','filled') "
        "OR offer_id IN (SELECT offer_id FROM swap_events WHERE kind='swap-fill' AND dropped=0)) "
        "AND (node_checked IS NULL OR node_checked <= ?) "
        "AND COALESCE(fill_ts, last_open_seen, created_ts, 0) >= ? "
        "ORDER BY COALESCE(node_checked, 0), offer_id LIMIT ?",
        (now - R15_INFLIGHT_RECHECK_S, now - window, R15_INFLIGHT_PER_RUN * 4))
    if not rows:
        return []
    from . import store as S
    bodies = S.offer_bodies([r["offer_id"] for r in rows])
    out = []
    for r in rows:
        oid = r["offer_id"]
        if oid in exclude:
            continue
        if H.swap_v2_version(bodies.get(oid))[0] != 2:
            continue
        out.append(oid)
        if len(out) >= R15_INFLIGHT_PER_RUN:
            break
    return out


def node_candidates(now, limit=NODE_PER_RUN):
    """Offers to read: a fill was submitted, or POAScan has them filled or held, the node has not said filled yet, and
    the last attempt is older than NODE_RECHECK_S (NODE_RECHECK_NEAR_QUORUM_S when payment_attestations or
    qualified_attestations is at least NODE_NEAR_QUORUM). Oldest attempt first.

    POASCAN_SWAP_V2 (off by default): a v2 attested offer uses the v2 near-quorum rule instead, external_final_k from
    /api/params on its qualifying external-final count (qualified_attestations), and a v2 row with no published
    external_final_k stays on the slow cadence (never v1's fixed 4). The flag-off path is the v1 SQL below, unchanged.
    v2 detection reads the offer's archived swap-offer body (store.offer_bodies); read only and local, no upstream read.

    A SQL pre-filter keeps only rows that are never checked or at least fast-due (node_checked <= now minus
    NODE_RECHECK_NEAR_QUORUM_S), so the NODE_V2_SCAN_MAX window never holds a row that _node_due would reject anyway
    (the fast cadence is the shortest, so a row newer than it can be neither fast nor slow due). This trims the
    store.offer_bodies read set and keeps the returned set identical to the un-prefiltered scan.

    The NODE_V2_SCAN_MAX window orders near-quorum rows first, then oldest attempt first within each tier. A v1 row is
    near quorum at COALESCE(node_atts, qualified_atts) >= NODE_NEAR_QUORUM; a v2 row is near quorum at its own
    external_final_k from /api/params (qualified_atts >= k), and never at v1's fixed 4, so a v2 row with no published k
    stays in the slow tier like _node_due reads it. A row near release otherwise gets starved behind more than
    NODE_V2_SCAN_MAX older low-count rows and never enters the window, so its release stays hidden a cadence. The tier
    key matches the count _node_due reads for each row kind, so under the window it never adds or drops a due row; it
    only brings the near-quorum ones forward. Pure ordering, flag on only; the flag-off v1 SQL below is unchanged."""
    if H.swap_v2_on():
        params = H.params() or {}
        k = H.swap_v2_near_quorum_threshold(params)   # v2 fast-cadence count (external_final_k), None when unpublished
        rows = H.q(
            "SELECT offer_id, node_atts, qualified_atts, node_checked FROM swaps "
            "WHERE COALESCE(node_state,'') <> 'filled' AND (status IN ('filled','held') OR node_state='held' "
            "OR offer_id IN (SELECT offer_id FROM swap_events WHERE kind='swap-fill' AND dropped=0)) "
            "AND (node_checked IS NULL OR node_checked <= ?) "
            "ORDER BY (CASE WHEN COALESCE(node_atts, qualified_atts, 0) >= ? "
            "OR (? IS NOT NULL AND COALESCE(qualified_atts, 0) >= ?) THEN 0 ELSE 1 END), "
            "COALESCE(node_checked, 0), offer_id LIMIT ?",
            (now - NODE_RECHECK_NEAR_QUORUM_S, NODE_NEAR_QUORUM, k, k, NODE_V2_SCAN_MAX))
        out = []
        if rows:
            from . import store as S
            bodies = S.offer_bodies([r["offer_id"] for r in rows])
            for r in rows:
                v2 = H.swap_v2_version(bodies.get(r["offer_id"]))[0] == 2
                nat, qat = r["node_atts"], r["qualified_atts"]
                count = qat if v2 else (nat if nat is not None else qat)   # v2: external-final count; v1: COALESCE(node_atts, qualified_atts)
                if _node_due(now, v2, count, params, r["node_checked"]):
                    out.append(r["offer_id"])
                    if len(out) >= int(limit):
                        break
        out += _leftbook_v2_candidates(now, set(out))   # WS33 item 4: also recheck a few open/delisted v2 offers that left the book (flag off: [])
        out += _r15_inflight_candidates(now, set(out))   # WS35 item 1: fast 30 s recheck of in-flight v2 fills (flag off: [])
        return out
    return [r["offer_id"] for r in H.q(
        "SELECT offer_id FROM swaps WHERE COALESCE(node_state,'') <> 'filled' AND (status IN ('filled','held') OR node_state='held' "
        "OR offer_id IN (SELECT offer_id FROM swap_events WHERE kind='swap-fill' AND dropped=0)) "
        "AND (node_checked IS NULL OR node_checked <= CASE WHEN COALESCE(node_atts, qualified_atts, 0) >= ? THEN ? ELSE ? END) "
        "ORDER BY COALESCE(node_checked, 0), offer_id LIMIT ?",
        (NODE_NEAR_QUORUM, now - NODE_RECHECK_NEAR_QUORUM_S, now - NODE_RECHECK_S, int(limit)))]

def job_node_states(now=None):
    now = int(now or time.time())
    try:
        r = H.q1("SELECT next_at FROM fetch_log WHERE endpoint=?", (NODE_EP,))
        if r and (r.get("next_at") or 0) > now: return 0   # the host's backoff for this endpoint (503 warming, 429)
    except Exception:
        pass
    n = 0
    for oid in node_candidates(now):
        if not re.fullmatch(r"[0-9a-f]{64}", oid or ""): 
            H.write("UPDATE swaps SET node_checked=?, node_err=? WHERE offer_id=?", (now, "bad id", oid)); continue
        try:
            d = H.fetch("/api/swaps/" + oid, timeout=10, endpoint=NODE_EP, soft=True)
        except H.Missing:
            H.write("UPDATE swaps SET node_checked=?, node_err=? WHERE offer_id=?", (now, "not found", oid)); continue
        except Exception as e:   # Busy, Shed, Notice: keep the last good state, stop this run (no hammering)
            H.write("UPDATE swaps SET node_checked=?, node_err=? WHERE offer_id=?", (now, type(e).__name__, oid))
            break
        st = apply_node(oid, d, now); n += 1
        if (_r16_item2() or _r17_ix()) and st == "filled":   # WS36 Addendum 1 / WS37 item 3+11: discover the fill txid + ext_ref from this same body (no extra read) so a node-filled row carries ext_ref on the first filled response
            try: _discover_node_fill(oid, d, now)
            except Exception: pass
        time.sleep(0.5)
    return n

def _ws38_record_watermarks(now):
    """WS38 round-5 P1-1 (flag on only): from the INDEXER CYCLE, record the per-address balance watermark for the three
    balance-changing transitions that were otherwise recorded only on a request-path swap read or projection, so a pure
    balance read before any swap read never served the pre-change balance as fresh: a published escrow refund, a
    segment-boundary refund, and a local-txs-only fill (txs.final=1 while the swap_events row is not final yet). Each goes
    through the SAME host hook (and change_id) the request path uses, deduped per offer/tx, so this never double-counts and
    the watermark exists before any /api/swaps read. Local reads only; bounded (published refunds + boundary-window offers
    + the open book); never raises past each guard."""
    # 1. published escrow refunds -> the maker's watermark (api.enrich records it on the request path; here from the cycle)
    try:
        refunds = H.escrow_refunds() if hasattr(H, "escrow_refunds") else {}
    except Exception:
        refunds = {}
    hook = getattr(H, "note_swap_change", None)
    if refunds and hook:
        ids = [o for o in refunds if isinstance(o, str) and o]
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            try:
                for r in H.q("SELECT offer_id, maker, poa FROM swaps WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                    if r.get("maker"):
                        try: hook([r["maker"]], change_id="escrow:" + str(r["offer_id"]), poa=r.get("poa"), maker=r["maker"], signer=False)   # round-7: the escrow refund is a +poa delta to the maker; round-8: an automatic refund is a non-signer change (the maker's nonce never advances for it)
                        except Exception: pass
            except Exception:
                pass
    # 2. segment-boundary refunds -> the maker's watermark (state.correct records it on the request path). Reuse the EXACT
    # detection in state._correct by passing the boundary-window candidate rows through state.correct, which fires the same
    # note_swap_change(change_id="segref:...") hook; bounded to offers open around a cut so it is never a full-table scan.
    try:
        from . import state as ST
        cuts = H.segment_cuts() if hasattr(H, "segment_cuts") else []
    except Exception:
        ST = None; cuts = []
    if ST is not None and cuts:
        try:
            cts = [int(c["ts"]) for c in cuts if isinstance(c, dict) and c.get("ts")]
            if cts:
                rows = [dict(r) for r in H.q(
                    "SELECT offer_id, maker, status, created_ts, last_open_seen, fill_txid, cancel_txid FROM swaps "
                    "WHERE status IN ('open','expired','delisted') AND fill_txid IS NULL AND cancel_txid IS NULL "
                    "AND COALESCE(last_open_seen,0) >= ? AND COALESCE(created_ts,0) < ?",
                    (min(cts) - ST.OPEN_AT_CUT_S, max(cts) + 60))]
                if rows:
                    ST.correct(rows)   # fires note_swap_change for each segment-boundary refund (deduped per offer)
        except Exception:
            pass
    # 3. local-txs-only fills -> the maker + taker watermark (store.statuses/project record it on the request path). Scan
    # the OPEN book for an offer with a final LOCAL swap-fill (txs.final=1) whose swap_events row is not final yet, so a
    # pure balance read before ingest_events finalizes it still finds the watermark. One batched local read; deduped per tx.
    try:
        from . import store as S
        open_ids = [r["offer_id"] for r in H.q("SELECT offer_id FROM swaps WHERE status='open'") if r.get("offer_id")]
        efids = S._event_filled_ids(open_ids) if open_ids else {}
        if efids:
            keys = [k for k in efids if isinstance(k, str)]
            rows = []
            for i in range(0, len(keys), 400):
                chunk = keys[i:i + 400]; ph = ",".join("?" * len(chunk))
                rows += [dict(r) for r in H.q("SELECT offer_id, maker FROM swaps WHERE offer_id IN (%s)" % ph, tuple(chunk))]
            if rows:
                S._note_event_fills(rows, efids)
    except Exception:
        pass

def job_swaps():
    now = int(time.time())
    try:
        d = H.fetch(C.SWAPS_EP, cond=True)
        if d is H.NOT_MODIFIED: d = H.get_blob("swaps")[0]   # same book as last read (304): run the rules on the stored copy
        elif isinstance(d, list): H.put_blob("swaps", d)
        if isinstance(d, list): apply_book(d, now)
    except H.Busy as e:
        log.warning("/api/swaps: %s", e)
    ingest_events(now)
    backfill_offer_fields(now)
    if _ws38_ix():   # WS38 round-5 P1-1 (flag off: skipped, byte-identical): record escrow/segment-refund and local-txs-only-fill watermarks from the cycle, so a pre-change balance is never served fresh before any swap read
        try: _ws38_record_watermarks(now)
        except Exception as e: log.warning("ws38 watermarks: %s", type(e).__name__)
    if _r17_ix():   # WS37 item 3 (flag off: skipped, byte-identical): reconcile from local evidence NOW, before the slow node reads
        try: _r17_early_local_reconcile(now)
        except Exception as e: log.warning("r17 early reconcile: %s", type(e).__name__)
    try: job_node_states(now)
    except Exception as e: log.warning("node states: %s", type(e).__name__)
    if getattr(H, "swap_v2_round10_on", None) and H.swap_v2_round10_on():   # WS29 item 4: recover thin-body cancels (off by default)
        try: link_orphan_cancels(now)
        except Exception as e: log.warning("cancel link: %s", type(e).__name__)
    for r in H.q("SELECT s.offer_id, s.fill_txid, s.chain, e.json AS body FROM swaps s JOIN swap_events e ON e.txid=s.fill_txid WHERE s.status='filled' AND (s.ext_ref IS NULL OR s.ext_ref='')"):
        if _r16_ix():   # WS36 item 2 (flag off: _ref_from_stored, byte-identical): local-first ext_ref with the chain check and Solana validation; idempotent and resumable
            ref = ext_ref_v2_stored(r["fill_txid"], r["body"], r["chain"], on_conflict=_log_ref_conflict)
        else:
            ref = _ref_from_stored(r["fill_txid"], r["body"])   # local swap_events and tx_detail only, no upstream call
        if ref: H.write("UPDATE swaps SET ext_ref=? WHERE offer_id=?", (ref, r["offer_id"]))
    if _r16_item2():   # WS36 Addendum 1 (Item 2 Part 2) Round 2: durable node-fill maintenance, all local/cached and bounded
        try: _mirror_fills(now)             # fix 4/B: mirror filled rows (partial on a valid txid, backfilled later) into durable evidence (frozen or not)
        except Exception as e: log.warning("fill mirror: %s", type(e).__name__)
        try: _recover_node_fills(now)       # fix 6: recover node-filled offers with null fill fields (the Round 16 case) from local data
        except Exception as e: log.warning("fill recover: %s", type(e).__name__)
        try: _reconcile_frozen_fills(now)   # fix 3/7/8: complete ext_ref while the Fast index is frozen (local + already-cached only)
        except Exception as e: log.warning("fill reconcile: %s", type(e).__name__)

def _r17_early_local_reconcile(now):
    """WS37 item 3 (only called with the flag on): run the LOCAL-ONLY fill reconciliation early in the cycle, right after
    ingest_events archived any new local swap txs and before the slow per-offer node reads, so local fill evidence (a
    filled row's ext_ref, a node-filled row missing its fill fields, a filled row not yet in durable evidence) surfaces
    within the same cycle instead of waiting a cadence for upstream work. Reuses the same bounded, rotating-cursor passes;
    local and already-cached reads only, no upstream read, the per-run caps unchanged. The late maintenance block still
    runs and is idempotent, so the only change is that local evidence is applied sooner. Never raises past each guard."""
    # Round 3 nice-to-have: the early ext_ref pass is bounded (a rotating cursor + LIMIT, its own "r17early" cursor) and
    # joins only the offer's actual swap-fill event (e.kind='swap-fill' AND not dropped), instead of the late pass's
    # unbounded JOIN; successive cycles advance the cursor so the whole backlog is reached without a full-table scan each
    # cycle. The late maintenance block in job_swaps is unchanged and idempotent, so this only applies local evidence sooner.
    rows = H.q("SELECT s.offer_id, s.fill_txid, s.chain, e.json AS body FROM swaps s "
               "JOIN swap_events e ON e.txid=s.fill_txid AND e.kind='swap-fill' AND COALESCE(e.dropped,0)=0 "
               "WHERE s.status='filled' AND (s.ext_ref IS NULL OR s.ext_ref='') AND s.offer_id > ? "
               "ORDER BY s.offer_id LIMIT ?", (_recon_cursor("r17early"), RECONCILE_WINDOW))
    last = ""
    for r in rows:
        last = r["offer_id"]
        if _r16_ix():
            ref = ext_ref_v2_stored(r["fill_txid"], r["body"], r["chain"], on_conflict=_log_ref_conflict)
        else:
            ref = _ref_from_stored(r["fill_txid"], r["body"])   # local swap_events and tx_detail only, no upstream call
        if ref: H.write("UPDATE swaps SET ext_ref=? WHERE offer_id=?", (ref, r["offer_id"]))
    _recon_commit("r17early", last, False, len(rows), RECONCILE_WINDOW)
    if _r16_item2():   # the durable node-fill passes are a WS36 feature; in prod the WS36 flag is on, so they run early too
        try: _recover_node_fills(now)       # recover a node-filled row with null fill fields from local data
        except Exception as e: log.warning("fill recover: %s", type(e).__name__)
        try: _mirror_fills(now)             # mirror a filled row into durable evidence (partial ok)
        except Exception as e: log.warning("fill mirror: %s", type(e).__name__)
        try: _reconcile_frozen_fills(now)   # complete ext_ref from local + already-cached data
        except Exception as e: log.warning("fill reconcile: %s", type(e).__name__)

def backfill_offer_fields(now=None):
    """1.26.283: an offer first learned from the upstream book (apply_book) has no created_ts; that is set only in
    ingest_swap_tx from the offer's own swap-offer tx detail, whose per-tx minepoa.com read has been shed since Nov 4.
    POAScan already holds the creation time in its core txs table (txs.ts for the offer id), so backfill created_ts from
    the offer's OWN swap-offer tx (exact id match) whenever it is null. This is never a guess: only a txs row that IS this
    offer's swap-offer tx is used, and txs.ts is the same ledger second ingest_swap_tx would later write from the body, so
    a later detail read does not change it. memo is deliberately NOT backfilled here: txs.memo is the tx's top-level memo,
    only the fallback source for an offer's memo (the body's memo wins in ingest_swap_tx), so it is not trivially the same
    value and is left for the real body read."""
    now = int(now or time.time())
    H.write("""UPDATE swaps SET created_ts=(SELECT t.ts FROM txs t WHERE t.id=swaps.offer_id AND t.type='swap-offer' AND t.ts IS NOT NULL),
      updated=? WHERE created_ts IS NULL AND EXISTS(SELECT 1 FROM txs t WHERE t.id=swaps.offer_id AND t.type='swap-offer' AND t.ts IS NOT NULL)""", (now,))

def apply_book(d, now):
    """One upstream book read: upsert listed offers (open, or expired past expires_ts or with upstream state=expired), then handle the ones it lacks."""
    _ws38 = _ws38_ix()
    _known = set()
    if _ws38:
        # WS38 item 1 (flag off: skipped, byte-identical): the ids already in swaps BEFORE this book upserts, so an offer
        # first seen through the book (no local swap-offer tx) is detected as new and the maker invalidated once. One
        # cheap local read; dedupe in the hook stops an ordinary re-poll of the same offer from re-invalidating.
        ids = [o["offer_id"] for o in d if isinstance(o, dict) and o.get("offer_id")]
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            try:
                for r in H.q("SELECT offer_id FROM swaps WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                    if r.get("offer_id"): _known.add(r["offer_id"])
            except Exception:
                _known = None; break   # on any read error, skip the new-offer detection (never block the book apply)
    for o in d:
        if not isinstance(o, dict) or not o.get("offer_id"): continue
        w = o.get("want") or {}; fee = o.get("fee") or {}
        H.write("""INSERT INTO swaps(offer_id,maker,poa,chain,asset,want,pay_to,expires_ts,status,fee_bp,last_open_seen,updated)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(offer_id) DO UPDATE SET status=CASE WHEN swaps.status IN ('filled','cancelled') THEN swaps.status
          ELSE excluded.status END, last_open_seen=excluded.last_open_seen, updated=excluded.updated, fee_bp=excluded.fee_bp, expires_ts=excluded.expires_ts""",
                (o["offer_id"], o.get("maker"), _f(o.get("poa_locked")), w.get("chain"), w.get("asset"), _f(w.get("amount")), w.get("to"),
                 o.get("expires_ts"), _book_status(o.get("expires_ts"), now, o.get("state")), fee.get("fee_bp"), now, now))
        if _ws38 and _known is not None and o["offer_id"] not in _known and o.get("maker"):
            # WS38 item 1: a NEW offer first seen through the book locked the maker's POA into escrow; invalidate the
            # maker once (records the balance watermark) so a pre-offer balance never reads fresh. Deduped in the hook.
            try:
                hook = getattr(H, "note_swap_offer", None)
                if hook: hook(o.get("maker"), offer_id=o["offer_id"], poa=_f(o.get("poa_locked")))   # WS38 round-7 P1-3: the escrowed POA is a -poa delta to the maker's expected settled balance
            except Exception: pass
    for o in d:   # 1.26.448: a book row that names held or filled is node state too (the book usually omits both)
        if isinstance(o, dict) and o.get("offer_id") and o.get("state") in ("held", "filled"):
            H.write("UPDATE swaps SET node_state=?, node_state_ts=?, updated=? WHERE offer_id=? AND COALESCE(node_state,'') <> 'filled'",
                    (o["state"], now, now, o["offer_id"]))
        if not isinstance(o, dict) or not o.get("offer_id"):
            continue
        # Optional node fields from the book, only when this row publishes a valid value. A thinner book row
        # must not clear a richer per-id read.
        _st, landed, atts, fatts, phase, qatts = _node_doc(o)
        sets, args = [], []
        if landed is not None:
            _, landed_at = _landed_pair(o)
            sets.append("payment_landed=?"); args.append(1 if landed else 0)
            sets.append("payment_landed_at=?"); args.append(landed_at)
        if atts is not None:
            sets.append("node_atts=?"); args.append(atts)
        if fatts is not None:
            sets.append("node_fill_atts=?"); args.append(_fill_store(fatts))
        if phase is not None:
            sets.append("node_phase=?"); args.append(phase)
        if qatts is not None:
            sets.append("qualified_atts=?"); args.append(qatts)
        if sets:
            H.write("UPDATE swaps SET " + ", ".join(sets) + ", updated=? WHERE offer_id=?", (*args, now, o["offer_id"]))
        _write_takes(o["offer_id"], o, now)
    listed = {o["offer_id"] for o in d if isinstance(o, dict) and o.get("offer_id")}
    for k in list(_miss):
        if k in listed: _miss.pop(k, None)
    for r in H.q("SELECT offer_id, expires_ts FROM swaps WHERE status IN ('open','delisted')"):
        exp = r["expires_ts"]; past = exp is not None and exp <= now
        if r["offer_id"] in listed: continue
        if past:   # past expiry: expired, listed or not
            H.write("UPDATE swaps SET status='expired', updated=? WHERE offer_id=? AND status IN ('open','delisted')", (now, r["offer_id"])); continue
        n = _miss[r["offer_id"]] = _miss.get(r["offer_id"], 0) + 1
        if n >= MISS_RUNS:
            H.write("UPDATE swaps SET status='delisted', updated=? WHERE offer_id=? AND status='open'", (now, r["offer_id"]))
    if len(_miss) > 10000: _miss.clear()

def _is_final(d, marks):
    m = marks.get(d.get("id"))
    return bool(d.get("final")) or bool(m and m[1])

def _scan_order(ids, known, recovery=None):
    """The order ingest_events reads the archived swap txs in. With POASCAN_SWAP_RECOVERY on, ids not yet in swap_events
    (not in known) are taken newest first so a backlog of body-less old offers cannot spend the whole NEW_PER_RUN budget
    before a fresh live offer is read; ids already in swap_events keep their order (oldest first) for the rechecks. Flag
    off: ids are returned unchanged (oldest first, as swap_tx_ids returns them). Pure: no reads, stable for equal input."""
    if recovery is None: recovery = RECOVERY
    if not recovery: return list(ids)
    kn = set(known)
    return [t for t in ids if t in kn] + [t for t in ids if t not in kn][::-1]

def _parse_stored_body(raw):
    """Parse a swap_events.json body. None when empty, not a dict, an empty dict, or truncated past parse (the body is
    stored as json.dumps(b)[:20000], so a long body can be cut mid-JSON). Pure: no reads."""
    if not raw: return None
    try:
        b = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None
    return b if isinstance(b, dict) and b else None

def recovered_body(txid):
    """The swap tx body POAScan stored while indexing the offer or fill (swap_events.json), for the archive fallback on
    /api/v1/tx when neither the node nor the fast index can serve it. No upstream read. None when nothing is stored or
    the stored JSON does not parse. The caller gates this on POASCAN_SWAP_RECOVERY."""
    if not txid: return None
    try:
        row = H.q1("SELECT json FROM swap_events WHERE txid=?", (txid,))
    except Exception:
        return None
    return _parse_stored_body(row["json"] if row else None)

def is_thin_archive(body):
    """True when an archived body carries no tx detail (only epoch, and maybe the sampled answer): the body-less case
    swap body recovery fills. Pure."""
    if not isinstance(body, dict): return True
    return not any(k not in ("epoch", "answer") for k in body)

def recover_archive_body(thin_body, stored):
    """Given a thin archive body and a stored swap body, return (body, recovered). When the archive body is thin and a
    stored body exists, the stored body is used with the archived epoch kept (and the sampled answer when the stored
    body has none); otherwise the thin body is returned unchanged and recovered is False. Pure: no reads, no env."""
    if not is_thin_archive(thin_body) or not isinstance(stored, dict) or not stored:
        return thin_body, False
    body = dict(stored)
    body["epoch"] = thin_body.get("epoch")
    if thin_body.get("answer"): body.setdefault("answer", thin_body["answer"])
    return body, True

def ingest_events(now):
    """Read each archived swap tx's detail once, then re-read the pending (non-final) ones until final; resolve offers."""
    known = {r["txid"]: r for r in H.q("SELECT txid, offer_id, final, checked, dropped, first_seen FROM swap_events")}
    ids = H.swap_tx_ids(); marks = H.tx_marks(ids); touched = set(); new = rech = 0
    fx_up = H.fast_index_up() if hasattr(H, "fast_index_up") else False   # 1.26.283: a final swap tx's body can come from the fast index
    for tid in _scan_order(ids, known):
        k = known.get(tid)
        if k and (k["final"] or k["dropped"]): continue
        m = marks.get(tid); final_mark = bool(m and m[1])   # the core feed (incl. the fast-index sync) already marks it final
        if k:   # pending: the explorer feed may already show it final (no upstream read), else re-read on schedule
            if final_mark and k["offer_id"]:   # offer already linked: finalize and resolve with no detail read at all
                H.write("UPDATE swap_events SET final=1, checked=? WHERE txid=?", (now, tid)); touched.add(k["offer_id"])
                if _ws38_ix(): _note_fast_final(tid, k["offer_id"], now)   # WS38 round-4 P1-1: record the watermark directly, so resolve() returning early never leaves the parties without one
                continue
            age = now - (k["first_seen"] or now); every = RECHECK_SLOW_S if age > SLOW_AFTER_S else RECHECK_S
            if k["checked"] and now - k["checked"] < every: continue
            if rech >= RECHECK_PER_RUN: continue
            rech += 1
        else:
            if new >= NEW_PER_RUN: continue
            new += 1
        try:
            # 1.26.283: a swap tx the core feed already marks final (e.g. a new swap-cancel) has its signed body read from
            # the fast index or POAScan's stored copy only (node=False), never the minepoa.com per-tx read that has been
            # shed since Nov 4. That links the cancel to its body.offer and lets resolve() flip the offer without the shed
            # read. Only when there is no fast index is the normal read (minepoa.com) used, so a box without one is
            # unchanged. If the fast index is up but has not synced this body yet, wait for it rather than fall to the shed.
            if final_mark and fx_up:
                try: d = H.get_tx_detail(tid, bg=H.SWAP_TX_EP, node=False)
                except H.Busy:
                    if k: H.write("UPDATE swap_events SET checked=? WHERE txid=?", (now, tid))
                    continue
            else:
                d = H.get_tx_detail(tid, bg=H.SWAP_TX_EP)
        except H.Missing:
            if k and now - (k["first_seen"] or now) >= DROP_AFTER_S:   # still unknown to the node an hour on: dropped
                H.write("UPDATE swap_events SET dropped=1, checked=? WHERE txid=?", (now, tid)); touched.add(k["offer_id"])
            elif k: H.write("UPDATE swap_events SET checked=? WHERE txid=?", (now, tid))
            continue
        except H.Shed:   # health-fix 1026: minepoa shed this one id (negative cached by the host); the others still read
            if k: H.write("UPDATE swap_events SET checked=? WHERE txid=?", (now, tid))
            continue
        except H.Busy: break
        if not d or not d.get("id"): continue
        o = ingest_swap_tx(d, final=_is_final(d, marks), now=now)
        if o: touched.add(o)
        time.sleep(0.5)
    if not _all[0]:
        touched |= {r["offer_id"] for r in H.q("SELECT DISTINCT offer_id FROM swap_events WHERE kind IN ('swap-fill','swap-cancel')")}
        touched |= {r["offer_id"] for r in H.q("SELECT offer_id FROM swaps WHERE status IN ('filled','cancelled')")}
        _all[0] = True
    for o in touched: resolve(o, now)

def ingest_swap_tx(d, final=None, now=None):
    """Store one swap tx (final or pending) and, for an offer tx, the offer's own fields. Returns the offer id.
    Fills and cancels change the offer only through resolve()."""
    b = d.get("body") or {}; typ = d.get("type"); ts = int(d.get("ts") or 0); now = int(now or time.time())
    final = bool(d.get("final")) if final is None else bool(final)
    offer = b.get("offer") or b.get("offer_id") or (b.get("fill") or {}).get("offer")
    if typ == "swap-offer":
        offer = d["id"]; w = b.get("want") or {}
        H.write("""INSERT INTO swaps(offer_id,maker,poa,chain,asset,want,pay_to,expires_ts,created_ts,status,memo,updated)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(offer_id) DO UPDATE SET created_ts=excluded.created_ts, memo=excluded.memo,
          maker=COALESCE(swaps.maker, excluded.maker), poa=COALESCE(swaps.poa, excluded.poa), chain=COALESCE(swaps.chain, excluded.chain),
          asset=COALESCE(swaps.asset, excluded.asset), want=COALESCE(swaps.want, excluded.want), pay_to=COALESCE(swaps.pay_to, excluded.pay_to)""",
                (offer, d.get("from_addr"), _f(b.get("amount") or d.get("amount")), w.get("chain"), w.get("asset"), _f(w.get("amount")), w.get("to"),
                 b.get("expires_ts"), ts, _book_status(b.get("expires_ts"), now), b.get("memo") or d.get("memo"), now))
        if _ws38_ix():
            # WS38 item 1 (flag off: skipped, byte-identical): offer creation locks the maker's POA into escrow and so
            # changes the maker's balance, but it never invalidated the balance caches, which let a pre-offer balance
            # read as fresh. Invalidate the maker through the host hook (which records the balance watermark). No upstream
            # read and no DB write here; never raises.
            try:
                hook = getattr(H, "note_swap_offer", None)
                if hook:
                    hook(d.get("from_addr"), offer_id=offer, poa=_f(b.get("amount") or d.get("amount")))   # WS38 round-7 P1-3: the escrowed POA is a -poa delta to the maker's expected settled balance
            except Exception:
                pass
    H.write("""INSERT INTO swap_events(txid,offer_id,kind,addr,ts,json,final,checked,dropped,first_seen) VALUES(?,?,?,?,?,?,?,?,0,?)
      ON CONFLICT(txid) DO UPDATE SET offer_id=excluded.offer_id, kind=excluded.kind, addr=excluded.addr, ts=excluded.ts, json=excluded.json,
      final=MAX(COALESCE(swap_events.final,0), excluded.final), checked=excluded.checked, dropped=0""",
            (d["id"], offer, typ, d.get("from_addr"), ts, json.dumps(b)[:20000], 1 if final else 0, now, now))
    if _ws38_ix() and final and typ in ("swap-fill", "swap-cancel") and offer:
        # WS38 item 1 (flag off: skipped, byte-identical): a final fill or cancel changes the maker's and (for a fill)
        # the taker's balance the moment it is indexed, which is BEFORE resolve() runs. Until WS38, neither party had a
        # watermark until resolve()/record_node_fill, so a pre-trade balance read as fresh in between. Invalidate both
        # parties here (recording the balance watermark) so the next read refreshes and is never served fresh until
        # proven. Deduped per tx by the host hooks. No upstream read; never raises.
        try:
            _sr = H.q1("SELECT maker, poa FROM swaps WHERE offer_id=?", (offer,)) or {}
            mk = _sr.get("maker"); mpoa = _sr.get("poa")
        except Exception:
            mk = None; mpoa = None
        if typ == "swap-fill":
            try:
                hook = getattr(H, "note_swap_fill", None)
                if hook: hook([d.get("from_addr"), mk], fill_ts=ts, fill_id=d["id"], signer=d.get("from_addr"))   # WS38 round-4: the fill signer (taker) is from_addr; the maker is a non-signer balance change
            except Exception: pass
        else:
            try:
                hook = getattr(H, "note_swap_change", None)
                if hook: hook([d.get("from_addr"), mk], change_id=d["id"], signer=d.get("from_addr"), poa=mpoa, maker=mk)   # WS38 round-4: the cancel signer is from_addr; round-8: the released escrow is a +poa delta to the maker
            except Exception: pass
    return offer

def _note_fast_final(tid, offer, now):
    """WS38 round-4 P1-1 (flag on only): record the per-address balance watermark for a swap-fill or swap-cancel the core
    feed marked final with no detail read, directly from the stored event and the swaps row, so neither maker nor taker
    waits on resolve() (which returns early when the swaps row is absent or an event is still unchecked, leaving both
    with no watermark). Deduped by the host hooks (per fill tx / change id), so resolve() firing the same hook next does
    not double-count. No upstream read; never raises."""
    try:
        ev = H.q1("SELECT kind, addr FROM swap_events WHERE txid=?", (tid,))
        if not ev:
            return
        kind = ev.get("kind"); addr = ev.get("addr")
        _sr = ((H.q1("SELECT maker, poa FROM swaps WHERE offer_id=?", (offer,)) or {}) if offer else {})
        mk = _sr.get("maker"); mpoa = _sr.get("poa")
        if kind == "swap-fill":
            hook = getattr(H, "note_swap_fill", None)
            if hook: hook([x for x in (addr, mk) if x], fill_id=tid, signer=addr)   # the fill signer (taker) is the event addr; the maker is a non-signer balance change
        elif kind == "swap-cancel":
            hook = getattr(H, "note_swap_change", None)
            if hook: hook([x for x in (addr, mk) if x], change_id=tid, signer=addr, poa=mpoa, maker=mk)   # round-8: the released escrow is a +poa delta to the maker
    except Exception:
        pass

def resolve(offer, now=None):
    """Offer status from its final fills and cancels (rule above); with none, the book status (open, expired, delisted)."""
    if not offer: return
    now = int(now or time.time())
    r = H.q1("SELECT * FROM swaps WHERE offer_id=?", (offer,))
    if not r: return
    if H.q1("SELECT 1 AS x FROM swap_events WHERE offer_id=? AND kind IN ('swap-fill','swap-cancel') AND final=0 AND dropped=0 AND checked IS NULL", (offer,)):
        return   # an event from before 1.26.3 not yet re-read: leave the offer as it is until it has been
    ev = H.q("SELECT txid, kind, addr, ts, json FROM swap_events WHERE offer_id=? AND kind IN ('swap-fill','swap-cancel') AND final=1 AND dropped=0 "
             "ORDER BY ts, txid LIMIT 1", (offer,))
    w = ev[0] if ev else None
    if w and w["kind"] == "swap-fill":
        if _r16_ix():   # WS36 item 2 (flag off: the _ref path below, byte-identical): validate the ref and the chain
            try: ref = ext_ref_v2_stored(w["txid"], w["json"], r.get("chain"), on_conflict=_log_ref_conflict)
            except Exception: ref = None
        else:
            try: ref = _ref(json.loads(w["json"] or "{}"))
            except Exception: ref = None
        same = r.get("fill_txid") == w["txid"]
        H.write("UPDATE swaps SET status='filled', taker=?, fill_txid=?, fill_ts=?, ext_ref=COALESCE(?, CASE WHEN ? THEN ext_ref END), "
                "fill_usd=CASE WHEN ? THEN fill_usd END, cancel_txid=NULL, cancel_ts=NULL, updated=? WHERE offer_id=?",
                (w["addr"], w["txid"], w["ts"], ref, 1 if same else 0, 1 if same else 0, now, offer))
        a = (r.get("asset") or "").upper(); fx = H.get_blob("fx")[0] or {}; rate = 1.0 if a == "USDC" else fx.get(a)
        if rate and now - (w["ts"] or 0) < 3 * 3600:   # only near fill time; older fills fall back to the current reference
            H.write("UPDATE swaps SET fill_usd=? WHERE offer_id=? AND fill_usd IS NULL", (rate, offer))
        if _r16_item2() or _r17_ix():   # WS36 Addendum 1 / WS37 item 3+4: mirror a complete resolve-set fill into durable evidence (no-op when incomplete) and, under WS37, invalidate the maker/taker balance caches through record_node_fill -> note_swap_fill
            from . import store as S
            rr = H.q1("SELECT taker, fill_txid, fill_ts, ext_ref FROM swaps WHERE offer_id=?", (offer,)) or {}
            S.record_node_fill(offer, rr.get("fill_txid"), rr.get("taker"), rr.get("fill_ts"), rr.get("ext_ref"), source="resolve", now=now)
    elif w:
        H.write("UPDATE swaps SET status='cancelled', cancel_txid=?, cancel_ts=?, taker=NULL, fill_txid=NULL, fill_ts=NULL, ext_ref=NULL, fill_usd=NULL, "
                "updated=? WHERE offer_id=?", (w["txid"], w["ts"], now, offer))
        if _ws38_ix():
            # WS38 item 1 (flag off: skipped, byte-identical): a cancel releases the maker's escrowed POA, changing the
            # maker's balance. Invalidate the maker (and the cancel signer) through the host hook (records the watermark)
            # so a pre-cancel balance never reads fresh; deduped per cancel tx. No upstream read; never raises.
            try:
                hook = getattr(H, "note_swap_change", None)
                if hook: hook([r.get("maker"), w.get("addr")], change_id=w.get("txid"), signer=w.get("addr"), poa=r.get("poa"), maker=r.get("maker"))   # WS38 round-4: the cancel signer advances its own nonce; round-7: the released escrow is a +poa delta to the maker
            except Exception: pass
    elif r.get("status") in ("filled", "cancelled"):   # no final settlement (dropped or never final): back to the book state
        if _r15_ix() and r.get("status") == "filled":
            return   # WS35 item 1 monotonic (flag off: unchanged): do not reset a filled row to the book state while its fill event is merely unchecked or temporarily dropped; a linked cancel (the branch above) or a published refund still moves it
        exp = r.get("expires_ts"); st = "expired" if exp is not None and exp <= now else ("open" if (r.get("last_open_seen") or 0) >= now - 180 else "delisted")
        H.write("UPDATE swaps SET status=?, taker=NULL, fill_txid=NULL, fill_ts=NULL, ext_ref=NULL, fill_usd=NULL, cancel_txid=NULL, cancel_ts=NULL, "
                "updated=? WHERE offer_id=?", (st, now, offer))
        if _ws38_ix():
            # WS38 item 1 (flag off: skipped, byte-identical): a dropped/never-final settlement reverting to the book state
            # changes the maker's expected balance, so invalidate the maker (records the watermark) and record the exact
            # delta: a FILLED row reverting keeps its escrow consumed (POA-neutral -> no delta, keep the running
            # expectation), while a CANCELLED row reverting re-locks escrow the cancel hook already released (+poa), so it
            # needs the REVERSE (-poa), not another +poa. The revert never advances the maker's nonce, so it is NOT a signer
            # change (signer=False); round-9: a reverting CANCEL also UNDOES the dropped cancel's signer count (revert=True),
            # since that cancel never consumed the nonce it was counted for, so the maker recovers at the real nonce (not
            # nonce+1, which the chain never reaches). A reverting FILL had no signer count to undo (a fill is non-signer for
            # the maker), so it stays signer=False with no revert. Deduped per (offer, new status). No upstream read; never raises.
            try:
                hook = getattr(H, "note_swap_change", None)
                if hook:
                    if r.get("status") == "cancelled":
                        _bd = -_f(r.get("poa")) if _f(r.get("poa")) is not None else None   # round-8: reverse the cancel hook's +poa release
                        hook([r.get("maker")], change_id="resolve:%s:%s:%s" % (offer, st, r.get("cancel_txid")), maker=r.get("maker"), signer=False, balance_delta=_bd, revert=True)   # round-10: key the revert on the dropped cancel's txid so a SECOND dropped cancel on the same offer (same book status) is not skipped as a duplicate; the maker recovers at the real nonce (not nonce+1), and the revert never advances the nonce (non-signer)
                    else:
                        hook([r.get("maker")], change_id="resolve:%s:%s" % (offer, st), maker=r.get("maker"), signer=False)   # round-8: filled->book is POA-neutral; keep the running expectation (no delta)
            except Exception: pass

# WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 4: a swap-cancel whose archived body is the thin {"epoch": null} placeholder
# (Tx lookup halted) carries no body.offer, so ingest_swap_tx stores it with offer_id NULL and resolve() never flips the
# offer, which then reads Expired. Recover the link, bounded, from the node's per-offer cancel_txids (a cancelled node
# body naming the archived thin cancel) or a fuller stored cancel body from tx_detail, and store it so resolve() sets the
# offer cancelled with its cancel_txid and cancel_ts. Gated under the Round 10 flag (called from job_swaps only when on),
# so with the flag off nothing here runs and the stored state is byte-identical to 5950071d.
CANCEL_LINK_PER_RUN = 5
CANCEL_CURSOR_BLOB = "swap_cancel_cursor"   # persisted rotating cursor so successive runs cover ALL expired-unsettled offers

def _cancel_cursor():
    """The last offer_id the cancel linker's node pass advanced past, so the next run resumes after it instead of
    re-reading the same first few rows every time (the rank-6 starvation bug). Empty string restarts from the top."""
    try:
        return (H.get_blob(CANCEL_CURSOR_BLOB)[0] or {}).get("after") or ""
    except Exception:
        return ""

def _set_cancel_cursor(after):
    try:
        H.put_blob(CANCEL_CURSOR_BLOB, {"after": after or ""})
    except Exception:
        pass

def _stored_cancel_offer(txid):
    """An offer id named by a fuller stored swap-cancel body (the core tx_detail), for a thin-body archived cancel, or
    None. Local read only, no upstream call; never guesses (only body.offer / body.offer_id is used)."""
    try:
        row = H.q1("SELECT json FROM tx_detail WHERE id=?", (txid,))
    except Exception:
        return None
    if not row or not row.get("json"):
        return None
    try:
        d = json.loads(row["json"])
    except Exception:
        return None
    b = d.get("body") if isinstance(d, dict) and isinstance(d.get("body"), dict) else d
    if not isinstance(b, dict):
        return None
    oid = b.get("offer") or b.get("offer_id")
    return oid if isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{64}", oid) else None

def _orphan_cancel_candidates(limit, after):
    """A rotating window of expired offers with no stored final fill/cancel linked: the offers a thin-body cancel may
    belong to. Ordered by offer_id (unique, a clean cursor) and resumed after the previous run's last offer_id, so over
    successive runs the window advances through ALL expired-unsettled offers (not just the first few), then wraps. A
    filled, cancelled or refunded offer is never a candidate (it keeps its state). Bounded by limit per run."""
    return [r["offer_id"] for r in H.q(
        "SELECT offer_id FROM swaps WHERE status='expired' AND fill_txid IS NULL AND cancel_txid IS NULL "
        "AND offer_id NOT IN (SELECT offer_id FROM swap_events WHERE offer_id IS NOT NULL AND dropped=0 "
        "AND kind IN ('swap-fill','swap-cancel')) "
        "AND offer_id > ? ORDER BY offer_id LIMIT ?", (after or "", int(limit)))]

def link_orphan_cancels(now=None):
    """Link archived thin-body final swap-cancels (offer_id NULL) to their offer and resolve() them cancelled. Bounded:
    at most CANCEL_LINK_PER_RUN candidate offers a run. First the cheap local path (a fuller stored cancel body in
    tx_detail naming body.offer), then the node per-offer cancel_txids for a bounded set of expired, unsettled offers.
    Only when the Round 10 flag is on. Read only upstream (the node read is the cached, soft host hook); the only writes
    are POAScan's own swap_events offer_id link and resolve()."""
    now = int(now or time.time())
    orphans = {r["txid"] for r in H.q("SELECT txid FROM swap_events WHERE kind='swap-cancel' AND final=1 AND dropped=0 "
                                      "AND (offer_id IS NULL OR offer_id='')")}
    if not orphans:
        return 0
    n = 0
    # 1) local: a fuller stored cancel body names the offer (no upstream read)
    for txid in list(orphans):
        oid = _stored_cancel_offer(txid)
        if oid and H.q1("SELECT 1 AS x FROM swaps WHERE offer_id=?", (oid,)):
            H.write("UPDATE swap_events SET offer_id=? WHERE txid=? AND (offer_id IS NULL OR offer_id='')", (oid, txid))
            resolve(oid, now); orphans.discard(txid); n += 1
    if not orphans:
        return n
    # 2) node per-offer cancel_txids for a bounded set of expired, unsettled offers
    node = getattr(H, "swap_node_offer", None)
    settle = getattr(H, "swap_v2_node_settlement", None)
    ctxids = getattr(H, "swap_v2_node_cancel_txids", None)
    if node is None or settle is None or ctxids is None:
        return n
    after = _cancel_cursor()
    cands = _orphan_cancel_candidates(CANCEL_LINK_PER_RUN, after)
    # advance the cursor so the next run resumes after this window; a short batch (reached the end) wraps to the top
    _set_cancel_cursor(cands[-1] if len(cands) >= CANCEL_LINK_PER_RUN else "")
    for oid in cands:
        nb = node(oid)
        if not isinstance(nb, dict):
            continue   # 404 (pruned) or budget: keep the stored state
        if (settle(nb) or {}).get("state") != "cancelled":
            continue
        match = next((t for t in ctxids(nb) if t in orphans), None)
        if match:
            H.write("UPDATE swap_events SET offer_id=? WHERE txid=? AND (offer_id IS NULL OR offer_id='')", (oid, match))
            resolve(oid, now); orphans.discard(match); n += 1
    return n

def job_fx():
    """Public USD reference for SOL/ETH (CoinGecko simple price). Display only; POA itself has no market price.
    With POASCAN_PRICE_PARITY on, SOL follows the reference /api/v1/fx (the venue that settles the fills) when it is fresh,
    and CoinGecko is only the fallback; a fallback rate past STALE_FX_S reads as null so the site shows no USD rather
    than a guessed one. Flag off this is the same direct CoinGecko read as before, byte for byte. ETH stays on CoinGecko
    (the reference /api/v1/fx is SOL-USD only; UNVERIFIED whether it will carry ETH)."""
    try:
        req = urllib.request.Request("https://api.coingecko.com/api/v3/simple/price?ids=solana,ethereum&vs_currencies=usd", headers={"User-Agent": H.UA})
        with urllib.request.urlopen(req, timeout=20) as r: d = json.loads(r.read())
        fx = {"SOL": d.get("solana", {}).get("usd"), "ETH": d.get("ethereum", {}).get("usd"), "src": "CoinGecko"}
        if not C.PRICE_PARITY:
            if fx["SOL"] or fx["ETH"]: H.put_blob("fx", fx)
            return
        from . import reference as R
        rate, as_of, stale = R.fx_rate("SOL")
        if rate is not None and not stale:
            fx["SOL"] = str(rate); fx["src"] = R.SRC; fx["as_of"] = as_of
        else:                                            # reference stale or null: the fresh CoinGecko read, stamped now
            fx["as_of"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time())))
        if fx["SOL"] or fx["ETH"]: H.put_blob("fx", fx)
    except Exception as e:
        log.warning("fx: %s", e)

def job_pxref():
    """POASCAN_PRICE_PARITY only: refresh the reference /api/v1/price and /api/v1/fx off the request path, so the readers
    (reference.market_price, reference.fx_rate, used by market._price_parity and job_fx) stay memory-only and no request
    ever waits on the reference venue. Each refresh honors reference.POLL_S and is single flight. No-op when the flag is off."""
    if not C.PRICE_PARITY:
        return
    from . import reference as R
    R.refresh("price")
    R.refresh("fx")

# name, fn, interval seconds, upstream endpoint key for the host's backoff
JOBS = [("swaps", job_swaps, 60, C.SWAPS_EP)]
JOBS.append(("fx", job_fx, 900, None))
# pxref is appended last (only when the flag is on) so "swaps" stays index 0 and "fx" index 1 for the host, which
# splices those two slots by index and reinserts pxref just before fx in its own list. With POASCAN_PRICE_PARITY off
# the job list is byte-identical to before.
if C.PRICE_PARITY:
    JOBS.append(("pxref", job_pxref, 60, None))
