#!/bin/sh
# Start the web UI as PUID:PGID (Unraid default nobody:users = 99:100) with HOME=/config,
# so Skyscraper's cache and settings live in /config/.skyscraper.
set -e
PUID=${PUID:-99}
PGID=${PGID:-100}
export HOME=/config
mkdir -p /config/.skyscraper /config/gamelists /config/webui
chown "$PUID:$PGID" /config /config/.skyscraper /config/gamelists /config/webui
exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups \
  /opt/webui/venv/bin/uvicorn app:app --app-dir /opt/webui \
  --host 0.0.0.0 --port "${WEBUI_PORT:-8097}" --no-access-log
