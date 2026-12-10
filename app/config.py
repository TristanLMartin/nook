"""Load config.yaml (path from NOOK_CONFIG) and fill in defaults.

Everything is optional: with an empty file nook still starts and shows the clock, the
uptime section (empty) and nothing else. Each integration switches on when its block is
present (see config.example.yaml and the README's Configuration table). Secrets never go
here; they come from environment variables (NOOK_*), see .env.example.
"""
import logging
import os

import yaml

log = logging.getLogger("nook")

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")


def load(path=None):
    path = path or os.environ.get("NOOK_CONFIG") or DEFAULT_PATH
    try:
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        log.warning("no config at %s: starting with nothing configured (copy config.example.yaml)", path)
        cfg = {}
    return normalize(cfg)


def normalize(cfg):
    cfg = dict(cfg or {})
    # apps: {name: {url, href?}} -- href (what the browser opens) defaults to url (what nook fetches)
    apps = {}
    for name, a in (cfg.get("apps") or {}).items():
        if isinstance(a, str):
            a = {"url": a}
        if not a or not a.get("url"):
            continue
        a = dict(a)
        a["url"] = a["url"].rstrip("/")
        a["href"] = (a.get("href") or a["url"]).rstrip("/")
        apps[name] = a
    cfg["apps"] = apps
    hosts = []
    for h in cfg.get("hosts") or []:
        if not h.get("id") or not h.get("glances"):
            log.warning("hosts: skipping an entry without id + glances: %r", h)
            continue
        h = dict(h)
        h["id"] = str(h["id"])
        h.setdefault("name", h["id"])
        hosts.append(h)
    cfg["hosts"] = hosts
    cfg["uptime"] = {g: [c for c in (items or []) if c.get("name") and c.get("url")]
                     for g, items in (cfg.get("uptime") or {}).items()}
    return cfg


def enabled(cfg, path):
    """Is the config value at a dotted path ("apps.jellyfin", "weather.lat") set?"""
    v = cfg
    for part in path.split("."):
        if not isinstance(v, dict) or part not in v:
            return False
        v = v[part]
    return v is not None and v is not False and v != "" and v != [] and v != {}
