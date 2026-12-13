"""S2 (SDK scan-sync): read-only POAScan freshness wrappers over the re-pinned scan spec. Three pure normalizers:
fresh_health over GET /api/v1/health (service and indexer freshness), fast_index over the same body's fast_index block
(fast-index lag and backfill), and price_fields over GET /api/v1/price (the POA USD reference). Read only and keyless:
these never sign, pay, or hold a key. The price fields are a reference value from filled swaps; each money field is carried
as the server's value turned into a string, so nothing here parses it to a float and no precision is lost."""

from decimal import Decimal


def _flag(v):
    """True only for a real boolean True; everything else (including None and truthy non-bools) is False."""
    return v is True


def _flag3(v):
    """Tri-state: keep a real boolean, else None. Used where the server distinguishes false from not-known (thin)."""
    return v if isinstance(v, bool) else None


def _int(v):
    """Keep a plain integer (not a bool), else None. Never coerces a float or string to int."""
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _num_str(v):
    """Shortest round-trip decimal string for a float: plain form, never exponent, no trailing '.0'. The JS side
    (scan-sync.js numToDecimalString) applies the same rule so the two languages emit one identical money string."""
    s = format(Decimal(repr(v)), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _money(v):
    """Keep a money value as the server's string, or render a number as a plain decimal string; else None. Never returns
    a float: the reference price is carried, never recomputed. An integer stringifies directly; a float goes through
    _num_str so a USD price never comes out in exponent form (for example 0.000057, not 5.7e-05) or with a trailing '.0'."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return _num_str(v)
    return str(v)


def _feeds(feeds):
    """The per-feed freshness rows (label, state, last_ok) as the server sent them. last_ok is a unix second or None."""
    out = []
    for f in feeds if isinstance(feeds, list) else []:
        if isinstance(f, dict):
            out.append({"label": f.get("label"), "state": f.get("state"), "last_ok": _int(f.get("last_ok"))})
    return out


def fast_index(reply):
    """GET /api/v1/health fast_index block normalized. Accepts the whole health body or the fast_index object itself.
    Returns None when the body has no fast_index. lag_s is the indexer's own reported lag; backfill carries catch-up
    progress. Read only, no money."""
    d = reply if isinstance(reply, dict) else {}
    fi = d.get("fast_index") if isinstance(d.get("fast_index"), dict) else (d if ("enabled" in d or "lag_s" in d or "backfill" in d) else None)
    if not isinstance(fi, dict):
        return None
    bf = fi.get("backfill") if isinstance(fi.get("backfill"), dict) else {}
    return {
        "enabled": _flag(fi.get("enabled")),
        "chain": fi.get("chain"),
        "lag_s": _int(fi.get("lag_s")),
        "index_txs": _int(fi.get("index_txs")),
        "checked_at": _int(fi.get("checked_at")),
        "backfill": {
            "caught_up": _flag(bf.get("caught_up")),
            "cursor_ts": _int(bf.get("cursor_ts")),
            "new_to_archive": _int(bf.get("new_to_archive")),
            "rows_read": _int(bf.get("rows_read")),
            "new_by_type": bf.get("new_by_type") if isinstance(bf.get("new_by_type"), dict) else {},
        },
    }


def fresh_health(reply):
    """GET /api/v1/health normalized to a compact freshness view. state is the headline (OK, Partial, ...); ok and degraded
    are booleans; node carries the upstream node's own freshness (as_of, stale, warming); feeds is the per-feed last_ok rows;
    fast_index is the nested fast-index view. Faithful passthrough of the server's own freshness, read only and no money."""
    d = reply if isinstance(reply, dict) else {}
    boot = d.get("boot") if isinstance(d.get("boot"), dict) else {}
    return {
        "state": d.get("state"),
        "ok": _flag(d.get("ok")),
        "degraded": _flag(d.get("degraded")),
        "chain": d.get("chain"),
        "commit": d.get("commit"),
        "started": d.get("started"),
        "txs_indexed": _int(d.get("txs_indexed")),
        "core": list(d.get("core")) if isinstance(d.get("core"), list) else [],
        "core_not_ok": list(d.get("core_not_ok")) if isinstance(d.get("core_not_ok"), list) else [],
        "core_basis": d.get("core_basis"),
        "node": {"as_of": d.get("node_as_of"), "stale": _flag(d.get("node_stale")), "warming": _flag(d.get("node_warming"))},
        "boot": {"warming": _flag(boot.get("warming")), "serving_at": boot.get("serving_at"), "done_at": boot.get("done_at")},
        "feeds": _feeds(d.get("feeds")),
        "fast_index": fast_index(d),
    }


def price_fields(reply):
    """GET /api/v1/price normalized. shown is false when no swap filled in the window; usd_per_poa and usd_per_1m_poa are then
    None. thin is tri-state (true, false, or None when not reported); sig_figs is the rounding the server applied. basis is
    last_fill or median_last_5_fills. Every money field is carried as the server's value as a string, never a float."""
    d = reply if isinstance(reply, dict) else {}
    tb = d.get("thin_below") if isinstance(d.get("thin_below"), dict) else {}
    shown = _flag(d.get("shown"))
    return {
        "shown": shown,
        "usd_per_poa": _money(d.get("usd_per_poa")) if shown else None,
        "usd_per_1m_poa": _money(d.get("usd_per_1m_poa")) if shown else None,
        "thin": _flag3(d.get("thin")),
        "sig_figs": _int(d.get("sig_figs")),
        "basis": d.get("basis"),
        "window_s": _int(d.get("window_s")),
        "thin_below": {"fills": _int(tb.get("fills")), "volume_usd": _money(tb.get("volume_usd"))},
        "last_fill": {"usd_per_poa": _money(d.get("last_fill_usd_per_poa")), "ts": _int(d.get("last_fill_ts"))},
    }
