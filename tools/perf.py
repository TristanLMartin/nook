#!/usr/bin/env python3
"""Measure how hard nook works an idle browser tab: total Chromium CPU (all processes, from /proc)
plus main-thread task/style/layout time, over a quiet window after load. Runs in the same
Playwright image as shot.py:

  docker run --rm --network host --ipc=host -v "$PWD/tools":/tool:ro \
    mcr.microsoft.com/playwright/python:v1.49.1-noble \
    sh -c 'pip -q install playwright==1.49.1 >/dev/null 2>&1; python3 /tool/perf.py [URL] [SECONDS]'

Variants isolate the cost: "reduced" = prefers-reduced-motion (all CSS animation off),
"nolive" = /api/events blocked (no live updates).
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8088/"
SECS = int(sys.argv[2]) if len(sys.argv) > 2 else 20
TICK = os.sysconf("SC_CLK_TCK")


def chrome_cpu():
    tot = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"chrom" not in f.read():
                    continue
            with open(f"/proc/{pid}/stat") as f:
                st = f.read().rsplit(")", 1)[1].split()
            tot += int(st[11]) + int(st[12])
        except OSError:
            continue
    return tot / TICK


async def run(p, name, vp, scale, mobile, reduced=False, nolive=False):
    b = await p.chromium.launch()
    ctx = await b.new_context(viewport=vp, device_scale_factor=scale, is_mobile=mobile, has_touch=mobile,
                              color_scheme="dark", reduced_motion="reduce" if reduced else "no-preference")
    pg = await ctx.new_page()
    if nolive:
        await pg.route("**/api/events", lambda r: r.abort())
    await pg.goto(URL, wait_until="domcontentloaded")
    await pg.wait_for_timeout(6000)
    cdp = await ctx.new_cdp_session(pg)
    await cdp.send("Performance.enable")
    m0 = {m["name"]: m["value"] for m in (await cdp.send("Performance.getMetrics"))["metrics"]}
    c0 = chrome_cpu()
    await pg.wait_for_timeout(SECS * 1000)
    c1 = chrome_cpu()
    m1 = {m["name"]: m["value"] for m in (await cdp.send("Performance.getMetrics"))["metrics"]}
    d = lambda k: m1.get(k, 0) - m0.get(k, 0)
    print(f"{name:<22} cpu {100 * (c1 - c0) / SECS:5.1f}%  main-thread {100 * d('TaskDuration') / SECS:5.1f}%  "
          f"script {1000 * d('ScriptDuration') / SECS:6.1f}ms/s  style {d('RecalcStyleCount') / SECS:5.1f}/s "
          f"({1000 * d('RecalcStyleDuration') / SECS:5.1f}ms/s)  layout {d('LayoutCount') / SECS:5.1f}/s "
          f"({1000 * d('LayoutDuration') / SECS:5.1f}ms/s)", flush=True)
    await b.close()


async def main():
    desk = ({"width": 1440, "height": 900}, 1, False)
    phone = ({"width": 390, "height": 844}, 2, True)
    async with async_playwright() as p:
        await run(p, "desktop", *desk)
        await run(p, "desktop reduced", *desk, reduced=True)
        await run(p, "desktop nolive", *desk, nolive=True)
        await run(p, "desktop reduced+nolive", *desk, reduced=True, nolive=True)
        await run(p, "phone", *phone)


if __name__ == "__main__":
    asyncio.run(main())
