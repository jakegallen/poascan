"""POASwap swap alerts (spec 1.1.13): typed events, a signed subscribe, replay, pending, an SSE follower with resume, and a webhook check.

Alerts only read state POASwap already holds. Nothing here signs: subscribe_alerts hands the body to YOUR signer and sends only the signature it returns.
The subscription secret goes in the Authorization header, never in a URL, and is never logged.

READ FIRST: minepoa's own docs (https://minepoa.com/go.md and https://minepoa.com/skill.md) are the source of truth for every write; then
https://poaswap.io/docs/sdk/ (alerts.md, timing.md, recovery.md)."""
import json
import os
import re
import time

from . import errors as E
from . import stream as _stream
from .webhooks import parse_swap_event

ALERT_TYPES = ("offer.listed", "offer.taken", "offer.held", "payment.held", "payment.attesting", "receipt.waiting", "receipt.signed", "offer.filled",
               "offer.settled", "offer.expired", "offer.cancelled", "offer.refunded", "network.warming", "network.ready", "epoch.closing", "test")
_TERMINAL = {"offer.settled", "offer.filled", "offer.expired", "offer.cancelled", "offer.refunded"}
_NETWORK = {"network.warming", "network.ready", "epoch.closing"}
_NONCE = re.compile(r"[A-Za-z0-9]{8,32}")


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def parse_alert(raw):
    """One alert as a typed dict: id, seq, type, known, offer_id, role, agent, time, seconds_left, action_needed, next_step, reminder, offer, terminal, network, raw.
    None for something that is not an alert object (no id or no type). Dedupe on id: delivery is at least once."""
    r = raw
    if isinstance(r, (str, bytes)):
        try:
            r = json.loads(r)
        except ValueError:
            return None
    if not isinstance(r, dict) or not isinstance(r.get("type"), str) or r.get("id") is None:
        return None
    t = r["type"]
    seq = r.get("seq")
    if not _isnum(seq):
        try:
            seq = float(seq) if seq not in (None, "") else None
        except (TypeError, ValueError):
            seq = None
    if isinstance(seq, float) and seq == int(seq):
        seq = int(seq)
    return {"id": str(r["id"]), "seq": seq, "type": t, "known": t in ALERT_TYPES, "offer_id": r["offer_id"] if isinstance(r.get("offer_id"), str) else None,
            "role": r["role"] if r.get("role") in ("maker", "taker") else None, "agent": r["agent"] if isinstance(r.get("agent"), str) else None,
            "time": r["time"] if isinstance(r.get("time"), str) else None, "seconds_left": r["seconds_left"] if _isnum(r.get("seconds_left")) else None,
            "action_needed": r.get("action_needed") is True, "next_step": E.clean_text(r["next_step"], 400) if isinstance(r.get("next_step"), str) else None,
            "reminder": r.get("reminder") is True, "offer": r["offer"] if isinstance(r.get("offer"), dict) else None,
            "terminal": t in _TERMINAL, "network": t in _NETWORK, "raw": r,
            # payment.attesting: attestations is n; required is K and is present only when minepoa publishes it. It fires when n changes.
            "attestations": r["attestations"] if _isnum(r.get("attestations")) else None, "required": r["required"] if _isnum(r.get("required")) else None,
            "trade_window": r["trade_window"] if isinstance(r.get("trade_window"), dict) else None}


def canonical_json(v):
    """Canonical JSON for a signature: keys sorted at every level, no spaces. This is the exact text your signer signs."""
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def alert_subscription_body(agent, offer=None, url=None, nonce=None, created=None):
    """The body to sign for a subscription: {type, agent, created, nonce, url?, offer?}. Pure."""
    if not isinstance(agent, str) or not agent.startswith("poa1"):
        raise ValueError("agent must be a poa1 address")
    if offer is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", str(offer)):
        raise ValueError("offer must be a 64-hex offer id")
    if url is not None and not str(url).lower().startswith("https://"):
        raise ValueError("url must be https")
    n = nonce if nonce is not None else os.urandom(8).hex()
    if not _NONCE.fullmatch(n):
        raise ValueError("nonce must be 8 to 32 letters or digits")
    body = {"type": "poaswap-swap-alerts-v1", "agent": agent, "created": int(created if created is not None else time.time()), "nonce": n}
    if url is not None:
        body["url"] = str(url)
    if offer is not None:
        body["offer"] = str(offer).lower()
    return body


def subscribe_alerts(swap, agent, signer, offer=None, url=None, nonce=None, created=None):
    """Subscribe to swap alerts. signer({"kind": "alert-subscribe", "body", "canonical"}) returns the base58 ed25519 signature of `canonical`
    (a string, or {"sig": ...}), made with your own poa1 key; the SDK never signs. Sent once, never retried. Without url you read by replay, SSE and pending.
    The reply carries the subscription id and, shown once, the Bearer secret (and a webhook signing_secret when you gave a url): keep them yourself."""
    if not callable(signer):
        raise TypeError("signer is required: a function that signs the canonical body with your own key")
    body = alert_subscription_body(agent, offer, url, nonce, created)
    canonical = canonical_json(body)
    r = signer({"kind": "alert-subscribe", "body": body, "canonical": canonical})
    sig = r if isinstance(r, str) else (r or {}).get("sig") if isinstance(r, dict) else None
    if not isinstance(sig, str) or not sig:
        raise E.FlowStopped("the signer returned no signature; nothing was sent")
    return swap.request("POST", "/swap-alerts", None, {"body": body, "sig": sig}, None, max_retries=0)


def _bearer(token):
    if not token:
        raise ValueError("token (the subscription secret) is required and travels in the Authorization header")
    return {"Authorization": token if str(token).startswith("Bearer ") else "Bearer " + str(token)}


def alerts_replay(swap, sub_id, token, since=0, limit=100):
    """Replay: one page of events after a cursor. Returns {"events" (typed), "cursor", "more", "gap", "raw"}. gap True means older events were dropped: read /status/{offer} to resync."""
    r = swap.request("GET", f"/swap-alerts/{sub_id}/events", {"since": since, "limit": limit}, None, _bearer(token))
    lst = r.get("events") if isinstance(r, dict) and isinstance(r.get("events"), list) else r if isinstance(r, list) else []
    d = r if isinstance(r, dict) else {}
    return {"events": [a for a in (parse_alert(x) for x in lst) if a], "cursor": d.get("cursor"), "more": d.get("more") is True, "gap": d.get("gap") is True, "raw": r}


def alerts_pending(swap, sub_id, token):
    """The standing list: everything waiting on your side, with time left. Call it at the start of every session. Returns {"pending", "raw"}."""
    r = swap.request("GET", f"/swap-alerts/{sub_id}/pending", None, None, _bearer(token))
    lst = r.get("pending") if isinstance(r, dict) and isinstance(r.get("pending"), list) else r.get("events") if isinstance(r, dict) and isinstance(r.get("events"), list) else r if isinstance(r, list) else []
    return {"pending": [parse_alert(x) or x for x in lst], "raw": r}


def verify_alert_signature(secret, raw_body, headers, tolerance=300, now=None):
    """Check a webhook delivery and return the typed alert. Uses the raw body bytes and the POASwap-Signature header (t=<unix>,sha256=<hex>); rejects a timestamp over 300 s off. Raises SignatureError."""
    return parse_alert(parse_swap_event(secret, raw_body, headers, tolerance, now))


def alert_events(swap, sub_id, token, since=0, stop=None, replay=True, include_heartbeats=False, on_cursor=None, **sse):
    """for ev in alert_events(swap, id, token): ...  Replays from `since` (pages until more is false), then follows the SSE stream with Last-Event-ID resume
    and backoff. Typed events, deduped on id (bounded memory). A replay with gap True yields {"type": "gap", "resync": True} once: read /status/{offer} to resync.
    After a reconnect it replays from the last cursor first. Options: stop (threading.Event), replay, include_heartbeats, on_cursor(seq), max_reconnects, base_backoff, max_backoff."""
    hdr = _bearer(token)
    seen, order, st = set(), [], {"cursor": since or 0}

    def fresh(e):
        if e["id"] in seen:
            return False
        seen.add(e["id"])
        order.append(e["id"])
        if len(order) > 2000:
            seen.discard(order.pop(0))
        return True

    def bump(e):
        if e["seq"] is not None and e["seq"] > (st["cursor"] or 0):
            st["cursor"] = e["seq"]
            if on_cursor:
                try:
                    on_cursor(st["cursor"])
                except Exception:
                    pass

    def drain():
        for _ in range(50):
            r = alerts_replay(swap, sub_id, token, st["cursor"])
            if r["gap"]:
                yield {"type": "gap", "resync": True, "id": f"gap:{r['cursor'] or st['cursor']}", "raw": r["raw"]}
            for e in r["events"]:
                bump(e)
                if fresh(e):
                    yield e
            if r["cursor"] is not None and _isnum(r["cursor"]) and r["cursor"] > (st["cursor"] or 0):
                st["cursor"] = r["cursor"]
            if not r["more"]:
                return

    if replay:
        yield from drain()
    again = False
    while True:
        if stop is not None and stop.is_set():
            return
        if again and replay:
            yield from drain()
        again = True
        ended = False
        try:
            q = {"since": st["cursor"]} if st["cursor"] else {}
            for m in _stream.sse_stream(swap, f"/swap-alerts/{sub_id}/stream", q, stop=stop, last_event_id=str(st["cursor"]) if st["cursor"] else None,
                                        headers=hdr, resume=True, include_heartbeats=include_heartbeats, stop_on_end=True, **sse):
                if m["event"] == "hb":
                    yield {"type": "heartbeat", "id": "hb", "heartbeat": True}
                    continue
                if m["event"] == "end":
                    ended = True
                    break
                a = parse_alert(m["data"])
                if not a:
                    continue
                bump(a)
                if fresh(a):
                    yield a
        except E.PoascanError as e:
            k = E.classify_error(e)
            if k["kind"] in ("reauth", "hard", "latched"):
                raise
            swap._sleep(max(1, k["retry_after_s"] or 2))
            continue
        if ended or (stop is not None and stop.is_set()):
            return
        swap._sleep(1)


def alerts_get(swap, sub_id, token):
    """GET /swap-alerts/{id}. token is the subscription secret and travels in the Authorization header, never the URL."""
    return swap.request("GET", f"/swap-alerts/{sub_id}", None, None, _bearer(token))


def alerts_test(swap, sub_id, token):
    """POST /swap-alerts/{id}/test: ask POASwap to send a test event to the subscription."""
    return swap.request("POST", f"/swap-alerts/{sub_id}/test", None, {}, _bearer(token), max_retries=0)


def alerts_remove(swap, sub_id, token):
    """DELETE /swap-alerts/{id}."""
    return swap.request("DELETE", f"/swap-alerts/{sub_id}", None, None, _bearer(token), max_retries=0)


def on_event(swap, sub_id, token, handler, **opts):
    """Run handler(event) for each alert until stop is set, the signal/stop aborts, or the handler returns False.
    An abort stops cleanly (no exception), as documented. A throwing handler never stops the follow."""
    try:
        for ev in alert_events(swap, sub_id, token, **opts):
            try:
                if handler(ev) is False:
                    return
            except Exception:
                pass
    except (E.FlowStopped, _stream.Stopped, KeyboardInterrupt):
        return
    except Exception as e:
        if getattr(e, "name", None) == "AbortError" or type(e).__name__ == "AbortError":
            return
        # urllib abort / timeout-on-stop
        if opts.get("stop") is not None and getattr(opts.get("stop"), "is_set", lambda: False)():
            return
        raise
