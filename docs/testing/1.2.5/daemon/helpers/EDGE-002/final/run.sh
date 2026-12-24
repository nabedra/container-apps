#!/usr/bin/env bash
# EDGE-002, final round, one run. Usage: NCA_BIN=binary run.sh product|control|worker OUT_DIR
#   product: m2 is a controller; check.py, then outage.py.
#   control: the same on the control binary (NCA_BIN); check.py only.
#   worker:  m2 joins as a worker; check.py judges the scheduling only.
# A copy of docs/testing/1.2.2-backlog/helpers/EDGE-002/run.sh; EXPECTED.md says what changed. check.py,
# lib.py and outage.py are the committed files, run from their directory. A fresh cluster for every run
# (up.sh), removed afterwards. Exit 0 when every check of check.py holds.
set -uo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../../../.." && pwd)
CHECK=$ROOT/docs/testing/1.2.2-backlog/helpers/EDGE-002
MODE=${1:?usage: run.sh product|control|worker OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control|worker OUT_DIR}")
: "${NCA_BIN:?the binary under this run}"
export NCA_BIN FIX_PREFIX=${FIX_PREFIX:-nca-e2} FIX_SUBNET=${FIX_SUBNET:-172.31.237} FIX_CPUS=2 FIX_MEMORY=3g
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
export LIVE_PREFIX=$FIX_PREFIX LIVE_SUBNET_PREFIX=$FIX_SUBNET LIVE_WORK=$FIX_WORK
export EDGE002_MODE=$MODE EDGE002_ROLE=controller PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=$ROOT/sdk/python/src
[ "$MODE" = worker ] && export EDGE002_ROLE=worker
mkdir -p "$OUT" "$HOME/nca123/live-$FIX_PREFIX"
ln -sfn "$NCA_BIN" "$HOME/nca123/live-$FIX_PREFIX/nca" # check.py hashes this path
cd "$ROOT"
cl() { bash "$SELF/../../shared/cluster.sh" "$@"; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }

bash "$SELF/up.sh" "$OUT/up.log" || { redact <"$OUT/up.log" | tail -20; bash "$SELF/up.sh" "$OUT/clean.log" clean; exit 2; }
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{
    git rev-parse HEAD
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$FIX_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$FIX_PREFIX-m1" nca --version
    docker exec "$FIX_PREFIX-m2" nca --version
    python3 --version
} >"$OUT/env.txt" 2>&1
echo "$(date -u +%H:%M:%S.%3N) check.py starts" >>"$OUT/env.txt"
timeout -s INT 900 python3 -B "$CHECK/check.py" "$OUT" >"$OUT/check.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/check.log"
echo "$(date -u +%H:%M:%S.%3N) check.py ended; $(uptime)" >>"$OUT/env.txt"
cut -c1-600 "$OUT/check.log" | grep -E '"ok": false|SUMMARY|Traceback|Error|^exit ' | tail -40
if [ "$MODE" = product ]; then
    timeout -s INT 1200 python3 -B "$CHECK/outage.py" "$OUT" >"$OUT/outage.log" 2>&1
    echo "outage exit $?" >>"$OUT/outage.log"
    echo "$(date -u +%H:%M:%S.%3N) outage.py ended; $(uptime)" >>"$OUT/env.txt"
    tail -6 "$OUT/outage.log" | cut -c1-300
fi
for m in m1 m2; do
    cl mx "$m" journalctl -u nca --no-pager -o short-precise </dev/null 2>&1 | redact | gzip >"$OUT/journal-$m.log.gz"
done
redact <"$FIX_WORK/fixture.log" | gzip >"$OUT/fixture.log.gz"
bash "$SELF/up.sh" "$OUT/clean.log" clean
for f in "$OUT/results.json" "$OUT/outage.json" "$OUT/raw/events.json"; do
    [ -f "$f" ] && gzip -f "$f"
done
exit "$rc"
