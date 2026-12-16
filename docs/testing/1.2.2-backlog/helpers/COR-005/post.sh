#!/usr/bin/env bash
# post.sh GROUP: what was done by hand after `run.sh GROUP` ended, in this order, while the cluster of the run was still up.
# (For `main` the first four commands came after repair-inputs.sh and collect-service.sh, see the evidence note.)
#   1. the binary the machines run, by sha256;  2. the sha256 of the raw trace;  3. the analysis;  4. live clean.
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t8}
G=${1:?main or mut}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
W=$HOME/nca123/live-$LIVE_PREFIX/cor005/$G
for m in m1 m2 m3 m4; do echo "$m $(docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | cut -c1-64) $(docker exec "$LIVE_PREFIX-$m" nca --version)"; done | tee "$W/machine-binary-sha256.txt"
sha256sum "$W/exec.out" | tee "$W/exec.out.sha256"
python3 "$HERE/analyze.py" "$G" "$W" "$W/analysis"
"$HOME/nca123/bin/live" clean
