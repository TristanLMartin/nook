"""Alerts: turn hub state into debounced alerts and one-off events, show them on
the page and push them to the phone through Apprise (nook detects, decides,
dedupes and retries; Apprise only delivers).

Delivery config (NOOK_APPRISE_CONFIG, default /config/apprise.txt), one line per
destination, "tags=url":
    critical=ntfys://ntfy.sh/<topic>?priority=high&click=...
    warning=ntfys://ntfy.sh/<topic>?priority=default&click=...
    info=ntfys://ntfy.sh/<topic>?priority=low&click=...
    event=ntfys://ntfy.sh/<topic>?priority=default&click=...
A message's own link replaces click= so tapping it opens the exact thing.
No config file = alerts show on the page only.
"""
import asyncio
import json
import logging
import os
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

log = logging.getLogger("nook")

GRACE = 120           # after start-up, let collectors fill in before judging
REMIND = 12 * 3600    # re-send still-active critical alerts this often
KEEP_HISTORY = 60
ICONS = {"critical": "🔴", "warning": "🟠", "info": "✓", "event": ""}

# What a guest (the public view, see guest.py) is told about an alert: one generic line per kind of
# alert, keyed by the alert id's prefix, never the host, disk, container or device it names. A rule
# whose prefix isn't listed shows as "Something needs attention".
GUEST_TITLES = {
    "svc": "A service is down", "host": "A server is offline", "ts": "A server is offline",
    "hot": "A server is running hot", "cpu": "A server is very busy", "mem": "A server is low on memory",
    "fsfull": "Storage is nearly full", "pool": "Storage is nearly full", "dfull": "Storage is nearly full",
    "smart": "A drive needs attention", "dtemp": "A drive is running hot",
    "ctr": "A service restarted", "bbbridge": "A sync service stopped",
    "import": "A download is stuck", "qbit": "Downloads are paused",
    "backup": "A backup needs attention", "tskey": "A server needs attention",
    "egress": "A server is near its data allowance",
}


def guest_title(alert_id):
    return GUEST_TITLES.get(str(alert_id or "").split(":", 1)[0], "Something needs attention")


class Alerts:
    def __init__(self, cfg, hub, data_dir):
        self.cfg, self.hub = cfg, hub
        self.path = os.path.join(data_dir, "alerts.json")
        self.pending = {}   # id -> first time the condition was seen
        self.active = {}    # id -> alert dict (fired)
        self.history = []   # newest first: {id, title, severity, at, event}
        self.memo = {}      # state for one-off events (seen requests, last IP, boots)
        self.started = time.time()
        self.targets = []   # [(set(tags), url)]
        self._load()
        self._load_targets()

    # -- persistence -------------------------------------------------------
    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.active, self.history = d.get("active", {}), d.get("history", [])
            self.memo = d.get("memo", {})
        except (OSError, ValueError):
            pass

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"active": self.active, "history": self.history[:KEEP_HISTORY], "memo": self.memo}, f)
        os.replace(tmp, self.path)

    def _load_targets(self):
        path = os.environ.get("NOOK_APPRISE_CONFIG", "/config/apprise.txt")
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        tags, url = line.split("=", 1)
                        self.targets.append(({t.strip() for t in tags.split(",")}, url.strip()))
        except OSError:
            log.info("alerts: no Apprise config at %s, page-only", path)
        if self.targets:
            log.info("alerts: Apprise delivery configured (%d destinations)", len(self.targets))

    @property
    def apprise(self):
        return bool(self.targets)

    def quiet_now(self):
        q = (self.cfg.get("alerts") or {}).get("quiet_hours")  # "23:00-06:30"
        if not q:
            return False
        a, b = [int(x[:2]) * 60 + int(x[3:]) for x in q.split("-")]
        t = time.localtime()
        m = t.tm_hour * 60 + t.tm_min
        return a <= m or m < b if a > b else a <= m < b

    def _urls(self, severity, click):
        tagged = [u for tags, u in self.targets if severity in tags]
        if not tagged and severity == "event":
            tagged = [u for tags, u in self.targets if "warning" in tags]
        quiet = severity != "critical" and self.quiet_now()
        out = []
        for url in tagged:
            parts = urlsplit(url)
            q = dict(parse_qsl(parts.query))
            if click:
                q["click"] = click
            if quiet:
                q["priority"] = "low"   # silent on the phone; still in the ntfy list
            out.append(urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), "")))
        return out

    async def send(self, severity, title, body, click=None):
        """Deliver via Apprise; returns True on success. Never raises."""
        urls = self._urls(severity, click)
        if not urls:
            return False
        import apprise
        ap = apprise.Apprise()
        for u in urls:
            ap.add(u)
        ntype = {"critical": apprise.NotifyType.FAILURE, "warning": apprise.NotifyType.WARNING,
                 "info": apprise.NotifyType.SUCCESS}.get(severity, apprise.NotifyType.INFO)
        for attempt in range(3):
            try:
                if await asyncio.to_thread(ap.notify, title=title, body=body, notify_type=ntype):
                    return True
            except Exception as e:
                log.warning("alerts: delivery error %s", e)
            await asyncio.sleep(5 * (attempt + 1))
        log.warning("alerts: delivery failed for %r", title)
        return False

    # -- ongoing conditions ---------------------------------------------------
    def conditions(self):
        """Yield (id, severity, title, detail, for_seconds, link) for every bad thing right now."""
        h, now = self.hub, time.time()
        D = h.last_ok.get

        def down_for(key):
            ok, since = h.ok.get(key, (True, now))
            return 0 if ok else now - since

        # services (uptime checks)
        for r in (D("uptime") or {}).get("rows", []):
            if r.get("up") is False:
                yield (f"svc:{r['id']}", "critical", f"{r['name']} is down",
                       f"{r['group']} · {r.get('code')}", 180, r.get("href"))
        # servers (Glances)
        for host in self.cfg.get("hosts") or []:
            hid = host["id"]
            info, live = D(f"host.{hid}.info") or {}, D(f"host.{hid}.live") or {}
            if down_for(f"host.{hid}.live") > 0:
                yield (f"host:{hid}", "critical", f"{host['name']} isn't answering", "Glances unreachable", 180, info.get("href"))
                continue
            t, crit = info.get("temp"), info.get("temp_crit") or 100
            if t is not None and t >= crit - 10:
                yield (f"hot:{hid}", "warning", f"{host['name']} is running hot", f"{t}°C", 300, info.get("href"))
            for f in (D(f"host.{hid}.fs") or {}).get("disks", []):
                if (f.get("pct") or 0) >= 95:
                    yield (f"fsfull:{hid}:{f['mnt']}", "warning", f"{host['name']} {f['mnt']} is nearly full",
                           f"{f['pct']:.0f}% used", 600, info.get("href"))
            if (live.get("cpu") or 0) >= 90 and "cpu" not in (host.get("quiet_alerts") or []):
                yield (f"cpu:{hid}", "warning", f"{host['name']} CPU is pegged", f"{live['cpu']:.0f}% for a while", 900, info.get("href"))
            if (live.get("mem") or 0) >= 92:
                yield (f"mem:{hid}", "warning", f"{host['name']} is low on memory", f"{live['mem']:.0f}% used", 900, info.get("href"))
        # storage
        st = D("storage") or {}
        pool = (st.get("pool") or {}).get("percent")
        if pool is not None and pool >= 90:
            yield ("pool:full", "warning", "Storage pool is filling up", f"{pool}% used", 600, None)
        for d in st.get("disks", []):
            if d.get("smart_ok") is False:
                yield (f"smart:{d['dev']}", "critical", f"{d['name']} ({d['dev']}) SMART is failing", "check the drive", 0, None)
            if (d.get("temp") or 0) >= 55:
                yield (f"dtemp:{d['dev']}", "warning", f"{d['name']} is hot", f"{d['temp']}°C", 600, None)
            if (d.get("pct") or 0) >= 98:
                yield (f"dfull:{d['dev']}", "warning", f"{d['name']} is nearly full", f"{d['pct']}%", 600, None)
        # containers (a Baby Buddy sync bridge, if configured, gets its own clearer rule below)
        ctr = D("containers") or {}
        ui = ctr.get("ui")
        bridge = ((self.cfg.get("apps") or {}).get("babybuddy") or {}).get("bridge_container")
        for host, v in (ctr.get("hosts") or {}).items():
            for name in v.get("unhealthy", []):
                if name == bridge:
                    continue
                yield (f"ctr:{host}:{name}", "warning", f"{name} is unhealthy", f"container on {host}", 300, ui)
            for name in v.get("restarting", []):
                yield (f"ctr:{host}:{name}", "warning", f"{name} keeps restarting", f"container on {host}", 300, ui)
            for c in v.get("list", []):
                if c["name"] in v.get("failed", []) and c.get("recent"):
                    yield (f"ctr:{host}:{c['name']}", "warning", f"{c['name']} crashed", f"{c['status']} on {host}", 0, ui)
        # a sensor -> Baby Buddy sync container (e.g. owlet-babybuddy-bridge): its health check failing
        # means no fresh data is reaching Baby Buddy
        if bridge:
            br = next((c for v in (ctr.get("hosts") or {}).values() for c in v.get("list", []) if c["name"] == bridge), None)
            if br and (br["state"] != "running" or br.get("health") == "unhealthy"):
                yield ("bbbridge", "warning", "Sync to Baby Buddy stopped",
                       f"{bridge} is {br.get('health') or br['state']}: no fresh data is being recorded", 300,
                       (D("babybuddy") or {}).get("href"))
        # downloads
        for app in ("sonarr", "radarr"):
            a = D(app) or {}
            for q in a.get("queue", []):
                if q.get("warn"):
                    yield (f"import:{app}:{q['title']}:{q['sub']}", "warning", f"{q['title']} {q['sub']} is stuck",
                           f"{app}: {q.get('status')}", 1800, q.get("href") or a.get("queue_href"))
        qb = D("qbittorrent") or {}
        if qb and qb.get("status") not in (None, "connected"):
            yield ("qbit:conn", "warning", f"Download client is {qb['status']}", "check the VPN connection", 600, qb.get("href"))
        # backups
        for p in (D("backrest") or {}).get("plans", []):
            href = (D("backrest") or {}).get("href")
            if p.get("last_status") and p["last_status"] not in ("success", "inprogress", "pending"):
                yield (f"backup:{p['id']}", "critical", f"Backup '{p['id']}' failed", p["last_status"], 0, href)
            elif p.get("next") and now - p["next"] > 3600:
                yield (f"backup:{p['id']}", "warning", f"Backup '{p['id']}' is overdue", "scheduled run didn't happen", 0, href)
        # tailscale
        ts = D("tailscale") or {}
        for dv in ts.get("devices", []):
            if not dv.get("server"):
                continue
            if not dv.get("online"):
                yield (f"ts:{dv['name']}", "warning", f"{dv['name']} is off Tailscale",
                       "links and remote access to it won't work", 600, ts.get("admin"))
            elif dv.get("key_days") is not None and dv["key_days"] < 14:
                yield (f"tskey:{dv['name']}", "warning", f"{dv['name']}'s Tailscale key expires soon",
                       f"in {dv['key_days']:.0f} days — disable key expiry in the admin console", 0, ts.get("admin"))
        # monthly egress (hosts with an `egress` endpoint, e.g. a cloud VM with a transfer allowance)
        for host in self.cfg.get("hosts") or []:
            eg = D(f"host.{host['id']}.egress") or {}
            if (eg.get("tx_pct") or 0) >= 80:
                yield (f"egress:{host['id']}", "warning", f"{host['name']} egress is high", eg.get("usage", f"{eg['tx_pct']}% of the allowance"), 0, None)
    # -- one-off events (no "recovery") ----------------------------------------
    def events(self):
        """Yield (key, title, body, link) for things that just happened. First sight only seeds memo."""
        D, m = self.hub.last_ok.get, self.memo
        # Jellyseerr: new requests and requests that became available
        js = D("jellyseerr")
        if js:
            seen = m.setdefault("requests", {})   # rid -> media status
            first = not seen
            for r in js.get("recent", []):
                rid = str(r.get("rid"))
                if not r.get("rid"):
                    continue
                if rid not in seen:
                    seen[rid] = r.get("status")
                    if not first:
                        who = r.get("by") or "someone"
                        yield (f"req:{rid}", f"🍿 {who} requested {r.get('title') or 'something'}",
                               "pending approval" if r.get("rstatus") == 1 else f"new {r.get('kind') or 'request'} · it's on the way",
                               r.get("href"))
                elif r.get("status") == 5 and seen[rid] != 5:
                    seen[rid] = 5
                    yield (f"ready:{rid}", f"✨ {r.get('title')} is ready to watch", f"requested by {r.get('by') or 'someone'}",
                           r.get("href"))
            if len(seen) > 200:   # keep the newest ids only
                for k in sorted(seen, key=int)[:-100]:
                    del seen[k]
        # public IP changed
        ip = (D("publicip") or {}).get("ip")
        if ip:
            if m.get("ip") and m["ip"] != ip:
                yield ("ip", "🌐 Home public IP changed", f"{m['ip']} → {ip}", None)
            m["ip"] = ip
        # host reboots (uptime went backwards AND it booted after our last sample;
        # Glances uptime is local-clock based, so a DST fall-back drops it an hour)
        boots = m.setdefault("uptime", {})
        for host in self.cfg.get("hosts") or []:
            info = D(f"host.{host['id']}.info") or {}
            secs = uptime_seconds(info.get("uptime"))
            if secs is None:
                continue
            prev = boots.get(host["id"])
            since = time.time() - prev[1] if prev else 0
            if prev is not None and secs + 120 < prev[0] + since and secs < since + 120:
                yield (f"boot:{host['id']}", f"🔄 {host['name']} rebooted", f"up {fmt_dur(secs)}", info.get("href"))
            boots[host["id"]] = (secs, time.time())

    # -- morning summary --------------------------------------------------------
    def morning_summary(self):
        """Once a day at alerts.morning_summary (local time): (title, body) or None."""
        at = (self.cfg.get("alerts") or {}).get("morning_summary")
        if not at:
            return None
        t = time.localtime()
        today = time.strftime("%Y-%m-%d", t)
        if "digest" not in self.memo:   # first run ever: start tomorrow, don't send a late "good morning"
            self.memo["digest"] = today
        if t.tm_hour * 60 + t.tm_min < int(at[:2]) * 60 + int(at[3:]) or self.memo.get("digest") == today:
            return None
        self.memo["digest"] = today
        D, now, lines = self.hub.last_ok.get, time.time(), []
        u = D("uptime") or {}
        bad = len(self.active)
        lines.append(f"{u.get('up', '?')}/{u.get('total', '?')} services up" + (f" · {bad} alert{'s' if bad != 1 else ''} open" if bad else " · nothing needs you"))
        plans = (D("backrest") or {}).get("plans", [])
        if plans:
            okp = sum(p.get("last_status") == "success" for p in plans)
            lines.append(f"backups: {okp}/{len(plans)} OK" + (f", last {fmt_dur(now - plans[0]['last_at'])} ago" if plans[0].get("last_at") else ""))
        w = D("weather") or {}
        if w.get("days"):
            d0 = w["days"][0]
            lines.append(f"{w.get('place', 'weather')}: {d0['text']}, {round(d0['hi'])}°/{round(d0['lo'])}°, rain {d0.get('rain', 0)}%")
        b = D("babybuddy") or {}
        if b:
            lines.append(f"{b.get('child') or 'baby'}: {b.get('feeds24', 0)} feeds, {b.get('changes24', 0)} diapers in 24h")
        fresh = [i["title"] for i in (D("jellyfin") or {}).get("latest", [])
                 if i.get("at") and _age(i["at"]) < 86400]
        if fresh:
            lines.append("new on Jellyfin: " + ", ".join(dict.fromkeys(fresh))[:120])
        eps = [f"{e['title']} {e['sub'].split(' · ')[0]}" for e in (D("sonarr") or {}).get("upcoming", [])
               if e.get("at") and 0 <= -_age(e["at"]) < 86400 and not e.get("has")]
        if eps:
            lines.append("airing today: " + ", ".join(eps[:4]))
        return "☀️ good morning — homelab summary", "\n".join(lines)

    # -- engine ---------------------------------------------------------------
    def snapshot(self):
        return {"active": sorted(self.active.values(), key=lambda a: (a["severity"] != "critical", a["since"])),
                "history": self.history[:30], "delivery": self.apprise,
                "quiet": self.quiet_now()}

    def _event(self, a, event):
        self.history.insert(0, {"id": a["id"], "title": a["title"], "severity": a["severity"],
                                "at": time.time(), "event": event})
        del self.history[KEEP_HISTORY:]

    async def tick(self):
        now = time.time()
        if now - self.started < GRACE:
            return
        seen = set()
        for aid, sev, title, detail, for_s, href in self.conditions():
            seen.add(aid)
            first = self.pending.setdefault(aid, now)
            if aid in self.active:
                self.active[aid].update(title=title, detail=detail, severity=sev, href=href)
                a = self.active[aid]
                if sev == "critical" and now - a.get("notified", 0) > REMIND:
                    await self._notify(a, reminder=True)
                continue
            if now - first >= for_s:
                a = {"id": aid, "severity": sev, "title": title, "detail": detail, "since": first, "href": href}
                self.active[aid] = a
                self._event(a, "fired")
                log.info("alert: %s", title)
                await self._notify(a)
        for aid in [a for a in self.active if a not in seen]:
            a = self.active.pop(aid)
            self._event(a, "resolved")
            log.info("resolved: %s", a["title"])
            if a.get("notified"):
                t = a["title"]
                t = t.replace(" is down", " is back up") if t.endswith(" is down") else f"Resolved: {t}"
                await self.send("info", f"✓ {t}", f"after {fmt_dur(now - a['since'])}", a.get("href"))
        for aid in [p for p in self.pending if p not in seen]:
            del self.pending[aid]
        summary = self.morning_summary()
        if summary:
            self._event({"id": "digest", "title": summary[0], "severity": "event"}, "event")
            await self.send("event", summary[0], summary[1], self.cfg.get("nook_url"))
        for key, title, body, href in list(self.events()):
            self._event({"id": key, "title": title, "severity": "event"}, "event")
            log.info("event: %s", title)
            await self.send("event", title, body, href)
        self.hub.publish("alerts", self.snapshot())

    async def _notify(self, a, reminder=False):
        title = f"{ICONS[a['severity']]} {a['title']}" + (" (still)" if reminder else "")
        if await self.send(a["severity"], title, f"{a['detail']} · since {fmt_dur(time.time() - a['since'])} ago", a.get("href")):
            a["notified"] = time.time()

    async def run(self):
        while True:
            try:
                await self.tick()
                await asyncio.to_thread(self.save)
            except Exception as e:
                log.exception("alerts tick failed: %s", e)
            await asyncio.sleep(30)


def _age(iso_s):
    """Seconds since an ISO timestamp (negative = in the future)."""
    from datetime import datetime, timezone
    t = datetime.fromisoformat(iso_s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return time.time() - t.timestamp()


def uptime_seconds(s):
    """Glances '23 days, 1:04:19' -> seconds."""
    m = re.match(r"(?:(\d+) days?, )?(\d+):(\d+):(\d+)", s or "")
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def fmt_dur(s):
    s = int(max(0, s))
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400} days"
