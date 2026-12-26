#!/usr/bin/env bash
# Install the systemd units for this kit, with paths taken from beszel-archive.env.
# Run from the kit directory, as root (sudo ./install.sh). Safe to re-run.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$HERE/beszel-archive.env"
[[ -f "$ENV_FILE" ]] || { echo "copy beszel-archive.env.example to beszel-archive.env and edit it first"; exit 1; }
[[ $EUID -eq 0 ]] || { echo "run as root: sudo ./install.sh"; exit 1; }

set -a; source "$ENV_FILE"; set +a
: "${BESZEL_LIVE_DB:?}" "${BESZEL_ARCHIVE_ROOT:?}"
[[ -f "$BESZEL_LIVE_DB" ]] || { echo "BESZEL_LIVE_DB not found: $BESZEL_LIVE_DB"; exit 1; }
[[ "$BESZEL_ARCHIVE_ROOT" == "$HERE" ]] || echo "note: BESZEL_ARCHIVE_ROOT ($BESZEL_ARCHIVE_ROOT) differs from this directory ($HERE)"

chmod 755 "$HERE"/export-tiers.py "$HERE"/import-archive.py "$HERE"/build.sh
mkdir -p "$BESZEL_ARCHIVE_ROOT/archive" "$BESZEL_ARCHIVE_ROOT/beszel_data/archive-refresh"
touch "$BESZEL_ARCHIVE_ROOT/beszel_data/archive-refresh/request"

for unit in beszel-archive.service beszel-archive.timer beszel-archive-refresh.path; do
  sed "s|__ROOT__|$BESZEL_ARCHIVE_ROOT|g" "$HERE/systemd/$unit" > "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --now beszel-archive.timer beszel-archive-refresh.path

echo "installed. next:"
echo "  1. ./build.sh                    # build the beszel-archive image (~2-3 min)"
echo "  2. docker compose up -d          # start the archive hub on :8091"
echo "  3. open it, create the first user"
echo "  4. systemctl start beszel-archive.service   # first export+import (or press Refresh archive in the UI)"
