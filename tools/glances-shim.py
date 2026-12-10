#!/usr/bin/env python3
"""Glances shim on :61209, running on the host (not in Docker) so it sees the real mount table.

  /api/4/processlist   Glances' programlist sorted by CPU (dashboards such as Homepage and nook call processlist,
                       Glances 4.x renamed it to programlist)
  /api/fs[?skip=glob,glob]
                       local block-device filesystems with size/used/free (statvfs only:
                       superblock counters, no disk I/O, so it never wakes a sleeping drive),
                       plus ssd/hdd/nvme + model from sysfs. Network, fuse (mergerfs) and
                       /boot mounts are left out; ?skip= drops mount points matching the globs.
  /api/ci              self-hosted GitHub Actions runners on this box: per runner the
                       current/last job from its newest _diag/Worker_*.log (job, workflow, branch,
                       run, actor, current step, result) plus the CPU % (of the whole box) and
                       memory each runner's cgroup is using. Only reads log heads/tails and
                       world-readable cgroup counters; no token, no root.
  /api/cpu             total + per-core busy % from /proc/stat deltas since the previous call
                       (nook falls back to this when Glances returns an all-zero cpu sample,
                       which some pip/uv-installed Glances builds do every time)

Run it on each host next to Glances (as a systemd service, as the user that owns any CI runners) and
point that host's `procs:` in nook's config.yaml at http://<host>:61209. Settings (environment):
  SHIM_BIND        address to listen on (127.0.0.1: this machine only). Set it to the host's LAN/VPN
                   address (or 0.0.0.0) so nook can reach it from elsewhere; the shim has no auth, so
                   don't expose it beyond the network nook runs on.
  SHIM_PORT        listen port (61209)
  GLANCES_URL      local Glances (http://localhost:61208)
  SHIM_CI_DIRS     colon-separated globs of GitHub Actions runner dirs (~/actions-runner*, the folder
                   name GitHub's install instructions use)
  SHIM_CI_HOMES    folder name that holds the bind-mounted home of each containerised runner, one
                   sub-folder per runner named after it (<anywhere>/runner-homes/<runner name>); used
                   to match a runner running in a container to its cgroup (runner-homes)
  SHIM_VM_CGROUPS  colon-separated globs of per-container cgroup dirs for runners inside VM-isolated
                   containers, whose processes the host can't see; a dir counts for a runner when its
                   name is the runner name, optionally after a "<prefix>_" or "<prefix>-"
                   (/sys/fs/cgroup/kata*/*, Kata Containers' layout; empty = off)
"""

import calendar
import fnmatch
import glob
import re
import http.server
import json
import os
import threading
import time
import urllib.parse
import urllib.request

BIND = os.environ.get("SHIM_BIND", "127.0.0.1")
PORT = int(os.environ.get("SHIM_PORT", "61209"))
GLANCES_URL = os.environ.get("GLANCES_URL", "http://localhost:61208")
LOCAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "bcachefs"}
SKIP_PREFIX = ("/boot", "/snap", "/var/lib/docker", "/var/snap", "/run", "/sys", "/proc", "/dev")


def sysfs(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def disk_info(dev):
    """('ssd'|'hdd'|'nvme', model) for /dev/sda1, /dev/mapper/x ..."""
    name = os.path.basename(os.path.realpath(dev))
    blk = f"/sys/class/block/{name}"
    if not os.path.exists(blk):
        return None, None
    if os.path.exists(f"{blk}/partition"):
        name = os.path.basename(os.path.dirname(os.path.realpath(blk)))
        blk = f"/sys/class/block/{name}"
    model = sysfs(f"{blk}/device/model")
    if name.startswith("nvme"):
        return "nvme", model
    rot = sysfs(f"{blk}/queue/rotational")
    return ("hdd" if rot == "1" else "ssd" if rot == "0" else None), model


def filesystems(skip):
    out, seen = [], set()
    with open("/proc/self/mounts") as f:
        mounts = [line.split()[:3] for line in f]
    for dev, mnt, fstype in sorted(mounts, key=lambda m: len(m[1])):
        mnt = mnt.encode().decode("unicode_escape")
        if fstype not in LOCAL_FS or not dev.startswith("/dev/") or dev in seen:
            continue
        if mnt != "/" and mnt.startswith(SKIP_PREFIX):
            continue
        if any(fnmatch.fnmatch(mnt, g) for g in skip):
            continue
        try:
            st = os.statvfs(mnt)
        except OSError:
            continue
        seen.add(dev)
        size = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        free = st.f_bavail * st.f_frsize
        kind, model = disk_info(dev)
        out.append({"mnt": mnt, "dev": dev, "type": fstype, "size": size, "used": used, "free": free,
                    "pct": round(100 * used / (used + free), 1) if used + free else 0,
                    "kind": kind, "model": model})
    return out


_cpu = {"t": 0, "stat": None, "out": None}
_cpu_lock = threading.Lock()


def read_stat():
    rows = {}
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break
            p = line.split()
            v = [int(x) for x in p[1:9]]  # user..steal; guest is already inside user
            rows[p[0]] = (sum(v), v[3] + v[4])  # (total, idle + iowait)
    return rows


def cpu_usage():
    with _cpu_lock:
        now = time.monotonic()
        if _cpu["out"] is not None and now - _cpu["t"] < 1:
            return _cpu["out"]
        cur, prev = read_stat(), _cpu["stat"]
        if prev is None:
            prev = cur
            time.sleep(0.5)
            cur = read_stat()

        def busy(k):
            dt, di = cur[k][0] - prev[k][0], cur[k][1] - prev[k][1]
            return round(100 * (1 - di / dt), 1) if dt > 0 else 0.0

        cores = sorted((k for k in cur if k != "cpu"), key=lambda k: int(k[3:]))
        out = {"total": busy("cpu"), "percpu": [busy(k) for k in cores]}
        _cpu.update(t=now, stat=cur, out=out)
        return out


# runner directories (each holds .runner and _diag/Worker_*.log); runners in containers whose home is
# bind-mounted from <somewhere>/<SHIM_CI_HOMES>/<name> are also matched to their cgroup by that name
# (runner_cgroups)
CI_DIRS = [d for d in os.environ.get("SHIM_CI_DIRS", "~/actions-runner*").split(":") if d]
CI_HOMES = os.environ.get("SHIM_CI_HOMES", "runner-homes").strip("/") or "runner-homes"
CI_HOME_RE = re.compile(r"(?:^|[/\s])%s/([A-Za-z0-9._-]+)" % re.escape(CI_HOMES))
VM_CGROUPS = [g for g in os.environ.get("SHIM_VM_CGROUPS", "/sys/fs/cgroup/kata*/*").split(":") if g]
CTX_KEYS = ("workflow", "ref_name", "head_ref", "run_id", "run_number", "repository", "event_name", "actor")
_ci_head = {}   # worker log path -> fields parsed from its head (the job message), parsed once


def _ci_job(path):
    if path not in _ci_head:
        with open(path, "rb") as f:
            head = f.read(3_000_000).decode("utf-8", "replace")
        job = {k: m.group(1) for k in CTX_KEYS
               if (m := re.search(r'"k":\s*"%s",\s*"v":\s*"([^"]*)"' % k, head))}
        m = re.search(r'"jobDisplayName":\s*"([^"]*)"', head)
        job["job"] = m.group(1) if m else None
        if len(_ci_head) > 64:
            _ci_head.pop(next(iter(_ci_head)))
        _ci_head[path] = job
    return _ci_head[path]


_cg_last = {}   # cgroup dir -> (monotonic t, usage_usec)


def runner_cgroups():
    """(runner name -> its cgroup dirs, all VM cgroup dirs, VM dir name -> dir). Runners in containers via
    their Runner.Listener process (name from the <SHIM_CI_HOMES>/<name> bind mount), user-service runners
    via the runner dir's .runner; runners inside VM-isolated containers are matched later by the
    SHIM_VM_CGROUPS dir names (vm_cgroups_for)."""
    out, vm = {}, {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"Runner.Listener" not in f.read():
                    continue
            with open(f"/proc/{pid}/cgroup") as f:
                cg = "/sys/fs/cgroup" + f.read().strip().split(":", 2)[2]
            name = None
            try:
                with open(f"/proc/{pid}/mountinfo") as f:
                    m = CI_HOME_RE.search(f.read())
                name = m.group(1) if m else None
            except OSError:
                pass
            if not name:
                rdir = os.path.dirname(os.path.dirname(os.readlink(f"/proc/{pid}/exe")))
                with open(os.path.join(rdir, ".runner"), encoding="utf-8-sig") as f:
                    name = json.load(f).get("agentName")
            if name:
                out.setdefault(name, set()).add(cg)
        except (OSError, ValueError, IndexError):
            continue
    for d in (d for pat in VM_CGROUPS for d in glob.glob(pat)):
        if os.path.exists(os.path.join(d, "cpu.stat")):
            vm[os.path.basename(d)] = d
    return out, set(vm.values()), vm


def vm_cgroups_for(name, vm):
    """VM cgroup dirs belonging to runner `name`: dir name == name, or <prefix>_name / <prefix>-name."""
    return {d for base, d in vm.items() if base == name or re.fullmatch(r"[A-Za-z0-9.]+[_-]" + re.escape(name), base)}


def cg_usage(dirs, vm_dirs=frozenset()):
    """(cpu % of the whole machine since the last call, memory bytes) summed over cgroup dirs."""
    now, pct, mem, ncpu = time.monotonic(), 0.0, 0, os.cpu_count() or 1
    for d in dirs:
        try:
            with open(os.path.join(d, "memory.current")) as f:
                mem += int(f.read())
        except (OSError, ValueError):
            try:   # a VM-isolated container's leaf cgroup may have no memory controller; its parent
                   # holds only that VM (unless it is the runtime's shared "overhead" group)
                with open(os.path.join(os.path.dirname(d), "memory.current")) as f:
                    mem += int(f.read()) if d in vm_dirs and "overhead" not in d else 0
            except (OSError, ValueError):
                pass
        try:
            with open(os.path.join(d, "cpu.stat")) as f:
                usec = int(f.readline().split()[1])
        except (OSError, ValueError, IndexError):
            continue
        last = _cg_last.get(d)
        _cg_last[d] = (now, usec)
        if last and now > last[0]:
            pct += 100 * (usec - last[1]) / ((now - last[0]) * 1e6 * ncpu)
    return round(max(pct, 0), 1), mem


def ci_runners():
    out, now = [], time.time()
    dirs = sorted({d for pat in CI_DIRS for d in glob.glob(os.path.expanduser(pat)) if os.path.isdir(d)})
    for d in dirs:
        diag = os.path.join(d, "_diag") if os.path.isdir(os.path.join(d, "_diag")) else d
        try:
            logs = sorted(glob.glob(os.path.join(diag, "Worker_*.log")), key=os.path.getmtime)
        except OSError:
            continue
        if not logs and not os.path.exists(os.path.join(d, ".runner")):
            continue
        name, repo = os.path.basename(d), None
        try:
            with open(os.path.join(d, ".runner"), encoding="utf-8-sig") as f:
                meta = json.load(f)
            name = meta.get("agentName") or name
            repo = (meta.get("gitHubUrl") or "").replace("https://github.com/", "") or None
        except (OSError, ValueError):
            pass
        row = {"name": name, "repo": repo, "busy": False}
        if logs:
            path = logs[-1]
            try:
                st = os.stat(path)
                with open(path, "rb") as f:
                    f.seek(max(0, st.st_size - 65536))
                    tail = f.read().decode("utf-8", "replace")
                job = _ci_job(path)
            except OSError:
                out.append(row)
                continue
            done = "Job completed." in tail
            steps = re.findall(r"Processing step: DisplayName='([^']*)'", tail)
            res = re.findall(r"Job result after all job steps finish: (\w+)", tail)
            m = re.search(r"Worker_(\d{8}-\d{6})-utc", path)
            started = calendar.timegm(time.strptime(m.group(1), "%Y%m%d-%H%M%S")) if m else None
            repo = job.get("repository") or repo
            row.update({
                "repo": repo, "busy": not done and now - st.st_mtime < 3 * 3600,
                "job": job.get("job"), "workflow": job.get("workflow"),
                "branch": job.get("head_ref") or job.get("ref_name"), "run": job.get("run_number"),
                "actor": job.get("actor"), "event": job.get("event_name"),
                "step": steps[-1] if steps and not done else None,
                "result": res[-1].lower() if res and done else None,
                "started": started, "ended": st.st_mtime if done else None,
                "url": f"https://github.com/{repo}/actions/runs/{job['run_id']}" if repo and job.get("run_id") else None,
            })
        out.append(row)
    cgs, vm_dirs, vm = runner_cgroups()
    for row in out:
        dirs = cgs.get(row["name"], set()) | vm_cgroups_for(row["name"], vm)
        if dirs:
            row["cpu"], row["mem"] = cg_usage(dirs, vm_dirs)
    return out


class ShimHandler(http.server.BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        try:
            if url.path.startswith("/api/4/processlist"):
                with urllib.request.urlopen(f"{GLANCES_URL}/api/4/programlist", timeout=5) as r:
                    data = json.load(r)
                if isinstance(data, list):
                    data.sort(key=lambda x: x.get("cpu_percent", 0), reverse=True)
                self.reply(200, json.dumps(data).encode())
            elif url.path == "/api/ci":
                self.reply(200, json.dumps(ci_runners()).encode())
            elif url.path == "/api/cpu":
                self.reply(200, json.dumps(cpu_usage()).encode())
            elif url.path == "/api/fs":
                q = urllib.parse.parse_qs(url.query)
                skip = [g for v in q.get("skip", []) for g in v.split(",") if g]
                self.reply(200, json.dumps(filesystems(skip)).encode())
            else:
                self.reply(404, b"not found", "text/plain")
        except Exception as e:
            self.reply(500, str(e).encode(), "text/plain")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer((BIND, PORT), ShimHandler).serve_forever()
