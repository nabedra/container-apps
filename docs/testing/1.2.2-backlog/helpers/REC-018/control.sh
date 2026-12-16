#!/usr/bin/env bash
# REC-018 negative control: case 1 (cut for 2 reschedule delays, reallocation, heal) of the same check against a daemon built from
# keep-stale-containers.patch, which does not remove a container whose allocation the view no longer lists.
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/REC-018/keep-stale-containers.patch ~/nca123/rel/mut-REC-018 e7c08286
#   LIVE_PREFIX=nca-bl-rec018 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 bash control.sh OUTDIR
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=$(realpath -m "${1:?usage: control.sh OUTDIR}")
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-REC-018}
rm -rf "$OUT"; mkdir -p "$OUT"
bash "$SELF/up.sh" --clean
bash "$SELF/up.sh" "$OUT/up.log" || exit 2
{ sha256sum "$NCA_BIN" "$HOME/nca123/live-$LIVE_PREFIX/nca"; for m in m1 m2 m3 m4; do echo -n "$m: "; docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca; done; uptime; } >"$OUT/binary-and-host.txt" 2>&1
sleep 45  # the last machine to join restarts its daemon once; deploy only when it has settled
cd "$SELF"
python3 setup.py >"$OUT/setup.log" 2>&1 || { tail -5 "$OUT/setup.log"; exit 2; }
python3 run.py "$OUT" --cases c1 --watch 150 --cap 150 >"$OUT/stdout.log" 2>&1
echo "exit $?" >>"$OUT/stdout.log"
uptime >>"$OUT/binary-and-host.txt"
