#!/usr/bin/env bash
# COR-213 run. Usage: run.sh OUT_DIR [check.py options]   (before: live prepare, enroll.sh, images.sh)
# The check runs under the shared lock of the timed measurements and starts once the 1-minute load is below 8 (every
# 30 s for up to 30 minutes, then anyway).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor213} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src PYTHONDONTWRITEBYTECODE=1
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
{
    echo "commit $(git -C "$HERE" rev-parse HEAD)"
    echo "binary $(sha256sum "$WORK/nca" | cut -d' ' -f1) $("$WORK/nca" --version)"
    echo "asked for the lock $(date -u +%FT%TZ): $(uptime)"
} >"$OUT/uptime.txt"
asked=$(date +%s)
mkdir -p "$HOME/nca123/locks"
(
    flock 9
    echo "lock held after $(($(date +%s) - asked)) s at $(date -u +%FT%TZ)" >>"$OUT/uptime.txt"
    for i in $(seq 0 60); do
        l=$(cut -d' ' -f1 /proc/loadavg)
        echo "$(date -u +%T) load1 $l" >>"$OUT/uptime.txt"
        awk -v l="$l" 'BEGIN{exit !(l < 8)}' && break
        sleep 30
    done
    echo "start: $(uptime)" >>"$OUT/uptime.txt"
    (while :; do
        echo "$(date +%s.%N) $(awk '/^(Dirty|Writeback):/ {printf "%s %s ", $1, $2}' /proc/meminfo)$(grep ^some /proc/pressure/io)"
        sleep 0.5
    done) >"$OUT/io.txt" 9>&- &
    sampler=$!
    python3 "$HERE/check.py" "$OUT" "$@" 9>&- 2>&1 | tee "$OUT/check.log"
    rc=${PIPESTATUS[0]}
    kill "$sampler"
    for m in m1 m2 m3; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u docker -u containerd -o short-unix --no-pager >"$OUT/journal-docker-$m.txt"
    done
    echo "check exit $rc" >>"$OUT/uptime.txt"
    echo "end: $(uptime)" >>"$OUT/uptime.txt"
    exit "$rc"
) 9>>"$HOME/nca123/locks/timed.lock"
