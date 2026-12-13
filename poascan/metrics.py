"""WS11 observability (flag POASCAN_METRICS, default off): GET /ops/metrics in Prometheus text, behind the same
POASCAN_STATS_TOKEN Bearer gate as the rest of /ops. Counts only, from in-process state POAScan already keeps: the page
cache counters and the /ops/memory report (RSS, heap, cache entries and bytes, WAL and DB sizes). No IPs, addresses, user
agents or referrers; no upstream call; nothing written. render() is pure (a families list in, text out) so the format is
tested without the server. gather() reads each source defensively and omits a series it cannot read this run.

Flag off: /ops/metrics is never routed, so it is the normal 404 byte for byte, OpenAPI stays 146 paths and MCP 63 tools.
"""
import os, threading, time

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_MB = 1 << 20
# gather() walks sampled structures (memstats.resident runs a bounded deep-size sample), so a scrape is not free. OPS_LIMIT
# only caps a client to one call every 5 s per IP, so a Prometheus scrape would run that walk every scrape. Memoize the
# rendered body for _TTL_S under a lock so concurrent or frequent scrapes share one build and the walk runs at most once
# per window regardless of scrape rate.
_TTL_S = 60.0
_cache_lock = threading.Lock()
_cache = {"at": 0.0, "body": None}


def enabled():
    """True only when POASCAN_METRICS is on. Read live so the flag governs routing without a restart."""
    return os.environ.get("POASCAN_METRICS", "") in ("1", "true")


def _esc_help(s):
    return str(s).replace("\\", "\\\\").replace("\n", "\\n")


def _esc_label(s):
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt_val(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    f = float(v)
    if f == int(f) and abs(f) < 1e15:
        return str(int(f))
    return repr(f)


def render(families):
    """Pure Prometheus text renderer. families is a list of {name, type, help, samples:[(labels_dict_or_None, value)]}.
    A None value is skipped. Deterministic: families and samples keep their given order."""
    out = []
    for fam in families:
        name = fam["name"]
        samples = [(lab, val) for lab, val in fam.get("samples", []) if val is not None]
        if not samples:
            continue
        out.append("# HELP %s %s" % (name, _esc_help(fam.get("help", ""))))
        out.append("# TYPE %s %s" % (name, fam.get("type", "gauge")))
        for labels, val in samples:
            if labels:
                lab = ",".join('%s="%s"' % (k, _esc_label(v)) for k, v in labels.items())
                out.append("%s{%s} %s" % (name, lab, _fmt_val(val)))
            else:
                out.append("%s %s" % (name, _fmt_val(val)))
    return "\n".join(out) + "\n"


def _flat(d, prefix="", out=None, depth=0):
    """Numeric leaves of a nested dict as (dotted_key, number), bounded in depth. Booleans, strings, None and error
    markers are dropped, so only counts and byte tallies survive."""
    if out is None:
        out = []
    if depth > 4 or not isinstance(d, dict):
        return out
    for k in sorted(d.keys(), key=str):
        v = d[k]
        key = "%s%s" % (prefix, k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            out.append((key, v))
        elif isinstance(v, dict):
            _flat(v, key + ".", out, depth + 1)
    return out


def gather():
    """Best-effort snapshot of cheap in-process counters, each source guarded. Returns a families list for render()."""
    fams = []

    try:
        from . import agentapi as AG
        fams.append({"name": "poascan_build_info", "type": "gauge", "help": "POAScan version, always 1.",
                     "samples": [({"version": AG.VERSION}, 1)]})
    except Exception:
        pass

    try:
        from . import htmlcache as HC
        s = dict(HC.stats)
        pc = [
            ("poascan_page_cache_hits_total", "counter", "Page cache hits.", "hit"),
            ("poascan_page_cache_misses_total", "counter", "Page cache misses.", "miss"),
            ("poascan_page_cache_evicts_total", "counter", "Page cache evictions.", "evict"),
            ("poascan_page_cache_warm_total", "counter", "Page cache warm renders.", "warm"),
            ("poascan_page_cache_restored_hits_total", "counter", "Page cache hits served from a restored copy.", "restored_hit"),
        ]
        for name, typ, hlp, key in pc:
            if key in s and isinstance(s[key], int):
                fams.append({"name": name, "type": typ, "help": hlp, "samples": [(None, int(s[key]))]})
    except Exception:
        pass

    rep = None
    try:
        from . import memstats as MS
        rep = MS.report()
    except Exception:
        rep = None

    if isinstance(rep, dict):
        proc = rep.get("proc") or {}
        # proc() reports VmRSS in MB (kB // 1024); publish the canonical gauge in bytes.
        if isinstance(proc.get("VmRSS"), int):
            fams.append({"name": "poascan_process_resident_memory_bytes", "type": "gauge",
                         "help": "Resident set size in bytes.", "samples": [(None, proc["VmRSS"] * _MB)]})
        if isinstance(proc.get("Threads"), int):
            fams.append({"name": "poascan_process_threads", "type": "gauge", "help": "OS thread count.",
                         "samples": [(None, proc["Threads"])]})
        if isinstance(rep.get("py_blocks"), int):
            fams.append({"name": "poascan_python_allocated_blocks", "type": "gauge",
                         "help": "CPython allocated memory blocks (sys.getallocatedblocks).",
                         "samples": [(None, rep["py_blocks"])]})
        # Generic passthrough of the remaining numeric leaves, grouped the way /ops/memory reports them. proc and malloc
        # are in MB; sqlite, caches and resident tallies are in bytes or counts, as that endpoint already states.
        groups = {"proc": "proc", "malloc": "malloc", "caches": "caches", "resident": "resident", "sqlite": "sqlite"}
        samples = []
        for group, gkey in groups.items():
            sub = rep.get(gkey)
            if isinstance(sub, dict):
                for stat, val in _flat(sub):
                    samples.append(({"group": group, "stat": stat}, val))
        if samples:
            fams.append({"name": "poascan_memstats", "type": "gauge",
                         "help": "Memory report leaves as /ops/memory reports them (proc and malloc in MB; sqlite, caches and resident in bytes or counts).",
                         "samples": samples})

    return fams


def text():
    """The full /ops/metrics body. Pure of request state. Memoized for _TTL_S under _cache_lock so the sampled walk in
    gather() runs at most once per window no matter how often /ops/metrics is scraped; building under the lock means
    concurrent scrapes wait and reuse the one build rather than each running gather()."""
    now = time.monotonic()
    with _cache_lock:
        body = _cache["body"]
        if body is not None and (now - _cache["at"]) < _TTL_S:
            return body
        body = render(gather())
        _cache["at"] = now
        _cache["body"] = body
        return body
