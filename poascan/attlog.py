"""1.26.442: attestation counts once attest-batch txs leave the tx stream.

minepoa v0.142 (#1724 piece 1, params att_open_log_from_epoch) keeps attestation records, from that epoch on, only in the
node's open epoch log plus the seals each close unpacks. client/poa.mjs reads that log from the node's own ledger directory
(openLogIndex); go.md and skill.md document no public endpoint for it (read 30 Nov 2026). So from that epoch POAScan's archive
gets no attest-batch txs, and any count built from them reads 0 although the network attests as before (E145's close lists
137,960 attestations from 909 Agents).

Views that count attestations therefore take them from the close records (basis.attestations, analytics.epoch_rows) for
epochs at or after the switch, and the live lane shows the newest close's figure instead of a false 0. Archive only: no new
upstream reads. Per-tx attestation counts (txs.atts, finality) still arrive on every tx and are unaffected."""
import threading, time
from . import analytics as A, segments as S

TTL = 30
_lock = threading.Lock(); _memo = {"t": 0.0, "v": None}

def from_epoch(p=None):
    """params att_open_log_from_epoch as an int, else None (unset: attest-batch txs still carry every attestation)."""
    v = (A.params() if p is None else p or {}).get("att_open_log_from_epoch")
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

def active(epoch, p=None):
    """True when `epoch` keeps its attestations off the tx stream."""
    f = from_epoch(p)
    return f is not None and epoch is not None and int(epoch) >= f

def _rows():
    with S.use(S.CURRENT): return A._epoch_rows_shared()

def since_ts(rows=None, p=None):
    """Unix time attest-batch txs stopped: the close of the epoch before the switch, else None (unset or not yet recorded)."""
    f = from_epoch(p)
    if f is None: return None
    for r in (_rows() if rows is None else rows):
        if r.get("epoch") == f - 1: return int(r["close_ts"])
    return None

def last_close(rows=None):
    """dict(epoch, n, agents) of the newest close whose record lists attestations, else None."""
    for r in reversed(_rows() if rows is None else rows):
        if r.get("attestations"): return dict(epoch=int(r["epoch"]), n=int(r["attestations"]), agents=int(r.get("attesters") or 0))
    return None

def lane(rows=None, p=None):
    """None while the open epoch's attestations still arrive as attest-batch txs. Otherwise the newest close's figure
    (dict(epoch, n, agents)), or {} when no close lists attestations yet. Cached TTL seconds when read from the archive."""
    now = time.time()
    if rows is None and p is None:
        with _lock:
            if _memo["v"] is not None and now - _memo["t"] < TTL: return _memo["v"][0]
    rs = _rows() if rows is None else rows
    opn = (int(rs[-1]["epoch"]) + 1) if rs else None
    v = (last_close(rs) or {}) if active(opn, p) else None
    if rows is None and p is None:
        with _lock: _memo.update(t=now, v=(v,))
    return v

def reset():
    with _lock: _memo.update(t=0.0, v=None)
