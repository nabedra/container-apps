#!/usr/bin/env bash
# VROLL-002: clusters of 3 machines that are containers, the load, the cases, k3s beside them, and the
# verdict of each sentence (EXPECTED.md).
#
#   run.sh BINARY OUT product|control
#
# product: a cluster of three controllers, m1 and m2 ingress (sentences 1-8, 9 with the leader killed, 10);
#          a cluster of one controller, m1 and m2 ingress (9 with ingress 2 cut off); k3s with (a).
# control: case (a) alone on a cluster of three controllers.
# For a smoke run that judges nothing, fewer and shorter: CASES="a d" STABLE=15 WINDOW=20 DEPLOYS=2
# PARTS="main cut k3s", STEPS="cases ten eight kill".
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "$1") out=$2 mode=$3
mkdir -p "$out"
out=$(realpath "$out")
if [ -n "$(ls -A "$out")" ]; then
    printf 'Use an empty output directory: %s\n' "$out" >&2
    exit 1
fi
P=nca-128r
work=$(mktemp -d)
export LIVE_PREFIX=$P LIVE_SUBNET_PREFIX=172.31.229 LIVE_WORK=$work LIVE_CPUS=4 LIVE_MEMORY=6g NCA_BIN=$binary
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=/dev/null
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
MACHINES=(m1 m2 m3)
LIVE_IMAGES=(busybox:stable)

stage() { printf '%s %5ss %s\n' "$mode" "$SECONDS" "$*"; }

down() { # part
    local m
    if [ -d "$out/$1" ]; then
        for m in "${MACHINES[@]}"; do
            mx "$m" journalctl -u nca --no-pager -n 3000 </dev/null >"$out/$1/$m-nca.log" 2>&1 || true
            mx "$m" journalctl -u 'nca-ingress*' --no-pager -n 3000 </dev/null >"$out/$1/$m-ingress.log" 2>&1 || true
        done
    fi
    docker ps -aq --filter "name=^$P-load-" | xargs -r docker rm -f >/dev/null 2>&1 || true
    clean >/dev/null 2>&1 || true
    sudo rm -rf "$work/out"
}
finish() {
    local code=$?
    down aborted
    docker ps -aq --filter "name=^$P-k3s-" | xargs -r docker rm -f -v >/dev/null 2>&1 || true
    docker network rm "$P-k3s" >/dev/null 2>&1 || true
    sudo rm -rf "$work"
    exit "$code"
}
trap finish EXIT

docker pull -q python:3.11-slim-bookworm >/dev/null
printf 'FROM python:3.11-slim-bookworm\nCOPY app.py /app.py\nCMD ["python3","-u","/app.py"]\n' |
    { mkdir -p "$work/image" && cp "$here/app.py" "$work/image/" && chmod 644 "$work/image/app.py" &&
        docker build -q -t vroll-app:1 -f - "$work/image" >/dev/null; }

formed() { # voters
    nca_on m1 machines </dev/null | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]
sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i) or sum(bool(m.get("ingress")) for m in i)!=2)' &&
        nca_on m1 cluster status </dev/null |
        python3 -c 'import json,sys; sys.exit(len(json.load(sys.stdin)["voter_ids"])!=int(sys.argv[1]))' "$1"
}

cluster() { # part voters steps...
    local part=$1 voters=$2 m role registry push digest
    shift 2
    mkdir -p "$out/$part"
    stage "$part: machines and registry"
    prepare >/dev/null
    registry=$(cut -d/ -f1 "$work/registry-push-ref")
    docker tag vroll-app:1 "$registry/vroll/app:1"
    push=$(docker push "$registry/vroll/app:1")
    digest=$(printf '%s' "$push" | grep -oE 'sha256:[0-9a-f]{64}' | head -n 1)
    export POD_IMAGE=$REGISTRY/vroll/app@$digest
    for m in "${MACHINES[@]}"; do
        docker cp "$binary" "$(ctr "$m"):/usr/local/bin/nca"
        MX_TIMEOUT=300 mx "$m" docker pull -q "$POD_IMAGE" </dev/null >/dev/null
    done
    docker image rm "$registry/vroll/app:1" >/dev/null 2>&1 || true
    "$binary" --version | tee "$out/$part/version.txt"
    sha256sum "$binary" >>"$out/$part/version.txt"

    stage "$part: nca setup on m1 and two joins ($voters controllers, m1 and m2 ingress)"
    MX_TIMEOUT=240 mx m1 nca setup </dev/null >"$work/setup.out" 2>&1 ||
        { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<key>/g' "$work/setup.out"; return 1; }
    (umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$work/setup.out" | head -1 >"$KEY_FILE")
    rm -f "$work/setup.out"
    [ -s "$KEY_FILE" ] || { echo "setup printed no key"; return 1; }
    role=controller
    [ "$voters" != 1 ] || role=worker
    MX_TIMEOUT=240 join_machine m2 m1 "$role" --ingress </dev/null
    MX_TIMEOUT=240 join_machine m3 m1 "$role" </dev/null
    wait_until 180 "three active machines, two ingress, $voters voters" formed "$voters" ||
        { echo "the cluster did not form"; tail -20 "$LOG"; return 1; }

    stage "$part: $*"
    python3 -B "$here/driver.py" "$out/$part" "$@" || stage "the driver ended early"
    gzip -f "$out/$part"/load-*.jsonl "$out/$part"/pods.jsonl 2>/dev/null || true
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
        mkdir -p "$out/k3s"
        stage "k3s with (a)"
        timeout 900 python3 -B "$here/k3s.py" "$out/k3s" "$work" || stage "k3s was not measured"
        docker ps -aq --filter "name=^$P-k3s-" | xargs -r docker rm -f -v >/dev/null 2>&1 || true
        docker network rm "$P-k3s" >/dev/null 2>&1 || true
        ;;
    esac
done
stage "judge"
python3 -I -B "$here/judge.py" "$out" "$mode" | tee "$out/result.txt"
exit "${PIPESTATUS[0]}"
