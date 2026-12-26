#!/usr/bin/env bash
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=${LIVE_PREFIX:-nca-vrlt007} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.207}
export LIVE_MACHINES=4 NCA_BIN=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
cleanup() {
  docker rm -f "$(ctr registry)" >/dev/null 2>&1 || true
  teardown
  rm -rf "$WORK"
}
trap cleanup EXIT
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$out/binary.sha256"
pull_and_save_images
start_machines
prepare_machines
registry=$LIVE_SUBNET_PREFIX.29:5000
docker run -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.29" -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
port=$(docker port "$(ctr registry)" 5000/tcp)
docker tag busybox:stable "$port/live/busybox:stable"
wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
docker push "$port/live/busybox:stable" >"$WORK/push.txt"
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push.txt" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="$registry/live/busybox@$digest"
for m in "${MACHINES[@]}"; do
  mx "$m" cat /etc/docker/daemon.json </dev/null >"$WORK/docker-$m.json"
  python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$registry" <"$WORK/docker-$m.json" >"$WORK/docker-$m.new.json"
  mx "$m" sh -c 'cat >/etc/docker/daemon.json' <"$WORK/docker-$m.new.json"
  mx "$m" systemctl restart docker
  wait_until 90 "inner Docker on $m" inner_docker_up "$m"
  mx "$m" docker pull "$image" >>"$LOG" 2>&1
done
PYTHONPATH="$ROOT/sdk/python/src" python3 -u "$here/check.py" "$out" "$WORK" "$ROOT" "$image"
