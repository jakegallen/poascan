"""Read-only event streams (Server-Sent Events) and the fill watcher for POASwap. Stdlib only. Nothing here writes.

It keeps the client's safety defaults: requests stay on the pinned host, redirects are refused, every message is size capped,
a long Retry-After fails fast, and server text loses its links before it reaches an exception."""
import json
import random as _random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from . import errors as E
from .plan import fill_confirmed, stuck_clock

DEFAULT_MAX_MESSAGE_BYTES = 1024 * 1024
# The public POASwap streams. Last-Event-ID is sent only on book (/stream) and agent (/agent/stream).
STREAMS = {"book": "/stream", "fills": "/fills/stream", "track": "/track/stream", "agent": "/agent/stream"}
RESUME_STREAMS = {"/stream", "/agent/stream", "/book/deltas/stream"}
# The payout.state values POASwap reports on a /book ask and after a fill. Anything else a future server sends reads as "unknown".
BookPayoutState = Literal["verified", "unverified", "unknown"]
PAYOUT_STATES = ("verified", "unverified", "unknown")


def payout_state_of(payout) -> BookPayoutState:
    """payout.state as one of PAYOUT_STATES. A missing payout, a missing state or a value this version does not know is "unknown", never "verified"."""
    s = payout.get("state") if isinstance(payout, dict) else None
    return s if s in PAYOUT_STATES else "unknown"


_FAILED = {"cancelled", "canceled", "delisted", "failed", "rejected", "refunded"}
_NO_QUERY = {"token", "secret", "key", "api_key", "apikey", "password", "private_key", "privkey", "mnemonic", "seed", "authorization", "page"}


class Stopped(Exception):
    """The caller's stop event was set."""


def parse_sse(fp, max_message_bytes=DEFAULT_MAX_MESSAGE_BYTES):
    """Yield (event, id, data, retry) from a file-like text/event-stream. Raises ResponseTooLarge past max_message_bytes for one message."""
    event, ident, data, retry, pending = "", None, [], None, 0
    while True:
        raw = fp.readline(max_message_bytes + 1)
        if not raw:
            return
        if len(raw) > max_message_bytes:
            raise E.ResponseTooLarge(f"one stream message is larger than max_message_bytes ({max_message_bytes})")
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line == "":
            if data or event:
                yield (event or "message", ident, "\n".join(data), retry)
            event, data, retry, pending = "", [], None, 0
            continue
        pending += len(raw)
        if pending > max_message_bytes:
            raise E.ResponseTooLarge(f"one stream message is larger than max_message_bytes ({max_message_bytes})")
        if line.startswith(":"):
            c = line[1:].strip()
            if c.lower().startswith("hb") or c.lower().startswith("heartbeat"):
                yield ("hb", ident, c, retry)
            continue
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
        elif name == "id":
            if "\0" not in value:
                ident = value
        elif name == "retry" and value.isdigit():
            retry = int(value)


def _json(s):
    try:
        return json.loads(s)
    except ValueError:
        return s


def sse_stream(client, path, query=None, stop=None, last_event_id=None, base_backoff=1.0, max_backoff=30.0, max_reconnects=None,
               idle_timeout=60.0, max_message_bytes=DEFAULT_MAX_MESSAGE_BYTES, include_heartbeats=False, stop_on_end=True,
               stop_when=None, rand=_random.random, on_reconnect=None, headers=None, resume=None):
    """Generator of {"event", "id", "data"} dicts (data parsed as JSON when it is).

    Reconnects on its own with exponential backoff and jitter, never longer than max_backoff seconds, and sends Last-Event-ID
    on a reconnect for /stream and /agent/stream only. Ends when the stop threading.Event is set (checked at least every 5 seconds),
    when you close() the generator, or after an "end" event. max_reconnects: failed connects in a row before it raises (None: keep trying).
    idle_timeout: reconnect when nothing, not even a heartbeat, arrives for this many seconds."""
    q = {k: v for k, v in (query or {}).items() if v is not None}
    bad = sorted(k for k in q if str(k).lower() in _NO_QUERY)
    if bad:
        raise ValueError(f"{', '.join(bad)} never goes in a URL")
    url = client.base_url + path + ("?" + urllib.parse.urlencode(q) if q else "")
    client._pin(url)
    do_resume = RESUME_STREAMS.__contains__(path) if resume is None else bool(resume)
    last_id, server_retry, fails = (last_event_id if do_resume else None), None, 0

    def check():
        if stop is not None and stop.is_set():
            raise Stopped()

    try:
        while True:
            check()
            reason, wait = "closed by the server", None
            hd = {"User-Agent": client.user_agent, "Accept": "text/event-stream"}
            if headers:
                hd.update({k: v for k, v in headers.items() if v is not None})
            if do_resume and last_id not in (None, ""):
                hd["Last-Event-ID"] = last_id
            req = urllib.request.Request(url, method="GET", headers=hd)
            resp, sock_timeout = None, min(5.0, idle_timeout)
            try:
                resp = client._opener.open(req, timeout=sock_timeout if client.timeout is None else min(client.timeout, 30))
            except urllib.error.HTTPError as e:
                if 300 <= e.code < 400:
                    raise E.RedirectRefused("the server answered with a redirect; redirects are refused", e.code) from None
                try:
                    d = json.loads(e.read(2000))
                except Exception:
                    d = {}
                if not isinstance(d, dict):
                    d = {}
                ra = _retry_after(e.headers.get("Retry-After"), d.get("retry_after_s"))
                if e.code in (429, 503) or e.code >= 500:
                    if ra is not None and ra > client.max_wait:
                        raise E.RetryAfterTooLong(f"the server asked to wait {ra:g}s, more than max_wait ({client.max_wait}s)", e.code, d.get("code"), ra, d) from None
                    reason, wait = f"HTTP {e.code}", ra
                else:
                    msg = d.get("error") if isinstance(d.get("error"), str) and d.get("error") else f"HTTP {e.code}"
                    raise E.BY_STATUS.get(e.code, E.PoascanError)(msg, e.code, d.get("code"), ra, d) from None
            except E.PoascanError:
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                if isinstance(getattr(e, "reason", None), E.PoascanError):
                    raise e.reason from None
                reason = "network error"
            if resp is not None:
                try:
                    ctype = resp.headers.get("Content-Type", "")
                    if "text/event-stream" not in ctype.lower():
                        raise E.PoascanError(f"expected an event stream, got {E.clean_text(ctype, 60) or 'no content type'}", getattr(resp, "status", None))
                    got, ended, idle_since = False, False, time.monotonic()
                    try:
                        _tune(resp, sock_timeout)
                        it = parse_sse(_Patient(resp, idle_timeout, check), max_message_bytes)
                        for ev, ident, data, retry in it:
                            idle_since = time.monotonic()
                            if do_resume and ident is not None:
                                last_id = ident
                            if retry is not None:
                                server_retry = retry / 1000.0
                            if not got:
                                got, fails = True, 0
                            if ev == "hb" and not include_heartbeats:
                                continue
                            out = {"event": ev, "id": ident, "data": _json(data)}
                            yield out
                            check()
                            if (stop_on_end and ev == "end") or (stop_when is not None and stop_when(out)):
                                ended = True
                                break
                    except _Idle:
                        reason = "idle"
                    except (OSError, ValueError) as e:   # connection reset, timeout, a bad read
                        if isinstance(e, E.PoascanError):
                            raise
                        reason = "network error"
                    if ended:
                        return
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
            fails += 1
            if max_reconnects is not None and fails > max_reconnects:
                raise E.PoascanError(f"stream lost ({reason}) and max_reconnects ({max_reconnects}) was reached")
            base = min(max_backoff, server_retry) if server_retry is not None else base_backoff
            cap = min(max_backoff, base * 2 ** (fails - 1))
            delay = cap / 2 + rand() * cap / 2   # half fixed, half jitter
            if wait is not None:
                delay = max(delay, wait)
            if on_reconnect:
                on_reconnect({"attempt": fails, "delay": delay, "reason": reason})
            check()
            client._sleep(delay)
    except Stopped:
        return


class _Idle(Exception):
    pass


def _tune(resp, seconds):
    """Make socket reads wake up every few seconds so a stop event and the idle limit are noticed."""
    try:
        resp.fp.raw._sock.settimeout(seconds)   # http.client keeps the socket here
    except Exception:
        pass


class _Patient:
    """readline that turns short socket timeouts into a stop check, and a long silence into _Idle."""

    def __init__(self, fp, idle_timeout, check):
        self.fp, self.idle, self.check, self.since = fp, idle_timeout, check, time.monotonic()

    def readline(self, n):
        while True:
            self.check()
            try:
                line = self.fp.readline(n)
                self.since = time.monotonic()
                return line
            except (socket.timeout, TimeoutError):
                if time.monotonic() - self.since >= self.idle:
                    raise _Idle() from None


def _retry_after(header, body_value):
    for v in (header, body_value):
        try:
            if v is not None and v != "":
                return max(0.0, float(v))
        except (TypeError, ValueError):
            pass
    return None


def _payout_of(r):
    if not isinstance(r, dict):
        return None
    w = r.get("watch") if isinstance(r.get("watch"), dict) else {}
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    cands = [r.get("payout"), w.get("payout"), data.get("payout"),
             (r.get("take") or {}).get("payout") if isinstance(r.get("take"), dict) else None,
             (r.get("payment") or {}).get("payout") if isinstance(r.get("payment"), dict) else None]
    return next((c for c in cands if isinstance(c, dict)), None)


def judge_fill(reply):
    """Classify one /watch or /status reply. Done only when the offer is filled and payout.state is exactly "verified".
    Unknown, missing or any other payout state is not done. An offer that ran out unfilled is its own outcome, "expired" (it can still fill late, so watch_fill waits a short grace window).
    Returns {"outcome": "verified"|"failed"|"expired"|"waiting", "done", "payout_state", "filled", "stage"}."""
    r = reply if isinstance(reply, dict) else {}
    w = r["watch"] if isinstance(r.get("watch"), dict) else r
    stage, status = str(w.get("stage") or w.get("state") or "").lower(), str(w.get("status") or "").lower()
    payout = _payout_of(r)
    ps = payout.get("state") if isinstance(payout, dict) and isinstance(payout.get("state"), str) else None
    claimed = w.get("filled") is True or stage in ("filled", "fill_pending") or status in ("released", "filled")
    confirmed = fill_confirmed(r) or fill_confirmed(w) or (claimed and ps == "verified")
    filled = claimed or confirmed
    out_stage = "fill_pending" if claimed and not confirmed else (stage or status)
    out = {"payout_state": ps, "filled": filled, "stage": out_stage}
    if not claimed and not confirmed and (stage.startswith("expired") or status.startswith("expired")):
        return {"outcome": "expired", "done": False, **out}
    if not claimed and not confirmed and (stage in _FAILED or status in _FAILED):
        return {"outcome": "failed", "done": False, **out}
    if filled and ps == "verified":
        return {"outcome": "verified", "done": True, **{**out, "stage": out_stage or "filled"}}
    return {"outcome": "waiting", "done": False, **out}


def _iso_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FillTimeout(E.PoascanError):
    """watch_fill ran out of time with throw_on_timeout=True. .result says what was last seen."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


@dataclass
class FillResult:
    """done is True only for outcome "verified" (filled and payout.state "verified")."""
    done: bool
    outcome: str            # "verified", "failed", "expired" or "timeout"
    reason: str
    id: str
    stage: Optional[str] = None
    filled: bool = False
    payout_state: Optional[str] = None
    reply: Any = field(default=None, repr=False)
    elapsed_s: float = 0.0


def watch_fill(client, offer_id, timeout=600.0, use_stream=True, min_interval=3.0, wait=20, max_backoff=60.0, throw_on_timeout=False,
               stop=None, now=time.monotonic, rand=_random.random, expiry_grace=120.0, on_stage=None, alerts=None,
               stuck_after=20 * 60.0, on_stuck=None, on_awaiting_attestation=None):
    """Follow one offer (64-hex id) until it is verified, failed or the timeout passes. Read only: GET /track/stream and GET /watch/{id}.

    Done only when the offer is filled and payout.state is "verified". A filled offer whose payout is "unknown" keeps waiting until the
    timeout, then the result says done False (or FillTimeout is raised with throw_on_timeout=True).
    An expired, unfilled offer is the outcome "expired" after expiry_grace seconds (120); a fill inside that window still counts. "failed" is
    cancelled, delisted, rejected or refunded. on_stage(event) gets a dict with stage, filled, payout_state, outcome, source, at and elapsed_s on
    each change; an exception in it never breaks the watch.
    alerts={"id", "token"} (0.6.0): wake from your swap alert subscription (each alert for this offer, and network events) instead of /track/stream.
    Polling sends at most one request every min_interval seconds (3 at least 1), longer after errors; wait is the long-poll window (at most 25)."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(offer_id)):
        raise ValueError("offer_id must be a 64-hex offer id")
    min_s = max(1.0, float(min_interval or 3.0))
    t0 = now()
    deadline = t0 + timeout
    st = {"last": None, "since": None, "start": -1e18, "errs": 0, "expired_at": None, "note": None}
    def _fwd(cb):
        return (lambda ev: cb(dict(ev, offer=offer_id))) if cb else None
    watch = stuck_clock(stuck_after=stuck_after, on_stuck=_fwd(on_stuck), on_awaiting_attestation=_fwd(on_awaiting_attestation), now=now)

    def left():
        return deadline - now()

    def check():
        if stop is not None and stop.is_set():
            raise Stopped()

    def nap(s):
        check()
        if s > 0:
            client._sleep(s)
        check()

    def result(outcome, reason):
        j = judge_fill(st["last"]) if st["last"] is not None else {}
        return FillResult(outcome == "verified", outcome, reason, offer_id, j.get("stage") or None, bool(j.get("filled")), j.get("payout_state"), st["last"], now() - t0)

    def note(j, source):
        if j:
            watch(j.get("stage"), {"offer": offer_id})
        if on_stage and j:
            k = (j.get("stage"), j.get("payout_state"), j.get("outcome"), j.get("filled"))
            if k != st["note"]:
                st["note"] = k
                try:
                    on_stage({"stage": j.get("stage") or None, "filled": bool(j.get("filled")), "payout_state": j.get("payout_state"), "outcome": j.get("outcome"),
                              "source": source, "at": _iso_now(), "elapsed_s": now() - t0})
                except Exception:
                    pass
        return j

    def timed_out():
        if st["expired_at"] is not None:
            return result("expired", "the offer expired unfilled")
        j = judge_fill(st["last"]) if st["last"] is not None else {"filled": False, "payout_state": None}
        r = result("timeout", "not done: " + (f"filled, but payout.state is {j.get('payout_state') or 'not reported'}, not verified" if j.get("filled") else "not filled yet")
                   + f" when the {timeout:g} s timeout passed")
        if throw_on_timeout:
            raise FillTimeout(r.reason, r)
        return r

    def settle(j):
        if j["outcome"] == "verified":
            return result("verified", "filled and payout.state is verified")
        if j["outcome"] == "failed":
            return result("failed", f"the offer ended as {j['stage']}")
        if j["outcome"] == "expired":
            if st["expired_at"] is None:
                st["expired_at"] = now()
            if now() - st["expired_at"] >= expiry_grace:
                return result("expired", f"the offer expired unfilled and stayed so for {expiry_grace:g} s")
        return None

    def read(long_poll):
        gap = st["start"] + min_s - now()
        if gap > 0:
            nap(min(gap, max(0.0, left())))
        if left() <= 0:
            return None
        st["start"] = now()
        w = max(0, min(25, int(wait), int(left()))) if long_poll and st["since"] else 0
        try:
            r = client.watch_by_offer_id(offer_id, **({"since": st["since"], "wait": w} if w else {}))
            st["errs"], st["last"] = 0, r
            k = ((r or {}).get("watch") or {}).get("state_key") or ((r or {}).get("next") or {}).get("since")
            if k:
                st["since"] = k
            return note(judge_fill(r), "watch")
        except E.NotFound:
            st["errs"] += 1   # not ingested yet
            return {"outcome": "waiting", "done": False}
        except E.RetryAfterTooLong as e:
            st["errs"] += 1
            if e.retry_after is not None:
                st["start"] = now() + e.retry_after - min_s
            return {"outcome": "waiting", "done": False}
        except E.PoascanError as e:
            if e.status and e.status != 429 and e.status < 500:
                raise
            st["errs"] += 1
            return {"outcome": "waiting", "done": False}

    def read_status():
        gap = st["start"] + min_s - now()
        if gap > 0:
            nap(min(gap, max(0.0, left())))
        if left() <= 0:
            return None
        st["start"] = now()
        try:
            r = client.status_by_offer_id(offer_id)
            if r is not None:
                st["last"] = r
            return note(judge_fill(r), "status")
        except E.PoascanError:
            return judge_fill(st["last"]) if st["last"] is not None else {"outcome": "waiting", "done": False}

    def maybe_status(j):
        if j and j.get("filled") and not j.get("payout_state"):
            return read_status()
        return j

    def backoff():
        if st["errs"]:
            d = min(max_backoff, min_s * 2 ** min(st["errs"], 10))
            nap(min(d / 2 + rand() * d / 2, max(0.0, left())))

    try:
        j = maybe_status(read(False))
        s = j and settle(j)
        if s:
            return s
        if use_stream:
            last_read = now()
            try:
                if alerts and alerts.get("id") and alerts.get("token"):
                    from .alerts import alert_events

                    def _src():
                        for a in alert_events(client, alerts["id"], alerts["token"], since=alerts.get("since") or 0, stop=stop, include_heartbeats=True, max_reconnects=3):
                            if a.get("heartbeat"):
                                yield {"event": "hb", "data": None}
                            elif a.get("offer_id") == offer_id or a.get("network"):
                                yield {"event": "stage", "data": None}
                    source = _src()
                else:
                    source = sse_stream(client, STREAMS["track"], {"offer": offer_id}, stop=stop, include_heartbeats=True, max_reconnects=3,
                                        stop_when=lambda e: isinstance(e["data"], dict) and e["data"].get("terminal") is True)
                for ev in source:
                    if left() <= 0:
                        return timed_out()
                    data = ev["data"] if isinstance(ev.get("data"), dict) else None
                    if data and ev["event"] in ("stage", "end"):
                        st["last"] = data
                        s = settle(note(judge_fill(data), "stream"))
                        if s:
                            return s
                    if ev["event"] == "hb" and now() - last_read < 15:
                        continue
                    if ev["event"] in ("hb", "stage", "end"):
                        last_read = now()
                        j = maybe_status(read(False))
                        if j:
                            s = settle(j)
                            if s:
                                return s
                        if ev["event"] == "end" or (data and data.get("terminal") is True):
                            break
            except E.PoascanError:
                if left() <= 0:
                    return timed_out()   # else the stream is not available: poll instead
        while True:
            if left() <= 0:
                return timed_out()
            backoff()
            if left() <= 0:
                return timed_out()
            j = maybe_status(read(True))
            if j is None:
                return timed_out()
            s = settle(j)
            if s:
                return s
    except Stopped:
        raise
