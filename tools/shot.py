#!/usr/bin/env python3
"""Screenshot nook at desktop (1440), monitor (1920), phone (390 @2x) and small phone (360 @2x) widths, and report
horizontal overflow + JS errors. Runs inside the Playwright image:

  docker run --rm --network host --ipc=host -v "$PWD/tools":/tool:ro -v "$OUT":/out \
    mcr.microsoft.com/playwright/python:v1.49.1-noble \
    sh -c 'pip -q install playwright==1.49.1 >/dev/null 2>&1; python3 /tool/shot.py [URL] [WAIT_MS]'

"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8088/"
WAIT = int(sys.argv[2]) if len(sys.argv) > 2 else 15000
OVERFLOW_JS = """(() => {
  const clipped = e => { for (let p = e.parentElement; p && p !== document.body; p = p.parentElement)
    if (getComputedStyle(p).overflowX !== 'visible') return true; return false; };
  return [...document.querySelectorAll('body *')]
    .filter(e => e.getBoundingClientRect().right > innerWidth + 1 && !clipped(e) && getComputedStyle(e).position !== 'fixed')
    .slice(0, 6).map(e => `${e.tagName}.${e.getAttribute('class')} [${(e.closest('[data-card]') || {}).dataset?.card}]`);
})()"""


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch()
        for name, vp, scale, mobile in [("desktop", {"width": 1440, "height": 900}, 1, False),
                                        ("monitor", {"width": 1920, "height": 1080}, 1, False),
                                        ("phone", {"width": 390, "height": 844}, 2, True),
                                        ("phone-small", {"width": 360, "height": 780}, 2, True)]:
            ctx = await b.new_context(viewport=vp, device_scale_factor=scale, is_mobile=mobile,
                                      has_touch=mobile, color_scheme="dark",
                                      timezone_id=os.environ.get("TZ", "UTC"), locale="en-US")
            pg = await ctx.new_page()
            pg.on("pageerror", lambda e, n=name: print(f"[{n}] JS ERROR {e}"))
            await pg.goto(URL, wait_until="domcontentloaded")
            await pg.wait_for_timeout(WAIT)
            sw = await pg.evaluate("document.documentElement.scrollWidth")
            print(f"[{name}] page width {sw} (viewport {vp['width']}) overflow: {await pg.evaluate(OVERFLOW_JS) or 'none'}")
            h = await pg.evaluate("document.documentElement.scrollHeight")
            if mobile:
                # Phones: one screenful at a time while scrolling, like a person sees it.
                # (A single 2x full-height viewport exceeds Chromium's ~16k px paint limit
                # and leaves blank, mis-laid-out regions.)
                step, i, y = vp["height"] - 120, 0, 0
                while y < h:
                    await pg.evaluate(f"window.scrollTo(0, {y})")
                    await pg.wait_for_timeout(450)
                    i += 1
                    await pg.screenshot(path=f"/out/nook-{name}-{i:02d}.png")
                    y += step
            else:
                # Grow the viewport instead of full_page stitching: stitching paints
                # the fixed starfield over one viewport of content.
                await pg.set_viewport_size({"width": vp["width"], "height": h})
                await pg.wait_for_timeout(1200)
                await pg.screenshot(path=f"/out/nook-{name}.png")
            await ctx.close()
        await b.close()

asyncio.run(main())
