#!/usr/bin/env python3
"""nook — a cozy homelab dashboard. One aiohttp process: collectors + SSE + static page."""
import asyncio
import ipaddress
import logging
import os
import re
import socket
import time
from collections import Counter
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver

import config
import guest
from alerts import Alerts
from profiles import ProfileError, Profiles, host_rules, parse_host
from collectors import Ctx, build_collectors, docker_hosts, env
from hub import Hub
from uptime import Uptime

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DATA_DIR = os.environ.get("NOOK_DATA", "/data")
PORT = int(os.environ.get("NOOK_PORT") or "8088")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("nook")


def viewer(request):
    """(profile id, profile, identity) of whoever is asking; "guest" = anyone not on a member host."""
    return request.app["profiles"].resolve(request)


def is_guest(request):
    return viewer(request)[0] == "guest"


def members_only(request):
    """Refuse the anonymous guest (see profiles.py): returns the caller's profile id otherwise."""
    pid = viewer(request)[0]
    if pid == "guest":
        raise web.HTTPForbidden(text="not available on the public view")
    return pid


# ------------------------------------------------------------------ request checks
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# The page loads nothing from elsewhere except remote posters (https), data: icons and the city search
# (Open-Meteo geocoding). Inline style attributes are used by the card templates; scripts never inline.
CSP = "; ".join((
    "default-src 'self'", "script-src 'self'", "style-src 'self' 'unsafe-inline'", "img-src 'self' data: https:",
    "font-src 'self'", "connect-src 'self' https://geocoding-api.open-meteo.com", "manifest-src 'self'",
    "worker-src 'self'", "form-action 'self' https://www.google.com", "frame-ancestors 'none'",
    "base-uri 'none'", "object-src 'none'"))
SECURITY_HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "same-origin"}


def request_hosts(request):
    """The host the browser addressed: Host, then the first X-Forwarded-Host / Forwarded host= a reverse
    proxy passed on (parsed; unparseable ones are dropped)."""
    h = request.headers
    out = [h.get("Host")]
    out.append((h.get("X-Forwarded-Host") or "").split(",")[0])
    m = re.search(r'(?:^|[;,\s])host=("[^"]*"|[^;,\s]*)', h.get("Forwarded") or "", re.I)
    out.append(m[1].strip('"') if m else None)
    return [hp for hp in map(parse_host, out) if hp]


def same_origin(request):
    """Was this sent by nook's own page? A browser names the page's origin in Origin on every POST /
    PUT / DELETE; it must be the host the request was made to. Without Origin, only
    Sec-Fetch-Site: same-origin counts."""
    origin = request.headers.get("Origin")
    if origin is None:
        return request.headers.get("Sec-Fetch-Site") == "same-origin"
    try:
        u = urlsplit(origin)
        oport = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return False
    o = parse_host(u.netloc)
    if u.scheme not in ("http", "https") or o is None or u.path or u.query:
        return False
    return any(hp[0] == o[0] and (hp[1] or oport) == oport for hp in request_hosts(request))


@web.middleware
async def csrf_guard(request, handler):
    """State-changing requests must be JSON from nook's own page: a cross-site form or fetch can't set
    Content-Type: application/json without a preflight, and can't fake Origin."""
    if request.method not in SAFE_METHODS:
        if request.content_type != "application/json":
            raise web.HTTPForbidden(text="application/json expected")
        if not same_origin(request):
            raise web.HTTPForbidden(text="cross-origin request refused")
    return await handler(request)


async def security_headers(request, response):
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)


MAX_SSE_PER_IP, MAX_SSE = 10, 200   # live streams per client address / in total


async def events(request):
    hub = request.app["hub"]
    as_guest = is_guest(request)
    open_ = request.app["sse"]
    ip = request.remote or "?"
    if open_[ip] >= MAX_SSE_PER_IP or sum(open_.values()) >= MAX_SSE:
        raise web.HTTPTooManyRequests(text="too many open streams", headers={"Retry-After": "30"})
    open_[ip] += 1
    q = asyncio.Queue(maxsize=500)
    q.guest = as_guest   # the hub sends this queue the redacted (guest) messages
    try:
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no"})
        await resp.prepare(request)
        hub.subs.add(q)
        await resp.write(f"event: snapshot\ndata: {hub.snapshot(guest=as_guest)}\n\n".encode())
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), 20)
                await resp.write(f"data: {msg}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        hub.subs.discard(q)
        open_[ip] -= 1
        if open_[ip] <= 0:
            del open_[ip]
    return resp


async def state(request):
    return web.Response(text=request.app["hub"].snapshot(guest=is_guest(request)), content_type="application/json")


async def index(request):
    return web.FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})


_img_cache = {}


async def jf_image(request):
    """Proxy Jellyfin posters for members (the guest view gets no poster ids)."""
    members_only(request)
    item = request.match_info["id"]
    if not re.fullmatch(r"[0-9a-f]{32}", item) or "jellyfin" not in request.app["cfg"]["apps"]:
        raise web.HTTPNotFound()
    hit = _img_cache.get(item)
    if not hit or time.time() - hit[0] > 3600:
        jf, hdr = request.app['cfg']['apps']['jellyfin']['url'], {"X-Emby-Token": env("NOOK_JELLYFIN_KEY")}
        http = request.app["http"]

        async def fetch(i):
            async with http.get(f"{jf}/Items/{i}/Images/Primary", params={"maxHeight": "288", "maxWidth": "288", "quality": "85"},
                                headers=hdr, timeout=aiohttp.ClientTimeout(total=20)) as r:
                return (time.time(), await r.read(), r.headers.get("Content-Type", "image/jpeg")) if r.status == 200 else None

        hit = await fetch(item)
        if hit is None:   # no image of its own (some episodes, recordings): try its series / parent
            try:
                async with http.get(f"{jf}/Items", params={"Ids": item, "Fields": "SeriesId,ParentId"}, headers=hdr,
                                    timeout=aiohttp.ClientTimeout(total=10)) as r:
                    it = ((await r.json()).get("Items") or [{}])[0]
            except Exception:
                it = {}
            for alt in (it.get("SeriesId"), it.get("ParentId")):
                if alt and re.fullmatch(r"[0-9a-f]{32}", alt) and (hit := await fetch(alt)):
                    break
        if hit is None:
            raise web.HTTPNotFound()
        if len(_img_cache) > 64:
            _img_cache.pop(next(iter(_img_cache)))
        _img_cache[item] = hit
    return web.Response(body=hit[1], content_type=hit[2], headers={"Cache-Control": "max-age=3600"})


# ------------------------------------------------------------------ profiles
GUEST_HOME_FIELDS = ("hidden", "order")   # no name, weather coordinates, shortcuts or email for guests


async def me(request):
    pid, prof, ident = viewer(request)
    home = request.app["profiles"].all()["home"]
    if pid == "guest":
        home = {k: home[k] for k in GUEST_HOME_FIELDS if k in home}
    return web.json_response({"id": pid, "profile": prof, "identity": ident, "home": home,
                              "can_choose": request.app["profiles"].can_choose(request)})


async def profiles_list(request):
    """The profile menu's list: members, plus visitors on a public host when the operator opted in
    with profiles.public_profiles (the same rule as picking a profile)."""
    if not request.app["profiles"].can_choose(request):
        members_only(request)
    return web.json_response(request.app["profiles"].listing())


async def profile_select(request):
    """Profile menu: pick an existing profile ({"id"}) or create one ({"new": name}); remembered in a
    year-long cookie for this browser."""
    from profiles import COOKIE
    profs = request.app["profiles"]
    if not profs.can_choose(request):
        raise web.HTTPForbidden(text="profiles can't be picked on the public view")
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="json body expected")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="json object expected")
    if body.get("new"):
        try:
            pid = profs.create(str(body["new"]).strip()[:40] or "friend")
        except ProfileError as e:
            raise web.HTTPConflict(text=str(e))
    else:
        pid = body.get("id")
        if pid not in profs.all() or pid == "guest":
            raise web.HTTPNotFound(text="no such profile")
    resp = web.json_response({"id": pid})
    resp.set_cookie(COOKIE, pid, max_age=365 * 86400, httponly=True, samesite="Lax",
                    secure=request.headers.get("X-Forwarded-Proto") == "https")
    return resp


async def me_save(request):
    pid = members_only(request)   # the guest view is shared by every anonymous visitor: read-only
    try:
        patch = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="json body expected")
    if not isinstance(patch, dict):
        raise web.HTTPBadRequest(text="json object expected")
    try:
        prof = request.app["profiles"].update(pid, patch)
    except ProfileError as e:
        raise web.HTTPBadRequest(text=str(e))
    for c in request.app["collectors"]:   # fetch a newly picked city now, not at the next tick
        if c.key == "weather.x":
            c.kick()
    return web.json_response({"id": pid, "profile": prof})


def img_kind(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b"<svg" in b[:500].lower():
        return "image/svg+xml"
    return None


# ------------------------------------------------------------------ outside fetches (SSRF guard)
# /api/linkinfo makes nook fetch a URL someone typed, plus icon URLs that page names. Those fetches may
# only reach public internet addresses: never loopback, private (LAN), link-local (cloud metadata),
# CGNAT (Tailscale) or other special ranges. Every hop is checked: the host is resolved first,
# redirects are followed by hand, and the session's resolver refuses private answers again at
# connect time (so a DNS answer that changes between check and connect gets nowhere).
class Blocked(ValueError):
    pass


# IPv6 ranges ipaddress may still call global: IPv4-compatible (::a.b.c.d, deprecated, routes to an IPv4
# address on some stacks) and site-local fec0::/10 (deprecated, still routed inside some networks)
NON_PUBLIC_V6 = (ipaddress.ip_network("::/96"), ipaddress.ip_network("fec0::/10"))


def public_addr(addr):
    try:
        ip = ipaddress.ip_address(str(addr).split("%")[0])
    except ValueError:
        return False
    if ip.version == 6:
        if any(ip in n for n in NON_PUBLIC_V6):
            return False
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo or (None, None))[1]
        if embedded is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast


async def check_public(host, port=443):
    """Raise Blocked unless every address `host` resolves to is a public one."""
    host = (host or "").strip("[]")
    if not host:
        raise Blocked("no host")
    try:
        ipaddress.ip_address(host.split("%")[0])
        addrs = [host]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise Blocked(f"can't resolve {host}")
        addrs = [i[4][0] for i in infos]
    if not addrs or not all(public_addr(a) for a in addrs):
        raise Blocked(f"{host} is not a public internet address")


class PublicResolver(AbstractResolver):
    """Resolver for the outside-fetch session: refuses names that resolve to non-public addresses."""

    def __init__(self):
        self._r = aiohttp.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        res = await self._r.resolve(host, port, family)
        if not res or not all(public_addr(r["host"]) for r in res):
            raise OSError(f"{host} is not a public internet address")
        return res

    async def close(self):
        await self._r.close()


async def fetch_public(http, url, headers, limit, timeout, hops=5):
    """GET a public URL (following up to `hops` redirects, each checked): (status, final url, body)."""
    for _ in range(hops + 1):
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise Blocked("not an http(s) link")
        await check_public(u.hostname, u.port or (443 if u.scheme == "https" else 80))
        async with http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout),
                            allow_redirects=False) as r:
            if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                url = urljoin(str(r.url), r.headers["Location"])
                continue
            body = b""
            async for chunk in r.content.iter_chunked(65536):
                body += chunk
                if len(body) >= limit:
                    break
            return r.status, str(r.url), body[:limit]
    raise Blocked("too many redirects")


async def link_info(request):
    """For the nav's "+ shortcut": a page's title and icon (as a data: URI, so the shortcut needs no
    further fetches — and isn't blocked by an auth proxy or mixed content)."""
    import base64
    from html import unescape
    members_only(request)   # nook fetches the page itself: not for anonymous visitors on a public URL
    url = (request.query.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    u = urlsplit(url)
    if not u.hostname:
        raise web.HTTPBadRequest(text="not a link")
    try:
        await check_public(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except Blocked as e:
        raise web.HTTPBadRequest(text=f"won't fetch that: {e}")
    http = request.app["http_out"]
    hdr = {"User-Agent": "Mozilla/5.0 (nook dashboard)", "Accept-Language": "en-US"}
    title, icons = None, []
    try:
        _, base, raw = await fetch_public(http, url, hdr, 600_000, 8)
        html = raw.decode("utf-8", "replace")
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        title = unescape(m.group(1)).strip()[:80] if m else None
        for tag in re.findall(r"<link\b[^>]*>", html, re.I):
            rel = (re.search(r'rel=["\']([^"\']+)', tag, re.I) or [None, ""])[1].lower()
            href = (re.search(r'href=["\']([^"\']+)', tag, re.I) or [None, None])[1]
            if href and "icon" in rel:
                size = re.search(r'sizes=["\'](\d+)', tag)
                icons.append((("apple-touch" in rel) * 1000 + (int(size.group(1)) if size else 32), urljoin(base, unescape(href))))
    except Exception:
        base = url
    icons = [h for _, h in sorted(icons, reverse=True)]
    icons += [urljoin(base, "/favicon.ico"), f"https://www.google.com/s2/favicons?domain={u.hostname}&sz=64"]
    icon = None
    for h in icons:
        if h.startswith("data:image/"):
            icon = h
            break
        try:
            status, _, body = await fetch_public(http, h, hdr, 300_000, 6)
            kind = img_kind(body)   # trust the bytes, not the Content-Type (sites serve HTML as "favicon.ico")
            if status == 200 and kind and len(body) < 300_000:
                icon = f"data:{kind};base64,{base64.b64encode(body).decode()}"
                break
        except Exception:
            continue
    if title and re.match(r"(just a moment|attention required|access denied|before you continue|sign in)", title, re.I):
        title = None   # bot-check / consent pages: their title isn't the site's
    generic = {"streams", "videos", "live", "about", "home", "featured", "index", "shorts", "playlists", "community", "standings"}
    seg = next((x for x in reversed(u.path.split("/")) if x and x.lower() not in generic), "").lstrip("@")
    name = (title or (seg if seg and not seg.endswith((".html", ".php")) else "") or u.hostname.removeprefix("www."))
    name = name.split(" | ")[0].split(" - ")[0].strip()[:40]
    return web.json_response({"url": url, "name": name, "icon": icon})


async def jf_users(request):
    members_only(request)
    app = request.app["cfg"]["apps"].get("jellyfin")
    if not app:
        return web.json_response([])
    async with request.app["http"].get(f"{app['url']}/Users", headers={"X-Emby-Token": env("NOOK_JELLYFIN_KEY")},
                                       timeout=aiohttp.ClientTimeout(total=8)) as r:
        users = await r.json()
    return web.json_response(sorted(u.get("Name") for u in users if not (u.get("Policy") or {}).get("IsDisabled")))


async def alert_test(request):
    members_only(request)
    ok = await request.app["alerts"].send("warning", "🧸 nook test alert", "If you can read this, alerts reach your phone.")
    return web.json_response({"sent": ok, "delivery": bool(request.app["alerts"].apprise)})


async def restart_container(request):
    """Restart one container through a docker host marked `restart: true` (its socket proxy must
    allow POST .../restart and nothing else; see dockerproxy/haproxy.cfg.template)."""
    members_only(request)
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="json body expected")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="json object expected")
    host, name = body.get("host"), body.get("name", "")
    dh = next((h for h in docker_hosts(request.app["cfg"]) if h["name"] == host and h["restart"]), None)
    known = ((request.app["hub"].last_ok.get("containers") or {}).get("hosts") or {}).get(host) or {}
    if not dh or not known.get("can_restart") or name not in {c["name"] for c in known.get("list", [])}:
        raise web.HTTPForbidden(text="not restartable")
    async with request.app["http"].post(f"{dh['url']}/containers/{name}/restart",
                                        params={"t": "10"}, timeout=aiohttp.ClientTimeout(total=40)) as r:
        ok = r.status in (204, 304)
    log.info("restart %s/%s -> %s", host, name, "ok" if ok else r.status)
    return web.json_response({"ok": ok}, status=200 if ok else 502)


async def root_file(request):
    name = request.match_info["name"]
    types = {"manifest.webmanifest": "application/manifest+json", "sw.js": "text/javascript"}
    return web.FileResponse(os.path.join(STATIC, name), headers={
        "Content-Type": types[name], "Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


async def healthz(request):
    hub = request.app["hub"]
    return web.json_response({"ok": True, "keys": len(hub.cache), "viewers": len(hub.subs)})


HOST_COLORS = ["lilac", "mint", "sky", "peach", "butter", "pink"]


def meta(cfg, collectors):
    """What the page needs to lay itself out: host cards, which data keys exist at all (cards whose
    sources aren't configured are hidden), and a few labels."""
    hosts = [{"id": h["id"], "name": h["name"], "color": h.get("color") or HOST_COLORS[i % len(HOST_COLORS)]}
             for i, h in enumerate(cfg["hosts"])]
    keys = sorted({c.key for c in collectors} | {"alerts"} | ({"uptime"} if any(cfg["uptime"].values()) else set()))
    return {"greeting_name": cfg.get("greeting_name"), "hosts": hosts, "keys": keys,
            "storage_host": (cfg.get("storage") or {}).get("host"),
            "game_name": (cfg.get("game_server") or {}).get("name")}


async def start_background(app):
    cfg = app.get("cfg") or config.load()
    app["cfg"] = cfg
    hub = app["hub"]
    hub.guest_view = guest.view(cfg)
    http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=40, ttl_dns_cache=300),
                                 cookie_jar=aiohttp.CookieJar(unsafe=True))
    app["http"] = http
    # fetches of URLs visitors type (shortcut icons): public addresses only, no cookies kept
    app["http_out"] = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=10, resolver=PublicResolver()),
                                            cookie_jar=aiohttp.DummyCookieJar())
    ctx = Ctx(cfg, hub, http)
    app["ctx"] = ctx
    app["profiles"] = Profiles(cfg, DATA_DIR)
    ctx.profiles = app["profiles"]
    app["uptime"] = Uptime(cfg, hub, http, DATA_DIR)
    app["alerts"] = Alerts(cfg, hub, DATA_DIR)
    app["collectors"] = build_collectors(cfg)
    hub.publish("meta", meta(cfg, app["collectors"]))
    tasks = [asyncio.create_task(c.run(hub, ctx)) for c in app["collectors"]]
    tasks.append(asyncio.create_task(app["uptime"].run()))
    tasks.append(asyncio.create_task(app["alerts"].run()))
    app["tasks"] = tasks
    log.info("nook up on :%d with %d tasks: %s", PORT, len(tasks), ", ".join(c.key for c in app["collectors"]) or "nothing configured")


async def stop_background(app):
    for t in app["tasks"]:
        t.cancel()
    await asyncio.gather(*app["tasks"], return_exceptions=True)
    for k in ("uptime", "alerts"):
        try:
            app[k].save()
        except OSError:
            pass
    await app["http"].close()
    await app["http_out"].close()


SMALL_HOSTS = {"artworks.thetvdb.com"}   # TVDB serves full-size posters even when asked for thumbnails
SMALL_BOX = (192, 288)   # fits the biggest use (64x92 posters at 3x); icons/logos come out <= 192x192
_small_busy = {}


SMALL_FORMATS = ["PNG", "JPEG", "GIF", "WEBP", "ICO"]   # the only decoders Pillow may use here
SMALL_MAX_PIXELS = 40_000_000   # posters are at most ~2000x3000; anything far bigger is a decompression bomb


def _shrink(raw, path):
    from PIL import Image
    import io
    Image.MAX_IMAGE_PIXELS = SMALL_MAX_PIXELS   # Pillow refuses images over twice this outright
    im = Image.open(io.BytesIO(raw), formats=SMALL_FORMATS)
    if im.width * im.height > SMALL_MAX_PIXELS:
        raise ValueError(f"image too large ({im.width}x{im.height})")
    im.seek(0)
    im = im.convert("RGBA")
    im.thumbnail(SMALL_BOX, Image.LANCZOS)   # only ever shrinks
    alpha = im.getchannel("A").getextrema()[0] < 255
    out = io.BytesIO()
    if alpha:
        im.save(out, "PNG", optimize=True)
    else:
        im.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
    with open(path + ".tmp", "wb") as f:
        f.write(out.getvalue())
    os.replace(path + ".tmp", path)


async def small_image(request):
    """Shrunk copies of remote posters/logos/character icons (?u=<url>, allow-listed hosts only).
    Those hosts serve 500-2000 px originals that the page shows at 18-64 px, and a browser keeps every
    image decoded at full size: ~1 MB (icon) to ~24 MB (poster) of tab memory each. Made once, kept
    in DATA/small; if a copy can't be made the browser is sent to the original."""
    import hashlib
    from urllib.parse import urlsplit
    url = request.query.get("u", "")
    u = urlsplit(url)
    if u.scheme != "https" or u.hostname not in SMALL_HOSTS:
        raise web.HTTPNotFound()
    d = os.path.join(DATA_DIR, "small")
    path = os.path.join(d, hashlib.sha1(url.encode()).hexdigest()[:24])
    if not os.path.exists(path):
        job = _small_busy.get(path)
        if job is None:
            async def make():
                os.makedirs(d, exist_ok=True)
                async with request.app["http"].get(url, headers={"User-Agent": "Mozilla/5.0"},
                                                   timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status != 200:
                        raise ValueError(f"HTTP {r.status}")
                    raw = b""
                    async for chunk in r.content.iter_chunked(65536):   # content.read(n) can stop short
                        raw += chunk
                        if len(raw) > 8_000_000:
                            raise ValueError("too big")
                await asyncio.to_thread(_shrink, raw, path)
                if len(fs := os.listdir(d)) > 600:   # rarely: keep the 400 newest
                    for f in sorted((os.path.join(d, f) for f in fs), key=os.path.getmtime)[:-400]:
                        os.remove(f)
            job = _small_busy[path] = asyncio.ensure_future(make())
            job.add_done_callback(lambda _: _small_busy.pop(path, None))
        try:
            await asyncio.shield(job)
        except Exception as e:
            print(f"small: {url[:80]}: {type(e).__name__}: {e}", flush=True)
            raise web.HTTPFound(url)
    with open(path, "rb") as f:
        head = f.read(4)
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=604800, immutable",
                                           "Content-Type": "image/png" if head == b"\x89PNG" else "image/jpeg"})


async def no_cache_static(request, response):
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"


def make_app(cfg=None):
    """The aiohttp app; `cfg` (a normalized config) skips loading config.yaml (tests)."""
    app = web.Application(middlewares=[csrf_guard])
    if cfg is not None:
        app["cfg"] = cfg
    app["sse"] = Counter()   # open /api/events streams per client address
    app.on_response_prepare.append(no_cache_static)
    app.on_response_prepare.append(security_headers)
    app["hub"] = Hub(guest_view=guest.view({}))   # fail closed until the config is loaded
    app.router.add_get("/", index)
    app.router.add_get("/api/events", events)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/profiles", profiles_list)
    app.router.add_post("/api/profile/select", profile_select)
    app.router.add_put("/api/me", me_save)
    app.router.add_get("/api/jf-users", jf_users)
    app.router.add_get("/api/linkinfo", link_info)
    app.router.add_get("/img/jf/{id}", jf_image)
    app.router.add_get("/img/sm", small_image)
    app.router.add_get("/healthz", healthz)
    app.router.add_post("/api/alerts/test", alert_test)
    app.router.add_post("/api/containers/restart", restart_container)
    app.router.add_get("/{name:manifest.webmanifest|sw.js}", root_file)
    app.router.add_get("/favicon.ico", lambda r: web.FileResponse(os.path.join(STATIC, "icons", "favicon.ico"),
                                                                   headers={"Cache-Control": "max-age=86400"}))
    app.router.add_get("/apple-touch-icon.png", lambda r: web.FileResponse(os.path.join(STATIC, "icons", "apple-touch-icon.png")))
    app.router.add_static("/static/", STATIC)
    app.on_startup.append(start_background)
    app.on_cleanup.append(stop_background)
    return app


def main():
    try:
        cfg = config.load()
        host_rules(cfg)   # refuse to start on a malformed member_hosts / public_hosts entry
    except ValueError as e:
        log.error("config: %s", e)
        raise SystemExit(2)
    web.run_app(make_app(cfg), port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
