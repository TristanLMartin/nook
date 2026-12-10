"""Collectors: each returns a small JSON-able dict for one card.

Register with  @collector("key", every=seconds, needs="config.path")  for a single
source, or build per-host collectors in build_collectors(). A collector only runs when
the config value at `needs` is set, so every integration is off until configured.
Raise on failure; the hub marks the card as down and keeps the last good data.
"""
import asyncio
import json
import os
from collections import deque
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from config import enabled
from hub import Collector

_registry = []   # (needs, Collector)


def collector(key, every, needs=None, **kw):
    def deco(fn):
        _registry.append((needs, Collector(key, fn, every, **kw)))
        return fn
    return deco


class Ctx:
    """Shared state handed to every collector."""

    def __init__(self, cfg, hub, http):
        self.cfg, self.hub, self.http = cfg, hub, http
        self.mem = {}  # per-collector scratch (caches, sessions)

    async def get(self, url, headers=None, timeout=8, params=None):
        async with self.http.get(url, headers=headers, params=params,
                                 timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def get_text(self, url, headers=None, timeout=8):
        async with self.http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            r.raise_for_status()
            return await r.text()

    def cached(self, name, ttl):
        """Return (value, fresh?) for a slow sub-fetch kept in mem."""
        v = self.mem.get(name)
        if v and time.time() - v[0] < ttl:
            return v[1], True
        return (v[1] if v else None), False

    def store(self, name, value):
        self.mem[name] = (time.time(), value)
        return value


def env(name):
    return os.environ.get(name, "")


def link(cfg, url):
    """Rewrite an href for the browser. Data is fetched from wherever config says (often a LAN
    name or a Docker-network name), but links must work wherever the page is opened:
      link_hosts:   {fetch host: browser host}        e.g. host.docker.internal -> server1.tailnet.example
      public_links: {"<first label of host>:<port>": public base URL}, checked after link_hosts
    Path, query and #fragment are kept."""
    if not url:
        return url
    u = urlsplit(url)
    ts = (cfg.get("link_hosts") or {}).get(u.hostname, u.hostname or "")
    port = u.port or (443 if u.scheme == "https" else 80)
    public = (cfg.get("public_links") or {}).get(f"{ts.split('.')[0]}:{port}")
    if public:
        p = urlsplit(public)
        return urlunsplit((p.scheme, p.netloc, u.path, u.query, u.fragment))
    if ts == u.hostname:
        return url
    netloc = f"{ts}:{u.port}" if u.port else ts
    return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))


def jf_item(ctx, item_id):
    """Jellyfin web link to an item's page (movie, episode, series, live TV channel)."""
    sid = ctx.mem.get("jf-server-id")
    base = link(ctx.cfg, ctx.cfg["apps"]["jellyfin"]["href"])
    return f"{base}/web/#/details?id={item_id}" + (f"&serverId={sid}" if sid else "") if item_id else None


async def jf_server_id(ctx):
    if "jf-server-id" not in ctx.mem:
        info = await ctx.get(f"{ctx.cfg['apps']['jellyfin']['url']}/System/Info/Public", timeout=5)
        ctx.mem["jf-server-id"] = info.get("Id")

class FsHistory:
    """Hourly 'used bytes' samples per host filesystem, 8 days, persisted to DATA/storage-history.json
    so growth survives restarts. Samples are only added once an hour, so this stays tiny."""

    KEEP, EVERY = 8 * 86400, 3600

    def __init__(self, path):
        self.path, self.dirty = path, False
        try:
            with open(path) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def record(self, key, used):
        h = self.data.setdefault(key, [])
        now = int(time.time())
        if not h or now - h[-1][0] >= self.EVERY:
            h.append([now, used])
            self.dirty = True
        else:
            h[-1][1] = used  # keep the latest reading in the newest slot
        while h and now - h[0][0] > self.KEEP:
            h.pop(0)
        return h

    @staticmethod
    def delta(h, secs):
        """Growth over the last `secs`, or None until there's that much history (±1 h)."""
        if not h or h[-1][0] - h[0][0] < secs - 3600:
            return None
        then = next(u for t, u in h if t >= h[-1][0] - secs)
        return h[-1][1] - then

    def save(self):
        if not self.dirty:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, separators=(",", ":"))
        os.replace(tmp, self.path)
        self.dirty = False


FS_HIST = FsHistory(os.path.join(os.environ.get("NOOK_DATA", "/data"), "storage-history.json"))


class UsageHistory:
    """~1 h of cpu/mem per container and per program on one host (one sample per info poll, 30 s),
    so the expanded "busiest things" rows can draw sparklines. In memory only; a restart starts over.
    Things that are idle and small aren't tracked until they do something (a host has ~300
    programs), and anything unseen for an hour is dropped. All series share one time axis."""
    NOTABLE = 0.5   # % cpu or % mem before an untracked program/container starts a series

    def __init__(self, n=120):
        self.n, self.t, self.rows = n, deque(maxlen=n), {}   # key -> [last seen, cpu deque, mem deque]

    def record(self, samples, keep=()):
        """samples: {key: (cpu, mem, notable)}; keep: keys to track even if not notable (shown rows)."""
        now = int(time.time())
        self.t.append(now)
        keep = set(keep)
        for k, (c, m, notable) in samples.items():
            if k not in self.rows and (notable or k in keep):
                pad = [None] * (len(self.t) - 1)
                self.rows[k] = [now, deque(pad, maxlen=self.n), deque(pad, maxlen=self.n)]
        for k, r in list(self.rows.items()):
            s = samples.get(k)
            if s is None and now - r[0] > 3600:
                del self.rows[k]
                continue
            if s is not None:
                r[0] = now
            r[1].append(None if s is None else s[0])
            r[2].append(None if s is None else s[1])

    @staticmethod
    def thin(vals, n):   # average down to n points (the chart smooths to ~that anyway)
        vals = list(vals)
        if len(vals) <= n:
            return vals
        out, size = [], len(vals) / n
        for i in range(n):
            seg = [x for x in vals[int(i * size):int((i + 1) * size)] if x is not None]
            out.append(round(sum(seg) / len(seg), 1) if seg else None)
        return out

    def get(self, key, n=60):
        r = self.rows.get(key)
        return (self.thin(r[1], n), self.thin(r[2], n)) if r else (None, None)

    def times(self, n=60):
        return [int(x) for x in self.thin(self.t, n)]


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------- servers
def build_host_collectors(host):
    hid, base = host["id"], host["glances"].rstrip("/") + "/api/4"
    usage = UsageHistory()

    async def live(ctx):
        # Not /quicklook: under concurrent polling (another dashboard + nook) Glances 4
        # often returns a garbage sample there (total 0, every core 100).
        cpu, percpu, mem, load, net = await asyncio.gather(
            *(ctx.get(f"{base}/{p}", timeout=4) for p in ("cpu", "percpu", "mem", "load", "network")))
        last = ctx.mem.get(f"{hid}.cpu-last")
        if percpu and host.get("procs") and all(c.get("idle") == 0 and c.get("user") == 0 for c in percpu):
            # Glances sample is all zeros (some pip/uv-installed Glances builds always are): read
            # /proc/stat deltas from the host shim instead.
            sc = await ctx.get(host["procs"].rstrip("/") + "/api/cpu", timeout=4)
            cpu_total, cores = sc["total"], [round(c) for c in sc["percpu"]]
            ctx.mem[f"{hid}.cpu-last"] = (cpu_total, cores)
        elif percpu and all(c.get("idle") == 0 for c in percpu) and last:
            cpu_total, cores = last  # glitched sample: keep the previous reading
        else:
            # Average the cores: Glances' /cpu total glitches independently of /percpu.
            cores = [round(c.get("total", 0)) for c in percpu]
            cpu_total = round(sum(c.get("total", 0) for c in percpu) / len(percpu), 1) if percpu else cpu.get("total")
            ctx.mem[f"{hid}.cpu-last"] = (cpu_total, cores)
        nic = pick_nic(net, host.get("nic"))
        rx = nic.get("bytes_recv_rate_per_sec") or 0
        tx = nic.get("bytes_sent_rate_per_sec") or 0
        h = ctx.hub
        return {
            "cpu": cpu_total,
            "cores": cores,
            "mem": mem.get("percent"),
            "load": round(load.get("min1", 0), 2), "load5": round(load.get("min5", 0), 2),
            "ncpu": load.get("cpucore"),
            "rx": rx, "tx": tx,
            "h_cpu": h.push(f"{hid}.cpu", cpu_total),
            "h_mem": h.push(f"{hid}.mem", mem.get("percent")),
            "h_rx": h.push(f"{hid}.rx", rx),
            "h_tx": h.push(f"{hid}.tx", tx),
            "h_t": h.times(f"{hid}.cpu"),
        }

    async def info(ctx):
        names = ["sensors", "uptime", "mem", "system", "containers", "fs", "quicklook"]
        res = await asyncio.gather(*(ctx.get(f"{base}/{n}") for n in names),
                                   return_exceptions=True)
        sensors, uptime, mem, system, containers, fs, ql = (
            None if isinstance(r, Exception) else r for r in res)
        if mem is None and uptime is None:
            raise next(r for r in res if isinstance(r, Exception))
        temps = [s for s in (sensors or []) if s.get("type") == "temperature_core"
                 and isinstance(s.get("value"), (int, float)) and 0 < s["value"] < 150]
        pkg = next((s["value"] for s in temps if s["label"].startswith(("Package", "Composite", "Tctl"))), None)
        cores_t = [s["value"] for s in temps if s["label"].startswith("Core")]
        running = [c for c in (containers or []) if c.get("status") == "running"]
        top_c = sorted(running, key=lambda c: c.get("cpu_percent") or 0, reverse=True)[:5]
        root = next((f for f in (fs or []) if f.get("mnt_point") in ("/", "/etc/hostname", "/rootfs")), None)
        procs, pl = [], None
        if host.get("procs"):
            try:
                pl = await ctx.get(host["procs"].rstrip("/") + "/api/4/processlist", timeout=6)
                procs = [{"name": p.get("name"), "cpu": round(p.get("cpu_percent") or 0, 1),
                          "mem": round(p.get("memory_percent") or 0, 1)} for p in pl[:5]]
            except Exception:
                pass
        # per-row history for the sparklines (Glances already returns every container + program)
        samples = {}
        for c in running:
            samples["c:" + c["name"]] = (round(c.get("cpu_percent") or 0, 1),
                                         (c.get("memory") or {}).get("usage"), True)
        for p in pl or []:
            cpu, mp = p.get("cpu_percent") or 0, p.get("memory_percent") or 0
            samples["p:" + str(p.get("name"))] = (round(cpu, 1), round(mp, 2),
                                                  cpu >= UsageHistory.NOTABLE or mp >= UsageHistory.NOTABLE)
        if containers is not None or pl is not None:
            usage.record(samples, keep=[f"p:{p['name']}" for p in procs])
        top_rows = [{"name": c["name"], "cpu": round(c.get("cpu_percent") or 0, 1),
                     "mem": (c.get("memory") or {}).get("usage")} for c in top_c]
        for kind, rows in (("c", top_rows), ("p", procs)):
            for r in rows:
                r["hc"], r["hm"] = usage.get(f"{kind}:{r['name']}")
        return {
            "name": host["name"], "role": host.get("role"), "href": link(ctx.cfg, host.get("href")),
            "cpu_name": re.sub(r"\(R\)|\(TM\)| CPU| @.*", "", (ql or {}).get("cpu_name") or "").strip(),
            "threads": (ql or {}).get("cpu_log_core"),
            "uptime": uptime, "distro": (system or {}).get("linux_distro"),
            "mem_total": (mem or {}).get("total"), "mem_used": (mem or {}).get("used"),
            "temp": pkg if pkg is not None else (max(cores_t) if cores_t else None),
            "temp_cores": cores_t,
            "temp_crit": next((s.get("critical") for s in temps if s["label"].startswith(("Package", "Core"))), None),
            "temps": [{"label": s["label"], "v": s["value"]} for s in temps
                      if not s["label"].startswith("Core")][:6],
            "containers": len(running),
            "top_containers": top_rows,
            "procs": procs, "h_t": usage.times(),
            "root": {"used": root["used"], "size": root["size"], "pct": root["percent"]} if root else None,
        }

    async def fs(ctx):
        # Every local filesystem from the host's shim (/api/fs, statvfs only, so it never wakes a
        # sleeping drive); hosts without the endpoint fall back to Glances' root filesystem.
        rows = None
        if host.get("procs"):
            skip = ",".join(host.get("fs_skip") or [])
            try:
                rows = await ctx.get(host["procs"].rstrip("/") + "/api/fs", timeout=6,
                                     params={"skip": skip} if skip else None)
            except aiohttp.ClientResponseError as e:
                if e.status != 404:
                    raise
        if rows is None:
            g = await ctx.get(f"{base}/fs", timeout=6)
            root = next((f for f in g if f.get("mnt_point") in ("/", "/etc/hostname", "/rootfs")), None)
            rows = [{"mnt": "/", "dev": root.get("device_name"), "size": root["size"], "used": root["used"],
                     "free": root["free"], "pct": root["percent"], "kind": None, "model": None}] if root else []
        disks = []
        for r in sorted(rows, key=lambda r: (r["mnt"] != "/", r["mnt"])):
            h = FS_HIST.record(f"{hid}:{r['mnt']}", r["used"])
            disks.append({**r, "h": [u for _, u in h][-168:], "ht": [t for t, _ in h][-168:], "d1": FS_HIST.delta(h, 86400),
                          "d7": FS_HIST.delta(h, 7 * 86400), "span": h[-1][0] - h[0][0] if h else 0})
        FS_HIST.save()
        return {"disks": disks}

    out = [Collector(f"host.{hid}.live", live, every=5, idle_every=15, timeout=6),
           Collector(f"host.{hid}.info", info, every=30, timeout=15),
           Collector(f"host.{hid}.fs", fs, every=300, timeout=15)]

    if host.get("gpu"):
        async def gpu(ctx):
            g = await ctx.get(host["gpu"], timeout=3)
            g["name"] = host.get("gpu_name") or "iGPU"
            if not g.get("ok"):
                raise RuntimeError(g.get("error") or "no sample")
            # intel_gpu_top's samples are bursty during transcodes: show a rolling ~12 s mean
            # (last 3 samples at 4 s) so the gauges don't flicker; keep the peak too.
            win = ctx.mem.setdefault("gpu-win", deque(maxlen=3))   # ~12 s at the 4 s cadence
            win.append({k: g.get(k, 0) for k in ("render", "video", "enhance", "blitter", "freq_mhz", "rc6")})
            avg = {k: round(sum(x[k] for x in win) / len(win), 1) for k in win[0]}
            out = {**g, **avg, "peak_video": max(x["video"] for x in win), "peak_render": max(x["render"] for x in win),
                   "window_s": len(win) * 4}
            out["h_video"] = ctx.hub.push(f"{hid}.gpu.video", avg["video"])
            out["h_render"] = ctx.hub.push(f"{hid}.gpu.render", avg["render"])
            out["h_t"] = ctx.hub.times(f"{hid}.gpu.video")
            return out
        out.append(Collector(f"host.{hid}.gpu", gpu, every=4, idle_every=15, timeout=4))

    if host.get("ci"):
        async def ci(ctx):
            return await ci_status(ctx, host)
        out.append(Collector(f"host.{hid}.ci", ci, every=20, idle_every=120, timeout=20))

    if host.get("egress"):
        async def egress(ctx):
            return await ctx.get(host["egress"])
        out.append(Collector(f"host.{hid}.egress", egress, every=120))
    return out


VIRTUAL_NIC = re.compile(r"^(lo|docker\d*|br-|veth|virbr|tailscale|tun|wg|cni|flannel|cali|vxlan)")


def pick_nic(net, name=None):
    """The Glances network row for `name`, else the busiest physical-looking interface."""
    if name:
        return next((n for n in net if n.get("interface_name") == name), None) or {}
    real = [n for n in net if not VIRTUAL_NIC.match(n.get("interface_name") or "")]
    return max(real, key=lambda n: (n.get("bytes_recv") or 0) + (n.get("bytes_sent") or 0), default={})


# ------------------------------------------------------------------------ ci
def gh_time(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() if s else None


async def ci_status(ctx, host):
    """Self-hosted GitHub Actions runners on a host: live state from the GitHub API (optional
    fine-grained read-only token, NOOK_GITHUB_TOKEN: Actions + Administration read on the repos) and
    each runner's last job from the host shim's /api/ci (tools/glances-shim.py reads the runners' own
    Worker logs). Either source alone is enough."""
    cfg = host["ci"]
    local = []
    try:
        if host.get("procs"):
            local = await ctx.get(host["procs"].rstrip("/") + "/api/ci", timeout=8)
    except Exception:
        pass
    rows = {r["name"]: {"name": r["name"], "repo": r.get("repo"), "online": None, "busy": r.get("busy"),
                        "cpu": r.get("cpu"), "mem": r.get("mem"), "job": None, "last": None} for r in local}
    for r in local:   # last finished job (or the running one, if the API is unavailable)
        j = {k: r.get(k) for k in ("job", "workflow", "branch", "run", "actor", "event", "step", "result", "started", "ended", "url")}
        rows[r["name"]]["job" if r.get("busy") else "last"] = j
    token, queued, source = env("NOOK_GITHUB_TOKEN"), 0, "local"
    if token:
        hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
        api = "https://api.github.com/repos"
        runners, fresh = ctx.cached("ci-runners", 60)
        if not fresh:
            runners = {}
            for repo in cfg.get("repos") or []:
                d = await ctx.get(f"{api}/{repo}/actions/runners", hdr, params={"per_page": "100"})
                for r in d.get("runners", []):
                    runners[r["name"]] = {"repo": repo, "online": r.get("status") == "online", "busy": r.get("busy")}
            ctx.store("ci-runners", runners)
        for name, r in runners.items():
            row = rows.setdefault(name, {"name": name, "job": None, "last": None})
            row.update(repo=r["repo"], online=r["online"], busy=False)
        source = "github"
        for repo in cfg.get("repos") or []:
            q = await ctx.get(f"{api}/{repo}/actions/runs", hdr, params={"status": "queued", "per_page": "1"})
            queued += q.get("total_count") or 0
            d = await ctx.get(f"{api}/{repo}/actions/runs", hdr, params={"status": "in_progress", "per_page": "20"})
            for run in d.get("workflow_runs", []):   # jobs only for running runs (keeps well under the rate limit)
                jobs = await ctx.get(f"{api}/{repo}/actions/runs/{run['id']}/jobs", hdr,
                                     params={"filter": "latest", "per_page": "50"})
                for j in jobs.get("jobs", []):
                    if j.get("status") != "in_progress" or j.get("runner_name") not in rows:
                        continue
                    step = next((st["name"] for st in j.get("steps", []) if st.get("status") == "in_progress"), None)
                    done = sum(1 for st in j.get("steps", []) if st.get("status") == "completed")
                    rows[j["runner_name"]].update(busy=True, job={
                        "job": j.get("name"), "workflow": run.get("name"), "branch": run.get("head_branch"),
                        "run": run.get("run_number"), "actor": (run.get("actor") or {}).get("login"),
                        "event": run.get("event"), "step": step, "steps": [done, len(j.get("steps", []))],
                        "started": gh_time(j.get("started_at")), "url": j.get("html_url") or run.get("html_url")})
        for row in rows.values():
            if not row["busy"]:
                row["job"] = None
    order = {n: i for i, n in enumerate(cfg.get("order") or [])}
    out = sorted(rows.values(), key=lambda r: (order.get(r["name"], 99), r["name"]))
    return {"runners": out, "queued": queued, "source": source,
            "busy": sum(1 for r in out if r["busy"]), "total": len(out),
            "cpu": round(sum(r.get("cpu") or 0 for r in out), 1) if any(r.get("cpu") is not None for r in out) else None}


# ------------------------------------------------------------------- storage
@collector("storage", every=30, needs="storage.disks")
async def storage(ctx):
    """A pooled media array (e.g. mergerfs/snapraid) from small HTTP exporters on the NAS:
      storage.disks   {dev: {used, free, total, percent, state, idle_for}}   (per-disk usage + idle)
      storage.pool    {used, free, total, percent}                           (the pool as a whole)
      storage.health  {dev: {power, power_raw, temp, temp_age, model, hours, smart_ok}}  (optional)
    The pool's disks are drawn on the storage card next to `storage.host`'s own filesystems."""
    s = ctx.cfg["storage"]
    disks, pool = await asyncio.gather(ctx.get(s["disks"]), ctx.get(s["pool"]) if s.get("pool") else asyncio.sleep(0))
    health, fresh = ctx.cached("drive-health", 55)
    if not fresh and s.get("health"):
        try:
            health = ctx.store("drive-health", await ctx.get(s["health"], timeout=5))
        except Exception:
            ctx.store("drive-health", None)
            health = None
    out = []
    for dev, d in sorted(disks.items()):
        h = (health or {}).get(dev) or {}
        idle_s = parse_dur(d.get("idle_for"))
        # Real power condition from the optional drive-health exporter (SCSI/SAS power states):
        # active | idle (idle_a/b: spinning) | idle_c (slowed) | standby (spun down).
        # Without it, fall back to the disks exporter's "no I/O for a while" guess (state: idle).
        power = h.get("power")
        asleep = power in ("idle_c", "standby") if power else d.get("state") == "idle"
        dozing = power == "idle"
        out.append({
            "dev": dev, "name": s.get("mounts", {}).get(dev, dev),
            "used": d.get("used"), "free": d.get("free"), "total": d.get("total"),
            "pct": d.get("percent"), "idle_s": idle_s, "asleep": asleep, "dozing": dozing,
            "power": power, "power_raw": h.get("power_raw"), "temp": h.get("temp"), "temp_age": h.get("temp_age"),
            "model": h.get("model"), "hours": h.get("hours"), "smart_ok": h.get("smart_ok"),
        })
    for d in out:   # growth history, from numbers we already have (no extra disk I/O)
        if d.get("used") is not None:
            h = FS_HIST.record(f"pool:{d['dev']}", d["used"])
            d.update(h=[u for _, u in h][-168:], ht=[t for t, _ in h][-168:], d1=FS_HIST.delta(h, 86400),
                     d7=FS_HIST.delta(h, 7 * 86400), span=h[-1][0] - h[0][0] if h else 0)
    FS_HIST.save()
    if pool is None:   # no pool endpoint: sum the disks
        tot = {k: sum(d.get(k) or 0 for d in out) for k in ("used", "free")}
        tot["total"] = sum(d.get("total") or 0 for d in out)
        pool = {**tot, "percent": round(100 * tot["used"] / tot["total"], 1) if tot["total"] else 0}
    return {"pool": pool, "disks": out, "health": bool(health), "host": s.get("host"),
            "name": s.get("name") or "media pool"}


def parse_dur(s):
    if not s:
        return None
    total = 0
    for n, u in re.findall(r"(\d+)\s*([hms])", s):
        total += int(n) * {"h": 3600, "m": 60, "s": 1}[u]
    return total


# --------------------------------------------------------------------- media
def jf_hidden(ctx):
    """Jellyfin users never shown as viewers (e.g. a monitoring account)."""
    return set(ctx.cfg["apps"]["jellyfin"].get("hidden_users") or [])


@collector("jellyfin", every=10, idle_every=30, needs="apps.jellyfin")
async def jellyfin(ctx):
    app = ctx.cfg["apps"]["jellyfin"]
    hdr = {"X-Emby-Token": env("NOOK_JELLYFIN_KEY")}
    sessions = await ctx.get(f"{app['url']}/Sessions", hdr, params={"activeWithinSeconds": "900"})
    await jf_server_id(ctx)
    counts, fresh = ctx.cached("jf-counts", 900)
    if not fresh:
        counts = ctx.store("jf-counts", await ctx.get(f"{app['url']}/Items/Counts", hdr))
    latest, fresh = ctx.cached("jf-latest", 600)
    if not fresh:
        try:
            if "jf-user" not in ctx.mem:  # "Latest" is per-user; use the first admin
                users = await ctx.get(f"{app['url']}/Users", hdr)
                ctx.mem["jf-user"] = next(u["Id"] for u in users if u["Policy"].get("IsAdministrator"))
            raw = await ctx.get(f"{app['url']}/Users/{ctx.mem['jf-user']}/Items/Latest", hdr,
                                params={"Limit": "12", "GroupItems": "true", "Fields": "DateCreated"})
            latest = ctx.store("jf-latest", [{
                "title": i.get("SeriesName") or i.get("Name"),
                "sub": i.get("Name") if i.get("Type") == "Episode" else (str(i.get("ProductionYear") or "") or i.get("Type", "").lower()),
                "img": i.get("SeriesId") or i.get("Id"), "at": i.get("DateCreated"),
                "href": jf_item(ctx, i.get("Id")),
                "type": i.get("Type")} for i in raw])
        except Exception:
            latest = latest or []
    playing, hidden = [], jf_hidden(ctx)
    for s in sessions:
        it = s.get("NowPlayingItem")
        if not it or s.get("UserName") in hidden:
            continue
        ps, ti = s.get("PlayState") or {}, s.get("TranscodingInfo") or {}
        is_ep = it.get("Type") == "Episode"
        playing.append({
            "user": s.get("UserName"), "client": s.get("Client"), "device": s.get("DeviceName"),
            "title": it.get("Name"),
            "series": it.get("SeriesName") if is_ep else None,
            "ep": f"S{it.get('ParentIndexNumber', 0):02d}E{it.get('IndexNumber', 0):02d}" if is_ep else None,
            "year": it.get("ProductionYear"), "type": it.get("Type"),
            "img": it.get("SeriesId") if is_ep and it.get("SeriesId") else it.get("Id"),
            "href": jf_item(ctx, it.get("Id")),
            "pos": (ps.get("PositionTicks") or 0) / 1e7, "len": (it.get("RunTimeTicks") or 0) / 1e7,
            "paused": ps.get("IsPaused"), "method": ps.get("PlayMethod"),
            "hw": ti.get("HardwareAccelerationType"),
            "remux": bool(ti) and ti.get("IsVideoDirect") and ti.get("IsAudioDirect"),
            "tx_active": bool(ti),   # "Transcode" with no TranscodingInfo = nothing running yet (not a CPU transcode)
            "video_direct": ti.get("IsVideoDirect"),
            "vcodec": ti.get("VideoCodec"), "reasons": ti.get("TranscodeReasons"),
            "live": it.get("Type") == "TvChannel" or it.get("Type") == "Program",
        })
    return {"playing": playing, "latest": latest, "counts": {"movies": counts.get("MovieCount"),
            "series": counts.get("SeriesCount"), "episodes": counts.get("EpisodeCount")},
            "href": link(ctx.cfg, app["href"])}


def jf_time(s):
    """Jellyfin timestamps carry 7 fractional digits ('2024-05-01T12:00:00.1234567Z'); keep 6, assume UTC."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?", s)
    return datetime.fromisoformat(f"{m[1]}.{(m[2] or '0')[:6].ljust(6, '0')}+00:00")


@collector("jfactivity", every=120, timeout=20, needs="apps.jellyfin")
async def jfactivity(ctx):
    """Recent watching from Jellyfin's activity log, folded into sessions (one row per
    user + title; channel flips and pause/resume within 10 min merge)."""
    app = ctx.cfg["apps"]["jellyfin"]
    hdr = {"X-Emby-Token": env("NOOK_JELLYFIN_KEY")}
    await jf_server_id(ctx)
    log = await ctx.get(f"{app['url']}/System/ActivityLog/Entries", hdr, params={"limit": "400", "hasUserId": "true"})
    pat = re.compile(r"^(?P<user>.+?) (?:is playing|has finished playing) (?P<title>.+) on (?P<device>.+)$")
    open_, done, hidden = {}, [], jf_hidden(ctx)
    for e in sorted(log.get("Items", []), key=lambda e: e.get("Date", "")):
        if e.get("Type") not in ("VideoPlayback", "VideoPlaybackStopped", "AudioPlayback", "AudioPlaybackStopped"):
            continue
        m = pat.match(e.get("Name", ""))
        if not m or m["user"] in hidden:
            continue
        at = jf_time(e["Date"])
        key = (m["user"], e.get("ItemId"))
        if e["Type"].endswith("Stopped"):
            st = open_.pop(key, None)
            start = st["start"] if st else at
            last = done[-1] if done else None
            if last and last["user"] == m["user"] and last["item"] == e.get("ItemId") and (start - last["_end"]).total_seconds() < 600:
                last["_end"] = at   # resumed the same thing shortly after: same session
            else:
                done.append({"user": m["user"], "title": m["title"], "device": m["device"], "item": e.get("ItemId"),
                             "start": start, "_end": at})
        else:
            open_.setdefault(key, {"start": at})
    now = datetime.now(timezone.utc)
    rows = []
    for d in done[::-1]:
        mins = (d["_end"] - d["start"]).total_seconds() / 60
        if mins < 1:   # channel surfing / misclicks
            continue
        series, _, ep = d["title"].partition(" - ")
        rows.append({"user": d["user"], "title": series if ep else d["title"], "sub": ep or None,
                     "device": d["device"], "img": d["item"], "minutes": round(mins),
                     "ago": (now - d["_end"]).total_seconds(), "href": jf_item(ctx, d["item"])})
        if len(rows) >= 40:
            break
    for (user, item), st in open_.items():   # still playing (no stop yet)
        if (now - st["start"]).total_seconds() < 6 * 3600:
            rows.insert(0, {"user": user, "title": None, "img": item, "now": True})
    return {"rows": [r for r in rows if r.get("title")], "me": app.get("me"),
            "href": link(ctx.cfg, app["href"])}


@collector("jellyseerr", every=60, timeout=30, needs="apps.jellyseerr")
async def jellyseerr(ctx):
    app = ctx.cfg["apps"]["jellyseerr"]
    hdr = {"X-Api-Key": env("NOOK_JELLYSEERR_KEY")}
    count, recent = await asyncio.gather(
        ctx.get(f"{app['url']}/api/v1/request/count", hdr),
        ctx.get(f"{app['url']}/api/v1/request", hdr, params={"take": "20", "sort": "added"}))
    titles = ctx.mem.setdefault("seerr-titles", {})
    rows = recent.get("results", [])[:20]

    async def lookup(kind, tmdb):   # title + poster, cached forever per media item
        try:
            info = await ctx.get(f"{app['url']}/api/v1/{kind}/{tmdb}", hdr, timeout=8)
            titles[f"{kind}/{tmdb}"] = {"title": info.get("title") or info.get("name"), "poster": info.get("posterPath")}
        except Exception:
            pass   # retried next poll
    missing = {((r.get("media") or {}).get("mediaType"), (r.get("media") or {}).get("tmdbId")) for r in rows}
    await asyncio.gather(*(lookup(k, t) for k, t in missing if t and f"{k}/{t}" not in titles))
    items = []
    for r in rows:
        m = r.get("media") or {}
        kind, tmdb = m.get("mediaType"), m.get("tmdbId")
        t = titles.get(f"{kind}/{tmdb}", {})
        items.append({"title": t.get("title"), "poster": t.get("poster"), "kind": kind,
                      "status": m.get("status"), "by": (r.get("requestedBy") or {}).get("displayName"),
                      "rid": r.get("id"), "rstatus": r.get("status"),
                      "href": f"{link(ctx.cfg, app['href'])}/{kind}/{tmdb}" if tmdb else None,
                      "at": r.get("createdAt")})
    base = link(ctx.cfg, app["href"])
    return {"count": count, "recent": items, "href": base, "pending_href": f"{base}/requests?filter=pending"}


# ----------------------------------------------------------------- downloads
@collector("qbittorrent", every=5, idle_every=15, timeout=8, needs="apps.qbittorrent")
async def qbittorrent(ctx):
    app = ctx.cfg["apps"]["qbittorrent"]
    base = app["url"]

    async def call(path):
        for attempt in (0, 1):
            if attempt or "qb-login" not in ctx.mem:
                async with ctx.http.post(f"{base}/api/v2/auth/login", headers={"Referer": base},
                                         data={"username": env("NOOK_QBIT_USER"),
                                               "password": env("NOOK_QBIT_PASS")}) as r:
                    r.raise_for_status()
                ctx.mem["qb-login"] = True
            async with ctx.http.get(f"{base}{path}", timeout=aiohttp.ClientTimeout(total=6)) as r:
                if r.status == 403 and not attempt:
                    continue
                r.raise_for_status()
                return await r.json(content_type=None)

    info = await call("/api/v2/transfer/info")
    torrents, fresh = ctx.cached("qb-torrents", 12)
    if not fresh:
        t = await call("/api/v2/torrents/info?filter=active&sort=dlspeed&reverse=true")
        torrents = ctx.store("qb-torrents", t)
    port, fresh = ctx.cached("qb-port", 300)
    if not fresh:
        try:
            port = ctx.store("qb-port", (await call("/api/v2/app/preferences")).get("listen_port"))
        except Exception:
            pass
    dl, up = info.get("dl_info_speed", 0), info.get("up_info_speed", 0)
    downloading = [t for t in torrents if t.get("state") in
                   ("downloading", "forcedDL", "metaDL", "stalledDL", "queuedDL", "checkingDL")]
    return {
        "dl": dl, "up": up, "status": info.get("connection_status"),
        "vpn_ip": info.get("last_external_address_v4"), "port": port,
        "session_dl": info.get("dl_info_data"), "session_up": info.get("up_info_data"),
        "h_dl": ctx.hub.push("qb.dl", dl), "h_up": ctx.hub.push("qb.up", up), "h_t": ctx.hub.times("qb.dl"),
        "active": len(torrents), "downloading": [
            {"name": t.get("name"), "progress": round(t.get("progress", 0) * 100, 1),
             "speed": t.get("dlspeed"), "eta": t.get("eta"), "state": t.get("state"),
             "size": t.get("size")} for t in downloading[:5]],
        "seeding_active": sum(1 for t in torrents if t.get("state") in ("uploading", "forcedUP")),
        "gluetun_href": link(ctx.cfg, ctx.cfg["apps"]["gluetun"]["href"]) if "gluetun" in ctx.cfg["apps"] else None,
        "uploading": [{"name": t.get("name"), "speed": t.get("upspeed"), "ratio": round(t.get("ratio") or 0, 2)}
                      for t in sorted(torrents, key=lambda t: t.get("upspeed") or 0, reverse=True)[:4]
                      if (t.get("upspeed") or 0) > 0],
        "href": link(ctx.cfg, app["href"]),
    }


async def arr_common(ctx, name, key_env, cal_days):
    app = ctx.cfg["apps"][name]
    hdr = {"X-Api-Key": env(key_env)}
    base = f"{app['url']}/api/v3"
    inc = {"includeSeries": "true", "includeEpisode": "true"} if name == "sonarr" else {"includeMovie": "true"}
    queue, missing = await asyncio.gather(
        ctx.get(f"{base}/queue", hdr, params={"pageSize": "8", **inc}),
        ctx.get(f"{base}/wanted/missing", hdr, params={"pageSize": "1"}))
    cal, fresh = ctx.cached(f"{name}-cal", 900)
    if not fresh:
        now = datetime.now(timezone.utc)
        params = {"start": iso(now - timedelta(hours=12)), "end": iso(now + timedelta(days=cal_days))}
        if name == "sonarr":
            params["includeSeries"] = "true"
        cal = ctx.store(f"{name}-cal", await ctx.get(f"{base}/calendar", hdr, params=params))
    return app, queue, missing, cal


def small_poster(url):
    """Small variant of a TMDB/TVDB poster: the originals (up to 2000x3000, ~24 MB decoded each) are
    shown at ~30x44, so they cost the browser tab far more memory than they're worth."""
    if not url:
        return url
    if "image.tmdb.org/t/p/" in url:
        return re.sub(r"/t/p/[^/]+/", "/t/p/w154/", url)
    if "artworks.thetvdb.com/banners/" in url and not re.search(r"_t\.\w+$", url):
        return re.sub(r"(\.\w+)$", r"_t\1", url)
    return url


def poster(images):
    for i in images or []:
        if i.get("coverType") == "poster":
            return small_poster(i.get("remoteUrl"))
    return None


def q_item(r, title, sub, href=None):
    size, left = r.get("size") or 0, r.get("sizeleft") or 0
    return {"title": title, "sub": sub, "href": href, "progress": round((1 - left / size) * 100, 1) if size else 0,
            "timeleft": r.get("timeleft"), "status": r.get("trackedDownloadState") or r.get("status"),
            "warn": r.get("trackedDownloadStatus") not in (None, "ok")}


@collector("sonarr", every=60, timeout=15, needs="apps.sonarr")
async def sonarr(ctx):
    app, queue, missing, cal = await arr_common(ctx, "sonarr", "NOOK_SONARR_KEY", 7)
    base = link(ctx.cfg, app["href"])
    slug = lambda s: f"{base}/series/{s['titleSlug']}" if s and s.get("titleSlug") else None
    q = [q_item(r, (r.get("series") or {}).get("title"),
                f"S{(r.get('episode') or {}).get('seasonNumber', 0):02d}E{(r.get('episode') or {}).get('episodeNumber', 0):02d}",
                slug(r.get("series")))
         for r in queue.get("records", [])]
    up = [{"title": (e.get("series") or {}).get("title"),
           "sub": f"S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d} · {e.get('title') or ''}".strip(" ·"),
           "at": e.get("airDateUtc"), "has": e.get("hasFile"), "href": slug(e.get("series")),
           "poster": poster((e.get("series") or {}).get("images"))} for e in cal][:10]
    return {"queue": q, "queued": queue.get("totalRecords", 0), "missing": missing.get("totalRecords", 0),
            "upcoming": up, "href": base, "queue_href": f"{base}/activity/queue", "missing_href": f"{base}/wanted/missing"}


@collector("radarr", every=60, timeout=15, needs="apps.radarr")
async def radarr(ctx):
    app, queue, missing, cal = await arr_common(ctx, "radarr", "NOOK_RADARR_KEY", 30)
    base = link(ctx.cfg, app["href"])
    slug = lambda m: f"{base}/movie/{m['titleSlug']}" if m and m.get("titleSlug") else None
    q = [q_item(r, (r.get("movie") or {}).get("title"), str((r.get("movie") or {}).get("year") or ""),
                slug(r.get("movie")))
         for r in queue.get("records", [])]
    up = []
    lo = iso(datetime.now(timezone.utc) - timedelta(hours=12))
    for m in cal:
        dates = [(k, m.get(k)) for k in ("digitalRelease", "physicalRelease", "inCinemas")
                 if m.get(k) and m[k] >= lo]
        if not dates:
            continue
        kind, at = min(dates, key=lambda kv: kv[1])
        up.append({"title": m.get("title"), "sub": {"digitalRelease": "digital", "physicalRelease": "disc",
                   "inCinemas": "cinemas"}[kind], "at": at, "has": m.get("hasFile"), "href": slug(m),
                   "poster": poster(m.get("images"))})
    up.sort(key=lambda u: u["at"])
    return {"queue": q, "queued": queue.get("totalRecords", 0), "missing": missing.get("totalRecords", 0),
            "upcoming": up[:8], "href": base, "queue_href": f"{base}/activity/queue", "missing_href": f"{base}/wanted/missing"}


@collector("prowlarr", every=300, needs="apps.prowlarr")
async def prowlarr(ctx):
    app = ctx.cfg["apps"]["prowlarr"]
    hdr = {"X-Api-Key": env("NOOK_PROWLARR_KEY")}
    idx, status = await asyncio.gather(ctx.get(f"{app['url']}/api/v1/indexer", hdr),
                                       ctx.get(f"{app['url']}/api/v1/indexerstatus", hdr))
    names = {i["id"]: i.get("name") for i in idx}
    now = iso(datetime.now(timezone.utc))
    failing = [{"name": names.get(s["indexerId"], f"#{s['indexerId']}"), "until": s.get("disabledTill")}
               for s in status if (s.get("disabledTill") or "") > now]
    enabled = [i for i in idx if i.get("enable")]
    return {"total": len(idx), "enabled": len(enabled), "failing": failing, "href": link(ctx.cfg, app["href"]),
            "indexers_href": f"{link(ctx.cfg, app['href'])}/indexers"}


@collector("gluetun", every=60, needs="apps.gluetun")
async def gluetun(ctx):
    app = ctx.cfg["apps"]["gluetun"]
    ip = await ctx.get(f"{app['url']}/v1/publicip/ip", timeout=5)
    return {"up": True, "public_ip": ip.get("public_ip") or None, "href": link(ctx.cfg, app["href"])}


@collector("publicip", every=600, timeout=10, needs="public_ip")
async def publicip(ctx):
    return await ctx.get("https://api.ipify.org?format=json")


def build_collectors(cfg):
    """The registered collectors whose `needs` is configured, plus per-host ones."""
    out = [c for needs, c in _registry if needs is None or enabled(cfg, needs)]
    for h in cfg.get("hosts") or []:
        out += build_host_collectors(h)
    return out


# ---------------------------------------------------------------- upkeep
def docker_hosts(cfg):
    """[{name, url, restart}] from config docker.hosts (Docker API URLs, ideally read-only socket proxies)."""
    return [{"name": h.get("name") or h["url"], "url": h["url"].rstrip("/"), "restart": bool(h.get("restart"))}
            for h in ((cfg.get("docker") or {}).get("hosts") or []) if h.get("url")]


@collector("containers", every=30, needs="docker.hosts")
async def containers(ctx):
    """Docker containers on every configured host (through docker-socket-proxy; restart only where allowed)."""
    async def one(host, base, can_restart):
        try:
            rows = await ctx.get(f"{base}/containers/json", params={"all": "1"}, timeout=6)
        except Exception as e:
            return host, {"error": str(e)[:80] or type(e).__name__}
        out = []
        for c in rows:
            st = c.get("Status") or ""
            health = (c.get("Health") or {}).get("Status") if isinstance(c.get("Health"), dict) else None
            # Docker keeps the last health result on stopped containers; only running ones count.
            health = None if health in ("none", "") or c.get("State") != "running" else health
            if not health:
                m = re.search(r"\((healthy|unhealthy|health: starting)\)", st)
                health = m.group(1).replace("health: ", "") if m else None
            m = re.search(r"Exited \((\d+)\)", st)
            out.append({
                "name": (c.get("Names") or ["?"])[0].lstrip("/"),
                "project": (c.get("Labels") or {}).get("com.docker.compose.project"),
                "state": c.get("State"), "health": health,
                "exit": int(m.group(1)) if m else None,
                "status": re.sub(r"\s*\((?:un)?healthy\)|\s*\(health: starting\)", "", st),
                "recent": bool(re.search(r"second|minute|hour", st)) if m else None,
            })
        out.sort(key=lambda c: (c["state"] != "running", c["project"] or "~", c["name"]))
        return host, {"list": out, "running": sum(c["state"] == "running" for c in out),
                      "unhealthy": [c["name"] for c in out if c["health"] == "unhealthy"],
                      "restarting": [c["name"] for c in out if c["state"] == "restarting"],
                      "failed": [c["name"] for c in out if c["state"] == "exited" and c["exit"] not in (0, None)],
                      "can_restart": can_restart}
    res = await asyncio.gather(*(one(h["name"], h["url"], h["restart"]) for h in docker_hosts(ctx.cfg)))
    data = dict(res)
    if all("error" in v for v in data.values()):
        raise RuntimeError("no docker host reachable")
    ui = (ctx.cfg.get("docker") or {}).get("ui") or {}
    return {"hosts": data, "ui": link(ctx.cfg, ui.get("url")), "ui_name": ui.get("name") or "docker"}



@collector("backrest", every=120, needs="apps.backrest")
async def backrest(ctx):
    """Backrest (restic UI) plan summaries. Basic auth from NOOK_BACKREST_USER / NOOK_BACKREST_PASS."""
    app = ctx.cfg["apps"]["backrest"]
    base, ignore = app["url"], set(app.get("ignore_plans") or [])
    auth = aiohttp.BasicAuth(env("NOOK_BACKREST_USER"), env("NOOK_BACKREST_PASS"))
    async with ctx.http.post(f"{base}/v1.Backrest/GetSummaryDashboard", json={}, auth=auth,
                             timeout=aiohttp.ClientTimeout(total=10)) as r:
        r.raise_for_status()
        d = await r.json(content_type=None)
    plans = []
    for p in d.get("planSummaries", []):
        if p.get("id") in ignore:
            continue
        rb = p.get("recentBackups") or {}
        runs = sorted(zip(rb.get("timestampMs", []), rb.get("status", []), rb.get("bytesAdded", []),
                          rb.get("durationMs", [])), key=lambda x: int(x[0]), reverse=True)
        failed = sum(int(sc.get("count", 0)) for h in p.get("historyLast30days", [])
                     for sc in h.get("statusCounts", []) if "SUCCESS" not in (sc.get("status") or ""))
        last = runs[0] if runs else None
        plans.append({
            "id": p.get("id"), "ok30": int(p.get("backupsSuccessLast30days") or 0), "failed30": failed,
            "next": int(p.get("nextBackupTimeMs") or 0) / 1000 or None,
            "protected": int(p.get("protectedBytes") or 0), "added30": int(p.get("bytesAddedLast30days") or 0),
            "last_at": int(last[0]) / 1000 if last else None,
            "last_status": (last[1] or "").replace("STATUS_", "").lower() if last else None,
            "last_added": int(last[2] or 0) if last else None,
            "recent": [(r[1] or "").replace("STATUS_", "").lower() for r in runs[:12]][::-1],
        })
    return {"plans": plans, "href": link(ctx.cfg, app["href"])}


# ------------------------------------------------------------------ home
@collector("babybuddy", every=60, needs="apps.babybuddy")
async def babybuddy(ctx):
    """Baby Buddy: last feed / diaper / sleep, running timers and a 24 h timeline (NOOK_BABYBUDDY_TOKEN)."""
    app = ctx.cfg["apps"]["babybuddy"]
    base = app["url"]
    hdr = {"Authorization": f"Token {env('NOOK_BABYBUDDY_TOKEN')}"}
    api = lambda path, **p: ctx.get(f"{base}/api/{path}/", hdr, params=p)
    kids, feeds, changes, sleeps, timers = await asyncio.gather(
        api("children"), api("feedings", limit="40", ordering="-start"),
        api("changes", limit="40", ordering="-time"), api("sleep", limit="10", ordering="-start"),
        api("timers", limit="10"))
    now = datetime.now(timezone.utc)
    since = lambda iso_s: (now - datetime.fromisoformat(iso_s)).total_seconds() if iso_s else None
    day = lambda rows, key: sum(1 for r in rows if (since(r.get(key)) or 1e9) < 86400)
    gap_min = app.get("feed_gap_min")
    bundles = feed_bundles(feeds.get("results", []), FEED_GAP_MIN if gap_min is None else gap_min)
    fb = bundles[0] if bundles else None
    c = (changes.get("results") or [{}])[0]
    s = (sleeps.get("results") or [{}])[0]
    kid = (kids.get("results") or [{}])[0]
    href = link(ctx.cfg, app["href"])
    # a running timer named like a feed = feeding right now (Baby Buddy only writes the feeding when it stops)
    ft = next((t for t in timers.get("results", []) if FEED_TIMER.search(t.get("name") or "")), None)
    return {
        "child": kid.get("first_name"), "birth": kid.get("birth_date"),
        # A "feed" = one session: feedings closer together than feed_gap_min count as one. Time since = its first start.
        "feed": {"ago": since(fb["start"]), "ended_ago": since(fb["end"]), "sides": fb["sides"],
                 "type": fb["type"], "minutes": fb["minutes"], "amount": fb["amount"]} if fb else None,
        "change": {"ago": since(c.get("time")), "wet": c.get("wet"), "solid": c.get("solid")} if c else None,
        "sleep": {"ago": since(s.get("end")), "duration": s.get("duration"), "nap": s.get("nap"),
                  "asleep": bool(s) and not s.get("end")} if s else None,
        "feeds24": sum(1 for b in bundles if (since(b["start"]) or 1e9) < 86400),
        "sides24": day(feeds.get("results", []), "start"), "changes24": day(changes.get("results", []), "time"),
        "timers": [{"name": t.get("name"), "ago": since(t.get("start"))} for t in timers.get("results", []) if t is not ft],
        "feeding": {"since": datetime.fromisoformat(ft["start"]).timestamp(), "name": ft.get("name"),
                    "gap": (datetime.fromisoformat(ft["start"]) - datetime.fromisoformat(fb["start"])).total_seconds() if fb else None}
                   if ft and ft.get("start") else None,
        # last 24 h as seconds-ago, for the timeline strip
        "tl": {"feeds": [[since(b["start"]), since(b["end"])] for b in bundles if (since(b["start"]) or 1e9) < 86400],
               "changes": [[since(r.get("time")), bool(r.get("solid"))] for r in changes.get("results", [])
                           if (since(r.get("time")) or 1e9) < 86400],
               "sleeps": [[since(r.get("start")), since(r.get("end")) if r.get("end") else 0] for r in sleeps.get("results", [])
                          if (since(r.get("end")) if r.get("end") else 0) < 86400]},
        "href": href, "links": {k: f"{href}/{k}/" for k in ("feedings", "changes", "sleep", "timers")},
        # Baby Buddy Companion (iOS, github.com/kguy18/babybuddyios) registers babybuddy://;
        # its DeepLinkRouter handles home and day/<feeding|change|sleep> (that kind's day timeline).
        # Off with apps.babybuddy.ios_app: false.
        "app": None if app.get("ios_app") is False else {"home": "babybuddy://home", "feedings": "babybuddy://day/feeding",
                "changes": "babybuddy://day/change", "sleep": "babybuddy://day/sleep", "timers": "babybuddy://home"},
    }


FEED_GAP_MIN = 15   # default apps.babybuddy.feed_gap_min: feedings closer together than this count as one session
FEED_TIMER = re.compile(r"feed|nurs|breast|bottle", re.I)


def feed_bundles(rows, gap_min=FEED_GAP_MIN):
    """Group Baby Buddy feedings into sessions (newest first): feedings closer together than `gap_min`
    minutes (one ending, the next starting) count as one session. Each: start, end, sides, minutes."""
    gap = float(gap_min) * 60
    parse = lambda x: datetime.fromisoformat(x) if x else None
    out = []
    for r in sorted(rows, key=lambda r: r.get("start") or ""):
        st, en = parse(r.get("start")), parse(r.get("end")) or parse(r.get("start"))
        if not st:
            continue
        side = {"left breast": "left", "right breast": "right", "both breasts": "both",
                "bottle": "bottle"}.get((r.get("method") or "").lower(), r.get("method") or r.get("type") or "feed")
        b = out[-1] if out else None
        if b and (st - b["_end"]).total_seconds() <= gap:
            b["_end"] = max(b["_end"], en)
            b["sides"].append(side)
            b["amount"] += r.get("amount") or 0
        else:
            out.append({"_start": st, "_end": en, "sides": [side], "type": r.get("type"), "amount": r.get("amount") or 0})
    for b in out:
        b["start"], b["end"] = b.pop("_start").isoformat(), b.pop("_end").isoformat()
        b["minutes"] = round((datetime.fromisoformat(b["end"]) - datetime.fromisoformat(b["start"])).total_seconds() / 60)
    return out[::-1]


WMO = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "fog", 48: "fog",
       51: "drizzle", 53: "drizzle", 55: "drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
       61: "rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
       71: "snow", 73: "snow", 75: "heavy snow", 77: "snow", 80: "showers", 81: "showers",
       82: "heavy showers", 85: "snow showers", 86: "snow showers", 95: "thunderstorms",
       96: "thunderstorms", 99: "thunderstorms"}


@collector("weather", every=900, timeout=12, needs="weather.lat")
async def weather(ctx):
    return await weather_for(ctx, ctx.cfg.get("weather") or {})


def wx_key(w):
    return f"{float(w['lat']):.2f},{float(w['lon']):.2f}"


@collector("weather.x", every=900, timeout=40, needs="weather.lat")
async def weather_x(ctx):
    """Weather for every other city a profile picked, keyed "lat,lon" (the page picks its own)."""
    home = ctx.cfg.get("weather") or {}
    want = {}
    for p in (getattr(ctx, "profiles", None) and ctx.profiles.all() or {}).values():
        w = p.get("weather")
        if w and w.get("lat") is not None and wx_key(w) != wx_key(home):
            want[wx_key(w)] = {**home, **w}
    out = {}
    for k, w in want.items():
        try:
            out[k] = await weather_for(ctx, w)
        except Exception:
            pass
    return out


async def weather_for(ctx, w):
    """Open-Meteo forecast (free, no key). unit: celsius (default) or fahrenheit."""
    f = w.get("unit") == "fahrenheit"
    d = await ctx.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": str(w.get("lat")), "longitude": str(w.get("lon")), "timezone": "auto",
        "temperature_unit": "fahrenheit" if f else "celsius", "wind_speed_unit": "mph" if f else "kmh", "forecast_days": "6",
        "current": "temperature_2m,apparent_temperature,weather_code,is_day,wind_speed_10m,precipitation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "hourly": "temperature_2m,precipitation_probability", "forecast_hours": "12"}, timeout=10)
    cur, day, hr = d.get("current", {}), d.get("daily", {}), d.get("hourly", {})
    return {
        "place": w.get("name"), "unit": "°F" if f else "°C",
        "temp": cur.get("temperature_2m"), "feels": cur.get("apparent_temperature"),
        "code": cur.get("weather_code"), "text": WMO.get(cur.get("weather_code"), ""), "day": cur.get("is_day"),
        "wind": cur.get("wind_speed_10m"),
        "days": [{"date": day["time"][i], "code": day["weather_code"][i], "text": WMO.get(day["weather_code"][i], ""),
                  "hi": day["temperature_2m_max"][i], "lo": day["temperature_2m_min"][i],
                  "rain": day["precipitation_probability_max"][i]} for i in range(len(day.get("time", [])))],
        "sunrise": (day.get("sunrise") or [None])[0], "sunset": (day.get("sunset") or [None])[0],
        "hours": [{"t": hr["time"][i], "temp": hr["temperature_2m"][i], "rain": hr["precipitation_probability"][i]}
                  for i in range(len(hr.get("time", [])))],
        "href": w.get("href") or f"https://www.windy.com/?{w.get('lat')},{w.get('lon')},9",
    }


@collector("tailscale", every=60, needs="tailscale")
async def tailscale(ctx):
    """Tailnet devices via the host's tailscaled LocalAPI (its socket mounted read-only)."""
    tcfg = ctx.cfg["tailscale"] if isinstance(ctx.cfg["tailscale"], dict) else {}
    conn = aiohttp.UnixConnector(path=tcfg.get("socket") or "/var/run/tailscale/tailscaled.sock")
    async with aiohttp.ClientSession(connector=conn) as s:
        async with s.get("http://local-tailscaled.sock/localapi/v0/status",
                         timeout=aiohttp.ClientTimeout(total=5)) as r:
            r.raise_for_status()
            d = await r.json(content_type=None)
    now = datetime.now(timezone.utc)
    servers = set(tcfg.get("servers") or [])

    def dev(p, me=False):
        exp = p.get("KeyExpiry")
        days = (datetime.fromisoformat(exp.replace("Z", "+00:00")) - now).total_seconds() / 86400 if exp else None
        seen = p.get("LastSeen")
        seen_ago = (now - datetime.fromisoformat(seen.replace("Z", "+00:00"))).total_seconds() \
            if seen and not seen.startswith("0001") else None
        # iOS reports HostName "localhost"; the MagicDNS label is the real device name
        name = (p.get("DNSName") or "").split(".")[0] or p.get("HostName")
        return {"name": name, "dns": (p.get("DNSName") or "").rstrip("."), "os": p.get("OS"),
                "online": True if me else bool(p.get("Online")), "seen_ago": seen_ago,
                "key_days": round(days, 1) if days is not None else None, "server": name in servers,
                "ip": (p.get("TailscaleIPs") or [None])[0], "me": me}
    devs = [dev(d["Self"], True)] + [dev(p) for p in (d.get("Peer") or {}).values()]
    devs.sort(key=lambda x: (not x["server"], not x["online"], x["name"] or ""))
    return {"devices": devs, "admin": "https://login.tailscale.com/admin/machines"}



# ---------------------------------------------------------------- games
@collector("gameserver", every=5, idle_every=15, needs="game_server.url")
async def gameserver(ctx):
    """Who's on a game server, from a small status sidecar that follows the server's log.
    GET <game_server.url>/status returns (see README, "Game server"):
      {server: {state: up|down|unknown, status, world, version, build, build_updated, started,
                last_save, cpu_pct, mem}, players: [{name, online, since, last_seen, sessions,
                total_s, week_s}], online_now, capacity, today: {play_s, players}, peak: {n}}"""
    c = ctx.cfg["game_server"]
    d = await ctx.get(f"{c['url'].rstrip('/')}/status", timeout=5)
    d.pop("generated", None)   # unchanged data -> no re-render
    d["name"] = c.get("name") or "game server"
    d["where"] = c.get("host") or ""
    return d
