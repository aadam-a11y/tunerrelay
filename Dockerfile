# ─────────────────────────────────────────────────────────────────────────────
# TunerRelay  –  Reliable IPTV proxy / HDHomeRun emulator + Web GUI
# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim

LABEL maintainer="TunerRelay"
LABEL description="Reliable IPTV proxy that emulates an HDHomeRun tuner"

# Non-root user for safety
RUN groupadd -r tunerrelay && useradd -r -g tunerrelay tunerrelay

WORKDIR /app

# ffmpeg re-muxes live streams on the fly, fixing MPEG-TS timestamp
# discontinuities that cause Plex to replay segments.
# curl is used by the container healthcheck.
# DEBIAN_FRONTEND=noninteractive suppresses debconf TTY warnings during build.
RUN DEBIAN_FRONTEND=noninteractive apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ffmpeg curl \
 && rm -rf /var/lib/apt/lists/*

COPY tunerrelay.py .

# ── Environment variables (all optional — normally configured via the GUI) ───
# PLAYLIST     : M3U URL or path to a mounted file (seeds the legacy config)
# TR_DATA_DIR  : persisted state dir            (default: /data)
# TR_HOST      : LAN IP advertised in lineup URLs (default: auto-detect)
# TR_PORT      : HTTP port                       (default: 5004)
# TR_TUNERS    : advertised tuner count          (default: 6)
# TR_DEVICE_ID : 8-char hex device ID            (default: auto, persisted)
# TR_XMLTV     : XMLTV URL or mounted file path
# TR_MAP       : channel map file path
# TR_NO_SSDP   : "1" to disable SSDP auto-discovery
# TR_DEBUG     : "1" for verbose logging
ENV PLAYLIST="" \
    TR_DATA_DIR="/data" \
    TR_HOST="" \
    TR_PORT="5004" \
    TR_TUNERS="" \
    TR_DEVICE_ID="" \
    TR_XMLTV="" \
    TR_MAP="" \
    TR_NO_SSDP="0" \
    TR_DEBUG="0" \
    PYTHONUNBUFFERED=1

COPY docker-entrypoint.sh /app/docker-entrypoint.sh

# entrypoint is copied as root before the USER switch — fix perms first.
# Pre-create /data so the volume mount inherits tunerrelay ownership instead of
# defaulting to root (which would deny the process write access).
RUN chmod +x /app/docker-entrypoint.sh \
 && chown tunerrelay:tunerrelay /app/docker-entrypoint.sh /app/tunerrelay.py \
 && mkdir -p /data /data/logos \
 && chown -R tunerrelay:tunerrelay /data

VOLUME ["/data"]

# HTTP port (HDHomeRun standard) + SSDP discovery (host networking only)
EXPOSE 5004/tcp
EXPOSE 1900/udp

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://localhost:${TR_PORT:-5004}/discover.json" || exit 1

USER tunerrelay

ENTRYPOINT ["/app/docker-entrypoint.sh"]
