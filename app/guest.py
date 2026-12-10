"""What the anonymous "guest" is sent: an ALLOWLIST per payload key.

The guest is every request that isn't one of your members (see profiles.py): a public host, an unknown
host name, a malformed Host. It gets the same live stream as everyone else, but each payload goes
through the allowlist below first. Only the keys in GUEST are sent at all, and of those only the
fields listed: a key or field that isn't listed (including any added to a collector later) is never
sent to a guest until it is added here on purpose.

By default a guest sees only:
- uptime as counts (up / down / total), plus the rows marked `public: true` in config.yaml;
- weather conditions, without the place name or coordinates;
- the game server's state and online count (players' names only with game_server.public_players);
- alerts with a generic title per kind ("A server is offline"), never the host, disk or container;
- the greeting without anyone's name.
With `profiles.guest_media: true` it also sees media titles (Jellyfin now playing / new / watched,
Jellyseerr requests, Sonarr/Radarr queues and calendars) without viewer, requester or device names
and without Jellyfin poster ids. Links survive only when they point at a `public_links` URL; error
messages are replaced by a generic one (hub.py), since they can quote internal URLs.

`view(cfg)` returns a function (key, data) -> redacted data, or HIDE when the key isn't sent at all.

Spec language: a dict maps field -> spec, where a spec is
  S       a plain value (str, number, bool, None); a list or object in its place is dropped
  LINK    a URL, kept only if it is under a public_links base
  {...}   a nested object with its own allowlist
  [spec]  a list whose items follow spec
  fn      fn(value, ctx) -> what the guest gets
"""
from alerts import guest_title

HIDE = object()
GENERIC_ERROR = "can't reach it"
S, LINK = "plain", "link"

WEATHER = {"unit": S, "temp": S, "feels": S, "code": S, "text": S, "day": S, "wind": S, "sunrise": S, "sunset": S,
           "days": [{"date": S, "code": S, "text": S, "hi": S, "lo": S, "rain": S}],
           "hours": [{"t": S, "temp": S, "rain": S}]}
UPTIME_ROW = {"name": S, "group": S, "href": LINK, "up": S, "ms": S, "since": S, "d1": [S], "d7": [S], "p1": S, "p7": S}
PLAYER = {"name": S, "online": S, "since": S, "last_seen": S, "sessions": S, "total_s": S, "week_s": S}
ARR = {"queue": [{"title": S, "sub": S, "href": LINK, "progress": S, "timeleft": S, "status": S, "warn": S}],
       "queued": S, "missing": S, "href": LINK, "queue_href": LINK, "missing_href": LINK,
       "upcoming": [{"title": S, "sub": S, "at": S, "has": S, "href": LINK, "poster": S}]}
MEDIA = {
    "jellyfin": {"playing": [{"title": S, "series": S, "ep": S, "year": S, "type": S, "href": LINK, "pos": S,
                              "len": S, "paused": S, "live": S}],
                 "latest": [{"title": S, "sub": S, "at": S, "href": LINK, "type": S}],
                 "counts": {"movies": S, "series": S, "episodes": S}, "href": LINK},
    "jfactivity": {"rows": [{"title": S, "sub": S, "minutes": S, "ago": S, "href": LINK}], "href": LINK},
    "jellyseerr": {"count": {"total": S, "pending": S, "processing": S, "approved": S, "available": S},
                   "recent": [{"title": S, "poster": S, "kind": S, "status": S, "rstatus": S, "href": LINK, "at": S}],
                   "href": LINK, "pending_href": LINK},
    "sonarr": ARR,
    "radarr": ARR,
}


def allow(v, spec, ctx):
    """v filtered through spec (see the module docstring)."""
    if spec is S:
        return v if v is None or isinstance(v, (str, int, float, bool)) else None
    if spec is LINK:
        return ctx["link"](v)
    if callable(spec):
        return spec(v, ctx)
    if isinstance(spec, list):
        return [allow(x, spec[0], ctx) for x in v] if isinstance(v, list) else []
    if isinstance(v, dict):
        return {k: allow(v[k], sub, ctx) for k, sub in spec.items() if k in v}
    return None


def _meta(d, ctx):
    return {"greeting_name": None, "hosts": [], "storage_host": None, "game_name": allow(d.get("game_name"), S, ctx),
            "keys": [k for k in d.get("keys") or [] if k in ctx["keys"]]}


def _alerts(d, ctx):
    return {"active": [{"id": f"a{i}", "severity": "critical" if a.get("severity") == "critical" else "warning",
                        "title": guest_title(a.get("id")), "since": allow(a.get("since"), S, ctx)}
                       for i, a in enumerate(d.get("active") or []) if isinstance(a, dict)],
            "history": [], "delivery": bool(d.get("delivery")), "quiet": bool(d.get("quiet"))}


def _uptime(d, ctx):
    rows = [r for r in d.get("rows") or [] if isinstance(r, dict)]
    return {"up": sum(r.get("up") is True for r in rows), "down": sum(r.get("up") is False for r in rows),
            "total": len(rows),
            "rows": [{"id": f"u{i}", **allow(r, UPTIME_ROW, ctx)} for i, r in enumerate(x for x in rows if x.get("public") is True)]}


def _game(d, ctx):
    srv = d.get("server") if isinstance(d.get("server"), dict) else {}
    out = {"name": allow(d.get("name"), S, ctx), "server": allow(srv, {"state": S, "status": S}, ctx),
           "online_now": allow(d.get("online_now"), S, ctx), "capacity": allow(d.get("capacity"), S, ctx)}
    if ctx["public_players"]:
        out.update(allow(d, {"players": [PLAYER], "today": {"play_s": S, "players": S}, "peak": {"n": S}}, ctx))
    return out


GUEST = {"meta": _meta, "alerts": _alerts, "uptime": _uptime, "weather": WEATHER, "gameserver": _game}


def view(cfg):
    pc = cfg.get("profiles") or {}
    spec = {**GUEST, **(MEDIA if pc.get("guest_media") is True else {})}
    bases = [str(v).rstrip("/") for v in (cfg.get("public_links") or {}).values() if v]

    def public_link(u):
        if not isinstance(u, str):
            return None
        return u if any(u == b or u.startswith((b + "/", b + "?", b + "#")) for b in bases) else None

    ctx = {"link": public_link, "keys": spec,
           "public_players": ((cfg.get("game_server") or {}).get("public_players") is True)}

    def apply(key, data):
        if key not in spec:
            return HIDE
        if data is None:
            return None
        return allow(data, spec[key], ctx)

    return apply
