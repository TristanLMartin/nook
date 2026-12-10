"""Security tests: who counts as a member, what the guest is sent, CSRF, headers, limits, SSRF, images.
No network. Run:  python -m unittest discover -s tests   (needs requirements.txt installed)
"""
import asyncio
import copy
import io
import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "app")
sys.path.insert(0, APP if os.path.isdir(APP) else "/app")
os.environ.setdefault("NOOK_DATA", tempfile.mkdtemp(prefix="nook-test-"))

import alerts  # noqa: E402
import config  # noqa: E402
import guest  # noqa: E402
import profiles  # noqa: E402
import server  # noqa: E402
from hub import Hub  # noqa: E402
from multidict import CIMultiDict  # noqa: E402


class Req:
    def __init__(self, host="nook.home.arpa", headers=(), cookies=None):
        self.headers = CIMultiDict(headers)
        if host is not None:
            self.headers.add("Host", host)
        self.cookies = cookies or {}


# ------------------------------------------------------------------------------- N1: host allowlist
class HostParsingTests(unittest.TestCase):
    def test_parse_host(self):
        ok = {"nook.home.arpa": ("nook.home.arpa", None), "NOOK.HOME.ARPA:8088": ("nook.home.arpa", 8088), "nook.home.arpa.": ("nook.home.arpa", None),
              "192.0.2.10:80": ("192.0.2.10", 80), "[::1]:8088": ("[::1]", 8088), "[0:0::1]": ("[::1]", None),
              "my_box": ("my_box", None)}
        for v, want in ok.items():
            self.assertEqual(profiles.parse_host(v), want, v)
        for v in ("", " ", "nook.example.com:443:1", "x@nook.home.arpa", "ｎook.home.arpa", "nook.home.arpa:0", "nook.home.arpa:99999",
                  "nook.home.arpa/x", "nook.home.arpa,nook.home.arpa", "a..b", "-a.example", "::1", "[::1", "[zz::1]", "nook.home.arpa:",
                  "nook lan", "nook.home.arpa:8o", None, "a" * 64 + ".example"):
            self.assertIsNone(profiles.parse_host(v), v)

    def test_normalize_config_entries(self):
        ok = {"https://Nook.Example.com/": ("nook.example.com", None), "nook.example.com:443": ("nook.example.com", 443),
              "http://nook.home.arpa.:8088/x?y#z": ("nook.home.arpa", 8088), "ｎook.example.com": ("nook.example.com", None),
              "bücher.example": ("xn--bcher-kva.example", None), "::1": ("[::1]", None),
              "[::1]:8088": ("[::1]", 8088), "192.0.2.10": ("192.0.2.10", None)}
        for v, want in ok.items():
            self.assertEqual(profiles.normalize_host(v), want, v)
        for v in ("", "a b", "user@nook.home.arpa", "nook.home.arpa:99999", "host:443:1", 42, None, "https://", "[::1"):
            with self.assertRaises(ValueError, msg=v):
                profiles.normalize_host(v)

    def test_invalid_entry_is_a_clear_startup_error(self):
        with self.assertRaisesRegex(ValueError, r"profiles\.member_hosts: 'nook lan'"):
            profiles.Profiles({"profiles": {"member_hosts": ["nook lan"]}}, tempfile.mkdtemp())
        with self.assertRaisesRegex(ValueError, r"profiles\.public_hosts"):
            profiles.host_rules({"profiles": {"public_hosts": ["a@b"]}})

    def test_empty_member_hosts_defaults_to_loopback_and_bind_address(self):
        old = os.environ.get("NOOK_BIND")
        try:
            os.environ["NOOK_BIND"] = "192.0.2.10"
            member, _, defaulted = profiles.host_rules({})
            self.assertTrue(defaulted)
            self.assertEqual(member, [("localhost", None), ("127.0.0.1", None), ("[::1]", None), ("192.0.2.10", None)])
            os.environ["NOOK_BIND"] = "0.0.0.0"
            self.assertEqual(len(profiles.host_rules({})[0]), 3)
        finally:
            os.environ.pop("NOOK_BIND", None) if old is None else os.environ.__setitem__("NOOK_BIND", old)
        with self.assertLogs("nook", "WARNING") as cm:
            profiles.Profiles({}, tempfile.mkdtemp())
        self.assertIn("member_hosts is empty", cm.output[0])


class MemberGuestTests(unittest.TestCase):
    def setUp(self):
        self.p = profiles.Profiles({"profiles": {"member_hosts": ["nook.home.arpa", "192.0.2.10:8088"],
                                                 "public_hosts": ["https://nook.example.com/"],
                                                 "home_emails": ["me@example.com"]}}, tempfile.mkdtemp())

    def who(self, **kw):
        return self.p.resolve(Req(**kw))[0]

    def test_members(self):
        for kw in ({"host": "nook.home.arpa"}, {"host": "NOOK.HOME.ARPA:8088"}, {"host": "nook.home.arpa."}, {"host": "192.0.2.10:8088"},
                   {"host": "nook.home.arpa", "headers": [("X-Forwarded-Host", "nook.home.arpa")]},
                   {"host": "nook.home.arpa", "headers": [("Forwarded", "for=192.0.2.1;host=nook.home.arpa;proto=http")]}):
            self.assertEqual(self.who(**kw), "home", kw)
            self.assertTrue(self.p.can_choose(Req(**kw)))

    def test_everything_else_is_the_guest(self):
        cases = [
            {"host": "rebind.attacker.example"},                          # DNS rebinding
            {"host": "nook:8088"},                                        # proxy rewrote Host, no X-Forwarded-Host
            {"host": "192.0.2.10:9000"}, {"host": "192.0.2.10"},          # port-pinned entry
            {"host": "nook.example.com:443:1"}, {"host": "x@nook.home.arpa"}, {"host": "ｎook.home.arpa"}, {"host": "nook.home.arpa/x"},
            {"host": ""}, {"host": None}, {"host": "nook.home.arpa, nook.home.arpa"},
            {"host": "nook.home.arpa", "headers": [("Host", "nook.home.arpa")]},     # two Host headers
            {"host": "nook.home.arpa", "headers": [("X-Forwarded-Host", "evil.example")]},
            {"host": "nook.home.arpa", "headers": [("X-Forwarded-Host", "nook.home.arpa, evil.example")]},
            {"host": "nook.home.arpa", "headers": [("X-Forwarded-Host", "")]},
            {"host": "nook.home.arpa", "headers": [("Forwarded", 'host="evil.example"')]},
            {"host": "nook.example.com"}, {"host": "www.nook.example.com"}, {"host": "nook.example.com:443"},
            {"host": "nook.home.arpa", "headers": [("X-Forwarded-Host", "nook.example.com")]},
        ]
        for kw in cases:
            for extra in ({}, {"cookies": {"nook_p": "home"}}):
                kw2 = {**kw, **extra}
                if "Remote" not in str(kw2):
                    kw2["headers"] = list(kw2.get("headers", [])) + [("Remote-Email", "me@example.com")]
                self.assertEqual(self.who(**kw2), "guest", kw2)
                self.assertFalse(self.p.can_choose(Req(**kw2)), kw2)

    def test_public_profiles_opt_in_applies_to_public_hosts_only(self):
        p = profiles.Profiles({"profiles": {"member_hosts": ["nook.home.arpa"], "public_hosts": ["nook.example.com"],
                                            "public_profiles": True}}, tempfile.mkdtemp())
        self.assertEqual(p.resolve(Req("nook.example.com", cookies={"nook_p": "home"}))[0], "home")
        self.assertEqual(p.resolve(Req("rebind.attacker.example", cookies={"nook_p": "home"}))[0], "guest")
        self.assertFalse(p.can_choose(Req("rebind.attacker.example")))


# ------------------------------------------------------------------------------- N8 / N9: profile limits
class ProfileValueTests(unittest.TestCase):
    def setUp(self):
        self.p = profiles.Profiles({}, tempfile.mkdtemp())

    def test_shortcuts(self):
        icon = "data:image/png;base64,iVBORw0KGgo="
        prof = self.p.update("home", {"shortcuts": [{"url": "https://example.com/a", "name": "A", "icon": icon, "x": 1}]})
        self.assertEqual(prof["shortcuts"], [{"url": "https://example.com/a", "name": "A", "icon": icon}])
        for bad in ([{"url": "javascript:alert(1)"}], [{"url": "data:text/html,<script>"}], [{"url": "//evil.example"}],
                    [{"url": "https://ok.example", "icon": "data:text/html;base64,PHNjcmlwdD4="}],
                    [{"url": "https://ok.example", "icon": "javascript:alert(1)"}],
                    [{"url": "https://ok.example", "icon": "data:image/png;base64," + "A" * profiles.MAX_ICON}],
                    [{"url": "https://ok.example", "name": "x" * 81}], [{"url": "https://e.example/" + "a" * 2100}],
                    [{"url": "https://ok.example"}] * (profiles.MAX_SHORTCUTS + 1), ["https://ok.example"]):
            with self.assertRaises(profiles.ProfileError, msg=str(bad)[:80]):
                self.p.update("home", {"shortcuts": bad})

    def test_other_fields(self):
        prof = self.p.update("home", {"weather": {"name": "Town", "lat": 1.5, "lon": -2, "href": "javascript:x"}})
        self.assertEqual(prof["weather"], {"name": "Town", "lat": 1.5, "lon": -2})
        for bad in ({"weather": {"name": "T", "lat": 200, "lon": 0}}, {"weather": {"name": "T", "lat": True, "lon": 0}},
                    {"name": "x" * 41}, {"hidden": ["a"] * 101}, {"hidden": [1]}, {"jellyfin_user": ["x"]}):
            with self.assertRaises(profiles.ProfileError, msg=str(bad)):
                self.p.update("home", bad)

    def test_profile_count_is_capped(self):
        for i in range(profiles.MAX_PROFILES - 1):
            self.p.create(f"p{i}")
        with self.assertRaises(profiles.ProfileError):
            self.p.create("one too many")
        p = profiles.Profiles({"profiles": {"member_hosts": ["nook.home.arpa"]}}, tempfile.mkdtemp())
        for i in range(profiles.MAX_PROFILES - 1):
            p.resolve(Req(headers=[("Remote-Email", f"u{i}@example.com")]))
        self.assertEqual(p.resolve(Req(headers=[("Remote-Email", "late@example.com")]))[0], "guest")
        self.assertEqual(len(p.listing()), profiles.MAX_PROFILES)


# ------------------------------------------------------------------------------- N2: alert titles
class GuestAlertTitleTests(unittest.TestCase):
    def test_every_rule_has_a_generic_title(self):
        hub = Hub()
        cfg = config.normalize({"hosts": [{"id": "h1", "name": "secretbox", "glances": "x"}],
                                "tailscale": {"servers": ["secretbox"]}})
        hub.publish("uptime", {"rows": [{"id": "G/web", "name": "secretweb", "group": "G", "up": False, "code": 502}]})
        hub.publish("host.h1.live", {"cpu": 99, "mem": 99})
        hub.publish("host.h1.info", {"temp": 99, "temp_crit": 100})
        hub.publish("host.h1.fs", {"disks": [{"mnt": "/mnt/secretdisk", "pct": 97.0}]})
        hub.publish("host.h1.egress", {"tx_pct": 90})
        hub.publish("storage", {"pool": {"percent": 95}, "disks": [{"name": "secretdrive", "dev": "sda", "smart_ok": False,
                                                                    "temp": 60, "pct": 99}]})
        hub.publish("containers", {"hosts": {"secretbox": {"unhealthy": ["secretapp"], "restarting": [],
                                                           "list": [{"name": "secretcrash", "status": "Exited (1) 1 minute ago",
                                                                     "recent": True}], "failed": ["secretcrash"]}}})
        hub.publish("tailscale", {"devices": [{"name": "secretbox", "server": True, "online": False}]})
        hub.publish("qbittorrent", {"status": "firewalled"})
        hub.publish("backrest", {"plans": [{"id": "secretplan", "last_status": "error"}]})
        hub.publish("sonarr", {"queue": [{"title": "Show", "sub": "S01E01", "warn": True, "status": "x"}]})
        a = alerts.Alerts(cfg, hub, tempfile.mkdtemp(prefix="nook-al-"))
        conds = list(a.conditions())
        self.assertGreaterEqual(len(conds), 12)
        for aid, *_ in conds:
            self.assertNotEqual(alerts.guest_title(aid), "Something needs attention", aid)
        a.active = {c[0]: {"id": c[0], "severity": c[1], "title": c[2], "detail": c[3], "since": 1} for c in conds}
        out = json.dumps(guest.view({})("alerts", a.snapshot()))
        self.assertNotIn("secret", out)
        self.assertIn("A server is offline", out)
        self.assertIn("Storage is nearly full", out)
        self.assertIn("A service restarted", out)


# ------------------------------------------------------------------------------- N3: sentinel sweep
FULL_STATE = {
    "meta": {"greeting_name": "T", "hosts": [{"id": "T", "name": "T", "color": "T"}], "storage_host": "T", "game_name": "T",
             "keys": ["alerts", "uptime", "weather", "gameserver", "jellyfin", "host.T.live", "tailscale"]},
    "alerts": {"active": [{"id": "T", "severity": "T", "title": "T", "detail": "T", "since": 1, "href": "T", "notified": 1}],
               "history": [{"id": "T", "title": "T", "severity": "T", "at": 1, "event": "T"}], "delivery": True, "quiet": False},
    "uptime": {"up": 1, "total": 2, "rows": [
        {"id": "T", "name": "T", "group": "T", "href": "T", "up": False, "ms": 1, "since": 1, "code": "T", "d1": [1, None],
         "d7": [1], "p1": 99.0, "p7": 99.0, "public": False},
        {"id": "T", "name": "T", "group": "T", "href": "T", "up": True, "ms": 1, "since": 1, "code": "T", "d1": [1],
         "d7": [1], "p1": 99.0, "p7": 99.0, "public": True}]},
    "weather": {"place": "T", "unit": "T", "temp": 1, "feels": 1, "code": 1, "text": "T", "day": 1, "wind": 1,
                "days": [{"date": "T", "code": 1, "text": "T", "hi": 1, "lo": 1, "rain": 1}], "sunrise": "T", "sunset": "T",
                "hours": [{"t": "T", "temp": 1, "rain": 1}], "href": "T"},
    "weather.x": {"T": {"place": "T", "text": "T"}},
    "gameserver": {"name": "T", "where": "T", "online_now": 1, "capacity": 2,
                   "server": {"state": "T", "status": "T", "world": "T", "version": "T", "build": "T", "build_updated": 1,
                              "started": 1, "last_save": 1, "cpu_pct": 1, "mem": 1},
                   "players": [{"name": "T", "online": True, "since": 1, "last_seen": 1, "sessions": 1, "total_s": 1, "week_s": 1}],
                   "today": {"play_s": 1, "players": 1}, "peak": {"n": 1}},
    "jellyfin": {"playing": [{"user": "T", "client": "T", "device": "T", "title": "T", "series": "T", "ep": "T", "year": 1,
                              "type": "T", "img": "T", "href": "T", "pos": 1, "len": 1, "paused": False, "method": "T",
                              "hw": "T", "remux": False, "tx_active": False, "video_direct": True, "vcodec": "T",
                              "reasons": ["T"], "live": False}],
                 "latest": [{"title": "T", "sub": "T", "img": "T", "at": "T", "href": "T", "type": "T"}],
                 "counts": {"movies": 1, "series": 1, "episodes": 1}, "href": "T"},
    "jfactivity": {"rows": [{"user": "T", "title": "T", "sub": "T", "device": "T", "img": "T", "minutes": 1, "ago": 1,
                             "href": "T"}], "me": "T", "href": "T"},
    "jellyseerr": {"count": {"total": 1, "pending": 1, "processing": 1, "T": "T"},
                   "recent": [{"title": "T", "poster": "T", "kind": "T", "status": 1, "by": "T", "rid": 1, "rstatus": 1,
                               "href": "T", "at": "T"}], "href": "T", "pending_href": "T"},
    "sonarr": {"queue": [{"title": "T", "sub": "T", "href": "T", "progress": 1, "timeleft": "T", "status": "T", "warn": False}],
               "queued": 1, "missing": 1, "upcoming": [{"title": "T", "sub": "T", "at": "T", "has": False, "href": "T",
                                                        "poster": "T"}],
               "href": "T", "queue_href": "T", "missing_href": "T"},
    "prowlarr": {"total": 1, "enabled": 1, "failing": [{"name": "T", "until": "T"}], "href": "T", "indexers_href": "T"},
    "qbittorrent": {"dl": 1, "status": "T", "vpn_ip": "T", "port": 1, "downloading": [{"name": "T"}],
                    "uploading": [{"name": "T"}], "gluetun_href": "T", "href": "T"},
    "gluetun": {"up": True, "public_ip": "T", "href": "T"},
    "publicip": {"ip": "T"},
    "containers": {"hosts": {"T": {"list": [{"name": "T", "project": "T", "state": "T", "status": "T"}],
                                   "unhealthy": ["T"], "restarting": ["T"], "failed": ["T"], "can_restart": True}},
                   "ui": "T", "ui_name": "T"},
    "backrest": {"plans": [{"id": "T", "last_status": "T", "recent": ["T"]}], "href": "T"},
    "babybuddy": {"child": "T", "birth": "T", "timers": [{"name": "T"}], "href": "T", "links": {"T": "T"}, "app": {"T": "T"}},
    "tailscale": {"devices": [{"name": "T", "dns": "T", "os": "T", "ip": "T", "online": True}], "admin": "T"},
    "storage": {"name": "T", "pool": {"percent": 1}, "disks": [{"name": "T", "dev": "T", "mount": "T"}]},
    "host.T.live": {"cpu": 1, "cores": [1]},
    "host.T.info": {"name": "T", "role": "T", "href": "T", "cpu_name": "T", "distro": "T", "temps": [{"label": "T", "v": 1}],
                    "top_containers": [{"name": "T"}], "procs": [{"name": "T"}]},
    "host.T.fs": {"disks": [{"mnt": "T", "dev": "T", "model": "T"}]},
    "host.T.gpu": {"name": "T", "error": "T"},
    "host.T.ci": {"runners": [{"name": "T", "repo": "T"}]},
    "host.T.egress": {"usage": "T"},
}
# Fields a guest may see by default (list indexes as []): nothing else planted may show up.
ALLOWED = {"meta.game_name", "weather.unit", "weather.text", "weather.sunrise", "weather.sunset", "weather.days[].date",
           "weather.days[].text", "weather.hours[].t", "gameserver.name", "gameserver.server.state",
           "gameserver.server.status", "uptime.rows[1].name", "uptime.rows[1].group"}
ALLOWED_MEDIA = {f"{k}.{f}" for k in ("jellyfin.playing[]", "jellyfin.latest[]") for f in ("title", "type")} | {
    "jellyfin.playing[].series", "jellyfin.playing[].ep", "jellyfin.latest[].sub", "jellyfin.latest[].at",
    "jfactivity.rows[].title", "jfactivity.rows[].sub", "jellyseerr.recent[].title", "jellyseerr.recent[].poster",
    "jellyseerr.recent[].kind", "jellyseerr.recent[].at"} | {
    f"{k}.{f}" for k in ("sonarr.queue[]", "radarr.queue[]") for f in ("title", "sub", "timeleft", "status")} | {
    f"{k}.{f}" for k in ("sonarr.upcoming[]", "radarr.upcoming[]") for f in ("title", "sub", "at", "poster")}
ALLOWED_PLAYERS = {"gameserver.players[].name"}


def plant(state):
    """Every string (and dict key "T") in state -> a unique sentinel; every object also gets a field nobody
    has allowlisted yet. Returns (planted state, {sentinel: path})."""
    paths = {}

    def tok(path):
        t = f"SNTL{len(paths):04d}Q"
        paths[t] = path
        return t

    def walk(o, path):
        if isinstance(o, dict):
            out = {}
            for k, v in o.items():
                key = tok(f"{path}.<key>") if k == "T" else k
                out[key] = walk(v, f"{path}.{k}")
            out["zz_future_field"] = tok(f"{path}.zz_future_field")
            return out
        if isinstance(o, list):
            return [walk(x, f"{path}[{i}]") for i, x in enumerate(o)]
        return tok(path) if isinstance(o, str) else o

    state = copy.deepcopy(state)
    state["radarr"] = copy.deepcopy(state["sonarr"])
    return {k.replace("T", tok(f"{k}<key>")) if k.startswith("host.") else k: walk(v, k) for k, v in state.items()}, paths


def leaked(cfg):
    planted, paths = plant(FULL_STATE)
    hub = Hub(guest_view=guest.view(cfg))
    for k, v in planted.items():
        hub.publish(k, v)
    hub.publish("gameserver", error="Cannot connect to SNTL9999Q")
    snap = hub.snapshot(guest=True)
    found = set(re.findall(r"SNTL\d{4}Q", snap))
    norm = lambda p: re.sub(r"\[\d+\]", "[]", p)
    return {paths.get(t, t) for t in found}, norm


class GuestSentinelTests(unittest.TestCase):
    def check(self, cfg, allowed):
        got, norm = leaked(cfg)
        bad = {p for p in got if p not in allowed and norm(p) not in allowed}
        self.assertEqual(bad, set(), "fields a guest must not see")
        return got

    def test_default_guest_view(self):
        got = self.check({}, ALLOWED)
        self.assertIn("weather.text", got)   # sanity: the sweep does see allowed fields
        for p in ("meta.greeting_name", "weather.place", "gameserver.where", "gameserver.players[0].name",
                  "uptime.rows[0].name", "uptime.rows[0].group", "uptime.rows[0].id", "uptime.rows[1].id",
                  "alerts.active[0].title", "jellyfin.playing[0].title"):
            self.assertNotIn(p, got)

    def test_media_and_players_opt_ins(self):
        got = self.check({"profiles": {"guest_media": True}, "game_server": {"public_players": True}},
                         ALLOWED | ALLOWED_MEDIA | ALLOWED_PLAYERS)
        self.assertIn("jellyfin.playing[0].title", got)
        for p in ("jellyfin.playing[0].user", "jellyfin.playing[0].device", "jellyfin.playing[0].img",
                  "jfactivity.rows[0].user", "jellyseerr.recent[0].by"):
            self.assertNotIn(p, got)


# ------------------------------------------------------------------------------- HTTP: N1 N3 N4 N7 N9 N10
class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer
        self._old = (server.MAX_SSE_PER_IP, server.MAX_SSE, server.DATA_DIR)
        server.DATA_DIR = tempfile.mkdtemp(prefix="nook-http-")   # a fresh profiles.json per test
        cfg = config.normalize({"greeting_name": "Alexsecret",
                                "profiles": {"public_hosts": ["nook.example.com"],
                                             "member_hosts": ["127.0.0.1", "nook.home.arpa"]},
                                "apps": {"jellyfin": {"url": "http://127.0.0.1:9"}}})
        self.app = server.make_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        for t in self.app["tasks"]:
            t.cancel()
        await asyncio.gather(*self.app["tasks"], return_exceptions=True)
        self.app["tasks"] = []
        self.app["hub"].publish("publicip", {"ip": "203.0.113.7"})
        self.origin = f"http://{self.client.host}:{self.client.port}"

    async def asyncTearDown(self):
        server.MAX_SSE_PER_IP, server.MAX_SSE, server.DATA_DIR = self._old
        await self.client.close()

    async def req(self, method, path, headers=None, **kw):
        r = await self.client.request(method, path, headers=headers or {}, **kw)
        return r.status, await r.text(), r.headers

    async def test_rebinding_and_odd_hosts_are_guests(self):
        for host in ("rebind.attacker.example", "nook.example.com", "nook.example.com:443:1", "x@nook.home.arpa",
                     "nook:8088", "nook.home.arpa.evil.example"):
            for extra in ({}, {"Cookie": "nook_p=home"}, {"X-Forwarded-Host": "nook.home.arpa"}):
                h = {"Host": host, **extra}
                status, body, _ = await self.req("GET", "/api/state", h)
                self.assertEqual(status, 200, h)
                self.assertNotIn("203.0.113.7", body, h)
                me = json.loads((await self.req("GET", "/api/me", h))[1])
                self.assertEqual(me["id"], "guest", h)
                self.assertNotIn("Alexsecret", json.dumps(me))
                self.assertEqual((await self.req("GET", "/api/profiles", h))[0], 403, h)
        status, body, _ = await self.req("GET", "/api/state", {"Host": "nook.home.arpa:8088"})
        self.assertIn("203.0.113.7", body)
        status, body, _ = await self.req("GET", "/api/state", {"Host": "nook.home.arpa", "X-Forwarded-Host": "evil.example"})
        self.assertNotIn("203.0.113.7", body)

    async def test_csrf(self):
        sel = "/api/profile/select"
        cases = [  # (headers, body, expected)
            ({"Content-Type": "text/plain", "Origin": "http://evil.example"}, '{"new":"m1"}', 403),
            ({"Content-Type": "text/plain", "Origin": self.origin}, '{"new":"m2"}', 403),
            ({"Content-Type": "application/x-www-form-urlencoded"}, "new=m3", 403),
            ({"Content-Type": "application/json", "Origin": "http://evil.example"}, '{"new":"m4"}', 403),
            ({"Content-Type": "application/json", "Origin": "null"}, '{"new":"m5"}', 403),
            ({"Content-Type": "application/json"}, '{"new":"m6"}', 403),
            ({"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"}, '{"new":"m7"}', 403),
            ({"Content-Type": "application/json", "Origin": f"http://{self.client.host}:1"}, '{"new":"m8"}', 403),
            ({"Content-Type": "application/json", "Origin": self.origin}, '{"new":"ok1"}', 200),
            ({"Content-Type": "application/json; charset=utf-8", "Sec-Fetch-Site": "same-origin"}, '{"new":"ok2"}', 200),
            ({"Content-Type": "application/json", "Host": "127.0.0.1", "X-Forwarded-Host": "nook.home.arpa",
              "Origin": "https://nook.home.arpa"}, '{"new":"ok3"}', 200),
        ]
        for headers, body, want in cases:
            status, text, _ = await self.req("POST", sel, headers, data=body)
            self.assertEqual(status, want, (headers, text))
        names = {p.get("name") for p in self.app["profiles"].all().values()}
        self.assertFalse(names & {"m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8"})
        self.assertTrue({"ok1", "ok2", "ok3"} <= names)
        for method, path in (("POST", "/api/containers/restart"), ("POST", "/api/alerts/test"), ("PUT", "/api/me")):
            status, _, _ = await self.req(method, path, {"Content-Type": "text/plain", "Origin": "http://evil.example"},
                                          data='{"name":"pwned"}')
            self.assertEqual(status, 403, path)
        self.assertNotEqual(self.app["profiles"].all()["home"].get("name"), "pwned")

    async def test_security_headers_everywhere(self):
        for path in ("/", "/api/state", "/static/app.js?v=2", "/nope", "/healthz", "/sw.js"):
            status, _, h = await self.req("GET", path)
            self.assertIn("default-src 'self'", h.get("Content-Security-Policy", ""), path)
            self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
            self.assertNotIn("'unsafe-eval'", h["Content-Security-Policy"])
            self.assertNotRegex(h["Content-Security-Policy"], r"script-src[^;]*unsafe-inline")
            self.assertEqual(h.get("X-Content-Type-Options"), "nosniff", path)
            self.assertEqual(h.get("Referrer-Policy"), "same-origin", path)
        _, html, _ = await self.req("GET", "/")
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script> in index.html")
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html), "inline event handler in index.html")

    async def test_shortcuts_refuse_other_schemes(self):
        h = {"Origin": self.origin}
        for bad in ([{"url": "javascript:alert(1)", "name": "x"}], [{"url": "https://ok.example", "icon": "data:text/html,x"}]):
            status, _, _ = await self.req("PUT", "/api/me", h, json={"shortcuts": bad})
            self.assertEqual(status, 400, bad)
        status, _, _ = await self.req("PUT", "/api/me", h, json={"shortcuts": [{"url": "https://ok.example", "name": "ok"}]})
        self.assertEqual(status, 200)

    async def test_profile_cap_over_http(self):
        h = {"Origin": self.origin}
        codes = [(await self.req("POST", "/api/profile/select", h, json={"new": f"p{i}"}))[0]
                 for i in range(profiles.MAX_PROFILES + 2)]
        self.assertEqual(codes.count(200), profiles.MAX_PROFILES - 1)   # home already exists
        self.assertEqual(codes[-1], 409)

    async def test_sse_limits(self):
        server.MAX_SSE_PER_IP, server.MAX_SSE = 2, 100

        async def open_stream():
            r = await self.client.get("/api/events")
            if r.status == 200:
                await r.content.readuntil(b"\n\n")
            return r
        a, b = await open_stream(), await open_stream()
        self.assertEqual((a.status, b.status), (200, 200))
        c = await open_stream()
        self.assertEqual(c.status, 429)
        a.close()
        for _ in range(50):   # the server notices the closed stream on its next write
            self.app["hub"].publish("publicip", {"ip": f"203.0.113.{_}"})
            await asyncio.sleep(0.02)
            if sum(self.app["sse"].values()) < 2:
                break
        d = await open_stream()
        self.assertEqual(d.status, 200)
        server.MAX_SSE_PER_IP, server.MAX_SSE = 100, 2
        e = await open_stream()
        self.assertEqual(e.status, 429)
        for r in (b, d, e):
            r.close()

    async def test_jellyfin_posters_are_members_only(self):
        status, _, _ = await self.req("GET", "/img/jf/" + "a" * 32, {"Host": "nook.example.com"})
        self.assertEqual(status, 403)

    async def test_linkinfo_refuses_ipv4_compatible_and_site_local(self):
        for url in ("http://[::7f00:1]:8088/", "http://[::a00:1]/", "http://[fec0::1]/", "http://[::ffff:7f00:1]/"):
            status, body, _ = await self.req("GET", "/api/linkinfo?url=" + url)
            self.assertEqual(status, 400, (url, body))


class SsrfTests(unittest.TestCase):
    def test_ipv6_special_ranges(self):
        for a in ("::7f00:1", "::127.0.0.1", "::a00:1", "::808:808", "fec0::1", "feff:ffff::1"):
            self.assertFalse(server.public_addr(a), a)
        self.assertTrue(server.public_addr("2606:4700::1111"))


# ------------------------------------------------------------------------------- N5: image shrinking
class ShrinkTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="nook-small-")

    def img(self, fmt, size=(40, 60), mode="RGB"):
        from PIL import Image
        out = io.BytesIO()
        Image.new(mode, size).save(out, fmt)
        return out.getvalue()

    def test_allowed_formats_only(self):
        for fmt in ("PNG", "JPEG", "GIF", "WEBP"):
            path = os.path.join(self.dir, fmt)
            server._shrink(self.img(fmt), path)
            self.assertTrue(os.path.getsize(path) > 0, fmt)
        from PIL import UnidentifiedImageError
        for fmt in ("BMP", "TIFF"):
            with self.assertRaises(UnidentifiedImageError, msg=fmt):
                server._shrink(self.img(fmt), os.path.join(self.dir, "x"))

    def test_decompression_bomb_is_refused(self):
        raw = self.img("PNG", (8000, 6000), "1")   # 48 Mpx, a few kB compressed
        with self.assertRaises(Exception):
            server._shrink(raw, os.path.join(self.dir, "bomb"))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "bomb")))


if __name__ == "__main__":
    unittest.main()
