"""Unit tests for nook's config handling, link rewriting, collector gating and a few parsers.
No network. Run:  python -m unittest discover -s tests   (needs requirements.txt installed)
or in the image:  docker run --rm -v "$PWD/tests:/tests:ro" nook:local python -m unittest discover -s /tests
"""
import asyncio
import ipaddress
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "app")
sys.path.insert(0, APP if os.path.isdir(APP) else "/app")
os.environ["NOOK_DATA"] = tempfile.mkdtemp(prefix="nook-test-")

import alerts  # noqa: E402
import collectors  # noqa: E402
import config  # noqa: E402
import guest  # noqa: E402
import profiles  # noqa: E402
import server  # noqa: E402
from hub import Hub  # noqa: E402


class FakeRequest:
    """Just what Profiles reads: headers (Host included) and cookies."""
    def __init__(self, host="nook.example", headers=None, cookies=None):
        from multidict import CIMultiDict
        self.headers = CIMultiDict(headers or {})
        if host is not None and "Host" not in self.headers:
            self.headers["Host"] = host
        self.host, self.cookies = host, cookies or {}


class ConfigTests(unittest.TestCase):
    def test_empty_config_starts_with_nothing(self):
        cfg = config.normalize({})
        self.assertEqual(cfg["hosts"], [])
        self.assertEqual(cfg["apps"], {})
        self.assertEqual(collectors.build_collectors(cfg), [])

    def test_apps_get_href_and_drop_blank_entries(self):
        cfg = config.normalize({"apps": {"jellyfin": {"url": "http://jf.example:8096/"}, "sonarr": None,
                                         "radarr": "http://radarr.example:7878"}})
        self.assertEqual(cfg["apps"]["jellyfin"], {"url": "http://jf.example:8096", "href": "http://jf.example:8096"})
        self.assertNotIn("sonarr", cfg["apps"])
        self.assertEqual(cfg["apps"]["radarr"]["url"], "http://radarr.example:7878")

    def test_hosts_need_id_and_glances(self):
        cfg = config.normalize({"hosts": [{"id": "a", "glances": "http://a.example:61208"}, {"id": "b"}]})
        self.assertEqual([h["id"] for h in cfg["hosts"]], ["a"])
        self.assertEqual(cfg["hosts"][0]["name"], "a")

    def test_enabled(self):
        cfg = {"weather": {"lat": 0.0}, "public_ip": False, "tailscale": True, "docker": {"hosts": []}}
        self.assertTrue(config.enabled(cfg, "weather.lat"))      # 0.0 is a real latitude
        self.assertFalse(config.enabled(cfg, "public_ip"))
        self.assertTrue(config.enabled(cfg, "tailscale"))
        self.assertFalse(config.enabled(cfg, "docker.hosts"))
        self.assertFalse(config.enabled(cfg, "apps.jellyfin"))

    def test_example_config_loads(self):
        cfg = config.load(os.path.join(os.path.dirname(HERE), "config.example.yaml")) \
            if os.path.exists(os.path.join(os.path.dirname(HERE), "config.example.yaml")) else None
        if cfg is None:
            self.skipTest("config.example.yaml not available here")
        keys = {c.key for c in collectors.build_collectors(cfg)}
        self.assertIn("jellyfin", keys)
        self.assertIn("host.server1.live", keys)
        self.assertNotIn("weather", keys)        # commented out in the example
        self.assertNotIn("gameserver", keys)


class GatingTests(unittest.TestCase):
    def test_only_configured_collectors_run(self):
        cfg = config.normalize({"apps": {"jellyfin": {"url": "http://jf.example"}},
                                "hosts": [{"id": "h1", "glances": "http://h1.example:61208", "gpu": "http://igpu:8089"}]})
        keys = {c.key for c in collectors.build_collectors(cfg)}
        self.assertEqual(keys, {"jellyfin", "jfactivity", "host.h1.live", "host.h1.info", "host.h1.fs", "host.h1.gpu"})

    def test_meta_lists_hosts_keys_and_colors(self):
        cfg = config.normalize({"hosts": [{"id": "a", "glances": "x"}, {"id": "b", "glances": "y", "color": "pink"}],
                                "uptime": {"G": [{"name": "n", "url": "tcp://a.example:22"}]}})
        m = server.meta(cfg, collectors.build_collectors(cfg))
        self.assertEqual([h["color"] for h in m["hosts"]], ["lilac", "pink"])
        self.assertIn("uptime", m["keys"])
        self.assertIn("host.a.live", m["keys"])
        self.assertNotIn("uptime", server.meta(config.normalize({}), [])["keys"])


class LinkTests(unittest.TestCase):
    cfg = {"link_hosts": {"host.docker.internal": "server1.tailnet.example", "10.0.0.5": "nas.tailnet.example"},
           "public_links": {"server1:8096": "https://jellyfin.example.com"}}

    def test_public_link_keeps_path_and_fragment(self):
        self.assertEqual(collectors.link(self.cfg, "http://host.docker.internal:8096/web/#/details?id=1"),
                         "https://jellyfin.example.com/web/#/details?id=1")

    def test_host_rewrite_keeps_port(self):
        self.assertEqual(collectors.link(self.cfg, "http://10.0.0.5:8989/series/x"), "http://nas.tailnet.example:8989/series/x")

    def test_untouched(self):
        self.assertEqual(collectors.link({}, "http://a.example/"), "http://a.example/")
        self.assertIsNone(collectors.link(self.cfg, None))


class ParserTests(unittest.TestCase):
    def test_pick_nic(self):
        net = [{"interface_name": "lo", "bytes_recv": 10 ** 12}, {"interface_name": "docker0", "bytes_recv": 10 ** 11},
               {"interface_name": "eth0", "bytes_recv": 500}, {"interface_name": "enp3s0", "bytes_recv": 900}]
        self.assertEqual(collectors.pick_nic(net)["interface_name"], "enp3s0")
        self.assertEqual(collectors.pick_nic(net, "eth0")["interface_name"], "eth0")
        self.assertEqual(collectors.pick_nic(net, "wlan9"), {})

    def test_feed_bundles_gap(self):
        rows = [{"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:10:00+00:00", "method": "left breast"},
                {"start": "2026-01-01T00:20:00+00:00", "end": "2026-01-01T00:30:00+00:00", "method": "right breast"}]
        b = collectors.feed_bundles(rows)   # default feed_gap_min (15): one session
        self.assertEqual([(x["sides"], x["minutes"]) for x in b], [(["left", "right"], 30)])
        self.assertEqual(len(collectors.feed_bundles(rows, gap_min=5)), 2)

    def test_uptime_and_durations(self):
        self.assertEqual(alerts.uptime_seconds("2 days, 1:00:05"), 2 * 86400 + 3605)
        self.assertEqual(alerts.uptime_seconds("0:01:00"), 60)
        self.assertIsNone(alerts.uptime_seconds(None))
        self.assertEqual(alerts.fmt_dur(45), "45s")
        self.assertEqual(alerts.fmt_dur(600), "10 min")
        self.assertEqual(collectors.parse_dur("1h 2m 3s"), 3723)

    def test_jf_time(self):
        self.assertEqual(collectors.jf_time("2024-05-01T12:00:00.1234567Z").microsecond, 123456)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="nook-prof-")

    def test_lan_is_home_and_sso_gets_own_profile(self):
        p = profiles.Profiles({"greeting_name": "friend", "profiles": {"public_hosts": ["nook.example.com"],
                                                                       "member_hosts": ["192.0.2.10"],
                                                                       "public_profiles": True}}, self.dir)
        pid, prof, _ = p.resolve(FakeRequest(host="192.0.2.10:8088"))
        self.assertEqual((pid, prof["name"]), ("home", "friend"))
        pid, prof, ident = p.resolve(FakeRequest(host="nook.example.com", headers={"Remote-Email": "sam@example.com", "Remote-Name": "Sam"}))
        self.assertEqual(pid, "sam-example-com")
        self.assertEqual(prof["name"], "Sam")
        self.assertIn("servers", prof["hidden"])

    def test_public_host_without_identity_is_guest(self):
        p = profiles.Profiles({"profiles": {"public_hosts": ["example.com"]}}, self.dir)
        pid, _, _ = p.resolve(FakeRequest(host="nook.example.com"))
        self.assertEqual(pid, "guest")
        self.assertNotIn("guest", [x["id"] for x in p.listing()])

    def test_public_host_is_always_guest_by_default(self):
        p = profiles.Profiles({"profiles": {"public_hosts": ["nook.example.com"], "member_hosts": ["192.0.2.10"],
                                            "home_emails": ["me@example.com"]}}, self.dir)
        for req in (FakeRequest(host="nook.example.com", cookies={"nook_p": "home"}),
                    FakeRequest(host="nook.example.com", headers={"Remote-Email": "me@example.com"}),
                    FakeRequest(host="nook.example.com:443", headers={"X-Forwarded-Host": "192.0.2.10"}),
                    FakeRequest(host="192.0.2.10:8088", headers={"X-Forwarded-Host": "nook.example.com"}),
                    FakeRequest(host="192.0.2.10", headers={"X-Forwarded-Host": "a.example, nook.example.com"}),
                    FakeRequest(host="192.0.2.10", headers={"Forwarded": 'for=1.2.3.4;host="nook.example.com"'})):
            self.assertEqual(p.resolve(req)[0], "guest", req.headers or req.cookies)
            self.assertFalse(p.can_choose(req))
        self.assertTrue(p.can_choose(FakeRequest(host="192.0.2.10")))

    def test_public_profiles_opt_in_trusts_cookie(self):
        p = profiles.Profiles({"profiles": {"public_hosts": ["nook.example.com"], "public_profiles": True}}, self.dir)
        req = FakeRequest(host="nook.example.com", cookies={"nook_p": "home"})
        self.assertEqual(p.resolve(req)[0], "home")
        self.assertTrue(p.can_choose(req))
        self.assertEqual(p.resolve(FakeRequest(host="nook.example.com"))[0], "guest")

    def test_update_ignores_unknown_fields_and_refuses_bad_values(self):
        p = profiles.Profiles({}, self.dir)
        prof = p.update("home", {"name": "Alex", "hidden": ["media"], "evil": 1})
        self.assertEqual(prof["name"], "Alex")
        self.assertNotIn("evil", prof)
        with self.assertRaises(profiles.ProfileError):
            p.update("home", {"name": "Sam", "weather": "nope"})
        self.assertEqual(p.data["home"]["name"], "Alex")   # all or nothing
        self.assertNotIn("weather", p.data["home"])

    def test_new_profile_hidden_from_config(self):
        p = profiles.Profiles({"profiles": {"new_profile_hidden": []}}, self.dir)
        self.assertEqual(p.data[p.create("Sam")]["hidden"], [])


class GuestViewTests(unittest.TestCase):
    cfg = {"public_links": {"server1:8096": "https://jellyfin.example.com"}}

    def test_only_allowlisted_keys_are_sent(self):
        v = guest.view(self.cfg)
        for k in ("publicip", "gluetun", "qbittorrent", "prowlarr", "tailscale", "containers", "storage", "backrest",
                  "babybuddy", "weather.x", "host.a.live", "host.a.info", "jellyfin", "jfactivity", "jellyseerr",
                  "sonarr", "radarr", "some_future_key"):
            self.assertIs(v(k, {"x": 1}), guest.HIDE, k)
        for k in ("meta", "alerts", "uptime", "weather", "gameserver"):
            self.assertIsNot(v(k, {}), guest.HIDE, k)

    def test_media_opt_in_drops_people_devices_and_posters(self):
        v = guest.view({**self.cfg, "profiles": {"guest_media": True}})
        jf = v("jellyfin", {"playing": [{"user": "alice", "device": "TV", "client": "Web", "title": "T", "img": "a" * 32,
                                         "href": "https://jellyfin.example.com/web/#/details?id=1", "new_field": "x"}],
                            "href": "http://server1.example:8096"})
        self.assertEqual(jf["playing"][0], {"title": "T", "href": "https://jellyfin.example.com/web/#/details?id=1"})
        self.assertIsNone(jf["href"])   # internal link
        self.assertIs(v("prowlarr", {}), guest.HIDE)

    def test_weather_without_place_or_coordinates(self):
        wx = guest.view(self.cfg)("weather", {"place": "Town", "temp": 3, "text": "rain",
                                              "href": "https://www.windy.com/?51.51,-0.13,9", "lat": 51.5})
        self.assertEqual(wx, {"temp": 3, "text": "rain"})

    def test_meta_and_alerts(self):
        v = guest.view(self.cfg)
        m = v("meta", {"hosts": [{"id": "a"}], "storage_host": "a", "greeting_name": "Alex", "game_name": "Rust",
                       "keys": ["alerts", "host.a.live", "publicip", "jellyfin", "weather"]})
        self.assertEqual(m, {"greeting_name": None, "hosts": [], "storage_host": None, "game_name": "Rust",
                             "keys": ["alerts", "weather"]})
        a = v("alerts", {"active": [{"id": "fsfull:a:/mnt", "severity": "warning", "title": "box /mnt is nearly full",
                                     "detail": "10.0.0.5", "href": "http://10.0.0.5", "since": 1}],
                         "history": [{"title": "Home public IP changed"}], "delivery": True, "quiet": False})
        self.assertEqual(a["active"], [{"id": "a0", "severity": "warning", "title": "Storage is nearly full", "since": 1}])
        self.assertEqual(a["history"], [])

    def test_uptime_counts_and_public_rows(self):
        u = guest.view(self.cfg)("uptime", {"up": 2, "total": 3, "rows": [
            {"id": "G/ssh", "name": "SSH on server1", "group": "Infra", "up": False, "code": "timeout", "public": False},
            {"id": "G/web", "name": "Website", "group": "Public", "up": True, "ms": 12, "public": True,
             "href": "http://10.0.0.5/"},
            {"id": "G/x", "name": "x", "group": "G", "up": True}]})
        self.assertEqual((u["up"], u["down"], u["total"]), (2, 1, 3))
        self.assertEqual(u["rows"], [{"id": "u0", "name": "Website", "group": "Public", "up": True, "ms": 12, "href": None}])

    def test_game_server_count_only_unless_public_players(self):
        d = {"name": "Rust", "where": "server1", "online_now": 1, "capacity": 10,
             "server": {"state": "up", "world": "Home", "cpu_pct": 3}, "players": [{"name": "alice", "online": True}]}
        g = guest.view(self.cfg)("gameserver", d)
        self.assertEqual(g, {"name": "Rust", "server": {"state": "up"}, "online_now": 1, "capacity": 10})
        g = guest.view({"game_server": {"public_players": True}})("gameserver", d)
        self.assertEqual(g["players"], [{"name": "alice", "online": True}])
        self.assertNotIn("where", g)

    def test_hub_sends_guests_the_redacted_stream(self):
        hub = Hub(guest_view=guest.view({}))
        full, anon = asyncio.Queue(), asyncio.Queue()
        anon.guest = True
        hub.subs.update({full, anon})
        hub.publish("publicip", {"ip": "203.0.113.7"})
        hub.publish("weather", {"place": "Town", "temp": 1})
        hub.publish("gameserver", error="Cannot connect to host 10.0.0.5:5055")
        self.assertEqual(full.qsize(), 3)
        self.assertEqual(anon.qsize(), 2)
        msgs = [anon.get_nowait() for _ in range(2)]
        self.assertNotIn("Town", "".join(msgs))
        self.assertNotIn("10.0.0.5", "".join(msgs))
        self.assertNotIn("203.0.113.7", hub.snapshot(guest=True))
        self.assertIn("203.0.113.7", hub.snapshot())


CGNAT = str(ipaddress.ip_address((100 << 24) | (64 << 16) | 1))   # first carrier-grade NAT address (Tailscale's range)


class SsrfTests(unittest.TestCase):
    def test_public_addr(self):
        for a in ("93.184.216.34", "2606:4700::1111"):
            self.assertTrue(server.public_addr(a), a)
        for a in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "10.9.8.7", "169.254.169.254", CGNAT,
                  "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1", "2002:7f00:1::1",
                  "64:ff9b::a00:1", "not-an-ip"):
            self.assertFalse(server.public_addr(a), a)

    def test_check_public_resolves_names(self):
        for host in ("localhost", "127.0.0.1", "169.254.169.254", "[::1]", "10.0.0.1"):
            with self.assertRaises(server.Blocked, msg=host):
                asyncio.run(server.check_public(host))


PUBLIC = {"Host": "nook.example.com"}


class ServerTests(unittest.IsolatedAsyncioTestCase):
    """The HTTP API as a LAN visitor, a guest on the public host and a spoofer."""
    public_profiles = False

    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer
        cfg = config.normalize({"profiles": {"public_hosts": ["nook.example.com"], "public_profiles": self.public_profiles,
                                             "guest_media": True},
                                "public_links": {"server1:8096": "https://jellyfin.example.com"},
                                "apps": {"jellyfin": {"url": "http://127.0.0.1:9"}}})
        self.app = server.make_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        for t in self.app["tasks"]:   # no collectors/alerts in the background: the test publishes its own data
            t.cancel()
        await asyncio.gather(*self.app["tasks"], return_exceptions=True)
        self.app["tasks"] = []
        hub = self.app["hub"]
        hub.publish("meta", {"hosts": [{"id": "server1"}], "keys": ["publicip", "jellyfin", "host.server1.live"]})
        hub.publish("publicip", {"ip": "203.0.113.7"})
        hub.publish("qbittorrent", {"vpn_ip": "198.51.100.9", "port": 51413, "dl": 1})
        hub.publish("tailscale", {"devices": [{"name": "laptop", "ip": "192.0.2.44"}]})
        hub.publish("host.server1.info", {"name": "server1", "href": "http://server1.example:61208"})
        hub.publish("jellyfin", {"playing": [{"user": "alice", "device": "TV", "title": "Film",
                                              "href": "https://jellyfin.example.com/web/#/details?id=1"}]})
        self.app["profiles"].update("home", {"weather": {"name": "Town", "lat": 12.34, "lon": 56.78}})

    async def asyncTearDown(self):
        await self.client.close()

    async def call(self, method, path, headers=None, **kw):
        """A request as nook's own page would send it: POST/PUT carry Origin = the host addressed."""
        headers = dict(headers or {})
        if method not in ("GET", "HEAD"):
            headers.setdefault("Origin", f"http://{headers.get('Host') or f'{self.client.host}:{self.client.port}'}")
            if "json" not in kw and "data" not in kw:
                kw["json"] = {}
        r = await self.client.request(method, path, headers=headers, **kw)
        return r.status, await r.text()

    LEAKS = ("203.0.113.7", "198.51.100.9", "51413", "192.0.2.44", "alice", "server1.example", "12.34")

    async def test_state_is_redacted_for_guests_only(self):
        _, lan = await self.call("GET", "/api/state")
        for s in ("203.0.113.7", "alice", "192.0.2.44"):
            self.assertIn(s, lan)
        for headers in (PUBLIC, {**PUBLIC, "X-Forwarded-Host": "192.0.2.10"}, {"X-Forwarded-Host": "nook.example.com"},
                        {**PUBLIC, "Cookie": "nook_p=home", "Remote-Email": "me@example.com"}):
            status, body = await self.call("GET", "/api/state", headers)
            self.assertEqual(status, 200)
            for s in self.LEAKS:
                self.assertNotIn(s, body, (headers, s))
            self.assertIn("jellyfin.example.com", body)   # public links survive
            self.assertIn("Film", body)

    async def test_events_snapshot_is_redacted_for_guests(self):
        r = await self.client.get("/api/events", headers=PUBLIC)
        first = (await r.content.readuntil(b"\n\n")).decode()
        r.close()
        self.assertIn("event: snapshot", first)
        for s in self.LEAKS:
            self.assertNotIn(s, first)
        snap = json.loads(first.split("data: ", 1)[1])
        self.assertNotIn("publicip", {m["k"] for m in snap})

    async def test_me_for_guest_hides_home_details(self):
        status, body = await self.call("GET", "/api/me", {**PUBLIC, "Cookie": "nook_p=home"})
        me = json.loads(body)
        self.assertEqual((status, me["id"], me["can_choose"]), (200, "guest", False))
        self.assertNotIn("weather", me["home"])
        self.assertNotIn("12.34", body)
        me = json.loads((await self.call("GET", "/api/me"))[1])
        self.assertEqual((me["id"], me["home"]["weather"]["lat"]), ("home", 12.34))

    async def test_guest_cannot_pick_or_create_profiles(self):
        for body in ({"id": "home"}, {"new": "Mallory"}):
            status, _ = await self.call("POST", "/api/profile/select", PUBLIC, json=body)
            self.assertEqual(status, 403, body)
        self.assertNotIn("mallory", self.app["profiles"].all())
        status, _ = await self.call("POST", "/api/profile/select", json={"id": "home"})
        self.assertEqual(status, 200)

    async def test_member_endpoints_refuse_guests(self):
        for method, path, kw in (("GET", "/api/profiles", {}), ("GET", "/api/jf-users", {}),
                                 ("POST", "/api/alerts/test", {}), ("GET", "/api/linkinfo?url=example.com", {}),
                                 ("POST", "/api/containers/restart", {"json": {"host": "h", "name": "c"}}),
                                 ("PUT", "/api/me", {"json": {"name": "x"}}),
                                 ("PUT", "/api/me", {"json": {"weather": {"name": "x", "lat": 1, "lon": 1}}})):
            for headers in (PUBLIC, {**PUBLIC, "Cookie": "nook_p=home"}, {**PUBLIC, "X-Forwarded-Host": "192.0.2.10"}):
                status, _ = await self.call(method, path, headers, **kw)
                self.assertEqual(status, 403, (method, path, headers))
        self.assertEqual(self.app["profiles"].all()["home"].get("weather", {}).get("name"), "Town")
        status, body = await self.call("GET", "/api/profiles")
        self.assertEqual(status, 200)
        self.assertIn("home", body)

    async def test_linkinfo_refuses_private_targets(self):
        for url in ("http://127.0.0.1:1/", "http://localhost/", "http://169.254.169.254/latest/meta-data",
                    "http://10.0.0.1/", "http://[::1]/", f"http://{CGNAT}/", "172.31.255.1"):
            status, body = await self.call("GET", "/api/linkinfo?url=" + url)
            self.assertEqual(status, 400, (url, body))


class PublicProfilesServerTests(ServerTests):
    """profiles.public_profiles: true: the operator vouches for an auth proxy on the public host."""
    public_profiles = True

    async def test_state_is_redacted_for_guests_only(self):
        _, body = await self.call("GET", "/api/state", PUBLIC)   # still a guest without cookie/identity
        for s in self.LEAKS:
            self.assertNotIn(s, body)
        _, body = await self.call("GET", "/api/state", {**PUBLIC, "Cookie": "nook_p=home"})
        self.assertIn("203.0.113.7", body)

    async def test_me_for_guest_hides_home_details(self):
        me = json.loads((await self.call("GET", "/api/me", {**PUBLIC, "Cookie": "nook_p=home"}))[1])
        self.assertEqual(me["id"], "home")
        me = json.loads((await self.call("GET", "/api/me", PUBLIC))[1])
        self.assertEqual((me["id"], me["can_choose"]), ("guest", True))
        self.assertNotIn("weather", me["home"])

    async def test_guest_cannot_pick_or_create_profiles(self):
        status, _ = await self.call("POST", "/api/profile/select", PUBLIC, json={"new": "Sam"})
        self.assertEqual(status, 200)   # opted in: picking a profile on the public host is allowed

    async def test_member_endpoints_refuse_guests(self):
        # opted in: the profile menu on the public host can list profiles (otherwise picking is impossible)
        status, _ = await self.call("GET", "/api/profiles", PUBLIC)
        self.assertEqual(status, 200)
        status, _ = await self.call("GET", "/api/profiles", {**PUBLIC, "Cookie": "nook_p=home"})
        self.assertEqual(status, 200)
        status, _ = await self.call("GET", "/api/jf-users", PUBLIC)
        self.assertEqual(status, 403)

    async def test_events_snapshot_is_redacted_for_guests(self):
        pass   # same code path as the default case

    async def test_linkinfo_refuses_private_targets(self):
        pass


class AlertRuleTests(unittest.TestCase):
    def test_down_service_and_full_disk(self):
        from hub import Hub
        hub = Hub()
        cfg = config.normalize({"hosts": [{"id": "h1", "name": "box", "glances": "x"}]})
        hub.publish("uptime", {"rows": [{"id": "G/web", "name": "web", "group": "G", "up": False, "code": 502}]})
        hub.publish("host.h1.live", {"cpu": 5, "mem": 40})
        hub.publish("host.h1.fs", {"disks": [{"mnt": "/", "pct": 97.0}]})
        a = alerts.Alerts(cfg, hub, tempfile.mkdtemp(prefix="nook-al-"))
        ids = {c[0]: c for c in a.conditions()}
        self.assertEqual(ids["svc:G/web"][1], "critical")
        self.assertIn("fsfull:h1:/", ids)
        self.assertNotIn("host:h1", ids)


if __name__ == "__main__":
    unittest.main()
