#!/usr/bin/env bash
# VROLL-002 on Docker machines of one computer, with the corrected check of (5) (EXPECTED.md).
#
#   run.sh BINARY OUT product|control      OUT: a new directory
#
# product: (1)-(8), (9) with the leader killed and (10) on a cluster of three controllers, (9) with ingress 2 cut off
#          on one with a single controller, and k3s with (a). About 35 minutes.
# control: case (a) on a cluster of three controllers, with a build that has control.patch.
# All but the capture and (5) is the check in ../../../../1.2.6-rollouts/daemon/helpers/VROLL-002/.
# For a try that judges nothing: CASES="a d" STABLE=15 WINDOW=5 DEPLOYS=2 STEPS="cases" PARTS="main".
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
first=$root/docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002
binary=$(realpath "${1:?the nca binary}") out=${2:?a new directory} mode=${3:?product or control}
mkdir -p "$(dirname "$out")"
mkdir "$out"
out=$(realpath "$out")
P=nca-vroll002 K=nca-128r-k3s APP=vroll-app:1
work=$(mktemp -d)
export LIVE_PREFIX=$P LIVE_SUBNET_PREFIX=172.31.232 LIVE_WORK=$work LIVE_CPUS=4 LIVE_MEMORY=6g NCA_BIN=$binary
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=/dev/null
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
MACHINES=(m1 m2 m3)
LIVE_IMAGES=(busybox:stable)

stage() { printf '%s %5ss %s\n' "$mode" "$SECONDS" "$*"; }
remove() { docker ps -aq --filter "name=^/$1" | xargs -r docker rm -f -v >/dev/null 2>&1 || true; }

down() { # part
    local m
    if [ -d "$out/$1" ]; then
        for m in "${MACHINES[@]}"; do
            mx "$m" journalctl -u nca --no-pager -n 3000 </dev/null >"$out/$1/$m-nca.log" 2>&1 || true
            mx "$m" journalctl -u 'nca-ingress*' --no-pager -n 3000 </dev/null >"$out/$1/$m-ingress.log" 2>&1 || true
        done
    fi
    remove "$P-load-"
    clean >/dev/null 2>&1 || true
    rm -rf "$work/out"
}
finish() {
    local code=$?
    down aborted
    remove "$K"
    docker network rm "$K" >/dev/null 2>&1 || true
    docker image rm "$APP" >/dev/null 2>&1 || true
    rm -rf "$work"
    cat /proc/loadavg >>"$out/environment.txt"
    exit "$code"
}
trap finish EXIT

{
    "$binary" --version
    sha256sum "$binary" | cut -d' ' -f1
    git -C "$root" rev-parse HEAD
    uname -r
    nproc
} >"$out/environment.txt"
until awk '$1 < 8 { ok = 1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
cat /proc/loadavg >>"$out/environment.txt"

python=python:3.11-slim-bookworm
docker image inspect "$python" >/dev/null 2>&1 || docker pull -q "$python" >/dev/null
printf 'FROM %s\nCOPY --chmod=644 app.py /app.py\nCMD ["python3","-u","/app.py"]\n' "$python" |
    docker build -q -t "$APP" -f - "$first" >/dev/null

formed() { # voters
    nca_on m1 machines </dev/null | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]
sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i) or sum(bool(m.get("ingress")) for m in i)!=2)' &&
        nca_on m1 cluster status </dev/null |
        python3 -c 'import json,sys; sys.exit(len(json.load(sys.stdin)["voter_ids"])!=int(sys.argv[1]))' "$1"
}

cluster() { # part voters steps...
    local part=$1 voters=$2 m role=controller registry digest
    shift 2
    mkdir -p "$out/$part"
    stage "$part: 3 machines, $voters controllers, m1 and m2 ingress"
    prepare >/dev/null
    registry=$(cut -d/ -f1 "$work/registry-push-ref")
    docker tag "$APP" "$registry/vroll/app:1"
    digest=$(docker push "$registry/vroll/app:1" | grep -oE 'sha256:[0-9a-f]{64}' | head -n 1)
    docker image rm "$registry/vroll/app:1" >/dev/null 2>&1 || true
    export POD_IMAGE=$REGISTRY/vroll/app@$digest
    for m in "${MACHINES[@]}"; do
        docker cp "$binary" "$(ctr "$m"):/usr/local/bin/nca"
        MX_TIMEOUT=300 mx "$m" docker pull -q "$POD_IMAGE" </dev/null >/dev/null
    done
    # What setup prints holds the key.
    (umask 077; MX_TIMEOUT=240 mx m1 nca setup </dev/null >"$work/setup.out" 2>&1) || { echo "setup failed"; return 1; }
    (umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$work/setup.out" | head -n 1 >"$KEY_FILE")
    rm -f "$work/setup.out"
    [ -s "$KEY_FILE" ] || { echo "setup printed no key"; return 1; }
    [ "$voters" != 1 ] || role=worker
    MX_TIMEOUT=240 join_machine m2 m1 "$role" --ingress </dev/null
    MX_TIMEOUT=240 join_machine m3 m1 "$role" </dev/null
    wait_until 180 "three active machines, two ingress, $voters voters" formed "$voters" ||
        { echo "the cluster did not form"; tail -20 "$LOG"; return 1; }
    stage "$part: $*"
    python3 -B "$here/driver.py" "$out/$part" "$@" || stage "the driver ended early"
    gzip -f "$out/$part"/load-*.jsonl "$out/$part"/pods.jsonl "$out/$part"/*.pcap 2>/dev/null || true
}

parts=${PARTS:-main cut k3s}
[ "$mode" = product ] || parts=main
for part in $parts; do
    case $part in
    main)
        if [ "$mode" = product ]; then
            cluster main 3 ${STEPS:-cases ten eight kill} || stage "main failed"
        else
            CASES=a cluster main 3 cases || stage "main failed"
        fi
        down main
        ;;
    cut)
        cluster cut 1 cut || stage "cut failed"
        down cut
        ;;
    k3s)
        mkdir -p "$out/k3s" "$work/out"
        stage "k3s with (a)"
        timeout 900 python3 -B "$first/k3s.py" "$out/k3s" "$work" || stage "k3s was not measured"
        ;;
    esac
done
stage judge
python3 -B "$here/judge.py" "$out" "$mode" | tee "$out/result.txt"
exit "${PIPESTATUS[0]}"
