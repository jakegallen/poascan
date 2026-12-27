"""SDK S7 (POASwap items 1, 2): swap v2 readiness and the buy flow shape, feature-detected.

Read only and pure: it reads a server-info object the caller already fetched (/check, /netfacts, /status, /limits or a
features/capabilities block) and reports the buy flow shape. No route is called. Nothing here signs, holds a key or sends payment.

Feature detection is the gate. This helper only reports the historical buy-flow SHAPE (how many wallet approvals, whether a
claim/receipt step is present); it never performs a take. With nothing advertised it reports the legacy v1 shape, byte identical to
before this module existed. A server opts a client into v2 by advertising a swap v2 / flow-shape flag; only then does it read v2.

The live take path is Swap v2 (the intent path and the bundled Solana serializer in swapintent.py / swapwallet.py); v1 is off on
mainnet (POASWAP_V1_OFF=1). v2 has its own buy-flow shape: one wallet signature (your own wallet signs the unsigned payment the SDK
built; on Solana the bundled seller+fee transaction), then the node broadcasts it once and writes the fill, so there is no separate
sign_receipt or taker broadcast. The legacy v1 steps below (approve, sign_receipt, broadcast) are retained only for the v1 fallback
report, used when nothing advertises v2 or when prefer "v1" is passed.
"""
import re
import time

from .timing import TRADE_STEPS

#: The flow shape versions this module reports.
SWAP_FLOW_VERSIONS = ("v1", "v2")

#: The taker's (buyer's) steps in the legacy v1 flow, in order. signs: the step needs a wallet signature from YOU (the SDK never signs).
#: read: a poll, no signature. may_collapse: a step the v2 "fewer approvals" work may fold or remove (UNVERIFIED).
BUY_FLOW_V1_STEPS = (
    {"name": "quote", "signs": False, "read": True},
    {"name": "preflight", "signs": False, "read": True},
    {"name": "approve", "signs": True, "read": False, "may_collapse": True},
    {"name": "take", "signs": False, "read": False},
    {"name": "sign_receipt", "signs": True, "read": False, "may_collapse": True},
    {"name": "broadcast", "signs": True, "read": False},
    {"name": "await_fill", "signs": False, "read": True},
    {"name": "settled", "signs": False, "read": True},
)

#: The signing steps of the v1 buy flow (approve, sign_receipt, broadcast): 3.
BUY_APPROVALS_V1 = sum(1 for s in BUY_FLOW_V1_STEPS if s["signs"])

#: The taker's (buyer's) steps in the live v2 (intent-path) flow, in order. One signature only: sign_payment, the single payment
#: your own wallet signs (on Solana the bundled seller+fee transaction). The node broadcasts it and writes the fill, so there is no
#: sign_receipt and no taker broadcast step.
BUY_FLOW_V2_STEPS = (
    {"name": "quote", "signs": False, "read": True},
    {"name": "preflight", "signs": False, "read": True},
    {"name": "prepare_take", "signs": False, "read": True},
    {"name": "sign_payment", "signs": True, "read": False},
    {"name": "submit_intent", "signs": False, "read": False},
    {"name": "await_fill", "signs": False, "read": True},
    {"name": "settled", "signs": False, "read": True},
)

#: The signing steps of the live v2 buy flow: 1 (the single bundled / self-custody payment signature).
BUY_APPROVALS_V2 = sum(1 for s in BUY_FLOW_V2_STEPS if s["signs"])

_UNVERIFIED_V2 = (
    "the swap v2 cancel rules (the offer, fill, payment and chains-update transaction shapes are now documented in the swapguard S9 contract)",
    "the exact server-stated buy-approval count for v2 (the SDK reports one signature, the single payment, until the server states otherwise)",
    "batching of cancel plus relist",
)

_V2_READY_FROM = (1, 1, 25)

_SCOPES = ("", "params", "features", "feature_flags", "featureFlags", "capabilities", "caps", "flags", "swap", "swap_v2", "swapV2")
_SWAP_V2_KEYS = ("swap_v2", "swapV2", "v2", "swap_v2_ready", "swapV2Ready", "v2_ready", "v2Ready")
_FLOW_SHAPE_KEYS = ("flow_shape", "flowShape", "fewer_buy_approvals", "fewerBuyApprovals", "buy_flow_v2", "buyFlowV2")
_SPEC_VERSION_KEYS = ("spec_version", "specVersion", "swap_spec_version", "swapSpecVersion", "version")
_BUY_APPROVALS_KEYS = ("buy_approvals", "buyApprovals", "approvals")
_CLAIM_STEP_KEYS = ("claim_step", "claimStep", "receipt_step", "receiptStep")
#: /api/params activation timestamps (unix seconds): minepoa turns swap v2 and payer-bind on from these.
_V2_FROM_TS_KEYS = ("swap_v2_from_ts", "swapV2FromTs")
_PAYER_BIND_TS_KEYS = ("swap_v2_payer_bind_from_ts", "swapV2PayerBindFromTs", "payer_bind_from_ts", "payerBindFromTs")


def _lc(v):
    return str("" if v is None else v).lower()


def _truthy_flag(v):
    """A boolean flag read true. Accepts True, "true", 1, "1", "on", "yes", "enabled", "ready". Anything else (incl. absent) is not true."""
    if v is True:
        return True
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return v == 1
    return _lc(v).strip() in ("true", "1", "on", "yes", "enabled", "ready")


def _ts_or_none(v):
    """A positive unix timestamp (seconds) as an int, else None. Never a bool."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else None
    try:
        n = int(float(str(v).strip()))
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _int_or_none(v):
    """A non negative integer, else None. Never a float (approvals is a count)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float):
        return int(v) if v.is_integer() and v >= 0 else None
    try:
        n = int(str(v).strip())
        return n if n >= 0 else None
    except (TypeError, ValueError):
        return None


def _semver_parts(v):
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", str("" if v is None else v).strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _semver_gte(a, b):
    for i in range(3):
        x, y = a[i] if i < len(a) else 0, b[i] if i < len(b) else 0
        if x != y:
            return x > y
    return True


def _lookup(info, keys):
    """First present key from keys across info and its known nested scopes. Returns (value, path) or None."""
    if not isinstance(info, dict):
        return None
    for scope in _SCOPES:
        obj = info if scope == "" else info.get(scope)
        if not isinstance(obj, dict):
            continue
        for k in keys:
            if k in obj and obj[k] is not None and obj[k] != "":
                return obj[k], (k if scope == "" else f"{scope}.{k}")
    return None


def swap_flow_shape(info, prefer="auto", now=None):
    """swap_flow_shape(info, prefer="auto", now=None): the buy flow shape, feature-detected from a server-info object the caller fetched. Pure, read only.

    info: any of /check, /netfacts, /status, /limits, /api/params or a features/capabilities block (or None). Detection reads these flags, at the top
      level or under params/features/capabilities/flags/swap: swap_v2 (v2 readiness, item 1), flow_shape or fewer_buy_approvals (the buy flow change,
      item 2), a spec_version, swap_v2_from_ts and swap_v2_payer_bind_from_ts (the /api/params activation timestamps minepoa turns v2 and payer-bind
      on from), and, when the server states them, buy_approvals (a count) and claim_step (a boolean).
    prefer: "v1" forces the v1 shape even when v2 is advertised (to describe the fallback); "auto" (default) follows detection.
    now: unix seconds used to judge the activation timestamps; defaults to the current time. Pass it to make detection deterministic.

    version is "v2" when a swap_v2 or flow_shape flag reads true, or when swap_v2_from_ts is set and at or before now; a spec_version at or past
    1.1.25 alone is readiness, not v2, and is reported under detected["spec_ready"]. payer-bind is reported on its own under detected["payer_bind"]
    (active when swap_v2_payer_bind_from_ts is at or before now), separate from the version decision. In v2, buy["steps"] are the live v2 intent-path
    steps (one signature, sign_payment; no sign_receipt or taker broadcast), buy["approvals"] defaults to 1 and buy["claim_step"] to False, and a
    server-stated buy_approvals / claim_step overrides them. In v1 (the fallback) buy["steps"] are the legacy v1 steps with may_collapse markers.
    Returns a plain dict; never fetches.
    """
    now_ts = time.time() if now is None else now

    v2_hit = _lookup(info, _SWAP_V2_KEYS)
    flow_hit = _lookup(info, _FLOW_SHAPE_KEYS)
    spec_hit = _lookup(info, _SPEC_VERSION_KEYS)
    approvals_hit = _lookup(info, _BUY_APPROVALS_KEYS)
    claim_hit = _lookup(info, _CLAIM_STEP_KEYS)
    v2_ts_hit = _lookup(info, _V2_FROM_TS_KEYS)
    pb_ts_hit = _lookup(info, _PAYER_BIND_TS_KEYS)

    v2_from_ts = _ts_or_none(v2_ts_hit[0]) if v2_ts_hit else None
    v2_ts_active = v2_from_ts is not None and v2_from_ts <= now_ts
    payer_bind_from_ts = _ts_or_none(pb_ts_hit[0]) if pb_ts_hit else None
    payer_bind = payer_bind_from_ts is not None and payer_bind_from_ts <= now_ts

    swap_v2 = (v2_hit is not None and _truthy_flag(v2_hit[0])) or v2_ts_active
    flow_shape = flow_hit is not None and _truthy_flag(flow_hit[0])
    spec_parts = _semver_parts(spec_hit[0]) if spec_hit else None
    spec_ready = spec_parts is not None and _semver_gte(spec_parts, _V2_READY_FROM)

    sources = []
    if v2_hit:
        sources.append({"flag": "swap_v2", "path": v2_hit[1], "value": _truthy_flag(v2_hit[0])})
    if v2_ts_hit:
        sources.append({"flag": "swap_v2_from_ts", "path": v2_ts_hit[1], "value": v2_from_ts, "active": v2_ts_active})
    if flow_hit:
        sources.append({"flag": "flow_shape", "path": flow_hit[1], "value": flow_shape})
    if spec_hit:
        sources.append({"flag": "spec_version", "path": spec_hit[1], "value": spec_hit[0]})
    if pb_ts_hit:
        sources.append({"flag": "payer_bind_from_ts", "path": pb_ts_hit[1], "value": payer_bind_from_ts, "active": payer_bind})

    want_v2 = (swap_v2 or flow_shape) and prefer != "v1"
    version = "v2" if want_v2 else "v1"

    if version == "v1":
        steps = [dict(s) for s in BUY_FLOW_V1_STEPS]
        approvals = BUY_APPROVALS_V1
        claim_step = True
        note = ("v1 shape forced (prefer v1); the server advertises v2. The legacy v1 buy flow: 3 signatures (approve, sign_receipt, broadcast), claim/receipt present."
                if prefer == "v1" and (swap_v2 or flow_shape)
                else "legacy v1 buy flow (no swap v2 or flow-shape flag advertised): 3 signatures (approve, sign_receipt, broadcast), claim/receipt present.")
    else:
        # v2 is the live take path: the v2 intent-path step list, one signature only (sign_payment). The node broadcasts the
        # payment and writes the fill, so there is no sign_receipt and no taker broadcast. A server-stated buy_approvals or
        # claim_step still overrides the reported count / claim flag.
        steps = [dict(s) for s in BUY_FLOW_V2_STEPS]
        stated_approvals = _int_or_none(approvals_hit[0]) if approvals_hit else None
        approvals = stated_approvals if stated_approvals is not None else BUY_APPROVALS_V2
        claim_step = _truthy_flag(claim_hit[0]) if claim_hit else False
        note = ("v2 (the live take path): take a v2 offer through the node's intent path. One signature: your own wallet signs the unsigned "
                "payment the SDK built (on Solana the bundled seller + 1% fee transaction), then the node broadcasts it once and writes the fill, "
                "so there is no sign_receipt and no taker broadcast. Confirm against minepoa.")

    return {
        "version": version,
        "detected": {
            "swap_v2": swap_v2,
            "flow_shape": flow_shape,
            "spec_version": str(spec_hit[0]) if spec_hit else None,
            "spec_ready": spec_ready,
            "swap_v2_from_ts": v2_from_ts,
            "payer_bind": payer_bind,
            "payer_bind_from_ts": payer_bind_from_ts,
            "sources": sources,
        },
        "buy": {"approvals": approvals, "claim_step": claim_step, "steps": steps},
        "take": {"steps": list(TRADE_STEPS)},
        "unverified": list(_UNVERIFIED_V2) if version == "v2" else [],
        "read_only": True,
        "note": note,
    }
