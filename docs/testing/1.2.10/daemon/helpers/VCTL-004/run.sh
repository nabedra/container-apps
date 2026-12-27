#!/usr/bin/env bash
# VCTL-004 on a dedicated Linux clone. The only external input is the local nca build.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-vctl004 LIVE_SUBNET_PREFIX=172.31.194 LIVE_MACHINES=4
export NCA_BIN=$(realpath "${1:?candidate binary}")
out=$(mkdir -p "${2:?evidence directory}" && realpath "$2")
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
docker image inspect "$LIVE_IMAGE" "${LIVE_IMAGES[@]}" registry:2.8.3 >/dev/null
test -x "$NCA_BIN"
exec 9>/tmp/nca1210-timed.lock
flock 9
while ! awk '$1 < 8 {exit 0} $1 >= 8 {exit 1}' /proc/loadavg; do sleep 10; done
if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then exit 2; fi
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
cleanup() {
    docker rm -fv "$(ctr registry)" >/dev/null 2>&1 || true
    if [[ -n ${tag:-} ]]; then docker image rm "$tag" >/dev/null 2>&1 || true; fi
    teardown
    rm -rf "$WORK"
}
trap cleanup EXIT
{
    git -C "$ROOT" rev-parse HEAD
    sha256sum "$NCA_BIN" | cut -d' ' -f1
    docker version --format '{{.Server.Version}}'
    printf '%s CPUs, %s memory per guest\n' "$LIVE_CPUS" "$LIVE_MEMORY"
    head -1 /proc/loadavg
} >"$out/environment.txt"
pull_and_save_images
start_machines
prepare_machines

# Resolve the local BusyBox image by content digest as in VRLT-011.
registry=$LIVE_SUBNET_PREFIX.29:5000
docker run -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.29" \
    -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
port=$(docker port "$(ctr registry)" 5000/tcp)
tag="$port/vctl004/busybox:stable"
docker tag busybox:stable "$tag"
wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
docker push "$tag" >"$WORK/push"
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="$registry/vctl004/busybox@$digest"
echo "$image" >>"$out/environment.txt"
for m in "${MACHINES[@]}"; do
    mx "$m" cat /etc/docker/daemon.json | python3 -c \
        'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' \
        "$registry" | mx "$m" sh -ec 'cat >/etc/docker/daemon.json'
    mx "$m" systemctl restart docker
    wait_until 90 "inner Docker on $m" inner_docker_up "$m"
    mx "$m" docker pull "$image" >>"$LOG" 2>&1
    printf '{"metadata_url":"http://%s:8081"}\n' "$GATEWAY" |
        mx "$m" sh -ec 'umask 077; mkdir -p /etc/nca; cat >/etc/nca/config.json'
done
while ! awk '$1 < 8 {exit 0} $1 >= 8 {exit 1}' /proc/loadavg; do sleep 10; done
head -1 /proc/loadavg >>"$out/environment.txt"
PYTHONPATH="$ROOT/sdk/python/src" python3 -uB "$here/check.py" "$image" | tee "$out/observations.jsonl"
