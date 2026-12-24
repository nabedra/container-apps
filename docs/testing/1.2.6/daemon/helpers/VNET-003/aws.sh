#!/usr/bin/env bash
# minutes: 40
# timed: yes
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
old=$root/docs/testing/1.2.0/daemon/helpers/networking
enroll=$here/../shared/older-a/over/COR-079/enroll.sh
out=${RECORD_OUT:?set by scripts/aws/check}
export LIVE_PREFIX=nca-vnet003 LIVE_SUBNET_PREFIX=172.31.238 LIVE_WORK
LIVE_WORK=$(mktemp -d)
export LIVE_CPUS=2 LIVE_MEMORY=3g LIVE_BASE_IMAGE=$LIVE_PREFIX-machine:1
export PYTHONPATH=$root/sdk/python/src PYTHONDONTWRITEBYTECODE=1
# shellcheck source=/dev/null
source "$old/../shared/live.sh"
MACHINES=(m1 m2 m3)
LIVE_IMAGES=(busybox:stable)
mkdir -p "$out"
: >"$out/stages.jsonl"

finish() {
    local rc=$?
    rm -f "$KEY_FILE"
    clean >/dev/null 2>&1 || true
    docker image rm "$LIVE_BASE_IMAGE" >/dev/null 2>&1 || true
    rm -rf -- "$LIVE_WORK"
    exit "$rc"
}
trap finish EXIT

setup() (
    # No setup stdout or journal is taken as evidence; enrollment handles an admin key.
    set -e
    : >"$LOG"
    printf 'CHECK fixture at %s\n' "$(date -u +%FT%TZ)"
    if ! docker image inspect "$LIVE_BASE_IMAGE" >/dev/null 2>&1; then
        build_machine_image
    fi
    for image in busybox:stable registry:2.8.3 python:3.11-slim-bookworm; do
        if ! docker image inspect "$image" >/dev/null 2>&1; then
            timeout 180 docker pull -q "$image" >/dev/null
        fi
    done
    prepare >/dev/null
    timeout 300 bash "$enroll" >"$LIVE_WORK/enroll.log" 2>&1
    nca_on m1 machines | python3 -c '
import json, sys
machines = json.load(sys.stdin)["items"]
actual = {int(m["id"]): (m["state"], m["ingress"]) for m in machines}
assert actual == {1: ("active", True), 2: ("active", True), 3: ("active", False)}, actual
print("CHECK topology", actual)'
    timeout 180 bash "$old/prepare-image.sh" >/dev/null
    ref=$REGISTRY/live/python:3.11
    for host in "${MACHINES[@]}"; do
        MX_TIMEOUT=120 mx "$host" docker pull "$ref" >/dev/null
        MX_TIMEOUT=15 mx "$host" docker image inspect "$ref" --format '{{index .RepoDigests 0}}'
    done
    git -C "$root" rev-parse HEAD >"$out/commit.txt"
    cp "$LIVE_WORK/candidate.sha256" "$out/binary.sha256"
)
# Leave stages available for verdicts even when an early prerequisite did not hold.
# Use a subshell with errexit, preserving the status independently of result summarization.
set +e
setup
rc=$?
if [ "$rc" -eq 0 ]; then
    timeout 1350 python3 "$here/run.py" "$out" >"$out/stages.jsonl"
    rc=$?
else
    echo "CHECK fixture setup ended with status $rc"
fi
set -e
python3 "$here/run.py" "$out" "$rc"
