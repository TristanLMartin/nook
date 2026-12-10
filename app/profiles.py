"""Per-person profiles (preferences only — every viewer still receives the same live data), and the
one access-control rule nook has: who is a member and who is the read-only "guest".

Members vs guests (an allowlist; it fails closed):
- `profiles.member_hosts` lists the host names (optionally host:port) your own people open nook by on
  the LAN / VPN, e.g. [nook.home.arpa, 10.0.0.20, localhost]. A request is a member only if its Host and
  every X-Forwarded-Host / Forwarded host= hop it carries parse cleanly and are all in that list.
- Anything else is the shared, read-only "guest": a host that isn't listed (DNS rebinding, a reverse
  proxy that rewrites Host), a malformed Host, or a forwarded hop that isn't listed. The guest gets
  redacted data (see guest.py) and can't pick, create or edit profiles.
- Empty member_hosts = localhost, 127.0.0.1, [::1] and NOOK_BIND (if it is a specific address), with
  a startup warning. Note a reverse proxy that reaches nook as 127.0.0.1 and rewrites Host to that
  would then turn every visitor into a member: list your real LAN names instead.
- `profiles.public_hosts`: hosts reachable from the internet. A request that claims one of them (or a
  subdomain) is always the guest, whatever cookie or identity header it carries, unless
  `profiles.public_profiles: true` (the operator has an auth proxy in front of the public host that
  authenticates every request and strips client-sent Remote-* headers): then cookies and identity
  headers count there too.

Who a member is: the profile picked in the page's profile menu (a year-long cookie), else the
identity headers a forward-auth / SSO proxy sets (Remote-Email / Remote-User / Remote-Name, as sent
by Authelia, Authentik, oauth2-proxy and others). Members without them and the emails listed under
`profiles.home_emails` get the "home" profile. Anyone else gets their own profile, created on first
visit (up to MAX_PROFILES) and edited from the page's customize panel.

Profiles are preferences; the member/guest rule above is the only access control nook has. Put nook
behind your own auth if it is reachable from the internet.

Stored in DATA/profiles.json. A profile only holds overrides; missing keys mean "same as home".
"""
import ipaddress
import json
import logging
import math
import os
import re
import time

log = logging.getLogger("nook")

FIELDS = {
    "name": str,          # display name (greeting)
    "hidden": list,       # section ids ("media") and card ids ("card:baby") to hide
    "order": list,        # section ids, top to bottom
    "weather": dict,      # {name, lat, lon}
    "jellyfin_user": str, # Jellyfin username ("me" for recently watched)
    "shortcuts": list,    # [{url, name, icon (data: URI)}] — nav bar shortcuts
}
COOKIE = "nook_p"
# what a new (non-home) profile hides until its owner changes it; override with profiles.new_profile_hidden
NEW_PROFILE_HIDDEN = ["card:baby", "servers", "storage", "upkeep", "uptime", "downloads"]
MAX_PROFILES = 20        # home + everyone else (the guest isn't counted)
MAX_SHORTCUTS = 50
MAX_ICON = 420_000       # a data: URI; /api/linkinfo makes icons of up to 300 kB (base64: 400 kB)
DEFAULT_MEMBER_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


class ProfileError(ValueError):
    """A profile edit nook refuses (bad value, too many profiles)."""


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40] or "guest"


# ------------------------------------------------------------------ host names
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")


def _valid_name(h):
    return 0 < len(h) <= 253 and all(_LABEL.fullmatch(x) for x in h.split("."))


def parse_host(value):
    """A Host / X-Forwarded-Host / Forwarded host= value as a client sent it -> (host, port or None),
    lower case, without a trailing dot; or None unless it is exactly `name[:port]`, `a.b.c.d[:port]`
    or `[v6][:port]` (so `x@host`, `host:443:1`, `host/path`, non-ASCII and empty values are None)."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    if not v or len(v) > 300 or not v.isascii():
        return None
    if v.startswith("["):
        m = re.fullmatch(r"\[([0-9a-f:.]+)\](?::(\d{1,5}))?", v)
        if not m:
            return None
        try:
            host = f"[{ipaddress.IPv6Address(m[1]).compressed}]"
        except ValueError:
            return None
    else:
        m = re.fullmatch(r"([a-z0-9_.-]+?)\.?(?::(\d{1,5}))?", v)
        if not m or not _valid_name(m[1]):
            return None
        host = m[1]
    port = int(m[2]) if m[2] else None
    if port is not None and not 0 < port < 65536:
        return None
    return host, port


def normalize_host(entry, where="member_hosts"):
    """A member_hosts / public_hosts entry from config.yaml -> (host, port or None). Takes what people
    paste (a scheme, a path, a trailing dot, upper case, an IDN, a bare IPv6 address) and raises
    ValueError, naming the entry, for anything that still isn't a host name / IP with optional port."""
    bad = ValueError(f"profiles.{where}: {entry!r} is not a host name or IP address (optionally host:port)")
    if not isinstance(entry, str) or not entry.strip():
        raise bad
    s = entry.strip()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = re.split(r"[/?#]", s, maxsplit=1)[0]
    if "@" in s:
        raise bad
    if s.count(":") > 1 and not s.startswith("["):
        s = f"[{s}]"   # a bare IPv6 address
    if not s.startswith("["):
        host, sep, port = s.rpartition(":") if ":" in s else (s, "", "")
        host = host[:-1] if host.endswith(".") else host
        try:
            host = host.encode("idna").decode("ascii") if not host.isascii() else host
        except UnicodeError:
            raise bad from None
        s = host + sep + port
    hp = parse_host(s)
    if hp is None:
        raise bad
    return hp


def _host_list(pc, name):
    v = pc.get(name) or []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        raise ValueError(f"profiles.{name} must be a list of host names")
    return [normalize_host(x, name) for x in v]


def default_member_hosts():
    """localhost, 127.0.0.1, [::1] and the address Compose publishes nook on (NOOK_BIND), if specific."""
    out = [parse_host(h) for h in DEFAULT_MEMBER_HOSTS]
    bind = (os.environ.get("NOOK_BIND") or "").strip()
    try:
        ip = ipaddress.ip_address(bind.strip("[]"))
        if not ip.is_unspecified:
            out.append(normalize_host(str(ip), "NOOK_BIND"))
    except ValueError:
        pass
    return list(dict.fromkeys(out))


def host_rules(cfg):
    """(member hosts, public hosts, member hosts were defaulted?) from config; ValueError if invalid."""
    pc = cfg.get("profiles") or {}
    if not isinstance(pc, dict):
        raise ValueError("profiles must be a mapping")
    member, public = _host_list(pc, "member_hosts"), _host_list(pc, "public_hosts")
    return (member or default_member_hosts()), public, not member


def show_host(hp):
    return hp[0] + (f":{hp[1]}" if hp[1] else "")


def _getall(headers, name):
    if hasattr(headers, "getall"):
        return headers.getall(name, [])
    return [headers[name]] if name in headers else []


class Profiles:
    def __init__(self, cfg, data_dir):
        self.path = os.path.join(data_dir, "profiles.json")
        pc = cfg.get("profiles") or {}
        self.home_emails = {e.lower() for e in pc.get("home_emails") or []}
        self.member_hosts, self.public_hosts, defaulted = host_rules(cfg)
        if defaulted:
            log.warning("profiles.member_hosts is empty: only %s count as your own network; any other host "
                        "name nook is opened by (a LAN name or IP, a VPN name) gets the read-only guest view. "
                        "List the names you use in config.yaml, e.g. profiles: {member_hosts: [nook.home.arpa, 10.0.0.20]}",
                        ", ".join(show_host(h) for h in self.member_hosts))
        self.public_profiles = pc.get("public_profiles") is True   # opt-in: trust cookies/identity on public hosts
        self.new_hidden = list(pc.get("new_profile_hidden") if pc.get("new_profile_hidden") is not None else NEW_PROFILE_HIDDEN)
        try:
            with open(self.path) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("home", {"name": cfg.get("greeting_name") or "", "hidden": [],
                                      "created": int(time.time())})

    # -- who is asking --------------------------------------------------------
    @staticmethod
    def hosts(request):
        """Every host the request names: Host, each X-Forwarded-Host hop, each Forwarded host=, parsed
        with parse_host (None where a value doesn't parse, or the request has no single Host)."""
        h = request.headers
        hs = _getall(h, "Host")
        out = [parse_host(hs[0]) if len(hs) == 1 else None]
        for v in _getall(h, "X-Forwarded-Host"):
            out += [parse_host(x) for x in v.split(",")]
        for v in _getall(h, "Forwarded"):
            for m in re.finditer(r'(?:^|[;,\s])host=("[^"]*"|[^;,\s]*)', v, re.I):
                out.append(parse_host(m[1].strip('"')))
        return out

    def _member_host(self, hp):
        host, port = hp
        # an entry without a port takes any port; Host omits the scheme's default port (80/443)
        return any(host == h and (p is None or p == port or (port is None and p in (80, 443)))
                   for h, p in self.member_hosts)

    def _public_host(self, hp):
        return any(hp[0] == h or hp[0].endswith("." + h) for h, _ in self.public_hosts)

    def kind(self, request):
        """"member" (every claimed host is in member_hosts), "public" (a claimed host is a public one)
        or "unknown" (anything else, including a Host or forwarded hop that doesn't parse)."""
        hosts = self.hosts(request)
        if None in hosts:
            return "unknown"
        if any(self._public_host(hp) for hp in hosts):
            return "public"
        return "member" if all(self._member_host(hp) for hp in hosts) else "unknown"

    def public(self, request):
        """Did the request come through a public host?"""
        return self.kind(request) == "public"

    def can_choose(self, request):
        """May this request pick or create a profile (profile menu)? Members only, and on a public
        host only if the operator opted in with profiles.public_profiles."""
        k = self.kind(request)
        return k == "member" or (k == "public" and self.public_profiles)

    def guest(self):
        if "guest" not in self.data:
            self.data["guest"] = {"name": "", "hidden": list(self.new_hidden), "created": int(time.time())}
            self.save()
        return self.data["guest"]

    @staticmethod
    def identity(request):
        h = request.headers
        email = (h.get("Remote-Email") or "").strip().lower()
        user = (h.get("Remote-User") or "").strip()
        name = (h.get("Remote-Name") or "").strip()
        return {"email": email, "user": user, "name": name} if (email or user) else None

    def resolve(self, request):
        """(profile id, profile, identity) for a request; creates a profile for a new SSO user."""
        kind = self.kind(request)
        if kind == "unknown" or (kind == "public" and not self.public_profiles):
            # not one of our own host names, or the public host: always the anonymous guest. Cookies
            # and Remote-* headers are ignored because nothing proves a proxy set them
            return "guest", self.guest(), None
        ident = self.identity(request)
        pid = request.cookies.get(COOKIE)
        if pid in self.data and pid != "guest":   # picked in the profile menu
            self.data[pid]["seen"] = int(time.time())
            return pid, self.data[pid], ident
        if not ident and kind == "public":
            # came through the public URL, but the auth proxy in front of it sent no identity:
            # never hand out (or let them edit) the home profile
            return "guest", self.guest(), None
        if not ident or ident["email"] in self.home_emails:
            return "home", self.data["home"], ident
        pid = slug(ident["email"] or ident["user"])
        if pid not in self.data:
            if self.full():
                log.warning("profiles: %d profiles already; %s gets the guest view", MAX_PROFILES, pid)
                return "guest", self.guest(), None
            first = (ident["name"] or ident["user"] or ident["email"].split("@")[0]).split()[0]
            self.data[pid] = {"name": first.capitalize()[:40], "hidden": list(self.new_hidden),
                              "created": int(time.time()), "email": ident["email"]}
            self.save()
        self.data[pid]["seen"] = int(time.time())
        return pid, self.data[pid], ident

    # -- profiles -------------------------------------------------------------
    def listing(self):
        return [{"id": pid, "name": p.get("name") or pid} for pid, p in self.data.items() if pid != "guest"]

    def full(self):
        return sum(pid != "guest" for pid in self.data) >= MAX_PROFILES

    def create(self, name):
        """A new profile from the profile menu; returns its id."""
        if self.full():
            raise ProfileError(f"there are already {MAX_PROFILES} profiles")
        pid = slug(name)
        while pid in self.data:
            pid += "-2"
        self.data[pid] = {"name": name, "hidden": list(self.new_hidden), "created": int(time.time())}
        self.save()
        return pid

    def update(self, pid, patch):
        """Apply a customize-panel patch: unknown keys are ignored, None resets a key, and a value of
        the wrong shape raises ProfileError (nothing is changed then)."""
        clean = {}
        for k, v in (patch or {}).items():
            if k in FIELDS:
                clean[k] = None if v is None else check_field(k, v)
        p = self.data.setdefault(pid, {})
        for k, v in clean.items():
            if v is None:
                p.pop(k, None)
                if k == "hidden" and pid != "home":
                    p["hidden"] = list(self.new_hidden)   # "reset" = a new person's defaults
            else:
                p[k] = v
        p["updated"] = int(time.time())
        self.save()
        return p

    def all(self):
        return self.data

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


# ------------------------------------------------------------------ profile values
_DATA_ICON = re.compile(r"data:image/[a-z0-9.+-]+(;[a-z0-9=.+-]+)*(;base64)?,[A-Za-z0-9+/=%._~-]*", re.I)


def _text(v, field, limit):
    if not isinstance(v, str) or len(v) > limit or any(ord(c) < 32 for c in v):
        raise ProfileError(f"{field}: text of at most {limit} characters expected")
    return v


def _num(v, field, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise ProfileError(f"{field}: a number from {lo} to {hi} expected")
    return v


def http_url(v):
    """Is v an absolute http(s) URL with a host and nothing that could smuggle another scheme?"""
    return (isinstance(v, str) and len(v) <= 2048 and re.match(r"https?://[^\s/?#@\\]+", v, re.I) is not None
            and not any(ord(c) < 33 for c in v))


def check_field(k, v):
    """A validated copy of one profile field, or ProfileError."""
    if not isinstance(v, FIELDS[k]):
        raise ProfileError(f"{k}: {FIELDS[k].__name__} expected")
    if k == "name":
        return _text(v.strip(), k, 40)
    if k == "jellyfin_user":
        return _text(v.strip(), k, 80)
    if k in ("hidden", "order"):
        if len(v) > 100:
            raise ProfileError(f"{k}: too many entries")
        return [_text(x, k, 60) for x in v]
    if k == "weather":
        return {"name": _text(v.get("name") or "", "weather.name", 80),
                "lat": _num(v.get("lat"), "weather.lat", -90, 90), "lon": _num(v.get("lon"), "weather.lon", -180, 180)}
    if k == "shortcuts":
        if len(v) > MAX_SHORTCUTS:
            raise ProfileError(f"shortcuts: at most {MAX_SHORTCUTS}")
        out = []
        for x in v:
            if not isinstance(x, dict) or not http_url(x.get("url")):
                raise ProfileError("shortcuts: each needs an http(s) url")
            icon = x.get("icon") or None
            if icon is not None and (not isinstance(icon, str) or len(icon) > MAX_ICON or not _DATA_ICON.fullmatch(icon)):
                raise ProfileError("shortcuts: icon must be a data:image/... URI")
            out.append({"url": x["url"], "name": _text(x.get("name") or "", "shortcuts.name", 80), "icon": icon})
        return out
    return v
