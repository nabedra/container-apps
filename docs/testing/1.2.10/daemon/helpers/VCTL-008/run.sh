#!/usr/bin/env bash
# Run from a Linux clone with Docker, OpenSSL >= 3.5 and local images.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-vctl008-$$ LIVE_SUBNET_PREFIX=172.31.188 LIVE_MACHINES=3
export NCA_BIN=$(realpath "$1") PYTHONPATH=$ROOT/sdk/python/src
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
ip_of() { printf '%s.%d' "$LIVE_SUBNET_PREFIX" "$((10+${1#m}))"; }
cleanup() {
  docker rm -fv "$(ctr registry)" >/dev/null 2>&1 || true
  if [[ -n ${push_ref:-} ]]; then docker image rm "$push_ref" >/dev/null 2>&1 || true; fi
  teardown
  rm -rf "$WORK"
}
trap cleanup EXIT
docker image inspect "$LIVE_IMAGE" registry:2.8.3 busybox:stable >/dev/null
{
  git -C "$ROOT" rev-parse HEAD
  sha256sum "$NCA_BIN" | cut -d' ' -f1
  uname -r
  docker version --format '{{.Server.Version}}'
  python3 -c 'import ssl; print(ssl.OPENSSL_VERSION); assert ssl.OPENSSL_VERSION_INFO >= (3,5)'
} >"$out/environment.txt"
pull_and_save_images
if [[ ${3:-all} != placement ]]; then
  start_machines
  prepare_machines
  registry=$LIVE_SUBNET_PREFIX.29:5000
  docker run --pull=never -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.29" \
    -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
  port=$(docker port "$(ctr registry)" 5000/tcp)
  push_ref=$port/vctl008/busybox:stable
  docker tag busybox:stable "$push_ref"
  wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
  docker push "$push_ref" >"$WORK/push"
  digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push" | tail -1)
  [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
  image="$registry/vctl008/busybox@$digest"
  echo "$image" >>"$out/environment.txt"
  for m in "${MACHINES[@]}"; do
    mx "$m" cat /etc/docker/daemon.json </dev/null |
      python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$registry" >"$WORK/config"
    mx "$m" sh -c 'cat >/etc/docker/daemon.json' <"$WORK/config"
    mx "$m" systemctl restart docker
    wait_until 90 "inner Docker on $m" inner_docker_up "$m"
    mx "$m" docker pull "$image" >>"$LOG" 2>&1
  done
  exec 9>/tmp/nca1210-timed.lock
  flock 9
  until awk '$1 < 8 { ok=1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
  cat /proc/loadavg >>"$out/environment.txt"
  python3 -u "$here/scale.py" "$image" | tee "$out/scale.jsonl"
  flock -u 9
  docker rm -fv "$(ctr registry)" >/dev/null
  teardown
fi
if [[ ${3:-all} != scale ]]; then
  MACHINES+=(m4 m5 m6 m7 m8)
  start_machines
  prepare_machines
  python3 -u "$here/placement.py" | tee "$out/placement.jsonl"
fi
