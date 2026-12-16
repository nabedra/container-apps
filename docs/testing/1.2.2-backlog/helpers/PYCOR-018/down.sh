#!/usr/bin/env bash
# Removes the PYCOR-018 cluster and everything with its prefix, then lists what is left (must print nothing).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor018} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t6}
~/nca123/bin/live clean
rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
echo "left over with the prefix:"
docker ps -a --format '{{.Names}}' | grep "$LIVE_PREFIX"
docker network ls --format '{{.Name}}' | grep "$LIVE_PREFIX"
docker volume ls --format '{{.Name}}' | grep "$LIVE_PREFIX"
ls -d "$HOME/nca123/live-$LIVE_PREFIX" 2>/dev/null
true
