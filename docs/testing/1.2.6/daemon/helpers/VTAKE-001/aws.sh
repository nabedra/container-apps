#!/usr/bin/env bash
# An experiment for the design of 1.2.6, not a record: our ports taken over from a running Caddy, and back.
# minutes: 40
# timed: yes
# judged: no
# PART=1 was the first run (the takeover with Caddy stopped, and the control), PART=2 the units,
# PART=3 a program attached before ours opens, and a Caddy that keeps its connections.
set -euo pipefail
here=$(dirname "$0"); mkdir -p "$RECORD_OUT"
tools=$(mktemp -d)
curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
GO111MODULE=off CGO_ENABLED=0 "$tools/go/bin/go" build -o "$tools/toy" "$here/main.go"
sudo ip netns add kernel; sudo ip netns exec kernel ip link set lo up
sudo ip netns exec kernel python3 "$here/kernel.py" | tee "$RECORD_OUT/kernel.txt"
[ "${PART:-3}" != 1 ] || for run in 1 2 3; do sudo bash "$here/takeover.sh" "$RECORD_OUT/takeover-$run" "$tools/toy" 2000 200 product; done
if [ "${PART:-3}" = 2 ]; then ulimit -n 65536; sudo bash "$here/units.sh" "$RECORD_OUT/units" "$tools/toy"; sudo bash "$here/final.sh" "$RECORD_OUT/final" "$tools/toy"; fi
for run in 1 2; do sudo bash "$here/takeover.sh" "$RECORD_OUT/early-$run" "$tools/toy" 2000 200 early; done
for run in 1 2; do sudo bash "$here/takeover.sh" "$RECORD_OUT/stay-$run" "$tools/toy" 2000 200 stay; done
[ "${PART:-3}" != 1 ] || for run in 1 2; do sudo bash "$here/takeover.sh" "$RECORD_OUT/nosteer-$run" "$tools/toy" 2000 200 nosteer; done
sudo chown -R "$(id -u)" "$RECORD_OUT"
