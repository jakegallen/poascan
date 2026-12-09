"""Read-only composite endpoints (1.26.456, API review P1, P10, P11). Every part is an existing in-process read of
POAScan's archive or caches; nothing here adds a minepoa.com call beyond what the parts already make.

GET /api/v1/agents/{poa1 or name}  one Agent: balance, rewards, standing, earn verdict, wallet links, governance, 20 txs with next
GET /api/v1/addresses?ids=a,b,c     up to 20 Agents in one call (archive facts only)
GET /api/v1/network/warming         minepoa warm-up (phase, ETA), joining open or paused, POAScan's own boot state"""
import re, time

PAGE = 20
BATCH_MAX = 20
ADDR_RX = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
NAME_RX = re.compile(r"^[A-Za-z0-9 ._-]{2,64}$")

class Bad(ValueError): pass
class Missing(LookupError):
    def __init__(self, msg, **extra): super().__init__(msg); self.extra = extra

def resolve(key):
    """poa1 address as is; otherwise one exact (case-insensitive) Agent name from POAScan's archive."""
    from . import agentapi as AG
    k = (key or "").strip()
    if ADDR_RX.match(k): return k, None
    if not NAME_RX.match(k): raise Bad("agent must be a poa1 address or an Agent name (2 to 64 letters, digits, space, dot, dash or underscore)")
    hits = [h for h in AG.t_search({"query": k}).get("results", []) if h.get("kind") == "address"]
    exact = {h["id"]: h for h in hits if (h.get("name") or "").lower() == k.lower()}
    if len(exact) == 1: return next(iter(exact)), next(iter(exact.values())).get("name")
    if len(exact) > 1: raise Missing("more than one Agent has that name; use the address", candidates=sorted(exact))
    raise Missing("unknown agent", candidates=[h["id"] for h in hits[:PAGE]])

def _part(fn):
    try: return fn()
    except Exception as e: return dict(error=type(e).__name__ if not str(e) else str(e)[:160])

def profile(key, cursor=None):
    from . import agentapi as AG, standing as SD, governance as GV
    a, name = resolve(key)
    args = {"address": a, "tx_limit": PAGE}
    if cursor:
        if len(cursor) > 200: raise Bad("bad cursor")
        args["tx_cursor"] = cursor
    try: ad = AG.t_address(args)
    except AG.ToolError as e:
        if "cursor" in str(e): raise Bad(str(e))
        raise Missing("unknown agent")
    nxt = ad.get("next_tx_cursor")
    st = _part(lambda: SD.standing(a))
    er = _part(lambda: AG.EARN_FN(a) if AG.EARN_FN else None)
    gv = _part(lambda: GV.api_agent(a, "segment"))
    pick = lambda d, ks: {k: d.get(k) for k in ks} if isinstance(d, dict) and "error" not in d else d
    return dict(
        address=a, name=name or ad.get("forum_name"), url=f"{AG.BASE}/address/{a}",
        balance=dict(balance=ad.get("balance"), as_of=ad.get("balance_as_of"), stale=ad.get("balance_stale"),
                     spendable_est=ad.get("spendable_est"), locked_est=ad.get("locked_est"), segment=ad.get("balance_segment"),
                     light=bool(ad.get("light") or ad.get("reason"))),
        rewards=dict(lifetime=ad.get("lifetime_rewards", ad.get("rewards_total")), as_of=ad.get("rewards_as_of"), behind=ad.get("rewards_behind"),
                     by_segment=ad.get("rewards_by_segment")),
        standing=pick(st, ("established", "state", "at_risk", "last_challenge_eligible_epoch", "established_expires_epoch_est",
                           "established_expires_closes_left", "established_expires_ts_est", "established_until_epoch", "established_warn")),
        earn=pick(er, ("found", "headline", "tone", "verdict")) if er is not None else None,
        wallet=dict(binding=ad.get("wallet_binding"), addresses=ad.get("addresses")),
        governance=pick(gv, ("score", "level", "closes_left", "established", "rewards")),
        txs=ad.get("recent_txs") or [], next_cursor=nxt,
        next=f"{AG.BASE}{AG.API_PREFIX}/agents/{a}?cursor={nxt}" if nxt else None,
        sources=dict(address=f"{AG.API_PREFIX}/address/{a}", standing=f"{AG.API_PREFIX}/address/{a}/standing", earn=f"{AG.API_PREFIX}/earn/{a}",
                     wallet=f"{AG.API_PREFIX}/wallet/{a}", governance=f"{AG.API_PREFIX}/address/{a}/governance", txs=f"{AG.API_PREFIX}/address/{a}/txs"),
        note="One read of the parts above. A part that failed carries {error}; read its own route for detail.")

def batch(ids_param):
    from . import agentapi as AG, analytics as A
    ids = [x.strip() for v in (ids_param or []) for x in v.split(",") if x.strip()]
    if not ids: raise Bad("ids is required: up to 20 comma separated poa1 addresses")
    if len(ids) > BATCH_MAX: raise Bad(f"at most {BATCH_MAX} ids per call (got {len(ids)})")
    bad = [x for x in ids if not ADDR_RX.match(x)]
    if bad: raise Bad("every id must be a poa1 address")
    ids = list(dict.fromkeys(ids))
    fx = AG.address_facts(ids); names = A.forum_names(); est = A.established_set(); rb = A.rewards_by_addr()
    rows = []
    for a in ids:
        f = fx.get(a) or {}
        rows.append(dict(address=a, known=f.get("known", False), name=names.get(a), balance=f.get("balance"),
                         lifetime_rewards=round(sum((rb.get(a) or {}).values()), 6),
                         established=a in est, last_ts=f.get("last_ts"), url=f"{AG.BASE}/address/{a}", profile=f"{AG.BASE}{AG.API_PREFIX}/agents/{a}"))
    return dict(count=len(rows), max=BATCH_MAX, rows=rows)

_WARM = {"t": 0.0, "v": None}
WARM_TTL_S = 10

def _warm_parts():
    """node and join parts, cached WARM_TTL_S (1.26.458: the route is slot free, so repeat reads stay in memory)."""
    now = time.time()
    if _WARM["v"] is not None and now - _WARM["t"] < WARM_TTL_S: return _WARM["v"]
    from . import nodewarm as NW, maint as MT
    nw = NW.public()
    try: jr = MT.join_pow_route()
    except Exception: jr = None
    js = MT.join_state_api()
    _WARM.update(t=now, v=(nw, jr, js))
    return _WARM["v"]

def warming(boot):
    """boot: server.boot_state() (passed in, no import cycle)."""
    nw, jr, js = _warm_parts()
    return dict(node=dict(warming=bool(nw), phase=(nw or {}).get("phase"), ready_eta_seconds=(nw or {}).get("ready_eta_seconds"),
                          ready_at=(nw or {}).get("ready_at"), since=(nw or {}).get("since"), as_of=(nw or {}).get("as_of"),
                          checkpoint_epoch=(nw or {}).get("checkpoint_epoch")),
                join=dict(state=js, open=js == "open", http_route=jr),
                poascan=dict(boot),
                checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                note="node is minepoa.com (warming after a restart answers 503 warming); poascan is this server's own warm up after a deploy. Joining paused means wait, not retry in a loop.")
