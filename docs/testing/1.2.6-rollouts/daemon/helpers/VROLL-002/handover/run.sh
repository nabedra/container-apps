#!/usr/bin/env bash
# VROLL-002 supplementary check: a live trial overlaps a real ingress switch.
# Usage: bash run.sh BINARY EMPTY_OUTPUT_DIR control|product|overlap
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
binary=$(realpath "$1") mode=$3
[[ "$mode" == control || "$mode" == product || "$mode" == overlap ]]
mkdir -p "$2"
out=$(realpath "$2")
[[ -z $(ls -A "$out") ]]

export LIVE_PREFIX=nca-128sol-handover LIVE_SUBNET_PREFIX=172.26.197 LIVE_CPUS=2 LIVE_MEMORY=3g NCA_BIN=$binary
if [[ "$mode" == overlap ]]; then
    export LIVE_PREFIX=nca-128sol-rolloverlap LIVE_SUBNET_PREFIX=172.26.198
fi
# Fail before registering cleanup if this fixture's names are in use.
[[ -z $(docker ps -a --filter "name=^$LIVE_PREFIX-" -q) ]]
[[ -z $(docker volume ls --filter "name=^$LIVE_PREFIX-" -q) ]]
! docker network inspect "$LIVE_PREFIX-net" >/dev/null 2>&1
work=$(mktemp -d)
export LIVE_WORK=$work
export PYTHONDONTWRITEBYTECODE=1
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
MACHINES=(m1 m2 m3)
LIVE_IMAGES=(busybox:stable)
cleanup() {
    local rc=$?
    docker rm -f "$(ctr load)" "$(ctr load-writer)" >/dev/null 2>&1 || true
    mx m1 journalctl -u 'nca-ingress*' --no-pager -o short-iso-precise </dev/null >"$out/ingress.log" 2>&1 || true
    clean >/dev/null 2>&1 || true
    if [[ -n ${tag:-} ]]; then docker image rm "$tag" >/dev/null 2>&1 || true; fi
    rm -rf -- "$LIVE_WORK"
    exit "$rc"
}
trap cleanup EXIT

uptime | tee "$out/laptop-start.txt"
awk '{exit $1 >= 8}' /proc/loadavg
"$binary" --version | tee "$out/version.txt"
sha256sum "$binary" >>"$out/version.txt"
prepare >/dev/null
registry=$(cut -d/ -f1 "$work/registry-push-ref")
tag="$registry/vroll/handover:1"
mkdir -p "$work/image" "$work/out"
install -m 644 "$here/app.py" "$work/image/app.py"
printf 'FROM python:3.11-slim-bookworm\nCOPY app.py /app.py\nCMD ["python3","-u","/app.py"]\n' |
    docker build -q -t "$tag" -f - "$work/image" >/dev/null
push=$(docker push "$tag")
digest=$(grep -oE 'sha256:[0-9a-f]{64}' <<<"$push" | head -n 1)
export POD_IMAGE="$REGISTRY/vroll/handover@$digest"
for m in "${MACHINES[@]}"; do
    docker cp "$binary" "$(ctr "$m"):/usr/local/bin/nca"
    MX_TIMEOUT=120 mx "$m" docker pull -q "$POD_IMAGE" </dev/null >/dev/null
done
printf '%s\n' 'Starting three controllers with m1 the only ingress'
MX_TIMEOUT=180 mx m1 nca setup </dev/null >"$work/setup.out" 2>&1
(umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$work/setup.out" | head -n 1 >"$KEY_FILE")
rm -f -- "$work/setup.out"
[[ -s $KEY_FILE ]]
MX_TIMEOUT=180 join_machine m2 m1 controller </dev/null
MX_TIMEOUT=180 join_machine m3 m1 controller </dev/null
formed() {
    nca_on m1 machines </dev/null | python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]
sys.exit(len(items)!=3 or any(m["state"]!="active" for m in items) or sum(bool(m.get("ingress")) for m in items)!=1)' &&
        nca_on m1 cluster status </dev/null | python3 -c 'import json,sys; sys.exit(len(json.load(sys.stdin)["voter_ids"])!=3)'
}
wait_until 180 'three active controllers, one ingress' formed
mx m1 test -s /run/nca-ingress.serving </dev/null
# A single target keeps the row's aggregate coverage rate throughout both switches.
docker run -d --name "$(ctr load)" --network "$LIVE_NET" --user "$(id -u):$(id -g)" \
    -v "$here/../load.py:/load.py:ro" -v "$work/out:/out" python:3.11-slim-bookworm \
    python3 -u /load.py --targets "$(ip_of m1)" --host web.test --out /out/load.jsonl >/dev/null
if [[ "$mode" == overlap ]]; then
    # Keep candidate samples sparse enough to give a decisive burst of upload failures.
    docker run -d --name "$(ctr load-writer)" --network "$LIVE_NET" --user "$(id -u):$(id -g)" \
        -v "$here/../load.py:/load.py:ro" -v "$work/out:/out" python:3.11-slim-bookworm \
        python3 -u /load.py --targets "$(ip_of m1)" --host writer.test --get 4 --post 1 \
        --out /out/load-writer.jsonl >/dev/null
    PYTHONPATH="$here/..${PYTHONPATH:+:$PYTHONPATH}" python3 -B -m handover.overlap "$out" "$mode" | tee "$out/result.txt"
else
    python3 -B "$here/driver.py" "$out" "$mode" | tee "$out/result.txt"
fi
