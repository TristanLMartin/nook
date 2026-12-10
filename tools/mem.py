#!/usr/bin/env python3
"""Measure how much memory a nook tab holds and whether it grows: JS heap, DOM nodes, listeners,
plus the renderer's RSS (from /proc), sampled over a window. Same Playwright image as perf.py:

  docker run --rm --network host --ipc=host -v "$PWD/tools":/tool:ro \
    mcr.microsoft.com/playwright/python:v1.49.1-noble \
    sh -c 'pip -q install playwright==1.49.1 >/dev/null 2>&1; python3 /tool/mem.py [URL] [SECONDS] [desktop|phone]'
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8088/"
SECS = int(sys.argv[2]) if len(sys.argv) > 2 else 120
MODE = sys.argv[3] if len(sys.argv) > 3 else "desktop"
PAGE = os.sysconf("SC_PAGE_SIZE")


def rss():
    """MB of RSS per Chromium process type (renderer, gpu, browser, other)."""
    out = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read()
            if b"chrom" not in cmd:
                continue
            with open(f"/proc/{pid}/statm") as f:
                mb = int(f.read().split()[1]) * PAGE / 2**20
        except OSError:
            continue
        kind = "browser"
        for k in (b"renderer", b"gpu-process", b"utility"):
            if b"--type=" + k in cmd:
                kind = k.decode()
        out[kind] = out.get(kind, 0) + mb
    return out


async def sample(cdp, label):
    await cdp.send("HeapProfiler.collectGarbage")
    m = {x["name"]: x["value"] for x in (await cdp.send("Performance.getMetrics"))["metrics"]}
    r = rss()
    print(f"{label:>6}  heap {m['JSHeapUsedSize'] / 2**20:6.1f}/{m['JSHeapTotalSize'] / 2**20:6.1f} MB  "
          f"nodes {int(m['Nodes']):6}  listeners {int(m['JSEventListeners']):5}  docs {int(m['Documents']):3}  "
          f"frames {int(m['Frames']):2}  renderer {r.get('renderer', 0):6.0f} MB  gpu {r.get('gpu-process', 0):5.0f} MB  "
          f"browser {r.get('browser', 0):5.0f} MB", flush=True)


async def main():
    vp, scale, mobile = (({"width": 390, "height": 844}, 3, True) if MODE == "phone"
                         else ({"width": 1440, "height": 900}, 2, False))
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(viewport=vp, device_scale_factor=scale, is_mobile=mobile, has_touch=mobile,
                                  color_scheme="dark")
        pg = await ctx.new_page()
        await pg.goto(URL, wait_until="domcontentloaded")
        cdp = await ctx.new_cdp_session(pg)
        await cdp.send("Performance.enable")
        await pg.wait_for_timeout(8000)
        await sample(cdp, "8s")
        step = max(10, SECS // 8)
        t = 8
        while t < SECS:
            await pg.wait_for_timeout(step * 1000)
            t += step
            await sample(cdp, f"{t}s")
        await b.close()


if __name__ == "__main__":
    asyncio.run(main())
