"""HTTP/TCP uptime checks with 24 h / 7 d history.

History is stored as 5-minute buckets [up, total, latency_ms_sum] per check,
pruned to 8 days and saved to DATA_DIR/uptime.json every few minutes. Losing
the file only loses history; it is rebuilt from scratch.
"""
import asyncio
import json
import os
import time
from urllib.parse import urlparse

import aiohttp

from collectors import link

BUCKET = 300
KEEP = 8 * 86400


class Uptime:
    def __init__(self, cfg, hub, http, data_dir):
        self.cfg, self.hub, self.http = cfg, hub, http
        self.path = os.path.join(data_dir, "uptime.json")
        self.checks = []
        for group, items in cfg.get("uptime", {}).items():
            for it in items:
                self.checks.append({"group": group, **it, "id": f"{group}/{it['name']}"})
        self.buckets = {}   # id -> {bucket_ts(str): [up, total, lat_sum]}
        self.state = {}     # id -> {"up": bool, "ms": int, "since": ts, "code": ...}
        self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                saved = json.load(f)
            self.buckets = saved.get("buckets", {})
            self.state = saved.get("state", {})
        except (OSError, ValueError):
            pass

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"buckets": self.buckets, "state": self.state}, f, separators=(",", ":"))
        os.replace(tmp, self.path)

    async def probe(self, c):
        url, t0 = c["url"], time.monotonic()
        try:
            if url.startswith("tcp://"):
                u = urlparse(url)
                _, w = await asyncio.wait_for(asyncio.open_connection(u.hostname, u.port), 6)
                w.close()
                code = "tcp"
            else:
                async with self.http.get(url, allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=8)) as r:
                    code = r.status
                    if code >= 500:
                        return False, None, code
            return True, int((time.monotonic() - t0) * 1000), code
        except Exception as e:
            return False, None, type(e).__name__

    async def tick(self):
        sem = asyncio.Semaphore(8)

        async def one(c):
            async with sem:
                return c, await self.probe(c)

        now = time.time()
        b = str(int(now // BUCKET * BUCKET))
        for c, (up, ms, code) in await asyncio.gather(*(one(c) for c in self.checks)):
            # Retry a failure once so a single dropped packet isn't an outage.
            if not up:
                await asyncio.sleep(2)
                up, ms, code = await self.probe(c)
            cb = self.buckets.setdefault(c["id"], {})
            slot = cb.setdefault(b, [0, 0, 0])
            slot[0] += int(up)
            slot[1] += 1
            slot[2] += ms or 0
            prev = self.state.get(c["id"])
            since = prev["since"] if prev and prev["up"] == up else int(now)
            self.state[c["id"]] = {"up": up, "ms": ms, "since": since, "code": code}
        cutoff = now - KEEP
        for cb in self.buckets.values():
            for k in [k for k in cb if int(k) < cutoff]:
                del cb[k]
        self.hub.publish("uptime", self.summary(now))

    def bars(self, cb, now, span, n):
        width = span // n
        start = (now // BUCKET * BUCKET) - span + BUCKET
        out = [[0, 0, 0] for _ in range(n)]
        for k, (u, t, lat) in cb.items():
            i = int((int(k) - start) // width)
            if 0 <= i < n:
                o = out[i]
                o[0] += u
                o[1] += t
                o[2] += lat
        return [None if t == 0 else round(u / t, 3) for u, t, _ in out]

    def pct(self, cb, now, span):
        u = t = 0
        for k, (bu, bt, _) in cb.items():
            if int(k) >= now - span:
                u += bu
                t += bt
        return None if t == 0 else round(100 * u / t, 2)

    def href(self, c):
        """Where a row links to: its href, else the checked app's root; Tailscale host."""
        url = c.get("href")
        if not url and c["url"].startswith("http"):
            u = urlparse(c["url"])
            url = f"{u.scheme}://{u.netloc}/"
        return link(self.cfg, url)

    def summary(self, now):
        rows = []
        for c in self.checks:
            cb = self.buckets.get(c["id"], {})
            st = self.state.get(c["id"], {})
            rows.append({
                "id": c["id"], "name": c["name"], "group": c["group"],
                "public": c.get("public") is True,   # shown to guests (see guest.py)
                "href": self.href(c),
                "up": st.get("up"), "ms": st.get("ms"), "since": st.get("since"), "code": st.get("code"),
                "d1": self.bars(cb, now, 86400, 48), "d7": self.bars(cb, now, 7 * 86400, 42),
                "p1": self.pct(cb, now, 86400), "p7": self.pct(cb, now, 7 * 86400),
            })
        up = sum(1 for r in rows if r["up"])
        return {"rows": rows, "up": up, "total": len(rows)}

    async def run(self):
        last_save = time.time()
        while True:
            try:
                await self.tick()
                if time.time() - last_save > 240:
                    await asyncio.to_thread(self.save)
                    last_save = time.time()
            except Exception as e:  # never let the checker die
                self.hub.publish("uptime", error=str(e)[:160])
            await asyncio.sleep(60 - time.time() % 60 + 1)
