# TunerRelay

A reliable IPTV proxy that emulates an **HDHomeRun** tuner, with a built-in web GUI for configuration. Point Plex / Emby / Jellyfin at it and watch your IPTV channels as if they were over-the-air TV — complete with an XMLTV guide.

Single-file Python app (`tunerrelay.py`), no third-party Python packages. `ffmpeg` is the only runtime dependency (used to re-mux streams for smooth playback).

## Features

- **HDHomeRun emulation** — `/discover.json`, `/lineup.json`, `/lineup_status.json`, so Plex/Emby/Jellyfin auto-detect it as a tuner.
- **Web GUI** at `/ui` — add devices, browse the Xtream channel library, map channels to groups, set channel numbers and logos. No CLI required.
- **Multiple sources** — plain M3U URLs, local M3U files, or **Xtream Codes** providers (via the JSON API). Multiple devices are pooled, so each provider account adds a tuner.
- **EPG / guide** from several providers: the Xtream server's own XMLTV, a custom URL/file upload, EPG.pw, TVmaze, or Schedules Direct.
- **ffmpeg re-mux** to fix MPEG-TS timestamp issues that cause Plex to stutter or replay segments.
- **Per-device tuner limits** with automatic failover — a channel available on more than one provider can stream from whichever account is free.

## Quick start (Docker — recommended)

```sh
git clone https://github.com/aadam-a11y/tunerrelay.git
cd tunerrelay

# Linux / Unraid (SSDP auto-discovery works):
docker compose --profile host up -d --build

# Mac / Windows (add the tuner URL manually afterward):
docker compose --profile bridge up -d --build
```

Then open **`http://<your-server-ip>:5004/ui`** to configure.

Config and channel maps persist in the mounted data volume (`./data` by default; on Unraid point it at `/mnt/user/appdata/tunerrelay`).

## Quick start (bare Python)

```sh
python3 tunerrelay.py                 # configure everything via the GUI
python3 tunerrelay.py playlist.m3u    # optionally seed a playlist from the CLI
```

Requires Python 3.8+ and `ffmpeg` on your `PATH`.

## Add to Plex / Emby / Jellyfin

- **HDHomeRun tuner:** `http://<your-lan-ip>:5004/discover.json`
- **XMLTV guide:** `http://<your-lan-ip>:5004/epg.xml`

## Configuration notes

- **Devices vs. tuners:** each enabled device contributes its `tuners` count. With Xtream providers, your real concurrency ceiling is the provider's `max_connections` per account — add another account/device for more simultaneous streams.
- **Networking:** host networking is recommended so the advertised LAN IP and SSDP discovery work. With bridge networking, set the **Host** field (or `TR_HOST`) to your server's LAN IP and add the tuner manually.
- Environment variables (`TR_PORT`, `TR_HOST`, `TR_TUNERS`, `TR_NO_SSDP`, `TR_DEBUG`, …) are documented in the `Dockerfile`.

## License

Released under the [MIT License](LICENSE).
