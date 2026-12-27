#!/usr/bin/env bash
# In an isolated Linux clone: bash run.sh /absolute/path/to/nca output-dir
set -eEuo pipefail
trap 'echo "Fixture failed at line $LINENO" >&2' ERR
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-vsc002-$$ LIVE_SUBNET_PREFIX=172.31.211 LIVE_MACHINES=3
export NCA_BIN=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(python:3.13-alpine)

cleanup() {
    docker rm -fv "$(ctr registry)" >/dev/null 2>&1 || true
    if [[ -n ${push_ref:-} ]]; then docker image rm "$push_ref" >/dev/null 2>&1 || true; fi
    teardown
    rm -rf "$WORK"
}
trap cleanup EXIT
docker image inspect "$LIVE_IMAGE" registry:2.8.3 "${LIVE_IMAGES[@]}" >/dev/null
{
    git -C "$ROOT" rev-parse HEAD
    sha256sum "$NCA_BIN" | cut -d' ' -f1
    uname -r
    docker version --format '{{.Server.Version}}'
    python3 --version
    echo "$LIVE_MACHINES x $LIVE_CPUS CPU $LIVE_MEMORY RAM"
} >"$out/environment.txt"
pull_and_save_images
start_machines
prepare_machines

# Deliver the exact cached image by digest on the isolated bridge.
registry=$LIVE_SUBNET_PREFIX.29:5000
docker run --pull=never -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.29" \
    -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
port=$(docker port "$(ctr registry)" 5000/tcp)
push_ref=$port/vsc002/python:local
docker tag "${LIVE_IMAGES[0]}" "$push_ref"
wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
docker push "$push_ref" >"$WORK/push"
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="$registry/vsc002/python@$digest"
echo "$image" >>"$out/environment.txt"
for m in "${MACHINES[@]}"; do
    mx "$m" cat /etc/docker/daemon.json </dev/null |
        python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$registry" >"$WORK/config"
    mx "$m" sh -c 'cat >/etc/docker/daemon.json' <"$WORK/config"
    mx "$m" systemctl restart docker
    wait_until 90 "inner Docker on $m" inner_docker_up "$m"
    mx "$m" docker pull "$image" >>"$LOG" 2>&1
    echo "$m cached $(mx "$m" docker image inspect --format '{{.Id}}' "$image")" >>"$out/environment.txt"
done
exec 9>/tmp/nca1211-timed.lock
flock 9
until awk '$1 < 8 { ok=1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
awk '{print $1, $2, $3}' /proc/loadavg >>"$out/environment.txt"
PYTHONPATH="$ROOT/sdk/python/src" python3 -u "$here/check.py" "$image" | tee "$out/events.jsonl"
