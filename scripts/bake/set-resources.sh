#!/bin/bash
# Set bake resources and grow the disk only when it is below the requested floor.
set -euo pipefail
NAME="${1:?VM name is required}"
CPU="${2:?CPU count is required}"
MEMORY="${3:?Memory in MB is required}"
DISK="${4:?Disk size in GB is required}"
[[ "$DISK" =~ ^(0|[1-9][0-9]*)$ ]] || { echo "Invalid disk size: $DISK" >&2; exit 1; }
CURRENT=$(tart get "$NAME" --format json | python3 -c 'import json, sys; print(int(json.load(sys.stdin)["Disk"]))')
ARGS=(set "$NAME" --cpu "$CPU" --memory "$MEMORY")
if [[ "$DISK" -gt "$CURRENT" ]]; then
  ARGS+=(--disk-size "$DISK")
else
  echo ">>> keeping the existing $CURRENT GB disk (requested floor: $DISK GB)"
fi
tart "${ARGS[@]}"
