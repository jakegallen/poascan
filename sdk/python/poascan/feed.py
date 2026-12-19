"""0.7.4 POAScan swap event feed client. ON by default inside swap_daemon (opt out with feed=False).
Polls GET https://poascan.io/api/v1/swaps/events (POAScan's own index: no minepoa load) and calls on_event for each event.
A speed hint only: the daemon uses it to wake its watchers early; every sign and pay still re-reads minepoa and verifies."""
import json
import threading
import urllib.parse
import urllib.request

FEED_TYPES = ("offer", "intent", "payment_landed", "fill", "release", "cancel", "expire")
FEED_POLL_S = 3.0
FEED_MIN_POLL_S = 2.0
FEED_DEFAULT_BASE = "https://poascan.io"


def _http_get(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "poascan-sdk-feed", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(5_000_000) or b"{}")


def parse_swap_events_sse(text):
    """Parse an SSE body (the emit-and-close /api/v1/swaps/events/stream reply) into [{"id", "event", "data"}]."""
    out = []
    for block in str(text or "").replace("\r\n", "\n").split("\n\n"):
        eid, event, data = None, "message", []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            k, _, v = line.partition(":")
            v = v[1:] if v.startswith(" ") else v
            if k == "id":
                eid = v
            elif k == "event":
                event = v
            elif k == "data":
                data.append(v)
        if not data:
            continue
        d = "\n".join(data)
        try:
            d = json.loads(d)
        except ValueError:
            pass
        out.append({"id": eid, "event": event, "data": d})
    return out


class EventFeed:
    def __init__(self, base_url=FEED_DEFAULT_BASE, fetch=None, offers=None, agent=None, since=None, on_event=None, on_error=None,
                 poll_s=FEED_POLL_S, feed=None, enabled=None, timeout_s=10.0, background=True):
        self.base_url = str(base_url or FEED_DEFAULT_BASE).rstrip("/")
        self.fetch = fetch or _http_get
        self.offers, self.agent = offers, agent
        self.cursor, self.on_event, self.on_error = since, on_event, on_error
        self.interval = max(FEED_MIN_POLL_S, float(poll_s or FEED_POLL_S))
        self.timeout_s = timeout_s
        self.reason = "opted_out" if (feed is False or enabled is False) else None
        self.polls = self.errors = self.delivered = 0
        self._stop, self._wake = threading.Event(), threading.Event()
        self.done = None
        self._thread = None
        if self.reason:
            self.done = {"stopped": True, "reason": self.reason}
        elif background:
            self._thread = threading.Thread(target=self._run, name="poascan-feed", daemon=True)
            self._thread.start()
        else:
            self._run()

    @property
    def active(self):
        return self.reason is None and not self._stop.is_set()

    def _ids(self):
        ids = self.offers() if callable(self.offers) else self.offers
        return ids

    def url(self):
        q = []
        if self.cursor:
            q.append(("since", self.cursor))
        ids = self._ids()
        if isinstance(ids, (list, tuple)) and ids:
            q.append(("offer", ",".join(list(ids)[:50])))
        if self.agent:
            q.append(("agent", self.agent))
        return f"{self.base_url}/api/v1/swaps/events" + ("?" + urllib.parse.urlencode(q) if q else "")

    def poll_once(self):
        self.polls += 1
        ids = self._ids()
        if isinstance(ids, (list, tuple)) and not ids and not self.agent:
            return {"skipped": "nothing_to_follow"}
        try:
            body = self.fetch(self.url(), self.timeout_s)
            for e in (body or {}).get("events") or []:
                if not isinstance(e, dict) or e.get("type") not in FEED_TYPES:
                    continue
                self.delivered += 1
                try:
                    self.on_event and self.on_event(e)
                except Exception:
                    pass
            if (body or {}).get("next"):
                self.cursor = body["next"]
            self.errors = 0
            return {"ok": True, "more": bool((body or {}).get("more"))}
        except Exception as err:
            self.errors += 1
            try:
                self.on_error and self.on_error(err)
            except Exception:
                pass
            return {"ok": False}

    def _run(self):
        while not self._stop.is_set():
            r = self.poll_once()
            if self._stop.is_set():
                break
            if r.get("more"):
                continue
            d = min(60.0, self.interval * 2 ** min(self.errors, 5)) if self.errors else self.interval
            self._wake.wait(d)
            self._wake.clear()
        self.done = {"stopped": True, "reason": "stopped", "polls": self.polls, "delivered": self.delivered, "cursor": self.cursor}

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(15)
        return self.done

    def status(self):
        return {"active": self.active, "reason": self.reason, "polls": self.polls, "errors": self.errors, "delivered": self.delivered, "cursor": self.cursor}


def event_feed(**options):
    return EventFeed(**options)
