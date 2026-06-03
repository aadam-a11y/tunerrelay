#!/usr/bin/env python3
"""
TunerRelay - Reliable IPTV proxy with HDHomeRun emulation + Web GUI
======================================================================
Start the server, then open  http://<your-ip>:5004/ui  to configure
everything via the browser: upload your M3U and XMLTV files, map
channels to guide data, and tweak server settings — no CLI required.

Requirements: Python 3.8+  (zero third-party packages)

Quick start:
  python3 tunerrelay.py                       # configure via GUI
  python3 tunerrelay.py playlist.m3u          # seed playlist from CLI

Add to Plex / Emby / Jellyfin:
  HDHomeRun tuner  →  http://<your-lan-ip>:5004/discover.json
  XMLTV guide      →  http://<your-lan-ip>:5004/epg.xml
"""

import argparse
import base64
import collections
import copy
import gzip
import json
import logging
import os
import queue
import re
import socket
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("tunerrelay")


# ─────────────────────────────────────────────────────────────────────────────
# Global mutable state
# (Updated atomically via do_reload(); reads are GIL-safe for simple refs)
# ─────────────────────────────────────────────────────────────────────────────

g_lock           = threading.Lock()
g_reload_lock    = threading.Lock()   # ensures only one reload runs at a time
g_channels:      list = []
g_epg_xml:       str  = None
g_epg_report:    dict = {}
g_xmltv_ch_list: list = []   # [{id, name}] for the picker UI
g_config:        dict = {}
g_devices:       list = []   # [{id, name, playlist_source, playlist, xtream_url, xtream_username, xtream_password, tuners, enabled}]
g_data_dir:      str  = "/data"


# ─────────────────────────────────────────────────────────────────────────────
# Config  (persisted to  <data_dir>/config.json)
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_CONFIG = {
    # ── Playlist source ──────────────────────────────────────────────────────
    "playlist":          "",       # plain M3U URL or local path
    "playlist_source":   "url",    # "url" | "xtream"
    "xtream_url":        "",       # e.g. http://provider.com:8080
    "xtream_username":   "",
    "xtream_password":   "",
    # ── Guide (XMLTV/EPG) source ─────────────────────────────────────────────
    "xmltv":             "",       # manual XMLTV URL or local path
    "epg_provider":      "manual", # "manual" | "xtream" | "epg_pw" | "tvmaze" | "schedules_direct"
    "epg_country":       "US",     # ISO-3166 alpha-2 code (for epg_pw)
    "epg_timezone":      "",       # IANA tz name for epg_pw (e.g. America/New_York); "" = country default
    "epg_days":          7,        # days of guide data to fetch
    # ── Schedules Direct credentials (for schedules_direct provider) ─────────
    "sd_username":       "",
    "sd_password":       "",
    "sd_lineup":         "",       # e.g. "USA-OTA-12345"; empty = auto-use first configured lineup
    # ── Channel map ──────────────────────────────────────────────────────────
    "map_file":          "",
    # ── Network ──────────────────────────────────────────────────────────────
    "host":              "",
    "port":              5004,
    "tuners":            6,
    "device_id":         "",
    "no_ssdp":           False,
    # ── Scheduling ───────────────────────────────────────────────────────────
    "refresh_hours":     0,        # 0 = disabled; >0 = interval refresh (hours)
    "refresh_hour":      -1,       # -1 = disabled; 0-23 = nightly at this local hour
    # ── Streaming ────────────────────────────────────────────────────────────
    "use_ffmpeg":        True,     # re-mux via ffmpeg to fix TS timestamp issues
}


def _cfg_path() -> str:
    return os.path.join(g_data_dir, "config.json")


def load_config() -> dict:
    try:
        with open(_cfg_path()) as f:
            return {**DEFAULT_CONFIG, **json.load(f)}
    except FileNotFoundError:
        return dict(DEFAULT_CONFIG)
    except Exception as e:
        log.warning(f"Config load error: {e}")
        return dict(DEFAULT_CONFIG)


def save_config(config: dict):
    try:
        os.makedirs(g_data_dir, exist_ok=True)
        with open(_cfg_path(), "w") as f:
            json.dump(config, f, indent=2)
    except Exception as e:
        log.error(f"Could not save config: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Devices  (persisted to  <data_dir>/devices.json)
# Each entry: {id, name, playlist_source, playlist, xtream_url,
#              xtream_username, xtream_password, tuners, enabled}
# ─────────────────────────────────────────────────────────────────────────────

def _devices_path() -> str:
    return os.path.join(g_data_dir, "devices.json")


def load_devices() -> list:
    """Load devices list.  If devices.json is missing, auto-migrate the
    legacy single-playlist config so existing installs keep working."""
    try:
        with open(_devices_path()) as f:
            return json.load(f)
    except FileNotFoundError:
        # First run or pre-devices install — migrate legacy config
        cfg = load_config()
        if cfg.get("playlist") or cfg.get("xtream_url"):
            return [{
                "id":               str(uuid.uuid4())[:8],
                "name":             "Default",
                "playlist_source":  cfg.get("playlist_source", "url"),
                "playlist":         cfg.get("playlist", ""),
                "xtream_url":       cfg.get("xtream_url", ""),
                "xtream_username":  cfg.get("xtream_username", ""),
                "xtream_password":  cfg.get("xtream_password", ""),
                "tuners":           int(cfg.get("tuners", 6)),
                "enabled":          True,
            }]
        return []
    except Exception as e:
        log.warning(f"Devices load error: {e}")
        return []


def save_devices(devices: list):
    try:
        os.makedirs(g_data_dir, exist_ok=True)
        with open(_devices_path(), "w") as f:
            json.dump(devices, f, indent=2)
    except Exception as e:
        log.error(f"Could not save devices: {e}")


def total_tuner_count(devices: list) -> int:
    """Sum of tuner counts across all enabled devices (min 1)."""
    total = sum(d.get("tuners", 1) for d in devices if d.get("enabled", True))
    return max(total, 1)


def effective_xtream_config() -> dict:
    """Resolve usable Xtream credentials for the builder / Xtream API endpoints.

    Xtream credentials may live in either of two places:
      • the legacy global g_config (single-playlist installs), or
      • a device entry in g_devices (the multi-device model the GUI uses).

    The channel builder originally read only g_config, so when a provider is
    added as a *device* the builder issued upstream player_api.php calls with
    empty/stale credentials and got HTTP 401 (or tripped the "Xtream not
    configured" guard → 400).  Prefer g_config when it carries a complete
    Xtream source; otherwise fall back to the first enabled Xtream device.
    Returns {} when no usable Xtream source is configured.
    """
    if (g_config.get("playlist_source") == "xtream"
            and g_config.get("xtream_url")
            and g_config.get("xtream_username")
            and g_config.get("xtream_password")):
        return g_config
    for d in g_devices:
        if not d.get("enabled", True):
            continue
        if d.get("playlist_source") == "xtream" and d.get("xtream_url"):
            return {
                "playlist_source": "xtream",
                "xtream_url":      d.get("xtream_url", ""),
                "xtream_username": d.get("xtream_username", ""),
                "xtream_password": d.get("xtream_password", ""),
            }
    return {}


# ─────────────────────────────────────────────────────────────────────────────
# Channel filter  (persisted to  <data_dir>/channel_filter.json)
# Each entry: { "tvg_id_or_name": { "enabled": bool, "name": str, "group": str } }
# New channels from the M3U are enabled by default if absent from the filter.
# ─────────────────────────────────────────────────────────────────────────────

def _ch_key(ch: dict) -> str:
    """Stable identifier for a channel used as the filter dict key.

    For Xtream channels the name is always used because multiple streams can
    share the same epg_channel_id (tvg_id), making it non-unique as a key.
    Xtream stream names are guaranteed unique by the provider platform.
    EPG matching uses tvg_id independently, so using name here doesn't break it.
    """
    if ch.get("xtream"):
        return ch["name"].strip()
    return (ch.get("tvg_id") or ch["name"]).strip()


def _cf_path() -> str:
    return os.path.join(g_data_dir, "channel_filter.json")


def load_channel_filter() -> dict:
    try:
        with open(_cf_path()) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning(f"Channel filter load error: {e}")
        return {}


def save_channel_filter(cf: dict):
    try:
        os.makedirs(g_data_dir, exist_ok=True)
        with open(_cf_path(), "w") as f:
            json.dump(cf, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log.error(f"Could not save channel filter: {e}")


def apply_channel_filter(channels: list, cf: dict) -> list:
    """Return the filtered + overridden channel list, sorted by user-defined order."""
    result = []
    for ch in channels:
        key   = _ch_key(ch)
        entry = cf.get(key, {})
        if not entry.get("enabled", True):   # absent → enabled by default
            continue
        ch = dict(ch)
        if entry.get("name", "").strip():
            ch["name"] = entry["name"].strip()
        if entry.get("group", "").strip():
            ch["group"] = entry["group"].strip()
        ch["custom_group"] = entry.get("group", "")
        ch["sort_order"]   = entry.get("sort_order", 99999)
        # Apply user-defined channel number if set in the filter
        if entry.get("channel_number", "").strip():
            ch["channel_number"] = entry["channel_number"].strip()
        result.append(ch)
    result.sort(key=lambda c: c.get("sort_order", 99999))
    return result


# ─────────────────────────────────────────────────────────────────────────────
# EPG provider registry
# ─────────────────────────────────────────────────────────────────────────────

EPG_PROVIDERS = {
    "manual": {
        "label": "Custom URL / file upload",
        "url_template": None,
    },
    "xtream": {
        "label": "Xtream Codes server (uses your API credentials)",
        "url_template": None,   # built dynamically from xtream_* config
    },
    "epg_pw": {
        "label": "EPG.pw — free, country + timezone",
        "url_template": "https://epg.pw/xmltv/epg_{country}.xml",
    },
    "tvmaze": {
        "label": "TVmaze — free, US networks (CNN, Fox, NBC, CBS, ESPN…)",
        "url_template": None,   # fetched via TVmaze JSON API, no key needed
    },
    "schedules_direct": {
        "label": "Schedules Direct — $35/yr, Gracenote-quality US/CA guide",
        "url_template": None,   # fetched via SD JSON API with credentials
    },
}

EPG_COUNTRIES = [
    ("US","United States"), ("GB","United Kingdom"), ("CA","Canada"),
    ("AU","Australia"),     ("NZ","New Zealand"),    ("IE","Ireland"),
    ("DE","Germany"),       ("FR","France"),          ("ES","Spain"),
    ("IT","Italy"),         ("NL","Netherlands"),     ("BE","Belgium"),
    ("CH","Switzerland"),   ("AT","Austria"),         ("SE","Sweden"),
    ("NO","Norway"),        ("DK","Denmark"),         ("FI","Finland"),
    ("PL","Poland"),        ("PT","Portugal"),        ("CZ","Czech Republic"),
    ("MX","Mexico"),        ("BR","Brazil"),          ("AR","Argentina"),
    ("IN","India"),         ("ZA","South Africa"),    ("JP","Japan"),
]

# Common IANA timezone names grouped by region.
# EPG.pw accepts ?timezone=<base64(tz_name)> to return times adjusted to that zone.
EPG_TIMEZONES = [
    # ── North America ────────────────────────────────────────────────────────
    ("America/New_York",        "US Eastern (UTC-5/4)"),
    ("America/Chicago",         "US Central (UTC-6/5)"),
    ("America/Denver",          "US Mountain (UTC-7/6)"),
    ("America/Phoenix",         "US Mountain — no DST (UTC-7)"),
    ("America/Los_Angeles",     "US Pacific (UTC-8/7)"),
    ("America/Anchorage",       "US Alaska (UTC-9/8)"),
    ("Pacific/Honolulu",        "US Hawaii (UTC-10)"),
    ("America/Toronto",         "Canada Eastern (UTC-5/4)"),
    ("America/Winnipeg",        "Canada Central (UTC-6/5)"),
    ("America/Edmonton",        "Canada Mountain (UTC-7/6)"),
    ("America/Vancouver",       "Canada Pacific (UTC-8/7)"),
    ("America/Halifax",         "Canada Atlantic (UTC-4/3)"),
    ("America/St_Johns",        "Canada Newfoundland (UTC-3:30/2:30)"),
    ("America/Mexico_City",     "Mexico Central (UTC-6/5)"),
    # ── Europe ───────────────────────────────────────────────────────────────
    ("Europe/London",           "UK / Ireland (UTC+0/1)"),
    ("Europe/Paris",            "Central Europe (UTC+1/2)"),
    ("Europe/Berlin",           "Germany / Central Europe (UTC+1/2)"),
    ("Europe/Madrid",           "Spain (UTC+1/2)"),
    ("Europe/Rome",             "Italy (UTC+1/2)"),
    ("Europe/Amsterdam",        "Netherlands / Belgium (UTC+1/2)"),
    ("Europe/Zurich",           "Switzerland (UTC+1/2)"),
    ("Europe/Stockholm",        "Sweden / Norway / Denmark (UTC+1/2)"),
    ("Europe/Helsinki",         "Finland / Baltic (UTC+2/3)"),
    ("Europe/Warsaw",           "Poland (UTC+1/2)"),
    ("Europe/Lisbon",           "Portugal (UTC+0/1)"),
    ("Europe/Prague",           "Czech Republic / Slovakia (UTC+1/2)"),
    ("Europe/Moscow",           "Russia Moscow (UTC+3)"),
    # ── Asia / Pacific ───────────────────────────────────────────────────────
    ("Asia/Tokyo",              "Japan (UTC+9)"),
    ("Asia/Shanghai",           "China (UTC+8)"),
    ("Asia/Kolkata",            "India (UTC+5:30)"),
    ("Asia/Dubai",              "UAE / Gulf (UTC+4)"),
    ("Asia/Riyadh",             "Saudi Arabia (UTC+3)"),
    ("Asia/Singapore",          "Singapore / Malaysia (UTC+8)"),
    ("Asia/Seoul",              "South Korea (UTC+9)"),
    ("Australia/Sydney",        "Australia Eastern (UTC+10/11)"),
    ("Australia/Adelaide",      "Australia Central (UTC+9:30/10:30)"),
    ("Australia/Perth",         "Australia Western (UTC+8)"),
    ("Pacific/Auckland",        "New Zealand (UTC+12/13)"),
    # ── Africa / Americas South ──────────────────────────────────────────────
    ("Africa/Johannesburg",     "South Africa (UTC+2)"),
    ("America/Sao_Paulo",       "Brazil East (UTC-3/2)"),
    ("America/Argentina/Buenos_Aires", "Argentina (UTC-3)"),
]


# ─────────────────────────────────────────────────────────────────────────────
# Logo overrides  (persisted to  <data_dir>/logo_overrides.json)
# Maps channel key (tvg-id or name) → logo URL (remote or local /logos/ path).
# Priority: logo_override > M3U tvg-logo > XMLTV <icon>
# ─────────────────────────────────────────────────────────────────────────────

def _logo_overrides_path() -> str:
    return os.path.join(g_data_dir, "logo_overrides.json")


def load_logo_overrides() -> dict:
    try:
        with open(_logo_overrides_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_logo_overrides(overrides: dict):
    os.makedirs(g_data_dir, exist_ok=True)
    with open(_logo_overrides_path(), "w", encoding="utf-8") as f:
        json.dump(overrides, f, indent=2)


def _logos_dir() -> str:
    return os.path.join(g_data_dir, "logos")


def _xtream_base(config: dict) -> str:
    """Return the Xtream Codes base URL with credentials query string, or ''."""
    base = config.get("xtream_url", "").strip().rstrip("/")
    user = config.get("xtream_username", "").strip()
    pw   = config.get("xtream_password", "").strip()
    if base and user and pw:
        return f"{base}/{{endpoint}}?username={user}&password={pw}"
    return ""


def _xtream_api_get(config: dict, action: str) -> object:
    """Call a single Xtream Codes player_api.php action and return parsed JSON."""
    base = config.get("xtream_url", "").strip().rstrip("/")
    user = config.get("xtream_username", "").strip()
    pw   = config.get("xtream_password", "").strip()
    url  = f"{base}/player_api.php?username={user}&password={pw}&action={action}"
    req  = urllib.request.Request(url, headers={"User-Agent": "VLC/3.0.18"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def _fetch_xtream_tvg_id_map(config: dict) -> dict:
    """Try to fetch the Xtream M3U playlist and return a name→tvg_id mapping.

    The JSON API's epg_channel_id is often empty even though the M3U has the
    tvg-id attribute filled in.  We do a best-effort M3U download just to build
    a lookup table — if it fails (e.g. provider 884s the endpoint) we return {}
    and the caller falls back to the JSON API data only.
    """
    base = config.get("xtream_url", "").strip().rstrip("/")
    user = config.get("xtream_username", "").strip()
    pw   = config.get("xtream_password", "").strip()
    if not (base and user and pw):
        return {}

    # Try m3u_plus format (most common); fall back to plain m3u
    for fmt in ("m3u_plus", "m3u"):
        url = f"{base}/get.php?username={user}&password={pw}&type={fmt}&output=ts"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "VLC/3.0.18"})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode("utf-8", errors="replace")
            # Parse #EXTINF lines to extract tvg-id and name
            tvg_map: dict = {}
            lines = raw.splitlines()
            i = 0
            while i < len(lines):
                line = lines[i].strip()
                if line.startswith("#EXTINF"):
                    tvg_id = ""
                    m = re.search(r'tvg-id="([^"]*)"', line)
                    if m:
                        tvg_id = m.group(1).strip()
                    # Channel name is after the last comma on the #EXTINF line
                    name_part = line.split(",", 1)[-1].strip() if "," in line else ""
                    if name_part and tvg_id:
                        tvg_map[name_part] = tvg_id
                i += 1
            if tvg_map:
                log.info(f"[xtream] M3U tvg-id map: {len(tvg_map)} entries")
                return tvg_map
        except Exception as e:
            log.debug(f"[xtream] M3U tvg-id fetch failed ({fmt}): {e}")
    return {}


def fetch_xtream_json_channels(config: dict) -> list:
    """Fetch live channels from the Xtream Codes JSON API (player_api.php).

    This bypasses the M3U /get.php endpoint entirely — some providers disable
    or rate-limit it while the JSON API remains open.  Returns a list of
    channel dicts in the same format parse_m3u() produces.

    TVG-IDs are first taken from epg_channel_id in the JSON response.  If that
    is empty, a background M3U fetch is used as a fallback so that channels
    which the provider labels in the M3U but not the JSON API still get their
    tvg-id populated (needed for auto EPG matching).
    """
    base = config.get("xtream_url", "").strip().rstrip("/")
    user = config.get("xtream_username", "").strip()
    pw   = config.get("xtream_password", "").strip()

    log.info("[xtream] Fetching categories via player_api.php …")
    cats_raw = _xtream_api_get(config, "get_live_categories")
    cat_map  = {str(c["category_id"]): c["category_name"] for c in cats_raw}
    log.info(f"[xtream] {len(cat_map)} categories")

    log.info("[xtream] Fetching live streams …")
    streams  = _xtream_api_get(config, "get_live_streams")
    log.info(f"[xtream] {len(streams)} streams")

    # Check how many streams are missing epg_channel_id — if any are missing,
    # do a best-effort M3U fetch to fill in the gaps.
    # Note: epg_channel_id may be missing OR present-but-null in the JSON, so
    # coerce with `or ""` before .strip() — `.get(k, "")` returns None when the
    # key exists with a null value, which would crash on .strip().
    missing = sum(1 for s in streams if not (s.get("epg_channel_id") or "").strip())
    tvg_id_from_m3u: dict = {}
    if missing:
        log.info(f"[xtream] {missing} streams missing epg_channel_id — trying M3U fallback …")
        tvg_id_from_m3u = _fetch_xtream_tvg_id_map(config)

    channels = []
    for s in streams:
        name     = s.get("name") or f"Channel {len(channels)+1}"
        sid      = s.get("stream_id", "")
        cat_name = cat_map.get(str(s.get("category_id", "")), "Uncategorized")
        # Prefer JSON epg_channel_id; fall back to M3U-derived tvg-id by name.
        # `or ""` guards against a present-but-null epg_channel_id (see above).
        tvg_id   = (s.get("epg_channel_id") or "").strip() or tvg_id_from_m3u.get(name, "")
        channels.append({
            "id":             len(channels) + 1,
            "name":           name,
            "url":            f"{base}/live/{user}/{pw}/{sid}.ts",
            "tvg_id":         tvg_id,
            "tvg_name":       name,
            "logo":           s.get("stream_icon", ""),
            "group":          cat_name,
            "channel_number": str(s.get("num", len(channels) + 1)),
            "xtream":         True,   # flag so _ch_key uses name (unique per stream)
        })

    log.info(f"[xtream] Built {len(channels)} channels from JSON API")
    return channels


def build_playlist_url(config: dict) -> str:
    """Return the effective M3U URL from config (plain URL or Xtream Codes)."""
    src = config.get("playlist_source", "url")
    if src == "xtream":
        tmpl = _xtream_base(config)
        if tmpl:
            # output=ts is preferred (gives MPEG-TS stream URLs which work best
            # with our ffmpeg relay), but some providers reject it.  The actual
            # output format tried at fetch time is handled by fetch_xtream_playlist.
            url = tmpl.format(endpoint="get.php") + "&type=m3u_plus&output=ts"
            log.info(f"[playlist] Xtream Codes M3U → {url}")
            return url
        log.warning("[playlist] Xtream Codes selected but credentials incomplete")
        return ""
    return config.get("playlist", "").strip()


def fetch_xtream_playlist(base_url: str) -> str:
    """Fetch an Xtream Codes M3U playlist, trying output format fallbacks.

    Some providers reject output=ts (returning non-standard codes like 884).
    We try ts → hls → no-output, accepting whichever variant the server serves.
    Returns the raw playlist text.
    """
    import random

    # Build candidate URLs: preferred format first, then fallbacks
    candidates = [base_url]
    if "output=ts" in base_url:
        candidates.append(base_url.replace("output=ts", "output=hls"))
        candidates.append(re.sub(r"&output=\w+", "", base_url))
    elif "output=hls" in base_url:
        candidates.append(re.sub(r"&output=\w+", "", base_url))

    user_agents = [
        "VLC/3.0.18",
        "Kodi/19.4",
        "Mozilla/5.0",
    ]

    last_exc = None
    for url_idx, url in enumerate(candidates):
        fmt     = url.split("output=")[-1].split("&")[0] if "output=" in url else "default"
        backoff = 5
        for attempt in range(1, 4):          # up to 3 attempts per URL variant
            ua = user_agents[url_idx % len(user_agents)]
            log.info(f"[playlist] Trying output={fmt} (attempt {attempt}/3) via {ua}")
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    content = r.read().decode("utf-8", errors="replace")
                if content.strip().startswith("#EXTM3U"):
                    log.info(f"[playlist] Fetched successfully with output={fmt}")
                    return content
                log.warning(f"[playlist] Response is not M3U (output={fmt}) — trying next variant")
                break   # bad content, move on immediately to next URL variant
            except urllib.error.HTTPError as e:
                last_exc = e
                # Any HTTP error (4xx/5xx/non-standard like 884) means the server
                # definitively rejected this variant — skip immediately to the next.
                log.warning(f"[playlist] HTTP {e.code} for output={fmt} — skipping to next variant")
                break
            except Exception as e:
                last_exc = e
                jitter = random.uniform(0, backoff * 0.25)
                wait   = round(backoff + jitter, 1)
                log.error(f"[playlist] Network error ({e}) — retrying in {wait}s")
                time.sleep(wait)
                backoff = min(backoff * 2, 30)

    raise RuntimeError(
        f"Playlist fetch failed on all {len(candidates)} URL variants. "
        f"Last error: {last_exc}. "
        f"Check credentials and that the provider server is reachable."
    )


def build_epg_url(config: dict) -> str:
    """Resolve the effective XMLTV URL from provider config or manual entry."""
    provider = config.get("epg_provider", "manual")
    if provider == "xtream":
        tmpl = _xtream_base(config)
        if tmpl:
            url = tmpl.format(endpoint="xmltv.php")
            log.info(f"[epg] Xtream Codes EPG → {url}")
            return url
        log.warning("[epg] Xtream selected but credentials incomplete — falling back to manual")
    elif provider == "epg_pw":
        country = config.get("epg_country", "US").upper()
        url = f"https://epg.pw/xmltv/epg_{country}.xml?lang=en"
        tz = config.get("epg_timezone", "").strip()
        if tz:
            tz_b64 = base64.b64encode(tz.encode()).decode()
            url += f"&timezone={tz_b64}"
        log.info(f"[epg] EPG.pw → {url}")
        return url
    return config.get("xmltv", "").strip()


# ─────────────────────────────────────────────────────────────────────────────
# TVmaze EPG provider  (free, no API key)
# ─────────────────────────────────────────────────────────────────────────────

def fetch_tvmaze_xmltv(days: int = 8) -> str:
    """Fetch US schedule data from the free TVmaze API and return XMLTV."""
    import datetime as _dt

    today     = _dt.date.today()
    all_items: list = []

    for delta in range(-1, days):              # yesterday + (days-1) forward = days total
        date = today + _dt.timedelta(days=delta)
        url  = f"https://api.tvmaze.com/schedule?country=US&date={date}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TunerRelay/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                all_items.extend(json.loads(r.read().decode()))
            time.sleep(0.15)   # be polite to the free API
        except Exception as e:
            log.warning(f"[tvmaze] {date}: {e}")

    if not all_items:
        raise RuntimeError("TVmaze returned no data — check network connectivity")

    _html_tag = re.compile(r"<[^>]+>")

    def _strip(s):
        return _html_tag.sub("", s or "").strip()

    def _fmt(dt):
        off = dt.utcoffset()
        if off is not None:
            total = int(off.total_seconds())
            sign  = "+" if total >= 0 else "-"
            h, m  = divmod(abs(total) // 60, 60)
            tz_s  = f"{sign}{h:02d}{m:02d}"
        else:
            tz_s = "+0000"
        return dt.strftime("%Y%m%d%H%M%S ") + tz_s

    channels: dict = {}   # net_name → {name, logo}
    progs:    list = []

    for item in all_items:
        show    = item.get("show") or {}
        network = show.get("network") or show.get("webChannel") or {}
        net     = network.get("name", "").strip()
        if not net:
            continue
        airstamp = item.get("airstamp", "")
        runtime  = int(item.get("runtime") or 60)
        if not airstamp:
            continue
        try:
            start = _dt.datetime.fromisoformat(airstamp)
            stop  = start + _dt.timedelta(minutes=runtime)
        except Exception:
            continue

        if net not in channels:
            img = show.get("image") or {}
            channels[net] = {"name": net, "logo": img.get("medium", "")}

        progs.append({
            "ch":      net,
            "start":   start,
            "stop":    stop,
            "title":   show.get("name") or "Unknown",
            "ep":      item.get("name", ""),
            "season":  item.get("season"),
            "episode": item.get("number"),
            "desc":    _strip(item.get("summary") or show.get("summary") or ""),
            "genres":  show.get("genres") or [],
        })

    progs.sort(key=lambda p: (p["ch"], p["start"]))

    root = ET.Element("tv")
    root.set("source-info-name", "TVmaze")
    root.set("generator-info-name", "TunerRelay")

    for ch_id, cd in sorted(channels.items()):
        ch_el = ET.SubElement(root, "channel")
        ch_el.set("id", ch_id)
        ET.SubElement(ch_el, "display-name").text = cd["name"]
        if cd.get("logo"):
            ET.SubElement(ch_el, "icon").set("src", cd["logo"])

    for p in progs:
        pe = ET.SubElement(root, "programme")
        pe.set("channel", p["ch"])
        pe.set("start",   _fmt(p["start"]))
        pe.set("stop",    _fmt(p["stop"]))
        t = ET.SubElement(pe, "title"); t.set("lang", "en"); t.text = p["title"]
        if p.get("ep"):
            s = ET.SubElement(pe, "sub-title"); s.set("lang", "en"); s.text = p["ep"]
        if p.get("desc"):
            d = ET.SubElement(pe, "desc"); d.set("lang", "en"); d.text = p["desc"]
        for g in p.get("genres", []):
            c = ET.SubElement(pe, "category"); c.set("lang", "en"); c.text = g
        if p.get("season") is not None and p.get("episode") is not None:
            ep = ET.SubElement(pe, "episode-num")
            ep.set("system", "xmltv_ns")
            ep.text = f"{p['season']-1}.{p['episode']-1}.0"

    log.info(f"[tvmaze] Built XMLTV: {len(channels)} channels, {len(progs)} programmes")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


# ─────────────────────────────────────────────────────────────────────────────
# Schedules Direct EPG provider  (paid — schedulesdirect.org)
# ─────────────────────────────────────────────────────────────────────────────

_SD_BASE            = "https://json.schedulesdirect.org/20141201"
_sd_token_cache: dict = {"token": None, "expires": 0.0}


def _sd_authenticate(username: str, password: str) -> str:
    """Return a valid SD API token, refreshing if needed."""
    import hashlib as _hl
    now = time.time()
    if _sd_token_cache["token"] and _sd_token_cache["expires"] > now + 300:
        return _sd_token_cache["token"]
    pw_hash = _hl.sha1(password.encode()).hexdigest()
    data    = json.dumps({"username": username, "password": pw_hash}).encode()
    req = urllib.request.Request(
        f"{_SD_BASE}/token", data=data,
        headers={"Content-Type": "application/json", "User-Agent": "TunerRelay/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        resp = json.loads(r.read().decode())
    if resp.get("code", -1) != 0:
        raise RuntimeError(f"Schedules Direct auth failed: {resp.get('message', resp)}")
    _sd_token_cache["token"]   = resp["token"]
    _sd_token_cache["expires"] = now + 23 * 3600
    log.info("[sd] Authenticated with Schedules Direct")
    return resp["token"]


def _sd_get(token: str, endpoint: str) -> dict:
    req = urllib.request.Request(
        f"{_SD_BASE}/{endpoint.lstrip('/')}",
        headers={"token": token, "User-Agent": "TunerRelay/1.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _sd_post(token: str, endpoint: str, payload) -> list:
    data = json.dumps(payload).encode()
    req  = urllib.request.Request(
        f"{_SD_BASE}/{endpoint.lstrip('/')}",
        data=data,
        headers={"token": token, "Content-Type": "application/json",
                 "User-Agent": "TunerRelay/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def fetch_sd_lineups(username: str, password: str) -> list:
    """Return the lineups configured in the user's SD account."""
    token = _sd_authenticate(username, password)
    return _sd_get(token, "/lineups").get("lineups", [])


def fetch_sd_xmltv(config: dict, days: int = 7) -> str:
    """Fetch guide data from Schedules Direct and return XMLTV."""
    import datetime as _dt

    username  = config.get("sd_username", "").strip()
    password  = config.get("sd_password", "").strip()
    lineup_id = config.get("sd_lineup", "").strip()
    if not username or not password:
        raise RuntimeError("Schedules Direct: username and password are required")

    token = _sd_authenticate(username, password)

    if not lineup_id:
        lineups = fetch_sd_lineups(username, password)
        if not lineups:
            raise RuntimeError(
                "No lineups found in your SD account — add one at schedulesdirect.org first"
            )
        lineup_id = lineups[0]["lineup"]
        log.info(f"[sd] Auto-selected lineup: {lineup_id}")

    lineup_data = _sd_get(token, f"/lineups/{lineup_id}")
    stations    = {s["stationID"]: s for s in lineup_data.get("stations", [])}
    if not stations:
        raise RuntimeError(f"No stations found in lineup {lineup_id}")
    log.info(f"[sd] Lineup {lineup_id}: {len(stations)} stations")

    today = _dt.date.today()
    dates = [(today + _dt.timedelta(days=i)).isoformat() for i in range(-1, days)]

    # Fetch schedules in batches of 500 stations
    sched_items: list = []
    sids = list(stations.keys())
    for i in range(0, len(sids), 500):
        payload = [{"stationID": sid, "date": dates} for sid in sids[i:i+500]]
        sched_items.extend(_sd_post(token, "/schedules", payload))

    # Collect program IDs and fetch details in batches of 5 000
    prog_ids = {
        p["programID"] for si in sched_items for p in si.get("programs", [])
        if p.get("programID")
    }
    prog_details: dict = {}
    pid_list = list(prog_ids)
    for i in range(0, len(pid_list), 5000):
        for pd in _sd_post(token, "/programs", pid_list[i:i+5000]):
            prog_details[pd["programID"]] = pd
    log.info(f"[sd] {len(sched_items)} station schedules, {len(prog_details)} programs")

    def _fmt(dt_str: str) -> str:
        try:
            dt  = _dt.datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
            off = dt.utcoffset()
            if off is not None:
                total = int(off.total_seconds())
                sign  = "+" if total >= 0 else "-"
                h, m  = divmod(abs(total) // 60, 60)
                tz_s  = f"{sign}{h:02d}{m:02d}"
            else:
                tz_s = "+0000"
            return dt.strftime("%Y%m%d%H%M%S ") + tz_s
        except Exception:
            return dt_str

    root = ET.Element("tv")
    root.set("source-info-name", "Schedules Direct")
    root.set("generator-info-name", "TunerRelay")

    for sid, sta in sorted(stations.items(), key=lambda x: x[1].get("name", "")):
        ch_el    = ET.SubElement(root, "channel"); ch_el.set("id", sid)
        callsign = sta.get("callsign") or sta.get("name", sid)
        ET.SubElement(ch_el, "display-name").text = callsign
        fullname = sta.get("name", "")
        if fullname and fullname != callsign:
            ET.SubElement(ch_el, "display-name").text = fullname
        logo_list = sta.get("stationLogo") or sta.get("logo") or []
        if isinstance(logo_list, list) and logo_list:
            logo_url = logo_list[0].get("URL", "")
        elif isinstance(logo_list, dict):
            logo_url = logo_list.get("URL", "")
        else:
            logo_url = ""
        if logo_url:
            ET.SubElement(ch_el, "icon").set("src", logo_url)

    for si in sched_items:
        sid = si.get("stationID", "")
        for slot in si.get("programs", []):
            pid      = slot.get("programID", "")
            air_time = slot.get("airDateTime", "")
            duration = slot.get("duration", 3600)
            if not air_time:
                continue
            try:
                start_dt = _dt.datetime.fromisoformat(air_time.replace("Z", "+00:00"))
                stop_dt  = start_dt + _dt.timedelta(seconds=int(duration))
            except Exception:
                continue

            pd    = prog_details.get(pid, {})
            title = next(
                (t["title120"] for t in pd.get("titles", []) if "title120" in t), pid
            )

            pe = ET.SubElement(root, "programme")
            pe.set("channel", sid)
            pe.set("start",   _fmt(air_time))
            pe.set("stop",    _fmt(stop_dt.isoformat()))
            t_el = ET.SubElement(pe, "title"); t_el.set("lang", "en"); t_el.text = title

            ep_title = pd.get("episodeTitle150", "")
            if ep_title:
                s = ET.SubElement(pe, "sub-title"); s.set("lang", "en"); s.text = ep_title

            descs     = pd.get("descriptions", {})
            desc_text = (
                next((d.get("description", "") for d in descs.get("description1000", [])), "")
                or next((d.get("description", "") for d in descs.get("description100", [])), "")
            )
            if desc_text:
                d_el = ET.SubElement(pe, "desc"); d_el.set("lang", "en"); d_el.text = desc_text

            for genre_obj in pd.get("genres", []):
                g = genre_obj.get("genre", "")
                if g:
                    c = ET.SubElement(pe, "category"); c.set("lang", "en"); c.text = g

            for meta_src in pd.get("metadata", []):
                for _, md in meta_src.items():
                    season  = md.get("season")
                    episode = md.get("episode")
                    if season and episode:
                        ep = ET.SubElement(pe, "episode-num")
                        ep.set("system", "xmltv_ns")
                        ep.text = f"{season-1}.{episode-1}.0"
                        break

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


def prepare_epg_source(config: dict) -> str:
    """Return the XMLTV source (URL or local path) for the configured provider.

    For tvmaze / schedules_direct, fetches data via their APIs, generates
    XMLTV, saves to g_data_dir, and returns the file path so the existing
    build_epg() pipeline can process it.  All other providers delegate to
    build_epg_url().
    """
    provider = config.get("epg_provider", "manual")
    days     = int(config.get("epg_days", 7))

    if provider == "tvmaze":
        log.info(f"[epg] TVmaze — fetching {days} days of US schedule data …")
        content  = fetch_tvmaze_xmltv(days)
        out_path = os.path.join(g_data_dir, "tvmaze_epg.xml")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(content)
        log.info(f"[epg] TVmaze — saved {len(content):,} bytes → {out_path}")
        return out_path

    if provider == "schedules_direct":
        log.info(f"[epg] Schedules Direct — fetching {days} days …")
        content  = fetch_sd_xmltv(config, days)
        out_path = os.path.join(g_data_dir, "sd_epg.xml")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(content)
        log.info(f"[epg] Schedules Direct — saved {len(content):,} bytes → {out_path}")
        return out_path

    return build_epg_url(config)


# ─────────────────────────────────────────────────────────────────────────────
# M3U parser
# ─────────────────────────────────────────────────────────────────────────────

def _attr(meta: str, key: str) -> str:
    m = re.search(rf'{key}="([^"]*)"', meta)
    return m.group(1) if m else ""


# ─────────────────────────────────────────────────────────────────────────────
# URL normalisation
# ─────────────────────────────────────────────────────────────────────────────

def normalize_source_url(url: str) -> str:
    """
    Rewrite well-known cloud-storage sharing URLs to direct-download form.

    Dropbox shared links:
      https://www.dropbox.com/s/<hash>/file.m3u?dl=0
      https://www.dropbox.com/scl/fi/<hash>/file.m3u?rlkey=<key>&dl=0
    Both need  dl=0  →  dl=1  (or  dl=1  appended if the param is absent).
    The rewritten URL is a direct HTTP download; urllib follows any remaining
    redirects to dl.dropboxusercontent.com automatically.
    """
    import urllib.parse

    if not (url.startswith("http://") or url.startswith("https://")):
        return url   # local file path — nothing to do

    parsed = urllib.parse.urlparse(url)
    host   = parsed.netloc.lower().lstrip("www.")

    if host in ("dropbox.com",):
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if params.get("dl") != ["1"]:
            params["dl"] = ["1"]
            new_query = urllib.parse.urlencode(
                {k: v[0] for k, v in params.items()}
            )
            url = urllib.parse.urlunparse(parsed._replace(query=new_query))
            log.info(f"[url] Dropbox link rewritten for direct download: {url}")

    return url


def parse_m3u(source: str, max_retries: int = 6,
              username: str = "", password: str = "") -> list:
    """Load and parse an M3U playlist from a URL or local file path.

    Retries up to max_retries times with exponential backoff + jitter, then
    raises the last exception so the caller can surface a clean error instead
    of looping forever and hammering the provider server.

    username / password: if provided, sent as HTTP Basic Auth headers.
    """
    import random
    source = normalize_source_url(source)
    if source.startswith("http://") or source.startswith("https://"):
        # Xtream Codes URLs get special multi-variant handling (output=ts fallbacks)
        if "get.php" in source and ("type=m3u" in source or "type=m3u_plus" in source):
            content = fetch_xtream_playlist(source)
        else:
            # Build auth header if credentials were supplied
            auth_header = {}
            if username:
                import base64 as _b64
                token = _b64.b64encode(f"{username}:{password}".encode()).decode()
                auth_header = {"Authorization": f"Basic {token}"}

            backoff = 5
            last_exc = None
            for attempt in range(1, max_retries + 1):
                log.info(f"Fetching playlist from {source}")
                req = urllib.request.Request(
                    source,
                    headers={"User-Agent": "VLC/3.0.18", **auth_header},
                )
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        content = r.read().decode("utf-8", errors="replace")
                    break
                except Exception as e:
                    last_exc = e
                    if attempt >= max_retries:
                        raise RuntimeError(
                            f"Playlist fetch failed after {max_retries} attempts: {e}"
                        ) from e
                    jitter  = random.uniform(0, backoff * 0.25)
                    wait    = round(backoff + jitter, 1)
                    log.error(f"Failed to fetch playlist: {e} — retrying in {wait}s "
                              f"(attempt {attempt}/{max_retries})")
                    time.sleep(wait)
                    backoff = min(backoff * 2, 60)
    else:
        log.info(f"Reading playlist from {source}")
        with open(source, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()

    channels = []
    lines = [l.rstrip() for l in content.splitlines()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF:"):
            meta = line
            name_m = re.search(r",(.+)$", meta)
            name = name_m.group(1).strip() if name_m else "Channel"
            i += 1
            while i < len(lines) and lines[i].startswith("#"):
                i += 1
            if i < len(lines) and lines[i].strip() and not lines[i].startswith("#"):
                url = lines[i].strip()
                ch_num = _attr(meta, "tvg-chno") or str(len(channels) + 1)
                channels.append({
                    "id":             len(channels) + 1,
                    "name":           name,
                    "url":            url,
                    "tvg_id":         _attr(meta, "tvg-id"),
                    "tvg_name":       _attr(meta, "tvg-name") or name,
                    "logo":           _attr(meta, "tvg-logo"),
                    "group":          _attr(meta, "group-title"),
                    "channel_number": ch_num,
                })
        i += 1

    log.info(f"Loaded {len(channels)} channels")
    return channels


# ─────────────────────────────────────────────────────────────────────────────
# XMLTV / EPG
# ─────────────────────────────────────────────────────────────────────────────

def _load_xmltv_content(source: str):
    """Fetch raw XMLTV bytes from URL or file, auto-decompress gzip."""
    source = normalize_source_url(source)
    if source.startswith("http://") or source.startswith("https://"):
        log.info(f"Fetching XMLTV from {source}")
        req = urllib.request.Request(source, headers={"User-Agent": "VLC/3.0.18"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
    else:
        log.info(f"Reading XMLTV from {source}")
        with open(source, "rb") as f:
            data = f.read()

    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data.decode("utf-8", errors="replace")


def load_map_file(path: str) -> dict:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if not k.startswith("//")}
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.error(f"Map file error: {e}")
        return {}


def save_map_file(path: str, map_data: dict):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    wrapper = {
        "//": [
            "TunerRelay channel map.",
            "Key = tvg-id or channel name from M3U.",
            "Value = channel id from XMLTV.",
        ],
        **map_data,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(wrapper, f, indent=2, ensure_ascii=False)


_BAD_GUIDE_NAMES = {"s-channel", "s channel", "unknown", "n/a", "none", "channel"}


def _clean_guide_name(name: str) -> str:
    """Produce a clean channel name from an M3U channel name for use as Plex GuideName.

    Strips IPTV provider noise so Plex has the best chance of matching the
    channel against its Gracenote database:
      "US: NBC 4 (KVOA) TUCSON (D) ᴿᴬᵂ"  →  "NBC 4 KVOA TUCSON"
      "US: ESPN HD"                         →  "ESPN"
      "UK| BBC One HD"                      →  "BBC One"
    """
    # Strip country/region prefix:  "US: ", "UK| ", "CA:", etc.
    name = re.sub(r'^[A-Z]{2,3}[:\|]\s*', '', name)
    # Strip bracketed / parenthesised suffixes like "(D)", "[TUCSON]", "(Pacific)"
    name = re.sub(r'\s*[\(\[][^\)\]]*[\)\]]', '', name)
    # Strip quality tags
    name = re.sub(r'\b(HD|SD|4K|FHD|UHD|WEST|EAST|PACIFIC|ATLANTIC)\b', '',
                  name, flags=re.IGNORECASE)
    # Strip non-ASCII (e.g. ᴿᴬᵂ superscript markers)
    name = re.sub(r'[^\x00-\x7F]+', '', name)
    # Collapse whitespace
    return ' '.join(name.split())


def build_epg(channels: list, xmltv_source: str, manual_map: dict) -> tuple:
    """
    Match M3U channels to XMLTV and return (epg_xml, report, xmltv_ch_list).
    Matching priority: manual override > exact tvg-id > icase tvg-id > display-name.
    """
    try:
        content = _load_xmltv_content(xmltv_source)
    except Exception as e:
        log.error(f"XMLTV load error: {e}")
        return None, {}, []

    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        log.error(f"XMLTV parse error: {e}")
        return None, {}, []

    # ── helpers for fuzzy name normalisation ─────────────────────────────────
    _COUNTRY_PREFIX = re.compile(
        r'^[a-z]{2,3}\s*[:|]\s*', re.IGNORECASE
    )
    _NOISE_WORDS = re.compile(
        r'\b(hd|fhd|sd|4k|uhd|full[\s-]?hd|the|\+\s*\d+|east|west|'
        r'central|mountain|pacific|eastern|channel|network|tv|television)\b',
        re.IGNORECASE
    )

    def _norm(s: str) -> str:
        """Normalise a channel name for fuzzy matching."""
        s = _COUNTRY_PREFIX.sub('', s.strip())
        s = _NOISE_WORDS.sub(' ', s)
        s = re.sub(r'[^a-z0-9 ]', ' ', s.lower())
        return ' '.join(s.split())

    # ── Index XMLTV channels ──────────────────────────────────────────────────
    xmltv_ch: dict[str, ET.Element] = {
        e.get("id", "").strip(): e
        for e in root.findall("channel")
        if e.get("id", "").strip()
    }
    xmltv_id_lower  = {k.lower(): k for k in xmltv_ch}

    # Build several lookup tables: exact name, normalised name,
    # and a sorted list of (norm, cid) for contains-search.
    xmltv_name_lower: dict[str, str] = {}    # display-name lower → cid
    xmltv_norm:       dict[str, str] = {}    # _norm(display-name) → cid
    xmltv_norm_list:  list           = []    # [(norm, cid)] — for partial search

    for cid, elem in xmltv_ch.items():
        dn = elem.findtext("display-name", "").strip()
        if dn:
            xmltv_name_lower[dn.lower()] = cid
            n = _norm(dn)
            if n and n not in xmltv_norm:
                xmltv_norm[n] = cid
                xmltv_norm_list.append((n, cid))

    log.info(
        f"[epg] XMLTV: {len(xmltv_ch)} channels, "
        f"{len(root.findall('programme'))} programmes"
    )
    # Diagnostic: show 8 sample XMLTV entries (id + display-name) to help
    # identify why auto-matching may fail.
    sample_items = list(xmltv_ch.items())[:8]
    for s_cid, s_elem in sample_items:
        s_dn = s_elem.findtext("display-name", "?")
        log.info(f"  [epg] xmltv sample  id={s_cid!r:<30}  name={s_dn!r}")

    ch_map: dict[int, str] = {}
    report: dict[str, dict] = {}

    for ch in channels:
        tvg_id = ch.get("tvg_id", "").strip()
        name   = ch["name"].strip()
        xmltv_id = src = None

        # 1 — Manual overrides (highest priority)
        if tvg_id in manual_map:
            xmltv_id, src = manual_map[tvg_id], "manual (tvg-id)"
        elif name in manual_map:
            xmltv_id, src = manual_map[name], "manual (name)"
        # 2 — Exact XMLTV channel-id match (provider tvg-id == XMLTV id)
        elif tvg_id and tvg_id in xmltv_ch:
            xmltv_id, src = tvg_id, "auto exact"
        elif tvg_id and tvg_id.lower() in xmltv_id_lower:
            xmltv_id, src = xmltv_id_lower[tvg_id.lower()], "auto (icase id)"
        # 3 — Exact display-name match (case-insensitive)
        elif (tvg_id or name).lower() in xmltv_name_lower:
            xmltv_id, src = xmltv_name_lower[(tvg_id or name).lower()], "auto (name)"
        else:
            # 4 — Normalised name match (strips HD, SD, 4K, country prefixes…)
            for search in dict.fromkeys(
                [_norm(tvg_id), _norm(name)]  # try tvg-id first, then display name
            ):
                if not search:
                    continue
                if search in xmltv_norm:
                    xmltv_id, src = xmltv_norm[search], "auto (norm)"
                    break

            # 5 — Partial / contains match:
            #     our normalised name is a substring of the XMLTV name,
            #     or the XMLTV name is a substring of ours.
            #     Prefer the candidate whose length is closest to ours.
            if not xmltv_id:
                search = _norm(name) or _norm(tvg_id)
                if search and len(search) >= 3:
                    best_cid = best_delta = None
                    for xn, xid in xmltv_norm_list:
                        if search in xn or xn in search:
                            delta = abs(len(xn) - len(search))
                            if best_delta is None or delta < best_delta:
                                best_cid, best_delta = xid, delta
                    if best_cid is not None:
                        xmltv_id, src = best_cid, "auto (partial)"

        if xmltv_id and xmltv_id in xmltv_ch:
            ch_map[ch["id"]] = xmltv_id
            report[name] = {"xmltv_id": xmltv_id, "match": src}
            log.info(f"  [epg] ✓  {name:<44}  →  {xmltv_id}  ({src})")
        else:
            report[name] = {"xmltv_id": None, "match": "unmatched"}
            # Log sample XMLTV display names so the user knows what to search
            # for in the Mapping tab.
            norm_search = (_norm(name) or _norm(tvg_id))[:4]
            hints = []
            if norm_search:
                for x_cid, x_elem in list(xmltv_ch.items())[:2000]:
                    x_dn = x_elem.findtext("display-name", "")
                    if norm_search in _norm(x_dn):
                        hints.append(x_dn)
                        if len(hints) >= 3:
                            break
            hint_str = ", ".join(f'"{h}"' for h in hints) if hints else "no close matches found"
            log.warning(
                f"  [epg] ✗  {name!r}  tvg-id={tvg_id!r}  "
                f"XMLTV hints: {hint_str}"
            )

    matched = sum(1 for v in report.values() if v["xmltv_id"])
    log.info(f"[epg] Matched {matched}/{len(channels)} channels")

    # Build filtered output XMLTV.
    needed = set(ch_map.values())   # set of XMLTV channel ids that have a match

    # Reverse map: XMLTV id → GuideNumber string (e.g. "ESPN.us1" → "1").
    # Using GuideNumber as the XMLTV channel id makes Plex auto-match
    # channels in the wizard (GuideNumber "1" matches XMLTV channel id "1")
    # AND programme lookups succeed because <programme channel="1"> matches
    # <channel id="1">.  Without this remapping the channel elements say "1"
    # but programme elements still say "ESPN.us1" → Plex finds zero matches
    # and the guide stays empty.
    reverse_map: dict[str, str] = {}   # XMLTV id → channel_number
    for ch in channels:
        xid = ch_map.get(ch["id"])
        if xid:
            reverse_map[xid] = ch["channel_number"]

    out = ET.Element("tv")
    out.set("source-info-url", "https://github.com/tunerrelay")
    out.set("source-info-name", "TunerRelay")
    out.set("generator-info-name", "TunerRelay")
    out.set("generator-info-url", "https://github.com/tunerrelay")

    for ch in channels:
        xid = ch_map.get(ch["id"])
        if not xid:
            continue
        new_ch = ET.SubElement(out, "channel")
        # Use GuideNumber as channel id so Plex wizard auto-matches and
        # programme lookups find <programme channel="GuideNumber">.
        new_ch.set("id", ch["channel_number"])
        # deepcopy each child so that if two M3U channels share the same
        # XMLTV id, both get a full <display-name> and <icon> — ET.append()
        # moves elements out of their source tree rather than copying them,
        # which would leave the second channel with an empty <channel> block.
        for child in xmltv_ch[xid]:
            new_ch.append(copy.deepcopy(child))

        # If the M3U provided a tvg-logo URL, use it as the channel icon.
        # Remove any <icon> elements inherited from the XMLTV source and
        # replace with the M3U logo so Plex shows the provider's logo even
        # when it cannot match the channel in its own database.
        m3u_logo = ch.get("logo", "").strip()
        if m3u_logo:
            for old_icon in new_ch.findall("icon"):
                new_ch.remove(old_icon)
            icon_el = ET.SubElement(new_ch, "icon")
            icon_el.set("src", m3u_logo)

    for prog in root.findall("programme"):
        orig_ch = prog.get("channel")
        if orig_ch in needed:
            # Remap channel attr from XMLTV id to GuideNumber before appending.
            # root.findall() returns a list so modifying in-place then
            # appending (which moves the element) is safe.
            prog.set("channel", reverse_map[orig_ch])

            # Plex DVR classifies a recording as Movie or TV Show based on
            # whether the programme has an <episode-num> element.  Without one,
            # Plex defaults to Movie for every recording.  We synthesise a
            # dd_progid-style episode-num (EP<start_time>.0000) so Plex treats
            # the programme as a TV show episode.  Programmes that already carry
            # an <episode-num> are left untouched, and programmes whose
            # <category> text contains "movie" or "film" are skipped so that
            # genuine movies still record into the Movies library.
            if prog.find("episode-num") is None:
                cats = [
                    (c.text or "").lower()
                    for c in prog.findall("category")
                ]
                is_movie = any(
                    kw in cat for cat in cats for kw in ("movie", "film")
                )
                if not is_movie:
                    ep = ET.SubElement(prog, "episode-num")
                    ep.set("system", "dd_progid")
                    # Use the start time digits as a unique programme ID so
                    # Plex can distinguish individual airings.
                    start_digits = re.sub(r"[^0-9]", "", prog.get("start", ""))[:14]
                    ep.text = f"EP{start_digits}.0000"

            out.append(prog)

    # No DOCTYPE declaration: Plex's background guide downloader tries to
    # fetch the DTD URL, gets 404, and enters a retry loop.  The wizard
    # parser ignores DOCTYPE (so channel-mapping worked), but the downloader
    # does not.  XMLTV is self-describing — no DOCTYPE needed.
    epg_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        + ET.tostring(out, encoding="unicode")
    )

    xmltv_ch_list = sorted(
        [{"id": cid, "name": elem.findtext("display-name", cid)}
         for cid, elem in xmltv_ch.items()],
        key=lambda x: x["name"].lower(),
    )

    return epg_xml, report, xmltv_ch_list


# ─────────────────────────────────────────────────────────────────────────────
# Hot reload
# ─────────────────────────────────────────────────────────────────────────────

def do_reload(config: dict) -> str:
    """Reload channels and EPG from config. Returns a human-readable status.

    Only one reload may run at a time.  If a reload is already in progress
    (e.g. triggered by simultaneous API calls during initial setup), the
    second caller returns immediately instead of spawning a concurrent fetch
    that would hammer the provider and trigger rate-limiting.
    """
    global g_channels, g_epg_xml, g_epg_report, g_xmltv_ch_list, g_config
    if not g_reload_lock.acquire(blocking=False):
        log.info("[reload] Already in progress — skipping duplicate request")
        return "Reload already in progress"
    try:
        return _do_reload_inner(config)
    finally:
        g_reload_lock.release()


def apply_mapping_update(config: dict) -> str:
    """Apply sort-order / XMLTV-map changes WITHOUT re-fetching the playlist.

    Called by _api_mapping_save so that drag-reorder is reflected immediately
    even for Xtream sources (which would otherwise require a slow network fetch
    of thousands of channels).  Re-sorts g_channels in-place using the updated
    channel_filter, then rebuilds the EPG from the already-loaded channel list.
    Falls back to a full do_reload if g_channels is empty (first run).
    """
    global g_channels, g_epg_xml, g_epg_report, g_xmltv_ch_list, g_config

    with g_lock:
        current_channels = list(g_channels)   # snapshot under lock

    if not current_channels:
        # Nothing loaded yet — do a full reload instead
        return do_reload(config)

    if not g_reload_lock.acquire(blocking=False):
        log.info("[mapping] Reload in progress — waiting to apply mapping update")
        # Block until the current reload finishes, then proceed
        g_reload_lock.acquire(blocking=True)

    try:
        # Re-apply channel filter (sort order + custom_group) to in-memory channels
        cf = load_channel_filter()
        channels = apply_channel_filter(current_channels, cf)

        # Apply logo overrides
        logo_overrides = load_logo_overrides()
        for ch in channels:
            key = (ch.get("tvg_id") or ch["name"]).strip()
            if key in logo_overrides:
                ch["logo"] = logo_overrides[key]

        # Rebuild EPG with the updated manual XMLTV map (no network fetch)
        epg_xml, epg_report, xmltv_ch_list = g_epg_xml, dict(g_epg_report), list(g_xmltv_ch_list)
        xmltv = prepare_epg_source(config)
        if xmltv:
            try:
                manual_map = load_map_file(config.get("map_file", ""))
                epg_xml, epg_report, xmltv_ch_list = build_epg(channels, xmltv, manual_map)
            except Exception as e:
                log.error(f"[mapping] EPG rebuild error: {e}\n{traceback.format_exc()}")

        # Write filtered EPG to disk
        if epg_xml:
            epg_file = os.path.join(g_data_dir, "epg_filtered.xml")
            try:
                with open(epg_file, "w", encoding="utf-8") as f:
                    f.write(epg_xml)
            except Exception as e:
                log.warning(f"[mapping] Could not write filtered guide: {e}")

        # Re-annotate guide names
        xmltv_display = {item["id"]: item["name"] for item in xmltv_ch_list}
        for ch in channels:
            xid        = epg_report.get(ch["name"], {}).get("xmltv_id")
            xmltv_name = xmltv_display.get(xid, "").strip() if xid else ""
            if xmltv_name and xmltv_name.lower() not in _BAD_GUIDE_NAMES:
                ch["guide_name"] = xmltv_name
            else:
                ch["guide_name"] = _clean_guide_name(ch["name"]) or ch["name"]

        with g_lock:
            g_channels      = channels
            g_epg_xml       = epg_xml
            g_epg_report    = epg_report
            g_xmltv_ch_list = xmltv_ch_list
            g_config        = config

        Handler.channels = channels
        Handler.epg_xml  = epg_xml

        log.info(f"[mapping] Applied — {len(channels)} channels, sort updated")
        return f"Mapping saved ({len(channels)} channels)"
    finally:
        g_reload_lock.release()


def _load_channels_for_device(device: dict) -> list:
    """Fetch raw channels from a single device config.
    Returns a list of channel dicts (may be empty on error)."""
    src = device.get("playlist_source", "url")
    dev_cfg = {
        "playlist_source": src,
        "playlist":        device.get("playlist", ""),
        "xtream_url":      device.get("xtream_url", ""),
        "xtream_username": device.get("xtream_username", ""),
        "xtream_password": device.get("xtream_password", ""),
    }
    try:
        if src == "xtream" and device.get("xtream_url"):
            chs = fetch_xtream_json_channels(dev_cfg)
        else:
            url = build_playlist_url(dev_cfg)
            if not url:
                log.warning(f"[device:{device['name']}] No playlist URL configured")
                return []
            # Apply HTTP Basic Auth credentials if provided for this device
            username = device.get("username", "").strip()
            password = device.get("password", "")
            chs = parse_m3u(url, username=username, password=password)
        log.info(f"[device:{device['name']}] Loaded {len(chs)} channels")
        return chs
    except Exception as e:
        log.error(f"[device:{device['name']}] Load error: {e}")
        return []


def _merge_device_channels(primary: list, extra: list, device_id: str) -> list:
    """Add channels from 'extra' as alternate sources on 'primary'.

    Matching is done by normalised name (_norm).  If a channel already exists
    in primary its sources list gains a new entry for device_id.  If it is
    new it is appended with only that device as a source.
    """
    import re as _re

    def _n(s):
        s = s.lower()
        s = _re.sub(r'\b(hd|sd|4k|channel|network|tv|the)\b', '', s)
        return _re.sub(r'[^a-z0-9]', '', s)

    name_idx = {_n(ch["name"]): i for i, ch in enumerate(primary)}
    for ch in extra:
        key = _n(ch["name"])
        if key in name_idx:
            src_list = primary[name_idx[key]].setdefault("sources", [])
            # Only add if this device isn't already listed
            if not any(s.get("device_id") == device_id for s in src_list):
                src_list.append({"device_id": device_id, "url": ch["url"]})
        else:
            ch["sources"] = [{"device_id": device_id, "url": ch["url"]}]
            name_idx[key] = len(primary)
            primary.append(ch)
    return primary


def _do_reload_inner(config: dict) -> str:
    """Inner reload logic — called only when g_reload_lock is held."""
    global g_channels, g_epg_xml, g_epg_report, g_xmltv_ch_list, g_config, g_devices

    # ── Load devices (multi-device pooling) ───────────────────────────────────
    devices = load_devices()
    enabled = [d for d in devices if d.get("enabled", True)]

    channels: list = []

    if enabled:
        # Primary device — load first so its channels get priority ordering
        primary_dev = enabled[0]
        channels = _load_channels_for_device(primary_dev)
        # Tag each primary channel with its source
        for ch in channels:
            ch.setdefault("sources", [{"device_id": primary_dev["id"], "url": ch["url"]}])

        # Additional devices — merge as alternate sources
        for dev in enabled[1:]:
            extra = _load_channels_for_device(dev)
            channels = _merge_device_channels(channels, extra, dev["id"])

        if not channels:
            g_config  = config
            g_devices = devices
            return "No channels loaded from any device — check device configs"
    else:
        # ── Legacy / single-playlist fallback ────────────────────────────────
        if config.get("playlist_source") == "xtream" and config.get("xtream_url"):
            try:
                channels = fetch_xtream_json_channels(config)
            except Exception as e:
                return f"Xtream API error: {e}"
            if not channels:
                g_config = config
                return "Xtream API returned no channels — check credentials"
        else:
            playlist = build_playlist_url(config)
            if not playlist:
                g_config = config
                return "No playlist configured — add one via the GUI"
            try:
                channels = parse_m3u(playlist)
            except Exception as e:
                return f"Playlist error: {e}"

    # Apply channel filter: enable/disable channels and custom name/group overrides
    cf = load_channel_filter()
    channels = apply_channel_filter(channels, cf)
    log.info(f"[filter] {len(channels)} channels after applying channel filter")

    # Apply logo overrides (uploaded images take priority over M3U tvg-logo)
    logo_overrides = load_logo_overrides()
    for ch in channels:
        key = (ch.get("tvg_id") or ch["name"]).strip()
        if key in logo_overrides:
            ch["logo"] = logo_overrides[key]

    epg_xml, epg_report, xmltv_ch_list = None, {}, []
    xmltv = prepare_epg_source(config)   # resolves provider → URL or fetches API data
    if xmltv:
        try:
            manual_map = load_map_file(config.get("map_file", ""))
            epg_xml, epg_report, xmltv_ch_list = build_epg(channels, xmltv, manual_map)
        except Exception as e:
            log.error(f"EPG error: {e}\n{traceback.format_exc()}")

    # Write filtered EPG to disk so Plex can read it as a local file
    if epg_xml:
        epg_file = os.path.join(g_data_dir, "epg_filtered.xml")
        try:
            with open(epg_file, "w", encoding="utf-8") as f:
                f.write(epg_xml)
            log.info(f"[epg] Filtered guide written to {epg_file}")
        except Exception as e:
            log.warning(f"[epg] Could not write filtered guide to disk: {e}")

    # Annotate each channel with a clean GuideName for lineup.json.
    # Preference order:
    #   1. XMLTV display-name (e.g. "ESPN") — if it looks like a real name
    #   2. Cleaned M3U name   (e.g. "NBC 4 KVOA TUCSON") — when XMLTV gives
    #      a generic placeholder like "S-channel" or "Unknown"
    xmltv_display = {item["id"]: item["name"] for item in xmltv_ch_list}
    for ch in channels:
        xid        = epg_report.get(ch["name"], {}).get("xmltv_id")
        xmltv_name = xmltv_display.get(xid, "").strip() if xid else ""
        if xmltv_name and xmltv_name.lower() not in _BAD_GUIDE_NAMES:
            ch["guide_name"] = xmltv_name
        else:
            # XMLTV name is missing or a generic placeholder — derive a clean
            # name from the M3U channel name so Plex shows something useful.
            ch["guide_name"] = _clean_guide_name(ch["name"]) or ch["name"]

    with g_lock:
        g_channels      = channels
        g_epg_xml       = epg_xml
        g_epg_report    = epg_report
        g_xmltv_ch_list = xmltv_ch_list
        g_config        = config
        g_devices       = devices   # keep in sync with what was loaded

    Handler.channels   = channels
    Handler.epg_xml    = epg_xml
    Handler.epg_report = epg_report
    Handler.tuner_count = total_tuner_count(devices) if devices else int(config.get("tuners", 6))

    # (Re-)arm the auto-refresh timer with the current interval setting.
    # Defined below; Python resolves function names at call time so the
    # forward reference is fine.
    _schedule_refresh(config.get("refresh_hours", 0))

    matched = sum(1 for v in epg_report.values() if v.get("xmltv_id"))
    dev_summary = f" across {len(devices)} device(s)" if devices else ""
    return f"Loaded {len(channels)} channels{dev_summary}, {matched} matched to guide"


# ─────────────────────────────────────────────────────────────────────────────
# Stream proxy
# ─────────────────────────────────────────────────────────────────────────────
# Auto-refresh background thread
# ─────────────────────────────────────────────────────────────────────────────

_refresh_lock  = threading.Lock()
_refresh_timer = None   # threading.Timer


def _schedule_refresh(hours: float):
    """Cancel any pending refresh and schedule the next one."""
    global _refresh_timer
    with _refresh_lock:
        if _refresh_timer is not None:
            _refresh_timer.cancel()
            _refresh_timer = None
        if hours and hours > 0:
            _refresh_timer = threading.Timer(
                hours * 3600, _do_auto_refresh, args=(hours,)
            )
            _refresh_timer.daemon = True
            _refresh_timer.start()
            log.info(f"[refresh] Next auto-refresh in {hours}h")


def _do_auto_refresh(hours: float):
    """Called by the timer: reload then reschedule."""
    log.info("[refresh] Auto-refresh triggered — re-fetching playlist and guide")
    with g_lock:
        cfg = dict(g_config)
    msg = do_reload(cfg)
    log.info(f"[refresh] {msg}")
    _schedule_refresh(hours)


def _start_nightly_watcher():
    """Background thread that fires do_reload at the configured local hour.

    Checks the clock every 30 s.  When the current local hour matches
    refresh_hour and the minute is < 2, the reload fires (once per calendar
    day).  This is independent of the interval-based refresh_hours timer so
    both can be active simultaneously.
    """
    def _watcher():
        last_fired_day = -1
        while True:
            time.sleep(30)
            with g_lock:
                cfg = dict(g_config)
            hour = int(cfg.get("refresh_hour", -1))
            if hour < 0:
                continue
            now = time.localtime()
            if now.tm_hour == hour and now.tm_min < 2 and now.tm_yday != last_fired_day:
                last_fired_day = now.tm_yday
                log.info(f"[scheduler] Nightly refresh firing at {hour:02d}:00 local time")
                try:
                    msg = do_reload(cfg)
                    log.info(f"[scheduler] {msg}")
                except Exception as e:
                    log.error(f"[scheduler] {e}\n{traceback.format_exc()}")

    t = threading.Thread(target=_watcher, daemon=True, name="nightly-watcher")
    t.start()
    log.info("[scheduler] Nightly watcher started")


# ─────────────────────────────────────────────────────────────────────────────

CHUNK_SIZE = 65536

# ── URL variant fallback & diagnostics ──────────────────────────────────────
# Some Xtream providers serve certain channels (often 24/7 news like CNN) as
# HLS only, even when the Xtream URL is built with .ts.  When a connection
# attempt produces less than _MIN_GOOD_BYTES before EOF, we fall back to the
# alternate extension (.ts ↔ .m3u8) and pin the variant that works.
#
# Also: ffmpeg stderr is no longer silenced — on failure it is logged, and
# the last N lines are kept for post-mortem inspection.
_URL_VARIANT_OVERRIDE: dict = {}
_URL_VARIANT_LOCK = threading.Lock()
_MIN_GOOD_BYTES = 512 * 1024   # 512 KB = ~0.5 s at 8 Mbps
_FFMPEG_STDERR_TAIL = 20       # lines of stderr to retain / log on failure


def _url_variants(url: str) -> list:
    """Return candidate URLs to try, in order, for Xtream-style endpoints."""
    u = url.rstrip("/")
    lower = u.lower()
    out = [url]
    if lower.endswith(".ts"):
        out.append(u[:-3] + ".m3u8")
    elif lower.endswith(".m3u8"):
        out.append(u[:-5] + ".ts")
    seen = set()
    uniq = []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def _remember_working_variant(original: str, working: str) -> None:
    if original == working:
        return
    with _URL_VARIANT_LOCK:
        _URL_VARIANT_OVERRIDE[original] = working
    log.info(f"[src] Pinned working variant: ...{original[-40:]}  →  ...{working[-40:]}")


def _resolved_url(url: str) -> str:
    with _URL_VARIANT_LOCK:
        return _URL_VARIANT_OVERRIDE.get(url, url)


def _drain_stderr_tail(proc, tail: collections.deque) -> None:
    """Background thread target: keep a rolling tail of ffmpeg's stderr."""
    try:
        for raw in iter(proc.stderr.readline, b""):
            try:
                line = raw.decode("utf-8", errors="replace").rstrip()
            except Exception:
                continue
            if line:
                tail.append(line)
    except Exception:
        pass

# Keep the per-client queue small.  At typical IPTV bitrates (5–10 Mbps) one
# 65 KB chunk ≈ 0.05–0.1 s of video, so 32 chunks ≈ 1.6–3.2 s — enough to
# absorb brief network hiccups without building a large backlog of stale data.
# The old value (512) was ~33 MB / 30–50 s, which meant stale chunks from
# before a reconnect were replayed by the client, causing repeated segments.
CLIENT_QUEUE_MAX = 64


class ChannelStream:
    def __init__(self, url: str, device_id: str = None):
        self.url = url
        self.device_id = device_id   # which device this stream belongs to
        self._clients: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.running = True
        self._active_clients = 0
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name=f"src-{url[-30:]}"
        )
        self._thread.start()

    def _worker(self):
        backoff = 1
        while self.running:
            resolved = _resolved_url(self.url)
            variants = _url_variants(resolved) if resolved == self.url else [resolved]
            session_was_healthy = False
            for try_url in variants:
                if not self.running:
                    break
                bytes_read = 0
                connect_ts = time.monotonic()
                pinned = False
                try:
                    req = urllib.request.Request(
                        try_url,
                        headers={"User-Agent": "Mozilla/5.0", "Connection": "keep-alive"},
                    )
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        ctype = resp.headers.get("Content-Type", "?")
                        log.info(f"[src] Connected  {try_url[-60:]}  "
                                 f"(HTTP {resp.status}, Content-Type: {ctype})")
                        backoff = 1
                        self._flush_clients()
                        while self.running:
                            chunk = resp.read(CHUNK_SIZE)
                            if not chunk:
                                elapsed = time.monotonic() - connect_ts
                                if bytes_read < _MIN_GOOD_BYTES and elapsed < 5:
                                    log.warning(
                                        f"[src] Short EOF after {bytes_read}B "
                                        f"in {elapsed:.1f}s on {try_url[-40:]} — "
                                        f"trying next variant"
                                    )
                                    break
                                log.warning(f"[src] EOF after {bytes_read}B "
                                            f"in {elapsed:.0f}s — reconnecting…")
                                session_was_healthy = True
                                break
                            bytes_read += len(chunk)
                            if bytes_read >= _MIN_GOOD_BYTES and not pinned:
                                pinned = True
                                session_was_healthy = True
                                _remember_working_variant(self.url, try_url)
                            self._distribute(chunk)
                except urllib.error.HTTPError as e:
                    log.warning(f"[src] HTTP {e.code} on {try_url[-40:]}")
                    continue
                except urllib.error.URLError as e:
                    log.warning(f"[src] Network error on {try_url[-40:]} ({e.reason})")
                    continue
                except Exception as e:
                    log.warning(f"[src] Error on {try_url[-40:]} ({e})")
                    continue
                if session_was_healthy:
                    break
            if self.running:
                time.sleep(backoff)
                backoff = min(backoff * 2, 15)

    def _flush_clients(self):
        """Drain all pending chunks from every client queue.

        Called immediately after the upstream reconnects so clients do not
        replay buffered data from before the drop.  Safe to call from the
        worker thread: Queue.get_nowait() is thread-safe.
        """
        with self._lock:
            for q in self._clients:
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break

    def _distribute(self, chunk: bytes):
        with self._lock:
            evict = [q for q in self._clients if q.full()]
            for q in evict:
                self._clients.remove(q)
                q.put_nowait(None)
                log.warning("[src] Dropped slow client")
            for q in self._clients:
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    pass

    def connect_client(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=CLIENT_QUEUE_MAX)
        with self._lock:
            self._clients.append(q)
            self._active_clients += 1
        return q

    def disconnect_client(self, q: queue.Queue):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)
                self._active_clients -= 1
        if not self._clients:
            self.stop()

    def stop(self):
        self.running = False


def _ffmpeg_available() -> bool:
    """Return True if ffmpeg is on PATH."""
    return shutil.which("ffmpeg") is not None


class FFmpegStream:
    """Like ChannelStream but pipes the source through ffmpeg -c copy.

    ffmpeg re-muxes the incoming MPEG-TS on the fly, rewriting PTS/DTS and
    PCR values so that every discontinuity in the provider stream is smoothed
    out before Plex ever sees it.  This eliminates the replayed-segment
    problem caused by timestamp jumps that trick Plex into seeking backwards
    in its DVR buffer.
    """

    def __init__(self, url: str, device_id: str = None):
        self.url       = url
        self.device_id = device_id   # which device this stream belongs to
        self._clients: list[queue.Queue] = []
        self._lock   = threading.Lock()
        self.running = True
        self._active_clients = 0
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name=f"ffmpeg-{url[-30:]}"
        )
        self._thread.start()

    def _worker(self):
        backoff = 1
        while self.running:
            resolved = _resolved_url(self.url)
            variants = _url_variants(resolved) if resolved == self.url else [resolved]
            session_was_healthy = False
            for try_url in variants:
                if not self.running:
                    break
                proc = None
                bytes_read = 0
                connect_ts = time.monotonic()
                pinned = False
                stderr_tail: collections.deque = collections.deque(maxlen=_FFMPEG_STDERR_TAIL)
                stderr_thread = None
                try:
                    cmd = [
                        "ffmpeg",
                        "-hide_banner", "-loglevel", "warning",
                        # ── Input: IPTV-hardened options ──────────────────────
                        "-reconnect",            "1",   # auto-reconnect HTTP on drop
                        "-reconnect_streamed",   "1",   # reconnect even on live streams
                        "-reconnect_delay_max",  "5",   # wait up to 5 s between retries
                        "-user_agent",           "Mozilla/5.0",
                        "-fflags",               "+genpts+discardcorrupt",
                        "-analyzeduration",      "1000000",  # 1 s probe (fast start)
                        "-probesize",            "1000000",
                        "-i", try_url,
                        # ── Output ────────────────────────────────────────────
                        "-c",                    "copy",    # no re-encode — just re-mux
                        "-f",                    "mpegts",
                        "-avoid_negative_ts",    "make_zero",
                        "-max_interleave_delta", "0",
                        "pipe:1",
                    ]
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,   # capture instead of discard
                    )
                    stderr_thread = threading.Thread(
                        target=_drain_stderr_tail, args=(proc, stderr_tail),
                        daemon=True, name=f"ffmpeg-stderr-{try_url[-20:]}"
                    )
                    stderr_thread.start()
                    log.info(f"[ffmpeg] Spawned   {try_url[-60:]}")
                    backoff = 1
                    self._flush_clients()
                    while self.running:
                        chunk = proc.stdout.read(CHUNK_SIZE)
                        if not chunk:
                            elapsed = time.monotonic() - connect_ts
                            # Let the stderr drainer catch up so we have useful logs.
                            time.sleep(0.1)
                            rc = proc.poll()
                            tail_text = " | ".join(list(stderr_tail)[-5:]) or "(no stderr)"
                            if bytes_read < _MIN_GOOD_BYTES and elapsed < 5:
                                log.warning(
                                    f"[ffmpeg] Short EOF after {bytes_read}B "
                                    f"in {elapsed:.1f}s (exit={rc}) on "
                                    f"{try_url[-40:]} — trying next variant. "
                                    f"stderr: {tail_text}"
                                )
                                break
                            log.warning(
                                f"[ffmpeg] EOF after {bytes_read}B in "
                                f"{elapsed:.0f}s (exit={rc}) — reconnecting. "
                                f"stderr: {tail_text}"
                            )
                            session_was_healthy = True
                            break
                        bytes_read += len(chunk)
                        if bytes_read >= _MIN_GOOD_BYTES and not pinned:
                            pinned = True
                            session_was_healthy = True
                            _remember_working_variant(self.url, try_url)
                        self._distribute(chunk)
                except Exception as e:
                    tail_text = " | ".join(list(stderr_tail)[-5:]) or "(no stderr)"
                    log.warning(f"[ffmpeg] Error on {try_url[-40:]} ({e}). "
                                f"stderr: {tail_text}")
                finally:
                    if proc and proc.poll() is None:
                        proc.kill()
                        try:
                            proc.wait(timeout=2)
                        except Exception:
                            pass
                if session_was_healthy:
                    break
            if self.running:
                time.sleep(backoff)
                backoff = min(backoff * 2, 15)

    def _flush_clients(self):
        with self._lock:
            for q in self._clients:
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break

    def _distribute(self, chunk: bytes):
        with self._lock:
            evict = [q for q in self._clients if q.full()]
            for q in evict:
                self._clients.remove(q)
                q.put_nowait(None)
                log.warning("[ffmpeg] Dropped slow client")
            for q in self._clients:
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    pass

    def connect_client(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=CLIENT_QUEUE_MAX)
        with self._lock:
            self._clients.append(q)
            self._active_clients += 1
        return q

    def disconnect_client(self, q: queue.Queue):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)
                self._active_clients -= 1
        if not self._clients:
            self.stop()

    def stop(self):
        self.running = False


class StreamManager:
    def __init__(self):
        self._streams: dict[str, ChannelStream] = {}
        self._lock = threading.Lock()

    def _make_stream(self, url: str, device_id: str = None):
        """Create a ChannelStream or FFmpegStream for the given URL."""
        cfg        = load_config()
        use_ffmpeg = cfg.get("use_ffmpeg", True) and _ffmpeg_available()
        cls        = FFmpegStream if use_ffmpeg else ChannelStream
        with self._lock:
            s = self._streams.get(url)
            if s and s.running and isinstance(s, cls):
                return s
            if s and s.running:
                s.stop()
            s = cls(url, device_id=device_id)
            self._streams[url] = s
            return s

    # Keep old name for any remaining internal callers
    def get_stream(self, url: str, device_id: str = None):
        return self._make_stream(url, device_id)

    def get_stream_for_channel(self, channel: dict, devices: list):
        """Pick the best available source for a channel, respecting per-device
        tuner limits.  Returns a (stream, device_id) tuple, or (None, None)
        when every device's tuners are fully occupied.

        Selection order:
          1. Iterate channel["sources"] in list order (primary device first).
          2. For each source, check active stream count on its device.
          3. Use the first source whose device still has capacity.
          4. Fall back to channel["url"] with no device tracking if no
             sources are defined (single-device / legacy mode).
        """
        # Build a quick lookup: device_id → tuner limit
        device_map = {d["id"]: d for d in devices if d.get("enabled", True)}

        sources = channel.get("sources")
        if not sources:
            # Legacy/single-device mode — no per-device limit enforcement
            return self._make_stream(channel["url"], None), None

        for source in sources:
            dev_id = source.get("device_id")
            device = device_map.get(dev_id)
            if device is None:
                continue   # device was deleted or disabled
            limit  = int(device.get("tuners", 1))
            active = self._device_active_count(dev_id)
            if active < limit:
                log.debug(f"[tuner] {channel['name']}  →  {device['name']}  "
                          f"({active + 1}/{limit} tuners)")
                return self._make_stream(source["url"], dev_id), dev_id

        log.warning(f"[tuner] All tuners busy for '{channel['name']}'")
        return None, None

    def _device_active_count(self, device_id: str) -> int:
        """Number of streams currently active on a specific device."""
        with self._lock:
            return sum(
                1 for s in self._streams.values()
                if s.running
                and s._active_clients > 0
                and s.device_id == device_id
            )

    def active_count(self) -> int:
        with self._lock:
            return sum(
                1 for s in self._streams.values()
                if s.running and s._active_clients > 0
            )

    def device_stats(self, devices: list) -> list:
        """Return per-device active/limit stats for the status API."""
        out = []
        for d in devices:
            if not d.get("enabled", True):
                continue
            out.append({
                "id":      d["id"],
                "name":    d["name"],
                "active":  self._device_active_count(d["id"]),
                "tuners":  d.get("tuners", 1),
            })
        return out


stream_manager = StreamManager()


# ─────────────────────────────────────────────────────────────────────────────
# SSDP
# ─────────────────────────────────────────────────────────────────────────────

SSDP_GROUP = "239.255.255.250"
SSDP_PORT  = 1900
SSDP_TARGETS = {
    "ssdp:all", "upnp:rootdevice",
    "urn:schemas-upnp-org:device:MediaServer:1",
    "urn:hdhr-com:device:HDHomeRun:1",
}
SSDP_TMPL = (
    "HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nEXT:\r\n"
    "LOCATION: http://{host}:{port}/device.xml\r\n"
    "SERVER: Linux/1.0 UPnP/1.0 HDHomeRun/1.0\r\n"
    "ST: {st}\r\nUSN: uuid:{uuid}::{st}\r\n\r\n"
)


def ssdp_server(host: str, port: int, dev_uuid: str):
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        struct.pack("4sL", socket.inet_aton(SSDP_GROUP), socket.INADDR_ANY))
        sock.bind(("", SSDP_PORT))
    except Exception as e:
        log.warning(f"[ssdp] Could not bind: {e} — auto-discovery disabled")
        return
    log.info(f"[ssdp] Listening on {SSDP_GROUP}:{SSDP_PORT}")
    while True:
        try:
            data, addr = sock.recvfrom(2048)
            msg = data.decode("utf-8", errors="replace")
            if "M-SEARCH" not in msg:
                continue
            st_m = re.search(r"ST:\s*(.+)\r?\n", msg)
            st = st_m.group(1).strip() if st_m else ""
            if st in SSDP_TARGETS or "ssdp:all" in st:
                sock.sendto(
                    SSDP_TMPL.format(host=host, port=port, uuid=dev_uuid, st=st).encode(),
                    addr,
                )
        except Exception as e:
            log.debug(f"[ssdp] {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Multipart file upload parser
# ─────────────────────────────────────────────────────────────────────────────

def _parse_upload(handler) -> tuple:
    """Parse multipart/form-data body. Returns (filename, data) or (None, None)."""
    ct     = handler.headers.get("Content-Type", "")
    length = int(handler.headers.get("Content-Length", 0))
    if not length:
        return None, None

    body = handler.rfile.read(length)
    m = re.search(r'boundary=([^\s;\"]+|"[^"]+")', ct)
    if not m:
        return None, None

    boundary = ("--" + m.group(1).strip('"')).encode()
    for part in body.split(boundary)[1:]:
        if part.lstrip(b"\r\n").startswith(b"--"):
            break
        sep = b"\r\n\r\n" if b"\r\n\r\n" in part else b"\n\n"
        if sep not in part:
            continue
        raw_hdr, data = part.split(sep, 1)
        data = data.rstrip(b"\r\n")
        hdr  = raw_hdr.decode("utf-8", errors="replace")
        fn_m = re.search(r'filename="([^"]*)"', hdr)
        if fn_m and re.search(r"Content-Disposition", hdr):
            filename = fn_m.group(1)
            # Auto-decompress gzip
            if data[:2] == b"\x1f\x8b":
                try:
                    data = gzip.decompress(data)
                except Exception:
                    pass
            return filename, data
    return None, None


# ─────────────────────────────────────────────────────────────────────────────
# Embedded GUI  (HTML / CSS / JS)
# ─────────────────────────────────────────────────────────────────────────────

UI_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: system-ui, -apple-system, sans-serif; background: #f0f2f5; color: #333; }
.nav { background: #1a1a2e; display: flex; align-items: center; padding: 0 1rem;
       position: sticky; top: 0; z-index: 100; box-shadow: 0 2px 8px rgba(0,0,0,.3); }
.nav-brand { font-weight: 700; font-size: 1.05rem; color: white; padding: 1rem 1.5rem 1rem 0;
             margin-right: .5rem; border-right: 1px solid rgba(255,255,255,.15); }
.nav a { color: rgba(255,255,255,.6); text-decoration: none; padding: 1.1rem .9rem;
         display: inline-block; font-size: .88rem; border-bottom: 3px solid transparent;
         transition: color .15s; }
.nav a:hover { color: white; }
.nav a.active { color: white; border-bottom-color: #e94560; }
.content { max-width: 1150px; margin: 2rem auto; padding: 0 1rem; }
.card { background: white; border-radius: 10px; padding: 1.5rem; margin-bottom: 1.5rem;
        box-shadow: 0 1px 4px rgba(0,0,0,.08); }
.card h2 { margin-bottom: 1.25rem; font-size: 1rem; color: #111; font-weight: 600; }
.stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
             gap: 1rem; margin-bottom: 1.5rem; }
.stat-card { background: white; border-radius: 10px; padding: 1.25rem 1rem; text-align: center;
             box-shadow: 0 1px 4px rgba(0,0,0,.08); }
.stat-card .value { font-size: 2.25rem; font-weight: 700; color: #1a1a2e; line-height: 1; }
.stat-card .label { color: #888; font-size: .8rem; margin-top: .4rem; }
.drop-zone { border: 2px dashed #d0d5dd; border-radius: 8px; padding: 2.5rem 1rem;
             text-align: center; cursor: pointer; transition: all .2s; color: #777; }
.drop-zone:hover, .drop-zone.drag-over { border-color: #1a1a2e; background: #f0f4ff; color: #1a1a2e; }
.drop-zone p { margin: 0; font-size: .95rem; }
.drop-zone small { opacity: .7; font-size: .82rem; }
.file-status { margin-top: .6rem; font-size: .85rem; color: #666; min-height: 1.2em; }
.url-row { display: flex; gap: .5rem; margin-top: 1rem; }
.url-row input { flex: 1; }
table { width: 100%; border-collapse: collapse; font-size: .88rem; }
th, td { text-align: left; padding: .5rem .75rem; border-bottom: 1px solid #f0f0f0;
         vertical-align: middle; }
th { background: #f8f9fa; font-weight: 600; color: #555; font-size: .78rem;
     text-transform: uppercase; letter-spacing: .04em; }
tr:hover td { background: #fafcff; }
input[type=text], input[type=number] { border: 1px solid #d0d5dd; border-radius: 6px;
  padding: .38rem .65rem; font-size: .88rem; width: 100%; }
input[type=text]:focus, input[type=number]:focus { outline: none; border-color: #1a1a2e;
  box-shadow: 0 0 0 3px rgba(26,26,46,.08); }
.btn { padding: .48rem 1.1rem; border: none; border-radius: 6px; cursor: pointer;
       font-size: .88rem; font-weight: 500; transition: background .15s; white-space: nowrap; }
.btn-primary { background: #1a1a2e; color: white; }
.btn-primary:hover { background: #16213e; }
.btn-secondary { background: #eef0f3; color: #444; }
.btn-secondary:hover { background: #e2e5ea; }
.btn-sm { padding: .3rem .75rem; font-size: .82rem; }
.filter-row { display: flex; gap: .5rem; align-items: center; margin-bottom: 1rem; }
.filter-row input { flex: 1; }
.form-grid { display: grid; gap: .9rem; }
.form-row { display: grid; grid-template-columns: 165px 1fr; align-items: start; gap: .75rem; }
.form-row label { font-weight: 500; font-size: .88rem; padding-top: .4rem; }
.form-row .hint { grid-column: 2; color: #999; font-size: .8rem; margin-top: -.45rem; }
.badge { display: inline-block; padding: .15rem .45rem; border-radius: 4px; font-size: .78rem; font-weight: 500; }
.badge-ok  { background: #dcfce7; color: #16a34a; }
.badge-manual { background: #fef3c7; color: #d97706; }
.badge-none { background: #f3f4f6; color: #9ca3af; }
.link-list { display: flex; flex-direction: column; gap: .6rem; }
.link-list a { color: #1a1a2e; font-size: .9rem; text-decoration: none; }
.link-list a:hover { text-decoration: underline; }
.code-box { margin-top: .75rem; background: #f8f9fa; border-radius: 6px; padding: .75rem 1rem;
            font-size: .82rem; color: #555; line-height: 1.7; }
.code-box strong { color: #333; }
.toast { position: fixed; bottom: 1.5rem; right: 1.5rem; padding: .75rem 1.25rem; border-radius: 8px;
         color: white; font-size: .88rem; z-index: 9999; box-shadow: 0 4px 12px rgba(0,0,0,.2);
         animation: fadeUp .2s ease; max-width: 340px; }
.toast-ok  { background: #16a34a; }
.toast-err { background: #dc2626; }
@keyframes fadeUp { from { opacity:0; transform: translateY(.5rem); } to { opacity:1; transform: none; } }
"""

UI_JS = r"""
let _channels = [], _xmltvIds = [];

// ── Tabs ─────────────────────────────────────────────────────────────────────
function showTab(tab) {
  document.querySelectorAll('.tab').forEach(t => t.style.display = 'none');
  document.getElementById('tab-' + tab).style.display = '';
  document.querySelectorAll('.nav a[data-tab]').forEach(a =>
    a.classList.toggle('active', a.dataset.tab === tab));
  ({dashboard: loadDashboard, files: loadFiles, devices: loadDevices,
    builder: loadBuilder, channels: loadChannels, mapping: loadMapping,
    settings: loadSettings})[tab]?.();
}

// ── Channel Builder ───────────────────────────────────────────────────────────
let _builderChannels = [];   // all channels for current category
let _builderGroups   = {};   // { groupName: [{ key, name, logo }] }
let _builderCatName  = '';

async function loadBuilder() {
  // Load persisted groups from channel-filter (custom_group assignments)
  try {
    const cf = await api('/api/channel-filter');
    _builderGroups = {};
    cf.forEach(ch => {
      const g = ch.custom_group || '';
      if (g) {
        if (!_builderGroups[g]) _builderGroups[g] = [];
        _builderGroups[g].push({ key: ch.key, name: ch.name, logo: ch.logo || '' });
      }
    });
    renderBuilderGroups();
  } catch(e) {}
  loadBuilderCategories();
}

async function loadBuilderCategories() {
  const el = document.getElementById('builder-cats');
  el.innerHTML = '<div style="color:#666;padding:1rem;font-size:.85rem">Loading…</div>';
  try {
    const cats = await api('/api/xtream/categories');
    if (cats.error) {
      el.innerHTML = `<div style="color:#e07;padding:1rem;font-size:.85rem">${esc(cats.error)}<br><br>Set up your Xtream source in Sources first, then reload.</div>`;
      return;
    }
    el.innerHTML = cats.map(c => `
      <div class="builder-cat" data-id="${escA(c.id)}" data-name="${escA(c.name)}"
           onclick="loadBuilderCategory('${escA(c.id)}','${escA(c.name)}')"
           style="padding:.5rem 1rem;cursor:pointer;font-size:.85rem;display:flex;justify-content:space-between;align-items:center">
        <span>${esc(c.name)}</span>
        <span style="color:#555;font-size:.75rem">${c.count}</span>
      </div>`).join('');
  } catch(e) {
    el.innerHTML = `<div style="color:#e07;padding:1rem;font-size:.85rem">${esc(e.message)}</div>`;
  }
}

async function loadBuilderCategory(catId, catName) {
  _builderCatName = catName;
  document.getElementById('builder-cat-title').textContent = catName;
  document.querySelectorAll('.builder-cat').forEach(el => {
    const sel = el.dataset.name === catName;
    el.style.background = sel ? '#d7ecdd' : '';   // light green — keeps dark text readable
    el.style.fontWeight = sel ? '600' : '';
  });
  const list = document.getElementById('builder-ch-list');
  list.innerHTML = '<div style="color:#666;padding:1rem;font-size:.85rem">Loading…</div>';
  try {
    _builderChannels = await api(`/api/xtream/streams?category=${encodeURIComponent(catName)}`);
    renderBuilderChannels();
  } catch(e) {
    list.innerHTML = `<div style="color:#e07;padding:1rem;font-size:.85rem">${esc(e.message)}</div>`;
  }
}

function renderBuilderChannels() {
  const q   = (document.getElementById('builder-search').value || '').toLowerCase();
  const vis = _builderChannels.filter(ch => !q || ch.name.toLowerCase().includes(q));
  const assignedKeys = new Set(Object.values(_builderGroups).flat().map(c => c.key));
  document.getElementById('builder-ch-list').innerHTML = vis.length
    ? vis.map(ch => {
        const inGroup = assignedKeys.has(ch.key);
        const logo    = ch.logo
          ? `<img src="${escA(ch.logo)}" style="width:28px;height:18px;object-fit:contain;border-radius:2px;margin-right:.5rem" onerror="this.style.display='none'">`
          : '<span style="width:28px;display:inline-block;margin-right:.5rem"></span>';
        return `<label style="display:flex;align-items:center;padding:.3rem .5rem;border-radius:4px;cursor:pointer;gap:.3rem;${inGroup?'color:#6c6;':''}">
          <input type="checkbox" class="bch-cb" data-key="${escA(ch.key)}" data-name="${escA(ch.name)}" data-logo="${escA(ch.logo||'')}">
          ${logo}<span style="font-size:.84rem">${esc(ch.name)}${inGroup?' ✓':''}</span>
        </label>`;
      }).join('')
    : '<div style="color:#666;padding:1rem;font-size:.85rem">No channels found</div>';
}

function builderSelectAll() {
  document.querySelectorAll('.bch-cb').forEach(cb => cb.checked = true);
}
function builderSelectNone() {
  document.querySelectorAll('.bch-cb').forEach(cb => cb.checked = false);
}

function addBuilderGroup() {
  const inp = document.getElementById('builder-new-group');
  const name = inp.value.trim();
  if (!name) return;
  if (!_builderGroups[name]) _builderGroups[name] = [];
  inp.value = '';
  renderBuilderGroups();
}

function renderBuilderGroups() {
  const groups = Object.keys(_builderGroups);
  // Update target dropdown
  const sel = document.getElementById('builder-target-group');
  const prev = sel.value;
  sel.innerHTML = '<option value="">— pick a group —</option>' +
    groups.map(g => `<option value="${escA(g)}" ${g===prev?'selected':''}>${esc(g)} (${_builderGroups[g].length})</option>`).join('');

  // Render group cards
  document.getElementById('builder-groups').innerHTML = groups.length
    ? groups.map(g => `
        <div style="padding:.45rem 1rem;border-bottom:1px solid #1a1a1a">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:.25rem">
            <strong style="font-size:.83rem">${esc(g)}</strong>
            <button class="btn btn-sm" style="color:#e07;padding:1px 6px"
                    onclick="deleteBuilderGroup('${escA(g)}')">✕</button>
          </div>
          <div style="font-size:.76rem;color:#666">${_builderGroups[g].length} channel${_builderGroups[g].length!==1?'s':''}</div>
        </div>`).join('')
    : '<div style="color:#555;padding:1rem;font-size:.83rem">No groups yet — create one above</div>';
}

function deleteBuilderGroup(name) {
  delete _builderGroups[name];
  renderBuilderGroups();
}

function builderAssign() {
  const grp = document.getElementById('builder-target-group').value;
  if (!grp) { toast('Pick a group first', 'err'); return; }
  const selected = [...document.querySelectorAll('.bch-cb:checked')].map(cb => ({
    key:  cb.dataset.key,
    name: cb.dataset.name,
    logo: cb.dataset.logo,
  }));
  if (!selected.length) { toast('Select at least one channel', 'err'); return; }
  if (!_builderGroups[grp]) _builderGroups[grp] = [];
  const existing = new Set(_builderGroups[grp].map(c => c.key));
  selected.forEach(ch => { if (!existing.has(ch.key)) _builderGroups[grp].push(ch); });
  toast(`Added ${selected.length} channel(s) to "${grp}"`);
  builderSelectNone();
  renderBuilderGroups();
  renderBuilderChannels();   // refresh ✓ markers
}

async function saveBuilderGroups() {
  // Build a channel-filter payload: every channel in every group gets
  // enabled=true and its custom_group set; channels not in any group keep
  // their current filter state.
  try {
    const current = await api('/api/channel-filter');
    const cfMap = {};
    current.forEach(ch => { cfMap[ch.key] = { ...ch }; });

    // Clear old custom_group assignments for channels that were in groups
    Object.values(cfMap).forEach(ch => { ch.custom_group = ch.custom_group || ''; });

    // Apply new group assignments
    Object.entries(_builderGroups).forEach(([grp, channels]) => {
      channels.forEach(ch => {
        if (!cfMap[ch.key]) cfMap[ch.key] = { key: ch.key, name: ch.name, enabled: true };
        cfMap[ch.key].enabled      = true;
        cfMap[ch.key].custom_group = grp;
      });
    });

    await api('/api/channel-filter', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.values(cfMap)),
    });
    toast('Groups saved — reloading lineup…');
    renderBuilderGroups();
  } catch(e) { toast('Save failed: ' + e.message, 'err'); }
}

// ── Toast ────────────────────────────────────────────────────────────────────
function toast(msg, type = 'ok') {
  const t = document.createElement('div');
  t.className = `toast toast-${type}`;
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 4000);
}

// ── API ──────────────────────────────────────────────────────────────────────
async function api(url, opts = {}) {
  const r = await fetch(url, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.message || r.statusText);
  return data;
}

// ── Dashboard ────────────────────────────────────────────────────────────────
async function loadDashboard() {
  try {
    const s = await api('/api/status');
    document.getElementById('stat-channels').textContent = s.channels;
    document.getElementById('stat-matched').textContent  = s.epg_configured ? s.matched : '—';
    document.getElementById('stat-streams').textContent  = s.active_streams;
    document.getElementById('dash-links').innerHTML = `
      <div class="link-list">
        <a href="/lineup.json" target="_blank">📋 lineup.json</a>
        <a href="/discover.json" target="_blank">🔍 discover.json</a>
        ${s.epg_configured ? '<a href="/epg.xml" target="_blank">📅 epg.xml</a>' : ''}
        <a href="/map" target="_blank">🗺️ Channel map JSON</a>
      </div>
      <div class="code-box">
        <strong>HDHomeRun Tuner URL:</strong><br>${s.base_url}/discover.json
        ${s.epg_configured ? `<br><br><strong>XMLTV Guide URL</strong> <span style="color:#4ade80;font-size:.85em">(recommended — use this in Plex/Emby/Jellyfin)</span><strong>:</strong><br>${s.base_url}/epg.xml<br><br><span style="color:#aaa;font-size:.85em">Tip: In Plex DVR → Guide → Add XMLTV, paste the URL above instead of a file path. File paths often fail due to permissions.</span><br><br><strong>XMLTV File Path (same-server fallback):</strong><br>${s.epg_file || '/data/epg_filtered.xml (on host: ./data/epg_filtered.xml)'}` : ''}
      </div>`;
  } catch(e) { toast('Status error: ' + e.message, 'err'); }
}

function initDrop(id, endpoint, accept) {
  const zone = document.getElementById(id);
  zone.addEventListener('click', () => {
    const inp = Object.assign(document.createElement('input'), {type:'file', accept});
    inp.onchange = e => doUpload(e.target.files[0], endpoint);
    inp.click();
  });
  zone.addEventListener('dragover', e => { e.preventDefault(); zone.classList.add('drag-over'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('drag-over'));
  zone.addEventListener('drop', e => {
    e.preventDefault(); zone.classList.remove('drag-over');
    doUpload(e.dataTransfer.files[0], endpoint);
  });
}

async function doUpload(file, endpoint) {
  if (!file) return;
  const fd = new FormData();
  fd.append('file', file, file.name);
  try {
    const res = await api(endpoint, {method:'POST', body:fd});
    toast(res.message || `Uploaded ${file.name}`);
    loadFiles(); loadDashboard();
  } catch(e) { toast('Upload failed: ' + e.message, 'err'); }
}

async function applyUrl(type) {
  const val = document.getElementById(type === 'playlist' ? 'playlist-url' : 'xmltv-url').value.trim();
  if (!val) return;
  try {
    const res = await api('/api/config', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({[type]: val}),
    });
    toast(res.message || 'Applied');
    loadFiles(); loadDashboard();
  } catch(e) { toast(e.message, 'err'); }
}

// ── Mapping ──────────────────────────────────────────────────────────────────
let _mapChannels = [];   // builder-group channels with xmltv info, sorted
let _mapRemoved  = new Set();  // keys removed this session — cleared from group on save

async function loadMapping() {
  document.getElementById('mapping-tbody').innerHTML =
    '<tr><td colspan="9" style="text-align:center;padding:2rem;color:#aaa">Loading…</td></tr>';
  document.getElementById('mapping-empty-hint').style.display = 'none';
  try {
    const [allCh, xmltvIds] = await Promise.all([api('/api/channels'), api('/api/xmltv-ids')]);

    // Populate EPG datalist
    const dl = document.getElementById('xmltv-dl');
    dl.innerHTML = xmltvIds.map(x =>
      `<option value="${escA(x.id)}">${esc(x.name)} (${esc(x.id)})</option>`
    ).join('');

    // Only show channels that belong to a Builder group, sorted by sort_order
    _mapChannels = allCh
      .filter(c => c.custom_group)
      .sort((a,b) => (a.sort_order??99999) - (b.sort_order??99999) || a.custom_group.localeCompare(b.custom_group));

    renderMapping();
  } catch(e) { toast('Load error: ' + e.message, 'err'); }
}

// drag state
let _dragSrc = null;

function renderMapping() {
  const f = (document.getElementById('ch-filter').value || '').toLowerCase();
  const visible = f
    ? _mapChannels.filter(c => c.name.toLowerCase().includes(f))
    : _mapChannels;

  const hint = document.getElementById('mapping-empty-hint');
  if (!_mapChannels.length) {
    document.getElementById('mapping-tbody').innerHTML = '';
    hint.style.display = '';
    return;
  }
  hint.style.display = 'none';

  if (!visible.length) {
    document.getElementById('mapping-tbody').innerHTML =
      '<tr><td colspan="9" style="text-align:center;padding:1.5rem;color:#aaa">No channels match filter</td></tr>';
    return;
  }

  // Build rows grouped by custom_group
  let lastGroup = null;
  const rows = [];
  visible.forEach((ch, i) => {
    if (ch.custom_group !== lastGroup) {
      lastGroup = ch.custom_group;
      rows.push(`<tr class="map-group-header">
        <td colspan="9" style="background:#1a2a1a;color:#6c6;font-weight:600;font-size:.82rem;
                               padding:.4rem .8rem;letter-spacing:.04em;user-select:none">
          ▸ ${esc(ch.custom_group)}
        </td></tr>`);
    }
    const xid     = ch.xmltv_id || '';
    const isMan   = ch.match_source && ch.match_source.startsWith('manual');
    const badge   = xid
      ? (isMan ? `<span class="badge badge-manual">manual</span>`
               : `<span class="badge badge-ok">✓ auto</span>`)
      : `<span class="badge badge-none">—</span>`;
    const chKey   = ch.key || ch.tvg_id || ch.name;   // ch.key = _ch_key() from backend (matches cf lookup)
    const logoKey = escA(chKey);
    const logoCell = ch.logo
      ? `<img src="${escA(ch.logo)}" title="Click to replace logo"
              style="width:36px;height:22px;object-fit:contain;border-radius:2px;cursor:pointer"
              onclick="uploadLogo('${logoKey}')"
              onerror="this.replaceWith(Object.assign(document.createElement('span'),{textContent:'⬆',title:'Upload logo',style:'cursor:pointer;font-size:1.1em',onclick:function(){uploadLogo('${logoKey}')}}))">`
      : `<span title="Upload logo" style="cursor:pointer;font-size:1.1em" onclick="uploadLogo('${logoKey}')">⬆</span>`;
    rows.push(`<tr draggable="true" data-idx="${i}" data-key="${escA(chKey)}"
                   data-group="${escA(ch.custom_group)}"
                   ondragstart="mapDragStart(event)"
                   ondragover="mapDragOver(event)"
                   ondrop="mapDrop(event)"
                   ondragend="mapDragEnd(event)"
                   style="cursor:grab">
      <td style="color:#555;font-size:1.1em;text-align:center;cursor:grab" title="Drag to reorder">⠿</td>
      <td><input type="text" class="map-chnum" data-key="${escA(chKey)}"
            value="${escA(ch.channel_number||'')}"
            placeholder="#"
            style="width:48px;padding:.25rem .35rem;background:#111;border:1px solid #333;
                   border-radius:3px;color:#eee;font-size:.82em;text-align:center"></td>
      <td style="text-align:center">${logoCell}</td>
      <td>${esc(ch.name)}</td>
      <td style="color:#bbb;font-size:.8em">${esc(ch.tvg_id || '—')}</td>
      <td style="color:#bbb;font-size:.8em">${esc(ch.xmltv_id || '—')}</td>
      <td><input type="text" list="xmltv-dl" class="map-input"
            data-key="${escA(chKey)}"
            value="${escA(xid)}" placeholder="type channel name or EPG ID…"></td>
      <td>${badge}</td>
      <td><button title="Remove from mapping" onclick="removeMapChannel('${escA(chKey)}')"
                  style="background:none;border:none;color:#c44;cursor:pointer;font-size:1rem;padding:0 4px">✕</button></td>
    </tr>`);
  });
  document.getElementById('mapping-tbody').innerHTML = rows.join('');
}

// ── Drag-and-drop reordering ──────────────────────────────────────────────────
function mapDragStart(e) {
  _dragSrc = e.currentTarget;
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', _dragSrc.dataset.idx);
  setTimeout(() => _dragSrc && (_dragSrc.style.opacity = '0.4'), 0);
}
function mapDragOver(e) {
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  const row = e.currentTarget;
  if (row !== _dragSrc && !row.classList.contains('map-group-header')) {
    row.style.borderTop = '2px solid #4a8';
  }
}
function mapDrop(e) {
  e.preventDefault();
  const target = e.currentTarget;
  if (!_dragSrc || target === _dragSrc || target.classList.contains('map-group-header')) return;
  const fromIdx = parseInt(_dragSrc.dataset.idx);
  const toIdx   = parseInt(target.dataset.idx);
  if (isNaN(fromIdx) || isNaN(toIdx)) return;
  // Move in _mapChannels array
  const [moved] = _mapChannels.splice(fromIdx, 1);
  // Adopt the group of the drop target
  moved.custom_group = target.dataset.group;
  _mapChannels.splice(toIdx, 0, moved);
  // Reassign sort_order
  _mapChannels.forEach((c, i) => c.sort_order = i);
  renderMapping();
}
function mapDragEnd(e) {
  document.querySelectorAll('#mapping-tbody tr').forEach(r => {
    r.style.opacity = '';
    r.style.borderTop = '';
  });
  _dragSrc = null;
}

function removeMapChannel(key) {
  const idx = _mapChannels.findIndex(c => (c.key || c.tvg_id || c.name) === key);
  if (idx === -1) return;
  _mapRemoved.add(key);
  _mapChannels.splice(idx, 1);
  // Reindex sort_order
  _mapChannels.forEach((c, i) => { c.sort_order = i; });
  renderMapping();
}

async function saveMapping() {
  // Collect XMLTV overrides
  const map = {};
  document.querySelectorAll('.map-input').forEach(inp => {
    if (inp.value.trim()) map[inp.dataset.key] = inp.value.trim();
  });
  // Collect order + channel numbers from current state
  // Channel numbers come from the input fields (may have been edited by user)
  const chnumMap = {};
  document.querySelectorAll('.map-chnum').forEach(inp => {
    if (inp.value.trim()) chnumMap[inp.dataset.key] = inp.value.trim();
  });
  const order = _mapChannels.map((ch, i) => {
    const cfKey = ch.key || ch.tvg_id || ch.name;   // must match _ch_key() in Python
    return {
      key:            cfKey,
      sort_order:     i,
      custom_group:   ch.custom_group,
      channel_number: chnumMap[cfKey] || ch.channel_number || String(i + 1),
    };
  });
  try {
    const res = await api('/api/mapping-save', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ map, order, removed: [..._mapRemoved] }),
    });
    toast(res.message || 'Mapping saved');
    _mapRemoved.clear();
    loadMapping();
  } catch(e) { toast('Save failed: ' + e.message, 'err'); }
}

function clearAllMapping() {
  document.querySelectorAll('.map-input').forEach(inp => inp.value = '');
}

function uploadLogo(key) {
  const inp = Object.assign(document.createElement('input'),
    {type: 'file', accept: 'image/*'});
  inp.onchange = async e => {
    const file = e.target.files[0];
    if (!file) return;
    const fd = new FormData();
    fd.append('file', file, file.name);
    try {
      const res = await api(`/api/upload/logo?key=${encodeURIComponent(key)}`,
        {method: 'POST', body: fd});
      toast(res.message || 'Logo uploaded');
      loadMapping();
    } catch(e) { toast('Upload failed: ' + e.message, 'err'); }
  };
  inp.click();
}

// ── Channels tab ──────────────────────────────────────────────────────────────
let _cfData = [];   // raw channel-filter data from server

async function loadChannels() {
  document.getElementById('ch-tbody').innerHTML =
    '<tr><td colspan="6" style="text-align:center;padding:2rem;color:#aaa">Loading…</td></tr>';
  try {
    _cfData = await api('/api/channel-filter');
    renderChannels();
  } catch(e) { toast('Load error: ' + e.message, 'err'); }
}

function renderChannels() {
  const f     = (document.getElementById('cf-search').value || '').toLowerCase();
  const gf    = document.getElementById('cf-group').value;
  const groups = [...new Set(_cfData.map(c => c.custom_group || c.group).filter(Boolean))].sort();
  // Rebuild group dropdown
  const gsel = document.getElementById('cf-group');
  const prev = gsel.value;
  gsel.innerHTML = '<option value="">All groups</option>' +
    groups.map(g => `<option value="${escA(g)}" ${g===prev?'selected':''}>${esc(g)}</option>`).join('');

  const visible = _cfData.filter(c => {
    if (gf && (c.custom_group || c.group) !== gf) return false;
    if (f && !c.name.toLowerCase().includes(f) && !(c.tvg_id||'').toLowerCase().includes(f)) return false;
    return true;
  });

  if (!visible.length) {
    const msg = _cfData.length === 0
      ? 'No mapped channels — use Channel Builder to add channels to groups first'
      : 'No channels match filter';
    document.getElementById('ch-tbody').innerHTML =
      `<tr><td colspan="6" style="text-align:center;padding:2rem;color:#aaa">${msg}</td></tr>`;
    return;
  }

  const allGroups = [...new Set(_cfData.map(c => c.custom_group || c.group).filter(Boolean))].sort();
  const grpOpts   = allGroups.map(g => `<option value="${escA(g)}">${esc(g)}</option>`).join('');

  document.getElementById('ch-tbody').innerHTML = visible.map((c,i) => {
    const enabled = c.enabled !== false;
    return `<tr style="opacity:${enabled?1:.45}">
      <td style="text-align:center">
        <input type="checkbox" class="cf-enabled" data-key="${escA(c.key)}" ${enabled?'checked':''}>
      </td>
      <td style="color:#aaa;font-size:.82em">${esc(c.channel_number)}</td>
      <td><input type="text" class="cf-name" data-key="${escA(c.key)}"
            value="${escA(c.custom_name||c.name)}" placeholder="${escA(c.name)}"></td>
      <td>
        <input type="text" list="cf-group-dl" class="cf-grp" data-key="${escA(c.key)}"
               value="${escA(c.custom_group||c.group)}" placeholder="${escA(c.group||'')}">
      </td>
      <td style="color:#bbb;font-size:.8em">${esc(c.tvg_id||'—')}</td>
    </tr>`;
  }).join('');

  document.getElementById('cf-group-dl').innerHTML = grpOpts;

  // Dim row when checkbox toggled
  document.querySelectorAll('.cf-enabled').forEach(cb => {
    cb.addEventListener('change', () => {
      const row = cb.closest('tr');
      row.style.opacity = cb.checked ? '1' : '.45';
    });
  });
}

function cfEnableAll(val) {
  document.querySelectorAll('.cf-enabled').forEach(cb => {
    cb.checked = val;
    cb.closest('tr').style.opacity = val ? '1' : '.45';
  });
}

async function saveChannels() {
  // Collect current edits from DOM back into _cfData
  document.querySelectorAll('.cf-enabled').forEach(cb => {
    const key = cb.dataset.key;
    const row = _cfData.find(c => c.key === key);
    if (row) row.enabled = cb.checked;
  });
  document.querySelectorAll('.cf-name').forEach(inp => {
    const key = inp.dataset.key;
    const row = _cfData.find(c => c.key === key);
    if (row) row.custom_name = inp.value;
  });
  document.querySelectorAll('.cf-grp').forEach(inp => {
    const key = inp.dataset.key;
    const row = _cfData.find(c => c.key === key);
    if (row) row.custom_group = inp.value;
  });
  try {
    // Use /patch so only the visible subset is updated — channels not currently
    // loaded (e.g. from an Xtream search) keep their existing filter settings.
    const res = await api('/api/channel-filter/patch', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify(_cfData),
    });
    toast(res.message || 'Channels saved');
    loadDashboard();
  } catch(e) { toast('Save failed: ' + e.message, 'err'); }
}

// ── Files tab (extended with Xtream Codes + EPG provider) ─────────────────────
async function loadFiles() {
  try {
    const [cfg, s, prov] = await Promise.all([
      api('/api/config'), api('/api/status'), api('/api/epg-providers'),
    ]);

    // Null-safe setters (some optional fields may be absent depending on the
    // selected EPG provider). Playlist/Xtream config lives on the Devices tab.
    const setVal = (id, v) => { const e = document.getElementById(id); if (e) e.value = v; };
    const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };

    // EPG provider
    const epgSel = document.getElementById('epg-provider');
    if (epgSel) epgSel.innerHTML = prov.providers.map(p =>
      `<option value="${escA(p.id)}"${cfg.epg_provider===p.id?' selected':''}>${esc(p.label)}</option>`
    ).join('');
    const ctrySel = document.getElementById('epg-country');
    if (ctrySel) ctrySel.innerHTML = prov.countries.map(c =>
      `<option value="${escA(c.code)}"${cfg.epg_country===c.code?' selected':''}>${esc(c.name)}</option>`
    ).join('');
    const tzSel = document.getElementById('epg-timezone');
    if (tzSel) tzSel.innerHTML = '<option value="">(Country default — no timezone override)</option>' +
      (prov.timezones || []).map(t =>
        `<option value="${escA(t.tz)}"${cfg.epg_timezone===t.tz?' selected':''}>${esc(t.label)} — ${esc(t.tz)}</option>`
      ).join('');
    setVal('epg-days',        cfg.epg_days ?? 7);
    setVal('epg-days-tvmaze', cfg.epg_days ?? 7);
    setVal('epg-days-sd',     cfg.epg_days ?? 7);
    setVal('xmltv-url',       cfg.xmltv || '');
    setVal('sd-username',     cfg.sd_username || '');
    setVal('sd-password',     cfg.sd_password || '');
    setVal('sd-lineup',       cfg.sd_lineup   || '');
    toggleEpgProvider(cfg.epg_provider || 'manual');

    setTxt('m3u-status',
      s.channels ? `${s.channels} channels loaded` : 'No playlist loaded');
    setTxt('xmltv-status',
      s.epg_configured ? 'Guide configured' : 'No guide loaded');
  } catch(e) {}
}

function toggleEpgProvider(prov) {
  document.getElementById('epg-manual-row').style.display   = prov==='manual'            ? '' : 'none';
  document.getElementById('epg-country-row').style.display  = prov==='epg_pw'            ? '' : 'none';
  document.getElementById('epg-tz-row').style.display       = prov==='epg_pw'            ? '' : 'none';
  document.getElementById('epg-tvmaze-row').style.display   = prov==='tvmaze'            ? '' : 'none';
  document.getElementById('epg-sd-row').style.display       = prov==='schedules_direct'  ? '' : 'none';
}

async function applyEpgSource() {
  const prov = document.getElementById('epg-provider').value;
  // Pick the right days field depending on provider
  const daysEl = prov === 'tvmaze'           ? document.getElementById('epg-days-tvmaze')
               : prov === 'schedules_direct' ? document.getElementById('epg-days-sd')
               :                               document.getElementById('epg-days');
  const cfg = {
    epg_provider:  prov,
    epg_country:   document.getElementById('epg-country').value,
    epg_timezone:  document.getElementById('epg-timezone').value,
    epg_days:      parseInt(daysEl.value) || 7,
  };
  if (prov === 'manual')           cfg.xmltv       = document.getElementById('xmltv-url').value.trim();
  if (prov === 'schedules_direct') {
    cfg.sd_username = document.getElementById('sd-username').value.trim();
    cfg.sd_password = document.getElementById('sd-password').value.trim();
    cfg.sd_lineup   = document.getElementById('sd-lineup').value.trim();
  }
  try {
    const res = await api('/api/config', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(cfg),
    });
    toast(res.message || 'Guide source applied');
    loadFiles(); loadDashboard();
  } catch(e) { toast(e.message, 'err'); }
}

async function fetchSdLineups() {
  try {
    // Save current credentials first so the backend can use them
    await api('/api/config', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({
        sd_username: document.getElementById('sd-username').value.trim(),
        sd_password: document.getElementById('sd-password').value.trim(),
      }),
    });
    const res = await api('/api/sd-lineups');
    const lineups = res.lineups || [];
    if (!lineups.length) { toast('No lineups found — add one at schedulesdirect.org', 'err'); return; }
    const sel = document.getElementById('sd-lineups-sel');
    sel.innerHTML = lineups.map(l =>
      `<option value="${escA(l.lineup)}">${esc(l.name)} (${esc(l.lineup)})</option>`
    ).join('');
    document.getElementById('sd-lineups-list').style.display = '';
    // Auto-fill the text input with the first lineup
    document.getElementById('sd-lineup').value = lineups[0].lineup;
    toast(`Found ${lineups.length} lineup(s)`);
  } catch(e) { toast('SD error: ' + e.message, 'err'); }
}

async function applyUrl(type) {
  const val = document.getElementById(type === 'playlist' ? 'playlist-url' : 'xmltv-url').value.trim();
  if (!val) return;
  try {
    const res = await api('/api/config', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({[type]: val}),
    });
    toast(res.message || 'Applied');
    loadFiles(); loadDashboard();
  } catch(e) { toast(e.message, 'err'); }
}

// ── Devices ──────────────────────────────────────────────────────────────────
let _devices = [];

async function loadDevices() {
  try {
    _devices = await api('/api/devices');
    renderDevices();
  } catch(e) { toast(e.message, 'err'); }
}

function renderDevices() {
  const tbody = document.getElementById('dev-tbody');
  tbody.innerHTML = '';
  _devices.forEach((d, i) => {
    const srcLabel = d.playlist_source === 'xtream'
      ? `Xtream: ${d.xtream_url || '—'}`
      : (d.playlist || '—');
    const srcShort = srcLabel.length > 48 ? srcLabel.slice(0,45)+'…' : srcLabel;
    const activeColor = d.active >= d.tuners ? '#f44336' : d.active > 0 ? '#ff9800' : '#4caf50';
    tbody.insertAdjacentHTML('beforeend', `
      <tr style="border-bottom:1px solid #222">
        <td style="padding:0.55rem 0.5rem;font-weight:500">${esc(d.name)}</td>
        <td style="padding:0.55rem 0.5rem;color:#888;font-size:0.85rem;font-family:monospace" title="${esc(srcLabel)}">${esc(srcShort)}</td>
        <td style="padding:0.55rem 0.5rem;text-align:center">${d.tuners}</td>
        <td style="padding:0.55rem 0.5rem;text-align:center;color:${activeColor};font-weight:600">${d.active ?? 0}</td>
        <td style="padding:0.55rem 0.5rem;text-align:center">
          <input type="checkbox" ${d.enabled !== false ? 'checked' : ''} onchange="_devices[${i}].enabled=this.checked">
        </td>
        <td style="padding:0.55rem 0.5rem;text-align:center">
          <button class="btn" style="padding:0.2rem 0.6rem;font-size:0.8rem;margin-right:4px" onclick="devEdit(${i})">Edit</button>
          <button class="btn" style="padding:0.2rem 0.6rem;font-size:0.8rem;background:#c62828" onclick="devDelete(${i})">✕</button>
        </td>
      </tr>`);
  });

  // Summary bar
  const total = _devices.filter(d=>d.enabled!==false).reduce((s,d)=>s+d.tuners,0);
  const active = _devices.reduce((s,d)=>s+(d.active??0),0);
  const devCount = _devices.filter(d=>d.enabled!==false).length;
  document.getElementById('dev-summary').innerHTML =
    `<b>${devCount}</b> enabled device${devCount!==1?'s':''} &nbsp;·&nbsp; `+
    `<b>${total}</b> total tuners advertised to Plex &nbsp;·&nbsp; `+
    `<b style="color:${active>0?'#ff9800':'#4caf50'}">${active}</b> active stream${active!==1?'s':''}`;
}

function esc(s) {
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function devAddRow() {
  _devices.push({id:'', name:'New Device', playlist_source:'url', playlist:'',
                 xtream_url:'', xtream_username:'', xtream_password:'',
                 tuners:2, enabled:true, active:0});
  devEdit(_devices.length - 1);
}

function devEdit(i) {
  const d = _devices[i];
  document.getElementById('dev-edit-idx').value   = i;
  document.getElementById('dev-edit-name').value  = d.name || '';
  document.getElementById('dev-edit-src').value   = d.playlist_source || 'url';
  document.getElementById('dev-edit-playlist').value    = d.playlist || '';
  document.getElementById('dev-edit-username').value    = d.username || '';
  document.getElementById('dev-edit-password').value    = d.password || '';
  document.getElementById('dev-edit-xtream-url').value  = d.xtream_url || '';
  document.getElementById('dev-edit-xtream-user').value = d.xtream_username || '';
  document.getElementById('dev-edit-xtream-pass').value = d.xtream_password || '';
  document.getElementById('dev-edit-tuners').value = d.tuners || 2;
  devToggleSrc(d.playlist_source || 'url');
  const modal = document.getElementById('dev-modal');
  modal.style.display = 'flex';
}

function devToggleSrc(src) {
  document.getElementById('dev-src-url').style.display    = src==='url'    ? '' : 'none';
  document.getElementById('dev-src-xtream').style.display = src==='xtream' ? '' : 'none';
}

function devModalClose() {
  document.getElementById('dev-modal').style.display = 'none';
  // If the last device is empty/unsaved, remove it
  const last = _devices[_devices.length - 1];
  if (last && !last.id && !last.playlist && !last.xtream_url) _devices.pop();
  renderDevices();
}

function devModalSave() {
  const i   = parseInt(document.getElementById('dev-edit-idx').value);
  const src = document.getElementById('dev-edit-src').value;
  _devices[i] = {
    ..._devices[i],
    name:             document.getElementById('dev-edit-name').value.trim() || 'Device',
    playlist_source:  src,
    playlist:         document.getElementById('dev-edit-playlist').value.trim(),
    username:         document.getElementById('dev-edit-username').value.trim(),
    password:         document.getElementById('dev-edit-password').value,
    xtream_url:       document.getElementById('dev-edit-xtream-url').value.trim(),
    xtream_username:  document.getElementById('dev-edit-xtream-user').value.trim(),
    xtream_password:  document.getElementById('dev-edit-xtream-pass').value,
    tuners:           parseInt(document.getElementById('dev-edit-tuners').value) || 2,
  };
  document.getElementById('dev-modal').style.display = 'none';
  renderDevices();
}

function devDelete(i) {
  if (!confirm(`Remove device "${_devices[i].name}"?`)) return;
  _devices.splice(i, 1);
  renderDevices();
}

async function devSave() {
  try {
    const r = await api('/api/devices', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(_devices)});
    document.getElementById('dev-msg').textContent = r.message || 'Saved';
    setTimeout(() => document.getElementById('dev-msg').textContent = '', 4000);
    // Refresh after reload settles
    setTimeout(loadDevices, 2500);
  } catch(e) { toast(e.message, 'err'); }
}

// ── Settings ─────────────────────────────────────────────────────────────────
async function loadSettings() {
  try {
    const c = await api('/api/config');
    ['host','port','tuners','device_id','refresh_hours','refresh_hour'].forEach(k => {
      const el = document.getElementById('cfg-' + k);
      if (el) el.value = c[k] ?? (k==='refresh_hour' ? '-1' : '');
    });
    const ffEl = document.getElementById('cfg-use_ffmpeg');
    if (ffEl) ffEl.checked = c.use_ffmpeg !== false;
  } catch(e) {}
}

async function saveSettings() {
  const cfg = {};
  ['host','port','tuners','device_id','refresh_hours','refresh_hour'].forEach(k => {
    const el = document.getElementById('cfg-' + k);
    if (el) cfg[k] = el.value;
  });
  cfg.port          = parseInt(cfg.port)   || 5004;
  cfg.tuners        = parseInt(cfg.tuners) || 6;
  cfg.refresh_hours = parseFloat(cfg.refresh_hours) || 0;
  cfg.refresh_hour  = parseInt(cfg.refresh_hour) ?? -1;
  const ffEl = document.getElementById('cfg-use_ffmpeg');
  if (ffEl) cfg.use_ffmpeg = ffEl.checked;
  try {
    await api('/api/config', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify(cfg),
    });
    let msg = 'Saved';
    if (cfg.refresh_hours > 0) msg += ` — interval refresh every ${cfg.refresh_hours}h`;
    if (cfg.refresh_hour >= 0) msg += ` — nightly at ${String(cfg.refresh_hour).padStart(2,'0')}:00`;
    toast(msg);
  } catch(e) { toast('Save failed: ' + e.message, 'err'); }
}

// ── Helpers ──────────────────────────────────────────────────────────────────
function esc(s)  { return String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function escA(s) { return String(s??'').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }

// ── Init ─────────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  initDrop('drop-m3u',   '/api/upload/playlist', '.m3u,.m3u8,text/plain');
  initDrop('drop-xmltv', '/api/upload/xmltv',    '.xml,.gz,text/xml,application/xml');
  document.getElementById('cf-search').addEventListener('input', renderChannels);
  showTab('dashboard');
});
"""

UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TunerRelay</title>
<link rel="stylesheet" href="/ui/app.css">
</head>
<body>

<nav class="nav">
  <span class="nav-brand">📡 TunerRelay</span>
  <a href="#" data-tab="dashboard" onclick="showTab('dashboard');return false">Dashboard</a>
  <a href="#" data-tab="files"     onclick="showTab('files');return false">Guide</a>
  <a href="#" data-tab="devices"   onclick="showTab('devices');return false">Devices</a>
  <a href="#" data-tab="builder"   onclick="showTab('builder');return false">Builder</a>
  <a href="#" data-tab="channels"  onclick="showTab('channels');return false">Channels</a>
  <a href="#" data-tab="mapping"   onclick="showTab('mapping');return false">Mapping</a>
  <a href="#" data-tab="settings"  onclick="showTab('settings');return false">Settings</a>
</nav>

<div class="content">

  <!-- Dashboard -->
  <div id="tab-dashboard" class="tab">
    <div class="stat-grid">
      <div class="stat-card"><div class="value" id="stat-channels">—</div><div class="label">Channels</div></div>
      <div class="stat-card"><div class="value" id="stat-matched">—</div><div class="label">Guide Matched</div></div>
      <div class="stat-card"><div class="value" id="stat-streams">—</div><div class="label">Active Streams</div></div>
    </div>
    <div class="card">
      <h2>Quick Links &amp; URLs</h2>
      <div id="dash-links">Loading…</div>
    </div>
  </div>

  <!-- Sources (Files) -->
  <div id="tab-files" class="tab" style="display:none">

    <!-- ── EPG / Guide source ─────────────────────────────────── -->
    <div class="card">
      <h2>Guide (EPG) Source</h2>
      <div class="form-row" style="margin-bottom:1rem">
        <label>Provider</label>
        <select id="epg-provider" onchange="toggleEpgProvider(this.value)">
          <!-- populated by loadFiles() -->
        </select>
      </div>

      <!-- Manual XMLTV URL row -->
      <div id="epg-manual-row">
        <div id="drop-xmltv" class="drop-zone">
          <p>Drop your .xml guide file here</p>
          <small>or click to browse — .gz files are auto-decompressed</small>
        </div>
        <div id="xmltv-status" class="file-status"></div>
        <div class="url-row">
          <input type="text" id="xmltv-url"
                 placeholder="https://provider.com/epg.xml  or  http://dropbox.com/…?dl=0">
        </div>
      </div>

      <!-- EPG.pw country + timezone selector -->
      <div id="epg-country-row" style="display:none">
        <div class="form-grid">
          <div class="form-row">
            <label>Country</label>
            <select id="epg-country">
              <!-- populated by loadFiles() -->
            </select>
            <span class="hint">Free XMLTV guide data from epg.pw for your region</span>
          </div>
          <div class="form-row">
            <label>Days</label>
            <input type="number" id="epg-days" value="7" min="1" max="14" style="width:80px">
            <span class="hint">How many days of guide data to request (1–14)</span>
          </div>
        </div>
      </div>
      <div id="epg-tz-row" style="display:none">
        <div class="form-grid">
          <div class="form-row">
            <label>Timezone</label>
            <select id="epg-timezone" style="max-width:420px">
              <!-- populated by loadFiles() -->
            </select>
            <span class="hint">Times in the guide will be adjusted to this timezone. Leave on "Country default" if guide times already look correct.</span>
          </div>
        </div>
      </div>

      <!-- TVmaze — just show days picker -->
      <div id="epg-tvmaze-row" style="display:none">
        <div class="form-grid">
          <div class="form-row">
            <label>Days</label>
            <input type="number" id="epg-days-tvmaze" value="7" min="1" max="14" style="width:80px">
            <span class="hint">Days of schedule data to fetch from TVmaze (free, covers all major US networks)</span>
          </div>
        </div>
      </div>

      <!-- Schedules Direct credentials -->
      <div id="epg-sd-row" style="display:none">
        <div class="form-grid">
          <div class="form-row">
            <label>SD Username</label>
            <input type="text" id="sd-username" placeholder="your schedulesdirect.org login"
                   style="max-width:320px">
          </div>
          <div class="form-row">
            <label>SD Password</label>
            <input type="password" id="sd-password" placeholder="password"
                   style="max-width:320px">
          </div>
          <div class="form-row">
            <label>Lineup</label>
            <div style="display:flex;gap:.5rem;align-items:center;flex-wrap:wrap">
              <input type="text" id="sd-lineup" placeholder="USA-OTA-12345 (leave blank to auto-select)"
                     style="max-width:280px">
              <button class="btn" onclick="fetchSdLineups()" style="padding:.35rem .7rem;font-size:.85em">
                Fetch My Lineups
              </button>
            </div>
            <span class="hint">Your lineup ID from schedulesdirect.org — click "Fetch My Lineups" to see options</span>
          </div>
          <div id="sd-lineups-list" style="display:none;margin-top:.5rem">
            <label>Available Lineups</label>
            <select id="sd-lineups-sel" style="max-width:400px"
                    onchange="document.getElementById('sd-lineup').value=this.value">
            </select>
          </div>
          <div class="form-row">
            <label>Days</label>
            <input type="number" id="epg-days-sd" value="7" min="1" max="14" style="width:80px">
            <span class="hint">Days of guide data to fetch ($35/yr — sign up at schedulesdirect.org)</span>
          </div>
        </div>
      </div>

      <div style="margin-top:1rem">
        <button class="btn btn-primary" onclick="applyEpgSource()">Apply Guide Source</button>
      </div>
    </div>

  </div>

  <!-- ── Devices tab ─────────────────────────────────────────────────── -->
  <div id="tab-devices" class="tab" style="display:none">
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:1rem">
        <div>
          <h2 style="margin:0">Tuner Devices</h2>
          <p style="margin:0.25rem 0 0;color:#888;font-size:0.85rem">
            Each device is an IPTV source with its own tuner limit.
            Plex sees one combined device with the total tuner count.
            When a device's tuners are full, the next available device is used automatically.
          </p>
        </div>
        <button class="btn" onclick="devAddRow()">+ Add Device</button>
      </div>

      <!-- Summary bar -->
      <div id="dev-summary" style="background:#1a1a2e;border:1px solid #333;border-radius:6px;padding:0.6rem 1rem;margin-bottom:1rem;font-size:0.88rem;color:#aaa">
        Loading…
      </div>

      <!-- Device table -->
      <table style="width:100%;border-collapse:collapse" id="dev-table">
        <thead>
          <tr style="border-bottom:1px solid #333;color:#888;font-size:0.82rem">
            <th style="text-align:left;padding:0.4rem 0.5rem">Name</th>
            <th style="text-align:left;padding:0.4rem 0.5rem">Playlist Source</th>
            <th style="text-align:center;padding:0.4rem 0.5rem;width:90px">Tuners</th>
            <th style="text-align:center;padding:0.4rem 0.5rem;width:90px">Active</th>
            <th style="text-align:center;padding:0.4rem 0.5rem;width:70px">Enabled</th>
            <th style="text-align:center;padding:0.4rem 0.5rem;width:120px">Actions</th>
          </tr>
        </thead>
        <tbody id="dev-tbody"></tbody>
      </table>

      <div style="margin-top:1.2rem;display:flex;gap:0.75rem">
        <button class="btn btn-primary" onclick="devSave()">Save &amp; Reload</button>
        <span id="dev-msg" style="line-height:2.2;color:#4caf50;font-size:0.9rem"></span>
      </div>
    </div>

    <!-- Edit modal -->
    <div id="dev-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.7);z-index:1000;align-items:center;justify-content:center">
      <div class="card" style="width:520px;max-width:95vw;max-height:90vh;overflow-y:auto">
        <h3 style="margin:0 0 1rem">Edit Device</h3>
        <input type="hidden" id="dev-edit-idx">

        <label style="display:block;margin-bottom:0.8rem">
          <span style="color:#aaa;font-size:0.85rem">Device Name</span>
          <input type="text" id="dev-edit-name" class="form-control" style="display:block;width:100%;margin-top:0.25rem" placeholder="e.g. Provider A">
        </label>

        <label style="display:block;margin-bottom:0.8rem">
          <span style="color:#aaa;font-size:0.85rem">Playlist Source</span>
          <select id="dev-edit-src" class="form-control" style="display:block;width:100%;margin-top:0.25rem" onchange="devToggleSrc(this.value)">
            <option value="url">M3U URL</option>
            <option value="xtream">Xtream Codes API</option>
          </select>
        </label>

        <div id="dev-src-url" style="margin-bottom:0.8rem">
          <label style="display:block;margin-bottom:0.5rem">
            <span style="color:#aaa;font-size:0.85rem">M3U URL</span>
            <input type="text" id="dev-edit-playlist" class="form-control" style="display:block;width:100%;margin-top:0.25rem" placeholder="http://provider/playlist.m3u">
          </label>
          <div style="display:flex;gap:0.75rem">
            <label style="flex:1">
              <span style="color:#aaa;font-size:0.85rem">Username <span style="color:#666">(optional)</span></span>
              <input type="text" id="dev-edit-username" class="form-control" style="display:block;width:100%;margin-top:0.25rem" autocomplete="off">
            </label>
            <label style="flex:1">
              <span style="color:#aaa;font-size:0.85rem">Password <span style="color:#666">(optional)</span></span>
              <input type="password" id="dev-edit-password" class="form-control" style="display:block;width:100%;margin-top:0.25rem" autocomplete="new-password">
            </label>
          </div>
        </div>

        <div id="dev-src-xtream" style="display:none;margin-bottom:0.8rem">
          <label style="display:block;margin-bottom:0.5rem">
            <span style="color:#aaa;font-size:0.85rem">Xtream Server URL</span>
            <input type="text" id="dev-edit-xtream-url" class="form-control" style="display:block;width:100%;margin-top:0.25rem" placeholder="http://provider:8080">
          </label>
          <label style="display:block;margin-bottom:0.5rem">
            <span style="color:#aaa;font-size:0.85rem">Username</span>
            <input type="text" id="dev-edit-xtream-user" class="form-control" style="display:block;width:100%;margin-top:0.25rem">
          </label>
          <label style="display:block">
            <span style="color:#aaa;font-size:0.85rem">Password</span>
            <input type="password" id="dev-edit-xtream-pass" class="form-control" style="display:block;width:100%;margin-top:0.25rem">
          </label>
        </div>

        <label style="display:block;margin-bottom:1.2rem">
          <span style="color:#aaa;font-size:0.85rem">Max Simultaneous Streams (Tuners)</span>
          <input type="number" id="dev-edit-tuners" class="form-control" style="display:block;width:100px;margin-top:0.25rem" min="1" max="99" value="2">
        </label>

        <div style="display:flex;gap:0.75rem;justify-content:flex-end">
          <button class="btn" onclick="devModalClose()">Cancel</button>
          <button class="btn btn-primary" onclick="devModalSave()">Apply</button>
        </div>
      </div>
    </div>
  </div>

  <!-- Channel Builder -->
  <div id="tab-builder" class="tab" style="display:none">
    <div style="display:flex;gap:1rem;height:calc(100vh - 160px);min-height:500px">

      <!-- Left: category list -->
      <div class="card" style="width:240px;flex-shrink:0;display:flex;flex-direction:column;padding:0;overflow:hidden">
        <div style="padding:.85rem 1rem;border-bottom:1px solid #2a2a2a;display:flex;align-items:center;justify-content:space-between">
          <strong style="font-size:.92rem">Categories</strong>
          <button class="btn btn-sm" onclick="loadBuilderCategories()" title="Refresh">↺</button>
        </div>
        <div id="builder-cats" style="overflow-y:auto;flex:1;padding:.4rem 0">
          <div style="color:#666;padding:1rem;font-size:.85rem">Load your Xtream source first</div>
        </div>
      </div>

      <!-- Centre: channel list -->
      <div class="card" style="flex:1;display:flex;flex-direction:column;padding:0;overflow:hidden">
        <div style="padding:.75rem 1rem;border-bottom:1px solid #2a2a2a;display:flex;align-items:center;gap:.6rem;flex-wrap:wrap">
          <strong id="builder-cat-title" style="font-size:.92rem;flex:1">Select a category</strong>
          <input type="text" id="builder-search" placeholder="Search channels…"
                 oninput="renderBuilderChannels()"
                 style="width:180px;padding:.35rem .6rem;background:#1a1a1a;border:1px solid #333;border-radius:4px;color:#eee;font-size:.85rem">
          <button class="btn btn-sm" onclick="builderSelectAll()">Select All</button>
          <button class="btn btn-sm" onclick="builderSelectNone()">Deselect All</button>
        </div>
        <div id="builder-ch-list" style="overflow-y:auto;flex:1;padding:.5rem">
          <div style="color:#666;padding:1rem;font-size:.85rem">Choose a category on the left</div>
        </div>
      </div>

      <!-- Right: groups & assignment -->
      <div class="card" style="width:260px;flex-shrink:0;display:flex;flex-direction:column;padding:0;overflow:hidden">
        <div style="padding:.85rem 1rem;border-bottom:1px solid #2a2a2a">
          <strong style="font-size:.92rem">My Groups</strong>
        </div>
        <div style="padding:.75rem 1rem;border-bottom:1px solid #2a2a2a;display:flex;gap:.5rem">
          <input type="text" id="builder-new-group" placeholder="New group name…"
                 style="flex:1;padding:.35rem .6rem;background:#1a1a1a;border:1px solid #333;border-radius:4px;color:#eee;font-size:.85rem"
                 onkeydown="if(event.key==='Enter')addBuilderGroup()">
          <button class="btn btn-primary btn-sm" onclick="addBuilderGroup()">+</button>
        </div>
        <div id="builder-groups" style="overflow-y:auto;flex:1;padding:.4rem 0"></div>
        <div style="padding:.75rem 1rem;border-top:1px solid #2a2a2a;display:flex;gap:.5rem;flex-direction:column">
          <div style="font-size:.8rem;color:#888">Add selected channels to:</div>
          <select id="builder-target-group"
                  style="background:#1a1a1a;border:1px solid #333;border-radius:4px;color:#eee;padding:.35rem .5rem;font-size:.85rem">
            <option value="">— pick a group —</option>
          </select>
          <button class="btn btn-primary" onclick="builderAssign()">Add to Group</button>
          <button class="btn" onclick="saveBuilderGroups()" style="margin-top:.25rem">Save &amp; Reload</button>
        </div>
      </div>
    </div>
  </div>

  <!-- Channels -->
  <div id="tab-channels" class="tab" style="display:none">
    <div class="card">
      <h2>Channel Manager</h2>
      <p style="color:#888;font-size:.88rem;margin-bottom:1rem">
        Enable or disable channels and customise their display names and groups.
        New channels from your playlist are enabled by default. Click
        <strong>Save Channels</strong> to apply — the lineup is reloaded automatically.
      </p>
      <div class="filter-row">
        <input type="text" id="cf-search" placeholder="Search by name or TVG-ID…">
        <select id="cf-group">
          <option value="">All groups</option>
        </select>
        <button class="btn btn-secondary" onclick="cfEnableAll(true)">Enable All</button>
        <button class="btn btn-secondary" onclick="cfEnableAll(false)">Disable All</button>
        <button class="btn btn-primary"   onclick="saveChannels()">Save Channels</button>
      </div>
      <datalist id="cf-group-dl"></datalist>
      <div style="overflow-x:auto;margin-top:.75rem">
        <table>
          <thead>
            <tr>
              <th style="width:44px;text-align:center">On</th>
              <th style="width:44px">#</th>
              <th>Name</th>
              <th>Group</th>
              <th>TVG-ID</th>
            </tr>
          </thead>
          <tbody id="ch-tbody">
            <tr><td colspan="5" style="text-align:center;padding:2rem;color:#aaa">Loading…</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- Mapping -->
  <div id="tab-mapping" class="tab" style="display:none">
    <div class="card">
      <p style="color:#666;font-size:.88rem;margin-bottom:1rem">
        Shows channels you organised in the <strong>Builder</strong> tab, grouped and in your chosen order.
        Drag <span style="color:#aaa">⠿</span> to reorder. Set the XMLTV ID for guide data, then
        click <strong>Save Mapping</strong>.
      </p>
      <div class="filter-row">
        <input type="text" id="ch-filter" placeholder="Filter by channel name…" oninput="renderMapping()">
        <button class="btn btn-primary" onclick="saveMapping()">Save Mapping</button>
        <button class="btn btn-secondary" onclick="clearAllMapping()">Clear EPG IDs</button>
      </div>
      <datalist id="xmltv-dl"></datalist>
      <div style="overflow-x:auto">
        <table id="mapping-table">
          <thead>
            <tr>
              <th style="width:28px"></th>
              <th style="width:52px">CH#</th>
              <th style="width:40px">Logo</th>
              <th>Channel Name</th>
              <th style="width:110px">TVG-ID</th>
              <th style="width:120px">Current XMLTV ID</th>
              <th>Override (name or EPG ID)</th>
              <th style="width:80px">Status</th>
              <th style="width:32px"></th>
            </tr>
          </thead>
          <tbody id="mapping-tbody">
            <tr><td colspan="9" style="text-align:center;padding:2rem;color:#aaa">Loading…</td></tr>
          </tbody>
        </table>
      </div>
      <p id="mapping-empty-hint" style="display:none;color:#888;font-size:.85rem;margin-top:.75rem">
        No channels with groups found. Use the <strong>Builder</strong> tab to create groups and assign channels first.
      </p>
    </div>
  </div>

  <!-- Settings -->
  <div id="tab-settings" class="tab" style="display:none">
    <div class="card">
      <h2>Server Settings</h2>
      <p style="color:#888;font-size:.85rem;margin-bottom:1.25rem">
        ⚠️ Network changes (host, port, device ID, tuners) require a container restart to take effect.
      </p>
      <div class="form-grid">
        <div class="form-row">
          <label>Host / LAN IP</label>
          <input type="text" id="cfg-host" placeholder="auto-detect">
          <span class="hint">Leave blank to auto-detect your LAN IP</span>
        </div>
        <div class="form-row">
          <label>Port</label>
          <input type="number" id="cfg-port" value="5004" style="width:120px">
        </div>
        <div class="form-row">
          <label>Tuner Count</label>
          <input type="number" id="cfg-tuners" value="6" style="width:120px">
          <span class="hint">Max simultaneous streams reported to Plex / Emby / Jellyfin</span>
        </div>
        <div class="form-row">
          <label>Device ID</label>
          <input type="text" id="cfg-device_id" placeholder="e.g. DEADBEEF" style="width:180px">
          <span class="hint">8-char hex. Pin this after first run so Plex remembers the device.</span>
        </div>
        <div class="form-row">
          <label>Interval refresh (hours)</label>
          <input type="number" id="cfg-refresh_hours" value="0" min="0" step="0.5" style="width:120px">
          <span class="hint">Re-fetch playlist &amp; guide on a fixed interval. 0 = disabled. Useful for IPTVBoss-managed URLs.</span>
        </div>
        <div class="form-row">
          <label>Nightly refresh (hour)</label>
          <input type="number" id="cfg-refresh_hour" value="-1" min="-1" max="23" style="width:120px">
          <span class="hint">Local hour 0–23 to reload playlist &amp; guide each night (e.g. 3 = 3 AM). -1 = disabled.</span>
        </div>
      </div>
      <h2 style="margin-top:1.75rem">Streaming</h2>
      <div class="form-group">
        <div class="form-row" style="align-items:flex-start">
          <label style="padding-top:2px">ffmpeg re-mux</label>
          <div>
            <label style="display:flex;align-items:center;gap:.5rem;cursor:pointer">
              <input type="checkbox" id="cfg-use_ffmpeg" style="width:16px;height:16px">
              <span>Fix stream timing via ffmpeg (recommended)</span>
            </label>
            <span class="hint" style="margin-top:.35rem;display:block">
              Pipes each channel through <code>ffmpeg -c copy</code> to repair MPEG-TS
              timestamp discontinuities. Eliminates the replayed-segment bug in Plex.
              Requires ffmpeg installed in the container (included by default).
              Disable only if streams stutter after enabling.
            </span>
          </div>
        </div>
      </div>
      <div style="margin-top:1.25rem">
        <button class="btn btn-primary" onclick="saveSettings()">Save Settings</button>
      </div>
    </div>
  </div>

</div><!-- .content -->
<script src="/ui/app.js"></script>
</body>
</html>
"""


# ─────────────────────────────────────────────────────────────────────────────
# HTTP server
# ─────────────────────────────────────────────────────────────────────────────

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    channels:    list = []
    host:        str  = "127.0.0.1"
    port:        int  = 5004
    tuner_count: int  = 6
    device_id:   str  = "DEADBEEF"
    device_uuid: str  = ""
    epg_xml:     str  = None
    epg_report:  dict = {}

    def log_message(self, fmt, *args):
        log.info(f"[http] {self.address_string()}  {fmt % args}")

    # ── helpers ──────────────────────────────────────────────────────────────

    def send_bytes(self, data: bytes, ct: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def send_json(self, obj, status: int = 200):
        self.send_bytes(json.dumps(obj, indent=2).encode(), "application/json", status)

    def send_xml(self, text: str):
        self.send_bytes(text.encode("utf-8"), "application/xml; charset=utf-8")

    def read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length)) if length else {}

    # ── routing ──────────────────────────────────────────────────────────────

    _GET = None   # populated after class definition

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        fn = self._GET.get(path)
        if fn:
            fn(self)
        elif path.startswith("/stream/"):
            self._stream(path)
        elif path.startswith("/logos/"):
            self._logos()
        else:
            self.send_response(404); self.end_headers()

    def do_HEAD(self):
        # Plex (and other DVR apps) send HEAD requests to check for EPG
        # updates before re-downloading.  Without this, Python returns 501
        # and the guide refresh task spins forever.
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_POST(self):
        path = self.path.split("?")[0]
        fn = self._POST.get(path)
        if fn:
            fn(self)
        else:
            self.send_response(404); self.end_headers()

    # ── GUI static assets ─────────────────────────────────────────────────────

    def _ui_html(self):    self.send_bytes(UI_HTML.encode(), "text/html; charset=utf-8")
    def _ui_css(self):     self.send_bytes(UI_CSS.encode(),  "text/css")
    def _ui_js(self):      self.send_bytes(UI_JS.encode(),   "application/javascript")

    def _root(self):
        self.send_response(302)
        self.send_header("Location", "/ui")
        self.end_headers()

    # ── HDHomeRun API ─────────────────────────────────────────────────────────

    def _discover(self):
        self.send_json({
            "FriendlyName":    "TunerRelay",
            "ModelNumber":     "HDHR5-4US",
            "FirmwareName":    "hdhomerun5_atsc",
            "FirmwareVersion": "20220101",
            "DeviceID":        self.device_id,
            "DeviceAuth":      "tunerrelay",
            "BaseURL":         f"http://{self.host}:{self.port}",
            "LineupURL":       f"http://{self.host}:{self.port}/lineup.json",
            "TunerCount":      self.tuner_count,
        })

    def _device_xml(self):
        self.send_xml(f"""<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <URLBase>http://{self.host}:{self.port}</URLBase>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
    <friendlyName>TunerRelay</friendlyName>
    <manufacturer>Silicondust</manufacturer>
    <manufacturerURL>http://www.silicondust.com/</manufacturerURL>
    <modelName>HDHR5-4US</modelName><modelNumber>HDHR5-4US</modelNumber>
    <serialNumber>{self.device_id}</serialNumber>
    <UDN>uuid:{self.device_uuid}</UDN>
  </device>
</root>""")

    def _lineup_status(self):
        self.send_json({"ScanInProgress":0,"ScanPossible":1,"Source":"Cable","SourceList":["Cable"]})

    def _lineup(self):
        # Only expose channels that have been assigned to a Builder group.
        # Sending the full Xtream library (10 000+ channels) causes Plex to
        # time out or report "problem fetching channel mappings".
        mapped = [ch for ch in self.channels if ch.get("custom_group")]
        if not mapped:
            # Fallback: if nothing is mapped yet, return empty list so Plex
            # doesn't try to process thousands of unmapped channels.
            self.send_json([])
            return
        self.send_json([
            {"GuideNumber": ch["channel_number"],
             "GuideName":   ch.get("guide_name", ch["name"]),
             "URL":         f"http://{self.host}:{self.port}/stream/{ch['id']}"}
            for ch in mapped
        ])

    def _epg(self):
        if not self.epg_xml:
            log.warning("[epg] Plex requested /epg.xml but EPG is not ready — returning 404")
            self.send_bytes(b"EPG not configured", "text/plain", 404)
        else:
            verb = "HEAD" if getattr(self, "_head_only", False) else "GET"
            log.info(f"[epg] Serving EPG ({verb})  size={len(self.epg_xml):,} bytes")
            self.send_xml(self.epg_xml)

    # Serve the XMLTV DTD so any strict XML parser that tries to fetch it
    # gets a valid document instead of 404 (which causes a retry loop in Plex).
    _XMLTV_DTD = (
        '<!ELEMENT tv (channel+, programme*)>\n'
        '<!ATTLIST tv date CDATA #IMPLIED\n'
        '  source-info-url CDATA #IMPLIED source-info-name CDATA #IMPLIED\n'
        '  source-data-url CDATA #IMPLIED generator-info-name CDATA #IMPLIED\n'
        '  generator-info-url CDATA #IMPLIED>\n'
        '<!ELEMENT channel (display-name+, icon*, url*)>\n'
        '<!ATTLIST channel id CDATA #REQUIRED>\n'
        '<!ELEMENT display-name (#PCDATA)>\n'
        '<!ATTLIST display-name lang CDATA #IMPLIED>\n'
        '<!ELEMENT icon EMPTY>\n'
        '<!ATTLIST icon src CDATA #REQUIRED width CDATA #IMPLIED height CDATA #IMPLIED>\n'
        '<!ELEMENT url (#PCDATA)>\n'
        '<!ELEMENT programme (title*, sub-title*, desc*, credits?, date?,\n'
        '  category*, language?, orig-language?, length?, icon*, url*,\n'
        '  country*, episode-num*, video?, audio?, previously-shown?,\n'
        '  premiere?, last-chance?, new?, subtitles*, rating*, star-rating*, review*)>\n'
        '<!ATTLIST programme start CDATA #REQUIRED stop CDATA #IMPLIED\n'
        '  pdc-start CDATA #IMPLIED vps-start CDATA #IMPLIED showview CDATA #IMPLIED\n'
        '  videoplus CDATA #IMPLIED channel CDATA #REQUIRED clumpidx CDATA #IMPLIED>\n'
        '<!ELEMENT title (#PCDATA)>\n'
        '<!ATTLIST title lang CDATA #IMPLIED>\n'
        '<!ELEMENT sub-title (#PCDATA)>\n'
        '<!ATTLIST sub-title lang CDATA #IMPLIED>\n'
        '<!ELEMENT desc (#PCDATA)>\n'
        '<!ATTLIST desc lang CDATA #IMPLIED>\n'
        '<!ELEMENT date (#PCDATA)>\n'
        '<!ELEMENT category (#PCDATA)>\n'
        '<!ATTLIST category lang CDATA #IMPLIED>\n'
        '<!ELEMENT episode-num (#PCDATA)>\n'
        '<!ATTLIST episode-num system CDATA #IMPLIED>\n'
        '<!ELEMENT previously-shown EMPTY>\n'
        '<!ATTLIST previously-shown start CDATA #IMPLIED channel CDATA #IMPLIED>\n'
        '<!ELEMENT credits (director|actor|writer|adapter|producer|composer'
        '|editor|presenter|commentator|guest)*>\n'
        '<!ELEMENT director (#PCDATA)>\n'
        '<!ELEMENT actor (#PCDATA)>\n'
        '<!ATTLIST actor role CDATA #IMPLIED>\n'
        '<!ELEMENT writer (#PCDATA)>\n'
        '<!ELEMENT adapter (#PCDATA)>\n'
        '<!ELEMENT producer (#PCDATA)>\n'
        '<!ELEMENT composer (#PCDATA)>\n'
        '<!ELEMENT editor (#PCDATA)>\n'
        '<!ELEMENT presenter (#PCDATA)>\n'
        '<!ELEMENT commentator (#PCDATA)>\n'
        '<!ELEMENT guest (#PCDATA)>\n'
        '<!ELEMENT video (present?, colour?, aspect?, quality?)>\n'
        '<!ELEMENT present (#PCDATA)>\n'
        '<!ELEMENT colour (#PCDATA)>\n'
        '<!ELEMENT aspect (#PCDATA)>\n'
        '<!ELEMENT quality (#PCDATA)>\n'
        '<!ELEMENT audio (present?, stereo?)>\n'
        '<!ELEMENT stereo (#PCDATA)>\n'
        '<!ELEMENT subtitles (language?)>\n'
        '<!ATTLIST subtitles type CDATA #IMPLIED>\n'
        '<!ELEMENT language (#PCDATA)>\n'
        '<!ELEMENT orig-language (#PCDATA)>\n'
        '<!ELEMENT length (#PCDATA)>\n'
        '<!ATTLIST length units CDATA #REQUIRED>\n'
        '<!ELEMENT country (#PCDATA)>\n'
        '<!ELEMENT rating (value, icon*)>\n'
        '<!ATTLIST rating system CDATA #IMPLIED>\n'
        '<!ELEMENT star-rating (value, icon*)>\n'
        '<!ATTLIST star-rating system CDATA #IMPLIED>\n'
        '<!ELEMENT value (#PCDATA)>\n'
        '<!ELEMENT review (#PCDATA)>\n'
        '<!ATTLIST review type CDATA #REQUIRED source CDATA #IMPLIED\n'
        '  reviewer CDATA #IMPLIED lang CDATA #IMPLIED>\n'
        '<!ELEMENT premiere (#PCDATA)>\n'
        '<!ATTLIST premiere lang CDATA #IMPLIED>\n'
        '<!ELEMENT last-chance (#PCDATA)>\n'
        '<!ATTLIST last-chance lang CDATA #IMPLIED>\n'
        '<!ELEMENT new EMPTY>\n'
    )

    def _xmltv_dtd(self):
        self.send_bytes(self._XMLTV_DTD.encode(), "application/xml-dtd")

    def _map_json(self):
        matched = sum(1 for v in self.epg_report.values() if v.get("xmltv_id"))
        self.send_json({
            "summary": f"{matched}/{len(self.epg_report)} matched",
            "channels": self.epg_report,
        })

    # ── REST API ──────────────────────────────────────────────────────────────

    def _api_status(self):
        matched = sum(1 for v in g_epg_report.values() if v.get("xmltv_id"))
        epg_file = os.path.join(g_data_dir, "epg_filtered.xml")
        self.send_json({
            "channels":       len(g_channels),
            "matched":        matched,
            "active_streams": stream_manager.active_count(),
            "epg_configured": g_epg_xml is not None,
            "epg_file":       epg_file if os.path.exists(epg_file) else None,
            "device_id":      self.device_id,
            "base_url":       f"http://{self.host}:{self.port}",
            "devices":        stream_manager.device_stats(g_devices),
            "total_tuners":   total_tuner_count(g_devices) if g_devices else int(g_config.get("tuners", 6)),
        })

    def _api_config_get(self):
        self.send_json(g_config)

    def _api_config_post(self):
        global g_config
        try:
            updates    = self.read_json_body()
            old_config = dict(g_config)
            new_config = {**old_config, **updates}
            save_config(new_config)
            # Always update g_config in memory so /api/config GET returns the
            # new values immediately (even when no reload is triggered).
            g_config = new_config
            content_changed = any(
                updates.get(k) != old_config.get(k)
                for k in ("playlist", "xmltv", "map_file",
                          "epg_provider", "epg_country", "epg_timezone", "epg_days")
            )
            msg = do_reload(new_config) if content_changed else "Settings saved"
            self.send_json({"status": "ok", "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_channels(self):
        result = []
        for ch in g_channels:
            rep = g_epg_report.get(ch["name"], {})
            result.append({
                "id":             ch["id"],
                "key":            _ch_key(ch),   # canonical cf key — matches apply_channel_filter lookup
                "channel_number": ch["channel_number"],
                "name":           ch["name"],
                "tvg_id":         ch.get("tvg_id", ""),
                "group":          ch.get("group", ""),
                "custom_group":   ch.get("custom_group", ""),
                "sort_order":     ch.get("sort_order", 99999),
                "logo":           ch.get("logo", ""),
                "xmltv_id":       rep.get("xmltv_id"),
                "match_source":   rep.get("match", ""),
            })
        self.send_json(result)

    def _api_xmltv_ids(self):
        self.send_json(g_xmltv_ch_list)

    def _api_map_post(self):
        try:
            new_map  = self.read_json_body()
            map_path = g_config.get("map_file") or os.path.join(g_data_dir, "map.json")
            # Build the config that do_reload will use — must include map_file
            # so load_map_file() can find the file we're about to write.
            effective_config = g_config
            if not g_config.get("map_file"):
                effective_config = {**g_config, "map_file": map_path}
                save_config(effective_config)
            save_map_file(map_path, new_map)
            msg = do_reload(effective_config)   # pass config WITH map_file set
            self.send_json({"status": "ok", "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_mapping_save(self):
        """Save XMLTV ID overrides + channel sort order in a single reload.

        Accepts { "map": {"key": "xmltv_id"}, "order": [{"key","sort_order","custom_group"}],
                  "removed": ["key", ...] }
        Writes map.json, updates channel_filter sort_order, clears group for removed keys,
        then reloads once.
        """
        try:
            body         = self.read_json_body()
            new_map      = body.get("map", {})
            order_list   = body.get("order", [])
            removed_keys = set(body.get("removed", []))

            # Save XMLTV map
            map_path = g_config.get("map_file") or os.path.join(g_data_dir, "map.json")
            effective_config = g_config
            if not g_config.get("map_file"):
                effective_config = {**g_config, "map_file": map_path}
                save_config(effective_config)
            save_map_file(map_path, new_map)

            # Update sort_order + custom_group in channel_filter
            cf = load_channel_filter()
            for item in order_list:
                key = (item.get("key") or "").strip()
                if not key:
                    continue
                entry = cf.get(key, {"enabled": True, "name": "", "group": ""})
                entry["sort_order"]  = int(item.get("sort_order", 99999))
                if item.get("custom_group"):
                    entry["group"] = item["custom_group"].strip()
                chnum = str(item.get("channel_number", "")).strip()
                if chnum:
                    entry["channel_number"] = chnum
                cf[key] = entry

            # Clear custom_group for removed channels (drops them from Mapping tab)
            for key in removed_keys:
                key = key.strip()
                if not key:
                    continue
                if key in cf:
                    cf[key]["group"] = ""
                    cf[key]["sort_order"] = 99999
                else:
                    cf[key] = {"enabled": True, "name": "", "group": "", "sort_order": 99999}

            save_channel_filter(cf)

            # Use apply_mapping_update (re-sorts in memory, no network fetch)
            # instead of do_reload so sort order is applied reliably even for
            # Xtream sources where a full reload fetches thousands of channels.
            msg = apply_mapping_update(effective_config)
            self.send_json({"status": "ok", "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_reload(self):
        try:
            msg = do_reload(g_config)
            self.send_json({"status": "ok", "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    # ── Channel filter API ────────────────────────────────────────────────────

    def _api_channel_filter_get(self):
        """Return channels merged with their current filter state.

        For Xtream sources only channels that have a custom_group (i.e. added via
        Channel Builder) are returned.  This keeps the Channels tab fast regardless
        of how large the Xtream library is.

        For non-Xtream (M3U) sources the full channel list is returned as before.
        """
        cf = load_channel_filter()
        # Xtream creds may live in g_config (legacy) or a device (multi-device GUI).
        is_xtream = (g_config.get("playlist_source") == "xtream"
                     or bool(effective_xtream_config()))

        if is_xtream:
            # Only include channels that have been assigned to a builder group.
            # Read directly from g_channels (already in memory, no network call).
            result = []
            for ch in g_channels:
                key   = _ch_key(ch)
                entry = cf.get(key, {})
                if not entry.get("group", "").strip():
                    continue   # skip channels with no custom_group
                result.append({
                    "key":            key,
                    "name":           ch["name"],
                    "group":          ch.get("group", ""),
                    "tvg_id":         ch.get("tvg_id", ""),
                    "channel_number": ch["channel_number"],
                    "logo":           ch.get("logo", ""),
                    "enabled":        entry.get("enabled", True),
                    "custom_name":    entry.get("name", ""),
                    "custom_group":   entry.get("group", ""),
                    "sort_order":     entry.get("sort_order", 99999),
                })
            self.send_json(result)
            return

        # Non-Xtream: return full channel list merged with filter state
        try:
            raw_playlist = build_playlist_url(g_config)
            if not raw_playlist:
                self.send_json([])
                return
            raw_channels = parse_m3u(raw_playlist)
        except Exception:
            raw_channels = g_channels

        result = []
        for ch in raw_channels:
            key   = _ch_key(ch)
            entry = cf.get(key, {})
            result.append({
                "key":            key,
                "name":           ch["name"],
                "group":          ch.get("group", ""),
                "tvg_id":         ch.get("tvg_id", ""),
                "channel_number": ch["channel_number"],
                "logo":           ch.get("logo", ""),
                "enabled":        entry.get("enabled", True),
                "custom_name":    entry.get("name", ""),
                "custom_group":   entry.get("group", ""),
                "sort_order":     entry.get("sort_order", 99999),
            })
        self.send_json(result)

    def _api_channel_filter_post(self):
        """Replace the entire channel filter and reload.

        Used by Channel Builder (saveBuilderGroups) which always sends the full list.
        """
        try:
            items = self.read_json_body()   # list of channel objects
            cf = {}
            for item in items:
                key = (item.get("key") or "").strip()
                if not key:
                    continue
                cf[key] = {
                    "enabled":      bool(item.get("enabled", True)),
                    "name":         item.get("custom_name", "").strip(),
                    "group":        item.get("custom_group", "").strip(),
                    "sort_order":   int(item.get("sort_order", 99999)),
                }
            save_channel_filter(cf)
            msg = apply_mapping_update(g_config)
            self.send_json({"status": "ok", "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_channel_filter_patch(self):
        """Merge-update the channel filter and reload.

        Only updates entries that are included in the payload — all other existing
        entries are left unchanged.  Used by the Channels tab saveChannels() when
        only a subset of channels is loaded (e.g. after a search on an Xtream source).
        """
        try:
            items = self.read_json_body()
            cf = load_channel_filter()   # start from existing
            for item in items:
                key = (item.get("key") or "").strip()
                if not key:
                    continue
                existing = cf.get(key, {})
                cf[key] = {
                    "enabled":    bool(item.get("enabled", existing.get("enabled", True))),
                    "name":       item.get("custom_name", existing.get("name", "")).strip(),
                    "group":      item.get("custom_group", existing.get("group", "")).strip(),
                    "sort_order": int(item.get("sort_order", existing.get("sort_order", 99999))),
                }
            save_channel_filter(cf)
            msg = apply_mapping_update(g_config)
            self.send_json({"status": "ok", "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_epg_providers_get(self):
        """Return available EPG providers, country list, and timezone list."""
        self.send_json({
            "providers": [
                {"id": k, "label": v["label"]}
                for k, v in EPG_PROVIDERS.items()
            ],
            "countries": [
                {"code": code, "name": name}
                for code, name in EPG_COUNTRIES
            ],
            "timezones": [
                {"tz": tz, "label": label}
                for tz, label in EPG_TIMEZONES
            ],
        })

    def _api_sd_lineups(self):
        """Fetch and return the Schedules Direct lineups for the configured credentials."""
        try:
            username = g_config.get("sd_username", "").strip()
            password = g_config.get("sd_password", "").strip()
            if not username or not password:
                self.send_json({"status": "error", "message": "Enter SD username and password first"}, 400)
                return
            lineups = fetch_sd_lineups(username, password)
            self.send_json({"status": "ok", "lineups": lineups})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_playlist_sources_get(self):
        """Return available playlist source types."""
        self.send_json([
            {"id": "url",    "label": "M3U URL or Dropbox link"},
            {"id": "xtream", "label": "Xtream Codes API"},
        ])

    # ── Devices API ───────────────────────────────────────────────────────────

    def _api_devices_get(self):
        """Return the full devices list with live active-stream counts."""
        stats = {s["id"]: s["active"] for s in stream_manager.device_stats(g_devices)}
        result = []
        for d in g_devices:
            result.append({**d, "active": stats.get(d["id"], 0)})
        self.send_json(result)

    def _api_devices_post(self):
        """Replace the full devices list and trigger a reload."""
        global g_devices
        try:
            devices = self.read_json_body()
            if not isinstance(devices, list):
                self.send_json({"status": "error", "message": "Expected a JSON array"}, 400)
                return
            # Ensure every device has an id
            for d in devices:
                if not d.get("id"):
                    d["id"] = str(uuid.uuid4())[:8]
            save_devices(devices)
            g_devices = devices
            # Update the advertised tuner count immediately
            Handler.tuner_count = total_tuner_count(devices) if devices else int(g_config.get("tuners", 6))
            # Reload channels from new device list in a background thread
            threading.Thread(target=do_reload, args=(g_config,), daemon=True).start()
            self.send_json({"status": "ok", "message": f"Saved {len(devices)} device(s) — reloading channels…"})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_xtream_categories(self):
        """Return Xtream live categories + stream counts for the channel builder UI."""
        xcfg = effective_xtream_config()
        if not xcfg:
            self.send_json({"error": "Xtream not configured"}, 400)
            return
        try:
            cats = _xtream_api_get(xcfg, "get_live_categories")
            # Count channels per category from cached list (fast, no re-fetch)
            from collections import Counter
            counts = Counter(
                str(ch.get("group", ""))
                for ch in g_channels
            )
            result = [
                {
                    "id":    str(c["category_id"]),
                    "name":  c["category_name"],
                    "count": counts.get(c["category_name"], 0),
                }
                for c in cats
            ]
            self.send_json(result)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def _api_xtream_streams(self):
        """Return all channels from the cached list, optionally filtered by category name."""
        from urllib.parse import parse_qs, urlparse
        qs  = parse_qs(urlparse(self.path).query)
        cat = qs.get("category", [None])[0]
        out = []
        for ch in g_channels:
            if cat and ch.get("group", "") != cat:
                continue
            out.append({
                "key":    _ch_key(ch),   # consistent with channel_filter.json keys
                "name":   ch["name"],
                "group":  ch.get("group", ""),
                "logo":   ch.get("logo", ""),
                "tvg_id": ch.get("tvg_id", ""),
            })
        self.send_json(out)

    def _api_upload_playlist(self):
        self._handle_upload("playlist", os.path.join(g_data_dir, "playlist.m3u"))

    def _api_upload_xmltv(self):
        self._handle_upload("xmltv", os.path.join(g_data_dir, "guide.xml"))

    def _handle_upload(self, config_key: str, save_path: str):
        filename, data = _parse_upload(self)
        if data is None:
            self.send_json({"status": "error", "message": "No file received"}, 400)
            return
        try:
            os.makedirs(os.path.dirname(save_path), exist_ok=True)
            with open(save_path, "wb") as f:
                f.write(data)
            new_config = {**g_config, config_key: save_path}
            save_config(new_config)
            msg = do_reload(new_config)
            self.send_json({
                "status": "ok", "filename": filename,
                "size": len(data), "message": msg,
            })
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_upload_logo(self):
        """Upload an image file as a channel logo override."""
        import urllib.parse as _up
        qs  = _up.parse_qs(_up.urlparse(self.path).query)
        key = qs.get("key", [""])[0].strip()
        if not key:
            self.send_json({"status": "error", "message": "Missing ?key= parameter"}, 400)
            return
        filename, data = _parse_upload(self)
        if data is None:
            self.send_json({"status": "error", "message": "No file received"}, 400)
            return
        try:
            logos_dir = _logos_dir()
            os.makedirs(logos_dir, exist_ok=True)
            ext = os.path.splitext(filename or "")[1].lower()
            if ext not in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"):
                ext = ".png"
            safe_key    = re.sub(r"[^a-zA-Z0-9_-]", "_", key)[:80]
            logo_fname  = f"{safe_key}{ext}"
            logo_path   = os.path.join(logos_dir, logo_fname)
            with open(logo_path, "wb") as fh:
                fh.write(data)
            logo_url = f"http://{self.host}:{self.port}/logos/{logo_fname}"
            overrides       = load_logo_overrides()
            overrides[key]  = logo_url
            save_logo_overrides(overrides)
            msg = do_reload(g_config)
            self.send_json({"status": "ok", "url": logo_url, "message": msg})
        except Exception as e:
            self.send_json({"status": "error", "message": str(e)}, 500)

    def _api_logo_delete(self):
        """Remove a logo override for a channel (reverts to M3U / XMLTV logo)."""
        import urllib.parse as _up
        qs  = _up.parse_qs(_up.urlparse(self.path).query)
        key = qs.get("key", [""])[0].strip()
        if not key:
            self.send_json({"status": "error", "message": "Missing ?key= parameter"}, 400)
            return
        overrides = load_logo_overrides()
        removed   = overrides.pop(key, None)
        save_logo_overrides(overrides)
        do_reload(g_config)
        self.send_json({"status": "ok", "removed": removed is not None})

    def _logos(self):
        """Serve uploaded channel logo images from /data/logos/."""
        fname = self.path.split("/logos/", 1)[-1].split("?")[0].strip("/")
        if not fname or "/" in fname or ".." in fname:
            self.send_response(404); self.end_headers(); return
        logo_path = os.path.join(_logos_dir(), fname)
        if not os.path.isfile(logo_path):
            self.send_response(404); self.end_headers(); return
        ext    = os.path.splitext(fname)[1].lower()
        ct_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp"}
        with open(logo_path, "rb") as fh:
            data = fh.read()
        self.send_bytes(data, ct_map.get(ext, "image/png"))

    def _lineup_post_ok(self):
        self.send_response(200); self.end_headers()

    # ── Stream proxy ──────────────────────────────────────────────────────────

    def _stream(self, path: str):
        try:
            ch_id   = int(path.split("/")[-1])
            channel = next(c for c in self.channels if c["id"] == ch_id)
        except (ValueError, StopIteration):
            self.send_response(404); self.end_headers(); return

        # Route to a device that still has available tuner capacity
        stream, dev_id = stream_manager.get_stream_for_channel(channel, g_devices)

        if stream is None:
            # All tuners on all devices are occupied
            log.warning(f"[tuner] 503 — all tuners busy for '{channel['name']}'")
            self.send_response(503)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Retry-After",  "5")
            self.end_headers()
            self.wfile.write(b"All tuners busy - try again shortly")
            return

        dev_label = f" [{next((d['name'] for d in g_devices if d['id']==dev_id), 'default')}]" if dev_id else ""
        log.info(f"[client] {self.address_string()}  →  {channel['name']}{dev_label}")
        client_q = stream.connect_client()

        self.send_response(200)
        self.send_header("Content-Type",    "video/mp2t")
        self.send_header("Cache-Control",   "no-cache, no-store")
        self.send_header("Accept-Ranges",   "none")
        self.send_header("Connection",      "keep-alive")
        self.end_headers()

        try:
            while True:
                try:
                    chunk = client_q.get(timeout=15)
                except queue.Empty:
                    log.warning(f"[client] stall on {channel['name']}")
                    break
                if chunk is None:
                    break
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
        finally:
            stream.disconnect_client(client_q)
            log.info(f"[client] {self.address_string()}  left  {channel['name']}{dev_label}")


# Wire up route tables after the class is defined
Handler._GET = {
    "/":                       Handler._root,
    "/ui":                     Handler._ui_html,
    "/ui/app.css":             Handler._ui_css,
    "/ui/app.js":              Handler._ui_js,
    "/discover.json":          Handler._discover,
    "/device.xml":             Handler._device_xml,
    "/lineup_status.json":     Handler._lineup_status,
    "/lineup.json":            Handler._lineup,
    "/epg.xml":                Handler._epg,
    "/xmltv.dtd":              Handler._xmltv_dtd,
    "/map":                    Handler._map_json,
    "/api/status":             Handler._api_status,
    "/api/config":             Handler._api_config_get,
    "/api/channels":           Handler._api_channels,
    "/api/xmltv-ids":          Handler._api_xmltv_ids,
    "/api/channel-filter":     Handler._api_channel_filter_get,
    "/api/epg-providers":      Handler._api_epg_providers_get,
    "/api/sd-lineups":         Handler._api_sd_lineups,
    "/api/playlist-sources":   Handler._api_playlist_sources_get,
    "/api/xtream/categories":  Handler._api_xtream_categories,
    "/api/xtream/streams":     Handler._api_xtream_streams,
    "/api/devices":            Handler._api_devices_get,
}
Handler._POST = {
    "/lineup.json":            Handler._lineup_post_ok,
    "/api/config":             Handler._api_config_post,
    "/api/devices":            Handler._api_devices_post,
    "/api/map":                Handler._api_map_post,
    "/api/mapping-save":           Handler._api_mapping_save,
    "/api/reload":                 Handler._api_reload,
    "/api/channel-filter":         Handler._api_channel_filter_post,
    "/api/channel-filter/patch":   Handler._api_channel_filter_patch,
    "/api/upload/playlist":    Handler._api_upload_playlist,
    "/api/upload/xmltv":       Handler._api_upload_xmltv,
    "/api/upload/logo":        Handler._api_upload_logo,
    "/api/logo/delete":        Handler._api_logo_delete,
}


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    global g_data_dir

    parser = argparse.ArgumentParser(
        description="TunerRelay – IPTV proxy + HDHomeRun emulator with web GUI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("playlist", nargs="?", default=None,
        help="M3U playlist URL or file (optional — can be set via GUI)")
    parser.add_argument("--data-dir", default="/data",
        help="Directory for config, uploads, and map file (default: /data)")
    parser.add_argument("--host",      default=None)
    parser.add_argument("--port", "-p", type=int, default=None)
    parser.add_argument("--tuners", "-t", type=int, default=None)
    parser.add_argument("--device-id",  default=None)
    parser.add_argument("--xmltv",      default=None)
    parser.add_argument("--map",        default=None, metavar="MAP_FILE")
    parser.add_argument("--no-ssdp",    action="store_true")
    parser.add_argument("--debug",      action="store_true")
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    g_data_dir = args.data_dir
    os.makedirs(g_data_dir, exist_ok=True)

    # Load saved config, then overlay any CLI args that were explicitly given
    config = load_config()
    if args.playlist:   config["playlist"]  = args.playlist
    if args.xmltv:      config["xmltv"]     = args.xmltv
    if args.map:        config["map_file"]  = args.map
    if args.host:       config["host"]      = args.host
    if args.port:       config["port"]      = args.port
    if args.tuners:     config["tuners"]    = args.tuners
    if args.device_id:  config["device_id"] = args.device_id
    if args.no_ssdp:    config["no_ssdp"]   = True

    host      = config.get("host") or get_lan_ip()
    port      = int(config.get("port", 5004))
    device_id = (config.get("device_id") or uuid.uuid4().hex[:8]).upper()
    dev_uuid  = str(uuid.uuid5(uuid.NAMESPACE_DNS, device_id))

    # Persist resolved device_id so it's stable across restarts
    config["device_id"] = device_id
    save_config(config)

    log.info("=" * 60)
    log.info("  TunerRelay")
    log.info(f"  GUI    →  http://{host}:{port}/ui")
    log.info(f"  Tuner  →  http://{host}:{port}/discover.json")
    log.info(f"  Device ID : {device_id}   UUID : {dev_uuid}")
    log.info("=" * 60)

    # Configure handler class attributes
    Handler.host        = host
    Handler.port        = port
    Handler.device_id   = device_id
    Handler.device_uuid = dev_uuid

    # Load devices and set advertised tuner count
    global g_devices
    g_devices = load_devices()
    Handler.tuner_count = total_tuner_count(g_devices) if g_devices else int(config.get("tuners", 6))
    log.info(f"  Devices   : {len(g_devices)} configured  ({Handler.tuner_count} total tuners)")

    # Initial load (non-fatal if no playlist yet)
    if g_devices or config.get("playlist") or config.get("xtream_url"):
        msg = do_reload(config)
        log.info(f"[init] {msg}")
    else:
        global g_config
        g_config = config
        log.info("[init] No playlist configured — open the GUI to add one")

    # SSDP
    if not config.get("no_ssdp"):
        threading.Thread(
            target=ssdp_server, args=(host, port, dev_uuid),
            daemon=True, name="ssdp",
        ).start()

    # Nightly scheduler
    _start_nightly_watcher()

    server = ThreadedHTTPServer(("", port), Handler)
    log.info(f"Ready — open  http://{host}:{port}/ui  to configure")
    log.info("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down.")


if __name__ == "__main__":
    main()
