#!/bin/sh
# Run cua-spacesd (MCP/automation) and vlm-bridge (external VLM endpoint)
# together in one container. cua-spacesd stays the main process; the bridge
# is a configurable external-VLM hook that shares the same X display.
set -e

cua-spacesd "$@" &
cua_pid=$!

python3 /usr/local/bin/vlm-bridge.py &
vlm_pid=$!

trap 'kill "$cua_pid" "$vlm_pid" 2>/dev/null' TERM INT

wait "$cua_pid"
code=$?
kill "$vlm_pid" 2>/dev/null || true
exit "$code"
