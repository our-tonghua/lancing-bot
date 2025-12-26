#!/bin/sh
# Runs BidPilot as an ordinary user. If the container starts as root (the default), make the data folders
# writable for that user first, then drop root.
set -e
if [ "$(id -u)" = "0" ]; then
  chown -R bidpilot:bidpilot /data /device 2>/dev/null || true
  exec setpriv --reuid=bidpilot --regid=bidpilot --init-groups "$@"
fi
exec "$@"
