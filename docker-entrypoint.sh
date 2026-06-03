#!/bin/sh
# TunerRelay Docker entrypoint — translate env vars into CLI args.

set -e

ARGS="--data-dir ${TR_DATA_DIR:-/data}"

[ -n "$PLAYLIST"     ] && ARGS="$ARGS $PLAYLIST"
[ -n "$TR_HOST"      ] && ARGS="$ARGS --host $TR_HOST"
[ -n "$TR_PORT"      ] && ARGS="$ARGS --port $TR_PORT"
[ -n "$TR_TUNERS"    ] && ARGS="$ARGS --tuners $TR_TUNERS"
[ -n "$TR_DEVICE_ID" ] && ARGS="$ARGS --device-id $TR_DEVICE_ID"
[ -n "$TR_XMLTV"     ] && ARGS="$ARGS --xmltv $TR_XMLTV"
[ -n "$TR_MAP"       ] && ARGS="$ARGS --map $TR_MAP"
[ "$TR_NO_SSDP" = "1" ] && ARGS="$ARGS --no-ssdp"
[ "$TR_DEBUG"   = "1" ] && ARGS="$ARGS --debug"

echo "[TunerRelay] Starting: python3 tunerrelay.py $ARGS"
exec python3 /app/tunerrelay.py $ARGS
