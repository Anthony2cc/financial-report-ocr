#!/bin/sh
set -eu
PACKAGE_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON_BIN=${PYTHON_BIN:-python3}
ENTRY="$PACKAGE_ROOT/app/start_web.py"
if [ ! -f "$ENTRY" ]; then ENTRY="$PACKAGE_ROOT/start_web.py"; fi
exec "$PYTHON_BIN" "$ENTRY" "$@"
