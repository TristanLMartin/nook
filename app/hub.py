"""The hub: runs collectors on their schedules, keeps the latest value of each
key plus short histories, and fans updates out to SSE subscribers.

Adding a tile = one @collector function (here or in collectors.py) + one card
renderer in static/app.js keyed by the same name.
"""
import asyncio
import json
import logging
import time
from collections import deque

from guest import GENERIC_ERROR, HIDE

log = logging.getLogger("nook")


class Hub:
    def __init__(self, guest_view=None):
        self.cache = {}        # key -> (body, message, guest message or None) as clients get them
        self.last_ok = {}      # key -> last good data (kept while a source is down)
        self.subs = set()      # asyncio.Queue per connected browser
        self.hist = {}         # series -> deque of numbers
        self.ok = {}           # key -> (ok?, since) for alert rules
        # (key, data) -> what a guest gets, or guest.HIDE; None = guests get the full payload
        self.guest_view = guest_view

    # -- history ---------------------------------------------------------
    def push(self, series, value, maxlen=120):
        d = self.hist.get(series)
        if d is None:
            d = self.hist[series] = deque(maxlen=maxlen)
            self.hist[series + "@t"] = deque(maxlen=maxlen)
        d.append(None if value is None else round(float(value), 2))
        self.hist[series + "@t"].append(int(time.time()))
        return list(d)

    def times(self, series):
        """Unix times of a series' points (same length as its values), for hover tooltips."""
        return list(self.hist.get(series + "@t", ()))

    def series(self, name):
        return list(self.hist.get(name, ()))

    # -- publishing -------------------------------------------------------
    def publish(self, key, data=None, error=None):
        ok = error is None
        if self.ok.get(key, (None,))[0] != ok:
            self.ok[key] = (ok, time.time())
        if error is None:
            self.last_ok[key] = data
            payload = {"k": key, "ok": True, "d": data, "t": int(time.time())}
        else:
            payload = {"k": key, "ok": False, "d": self.last_ok.get(key), "err": error,
                       "t": int(time.time())}
        # Skip identical updates (ignoring the timestamp).
        body = json.dumps({k: v for k, v in payload.items() if k != "t"},
                          separators=(",", ":"), default=str)
        old = self.cache.get(key)
        if old is not None and old[0] == body:
            return
        msg = json.dumps(payload, separators=(",", ":"), default=str)
        gmsg = msg if self.guest_view is None else self._guest_msg(key, payload)
        self.cache[key] = (body, msg, gmsg)
        for q in list(self.subs):
            m = gmsg if getattr(q, "guest", False) else msg
            if m is None:
                continue
            try:
                q.put_nowait(m)
            except asyncio.QueueFull:  # a stuck client; drop it, it reconnects
                self.subs.discard(q)

    def _guest_msg(self, key, payload):
        d = self.guest_view(key, payload.get("d"))
        if d is HIDE:
            return None
        g = {**payload, "d": d}
        if "err" in g:
            g["err"] = GENERIC_ERROR
        return json.dumps(g, separators=(",", ":"), default=str)

    def snapshot(self, guest=False):
        return "[" + ",".join(m for _, full, g in self.cache.values() if (m := g if guest else full) is not None) + "]"

    @property
    def watching(self):
        return bool(self.subs)


class Collector:
    def __init__(self, key, fn, every, idle_every=None, timeout=10, grace=2):
        self.key, self.fn, self.every = key, fn, every
        self.idle_every = idle_every or max(every, 30)
        self.timeout, self.grace = timeout, grace
        self.wake = None   # asyncio.Event, created in run(); kick() cuts the current sleep short

    def kick(self):
        if self.wake:
            self.wake.set()

    async def run(self, hub, ctx):
        self.wake = asyncio.Event()
        fails = 0
        await asyncio.sleep(0.05)
        while True:
            started = time.monotonic()
            try:
                data = await asyncio.wait_for(self.fn(ctx), self.timeout)
                fails = 0
                if data is not None:
                    hub.publish(self.key, data)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # a dead source must never take the page down
                fails += 1
                msg = short_error(e)
                if fails >= self.grace:
                    hub.publish(self.key, error=msg)
                if fails == self.grace:
                    log.warning("%s down: %s", self.key, msg)
            every = self.every if hub.watching else self.idle_every
            if fails >= self.grace:  # back off gently on a dead source
                every = max(every, min(60, self.every * fails))
            try:
                await asyncio.wait_for(self.wake.wait(), max(0.2, every - (time.monotonic() - started)))
            except asyncio.TimeoutError:
                pass
            self.wake.clear()


def short_error(e):
    name = type(e).__name__
    text = str(e).strip()
    if isinstance(e, asyncio.TimeoutError):
        return "timed out"
    if "Cannot connect" in text or "Connect call failed" in text:
        return "can't connect"
    return (f"{name}: {text}" if text else name)[:160]
