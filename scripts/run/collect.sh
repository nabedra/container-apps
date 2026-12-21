#!/usr/bin/env bash
# Gathers what a record run leaves into RECORD_DIR/upload: the command, the console log, the check's
# output directory, the fixture log of each cluster, and the last 3,000 lines of the nca journal of
# every machine container. No API key file is copied. scan.py checks the result before the upload.
# Usage: collect.sh RECORD_DIR
set -uo pipefail
mkdir -p "$1"
dir=$(realpath "$1")
up=$dir/upload
root=${NCA_WORKSPACE:-$HOME/nca123}
rm -rf "$up"
mkdir -p "$up/journals"
for name in command.sh check.log timings.txt; do
  if [ -f "$dir/$name" ]; then cp "$dir/$name" "$up/"; fi
done
# Some checks write from inside containers, as root.
if [ -d "$dir/out" ]; then
  sudo cp -r "$dir/out" "$up/out"
  sudo chown -R "$(id -u):$(id -g)" "$up/out"
fi
for work in "$root"/live-*; do
  [ -d "$work" ] || continue
  for name in fixture.log candidate.sha256; do
    if [ -f "$work/$name" ]; then cp "$work/$name" "$up/$(basename "$work")-$name"; fi
  done
done
for machine in $(docker ps --format '{{.Names}}' | grep -E -- '-m[0-9]+$'); do
  timeout 60 docker exec "$machine" journalctl -u nca --no-pager -n 3000 >"$up/journals/$machine.log" 2>&1 || true
done
docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}' >"$up/containers.txt" 2>&1 || true
find "$up" -type f | sed "s|^$up/||" | sort
