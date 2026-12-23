#!/usr/bin/env bash
# VFAST-002: one cluster, one run. Records; EXPECTED.md says what is expected.
#
#   run.sh full [OUTDIR]      the build under test, parts (1) to (3)
#   run.sh control [OUTDIR]   the 1.2.4 build, part (1)
#
# The caller holds the laptop (`~/nca127/bin/quiet on`). The fixture's commands call `quiet wait`, which would wait
# for that very hold, so they get a HOME that has no nca127/bin/quiet.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$(cd "$HERE/../shared" && pwd)
mode=${1:?usage: run.sh full|control [OUTDIR]}
export FIX_PREFIX=${FIX_PREFIX:-nca-f2} FIX_SUBNET=${FIX_SUBNET:-172.31.172} PYTHONDONTWRITEBYTECODE=1
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX SHARED
export FIXTURE_HOME=$FIX_WORK/fixture-home
out=${2:-$ROOT/.run/out-$mode}
mkdir -p "$FIXTURE_HOME" "$out"
chmod 700 "$FIX_WORK"
fix() { HOME=$FIXTURE_HOME DOCKER_CONFIG=${REAL_HOME:-$HOME}/.docker bash "$SHARED/cluster.sh" "$@"; }

case $mode in
full) binary=$HOME/nca127/rel/nca-125-6b8e39dc want=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd ;;
control) binary=$HOME/nca127/rel/nca-124-573ac3c5 want=33d38c52264dcb6ea986c9f5709dab88b1689d3fde3d10c2d64c1ab058fbaa0f ;;
*) echo "full or control" >&2; exit 2 ;;
esac
[ "$(sha256sum "$binary" | cut -d' ' -f1)" = "$want" ] || { echo "$binary is not the named build" >&2; exit 1; }
# `fix` changes HOME for the fixture (above), and Docker's own settings stay where they are.
REAL_HOME=$HOME

cleanup() {
    fix down >>"$out/fixture.txt" 2>&1 || echo "cluster.sh down failed, see $out/fixture.txt"
}
trap cleanup EXIT

echo "start $(date -u +%FT%TZ) $(uptime)" | tee "$out/times.txt"
if [ "$mode" = full ]; then
    fix up --binary "$binary" --controllers 3 --workers 0 2>&1 |
        sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g' >"$out/fixture.txt"
else
    fix machines 3 --binary "$binary" >"$out/fixture.txt" 2>&1
    for m in m1 m2 m3; do
        fix mx "$m" nca install </dev/null >>"$out/fixture.txt" 2>&1
        for _ in $(seq 60); do
            fix mx "$m" test -S /run/nca/nca.sock </dev/null && break
            sleep 1
        done
    done
    (
        umask 077
        fix cli m1 init --name "$FIX_PREFIX" --advertise "$FIX_SUBNET.11:7400" |
            python3 "$ROOT/scripts/live/lj.py" get api_key >"$FIX_WORK/api_key"
    )
    [ -s "$FIX_WORK/api_key" ] || { echo "nca init gave no API key" >&2; exit 1; }
    fix join m2 --role controller >>"$out/fixture.txt" 2>&1
    fix join m3 --role controller >>"$out/fixture.txt" 2>&1
    formed=0
    for _ in $(seq 90); do
        if fix cli m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
            [ "$(fix cli m1 cluster status | python3 "$ROOT/scripts/live/lj.py" len voter_ids)" = 3 ]; then
            formed=1
            break
        fi
        sleep 2
    done
    [ "$formed" = 1 ] || { echo "the control cluster did not form" >&2; exit 1; }
fi
echo "cluster up $(date -u +%FT%TZ) $(uptime)" | tee -a "$out/times.txt"
eval "$(fix env)"
python3 "$HERE/measure.py" "$mode" "$out" 2>&1 | tee "$out/measure.txt"
echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$out/times.txt"
