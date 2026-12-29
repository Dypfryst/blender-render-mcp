#!/bin/sh
# Starter serveren som PUID/PGID (Unraid: 99/100) i stedet for root.
set -e

PUID="${PUID:-99}"
PGID="${PGID:-100}"
umask "${UMASK:-000}"
CONFIG_DIR="${CONFIG_DIR:-/config}"

# Byggecontaineren: samme image, uten nett, nøkkel og /config. Startes som 99:100 med --user.
if [ "$1" = "bygger" ]; then
    export HOME=/tmp BYTTE_DIR="${BYTTE_DIR:-/bytte}" CONFIG_DIR=/finnes-ikke
    if [ "$(id -u)" = "0" ]; then
        echo "Byggecontaineren skal ikke kjøre som root. Legg --user=99:100 i Extra Parameters." >&2
        exit 1
    fi
    exec /opt/venv/bin/python -m app.byggcontainer
fi

# Blender lagrer innstillinger og kompilerte GPU-kjerner i $HOME. Legges i /config,
# så OPTIX-kjernene ikke må kompileres på nytt etter hver omstart.
export HOME="${CONFIG_DIR}/home"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$CONFIG_DIR" "$HOME"
    chown "$PUID:$PGID" "$CONFIG_DIR" "$HOME"
    find "$CONFIG_DIR" -maxdepth 1 -name 'ko.db*' -exec chown "$PUID:$PGID" {} +
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups /opt/venv/bin/python -m app.server
fi

mkdir -p "$HOME"
exec /opt/venv/bin/python -m app.server
