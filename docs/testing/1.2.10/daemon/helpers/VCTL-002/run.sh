#!/usr/bin/env bash
# Run in a private Linux clone. All three images must already be local.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-vctl002-$$ LIVE_SUBNET_PREFIX=172.31.182
export NCA_BIN=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
MACHINES+=(m5)
export CHECK_PART=${3:-all}
if [[ $CHECK_PART == responders ]]; then MACHINES=(m1 m5); fi
cleanup() {
  docker rm -fv "$(ctr registry)" >/dev/null 2>&1 || true
  if [[ -n ${push_ref:-} ]]; then docker image rm "$push_ref" >/dev/null 2>&1 || true; fi
  teardown
  rm -rf "$WORK"
}
trap cleanup EXIT
docker image inspect "$LIVE_IMAGE" registry:2.8.3 busybox:stable >/dev/null
git -C "$ROOT" rev-parse HEAD >"$out/environment.txt"
sha256sum "$NCA_BIN" | cut -d' ' -f1 >>"$out/environment.txt"
uname -r >>"$out/environment.txt"
docker version --format '{{.Server.Version}}' >>"$out/environment.txt"
pull_and_save_images
start_machines
prepare_machines
registry=$LIVE_SUBNET_PREFIX.29:5000
docker run --pull=never -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.29" \
  -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
port=$(docker port "$(ctr registry)" 5000/tcp)
push_ref=$port/vctl002/busybox:stable
docker tag busybox:stable "$push_ref"
wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
docker push "$push_ref" >"$WORK/push"
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="$registry/vctl002/busybox@$digest"
echo "$image" >>"$out/environment.txt"
for m in "${MACHINES[@]}"; do
  mx "$m" cat /etc/docker/daemon.json </dev/null |
    python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$registry" >"$WORK/config"
  mx "$m" sh -c 'cat >/etc/docker/daemon.json' <"$WORK/config"
  mx "$m" systemctl restart docker
  wait_until 90 "inner Docker on $m" inner_docker_up "$m"
  mx "$m" docker pull "$image" >>"$LOG" 2>&1
done
# Ephemeral trust root for just this private bridge. No external callbacks.
cd "$WORK"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -subj '/CN=fixture-ca' -days 1 -keyout ca.key -out ca.crt 2>>"$LOG"
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -subj '/CN=fixture' -keyout server.key -out server.csr 2>>"$LOG"
printf "subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\n" "$GATEWAY" >extension
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -days 1 -extfile extension 2>>"$LOG"
for m in "${MACHINES[@]}"; do
  mx "$m" sh -c 'cat >> /etc/ssl/certs/ca-certificates.crt' <ca.crt
done
PYTHONPATH="$ROOT/sdk/python/src" python3 -u "$here/check.py" "$image" | tee "$out/events.jsonl"
