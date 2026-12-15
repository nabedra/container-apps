#!/usr/bin/env bash
# COR-036 live run. Usage: run.sh product|mutant OUT_DIR
#   product: NCA_BIN (default: the binary ~/nca123/rel/CURRENT names)
#   mutant:  ~/nca123/rel/mut-COR-036, built with
#            ~/nca123/bin/mutant helpers/COR-036/retire-all-first.patch ~/nca123/rel/mut-COR-036 4d75c7d5
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh cluster (the fixture's 4 Docker
# machines) is made for every run and removed afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor036} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-COR-036; else export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}; fi
export COR036_MODE=$MODE
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
"$LIVE" clean >/dev/null 2>&1
{ "$LIVE" prepare && "$LIVE" enroll; } >"$OUT/bringup.log" 2>&1 || { tail -5 "$OUT/bringup.log"; exit 2; }
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
REPO=$(cd "$HERE/../../../../.." && pwd)
{
    echo "mode $MODE"; echo "commit $(git -C "$REPO" rev-parse HEAD)"
    echo "binary $NCA_BIN"; sha256sum "$NCA_BIN"
    uptime
    echo "host docker $(docker version --format '{{.Server.Version}}')"
    echo "python $($PY --version)"
} >"$OUT/env.txt" 2>&1
# Images: busybox given by digest (the fixture registry's manifest digest of live/busybox:stable), python for the client.
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
hostport=${ref%%/*}
digest=$(curl -sI -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json' \
    "http://$hostport/v2/live/busybox/manifests/stable" | tr -d '\r' | awk -F': ' 'tolower($1)=="docker-content-digest"{print $2}')
[ -n "$digest" ] || { echo "no digest for live/busybox:stable" >&2; exit 2; }
qimg="${ref%busybox:stable}python:alpine"
docker tag python:3.11-alpine "$qimg" && docker push "$qimg" >/dev/null || { echo "cannot push the client image" >&2; exit 2; }
export COR036_IMG_DIGEST="$LIVE_SUBNET_PREFIX.29:5000/live/busybox@$digest"
export COR036_IMG_CLI="$LIVE_SUBNET_PREFIX.29:5000/live/python:alpine"
echo "image $COR036_IMG_DIGEST" >>"$OUT/env.txt"
export PYTHONPATH=$REPO/sdk/python/src
"$PY" "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/env.txt"
uptime >>"$OUT/env.txt"
"$PY" "$HERE/analyze.py" "$OUT" "$MODE" 2>&1 | tee "$OUT/analyze.log"
rc=${PIPESTATUS[0]}
echo "analyze exit $rc" >>"$OUT/env.txt"
docker image rm "$qimg" >/dev/null 2>&1 || true
if [ -z "${KEEP:-}" ]; then "$LIVE" clean >/dev/null 2>&1; fi
exit "$rc"
