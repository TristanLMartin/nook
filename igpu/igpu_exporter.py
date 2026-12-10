#!/usr/bin/env python3
"""Tiny Intel iGPU exporter for nook.

Runs `intel_gpu_top -J` forever, keeps the latest sample, and serves it as
JSON on :8089 (GET /). Restarts intel_gpu_top if it exits. Needs /dev/dri and
CAP_PERFMON (needed when the host sets kernel.perf_event_paranoid above 2).
"""
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8089
INTERVAL_MS = 2000

latest = {"ok": False, "error": "starting", "ts": 0}
lock = threading.Lock()


def summarize(sample):
    eng = sample.get("engines", {})
    busy = lambda name: round(eng.get(name, {}).get("busy", 0.0), 1)
    return {
        "ok": True,
        "ts": time.time(),
        "render": busy("Render/3D"),
        "video": busy("Video"),           # QSV decode/encode (Jellyfin)
        "enhance": busy("VideoEnhance"),  # scaling / tone-mapping
        "blitter": busy("Blitter"),
        "freq_mhz": round(sample.get("frequency", {}).get("actual", 0.0)),
        "rc6": round(sample.get("rc6", {}).get("value", 100.0), 1),
        "power_gpu_w": round(sample.get("power", {}).get("GPU", 0.0), 2),
        "power_pkg_w": round(sample.get("power", {}).get("Package", 0.0), 2),
    }


def reader():
    global latest
    while True:
        try:
            proc = subprocess.Popen(
                ["intel_gpu_top", "-J", "-s", str(INTERVAL_MS), "-o", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            buf, depth, first = [], 0, True
            # The output is a stream of pretty-printed objects inside an
            # unterminated array, so split on brace depth.
            for line in proc.stdout:
                for ch in line:
                    if ch == "{":
                        depth += 1
                    if depth:
                        buf.append(ch)
                    if ch == "}":
                        depth -= 1
                        if depth == 0:
                            obj = json.loads("".join(buf))
                            buf = []
                            if first:  # first sample covers a tiny period
                                first = False
                                continue
                            with lock:
                                latest = summarize(obj)
            err = proc.stderr.read().strip()[-300:]
            proc.wait()
            with lock:
                latest = {"ok": False, "error": err or f"exit {proc.returncode}", "ts": time.time()}
        except Exception as e:  # keep the exporter alive no matter what
            with lock:
                latest = {"ok": False, "error": str(e), "ts": time.time()}
        time.sleep(5)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        with lock:
            body = json.dumps(latest).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


threading.Thread(target=reader, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
