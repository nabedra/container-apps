#!/usr/bin/env bash
# Run in a private Linux clone. All three images must already be local.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-vctl006-$$ LIVE_SUBNET_PREFIX=172.31.186
export NCA_BIN=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
MACHINES+=(m5 m6)
mkdir -p "$WORK/disks/vol-fixture"
touch "$WORK/disks/journal"
export LIVE_RUN_EXTRA="-v $WORK/disks:/fixture-disks"
export DISKS="$WORK/disks"
export FIXTURE="$ROOT/docs/testing/1.2.9/daemon/helpers/VRLT-003/fixture.py"
export ENDPOINT="http://$GATEWAY:8081"
cleanup() {
  if [[ -n ${provider:-} ]]; then kill "$provider" 2>/dev/null || true; fi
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
push_ref=$port/vctl006/busybox:stable
docker tag busybox:stable "$push_ref"
wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
docker push "$push_ref" >"$WORK/push"
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="$registry/vctl006/busybox@$digest"
echo "$image" >>"$out/environment.txt"
test "$digest" = sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f
python3 -B - "$GATEWAY" <<'PY' &
import os, runpy, sys
fixture = runpy.run_path(os.environ["FIXTURE"])
fixture['ZONES'].update(dict(zip(map(str, range(11, 17)), "CABABB")))
fixture["ThreadingHTTPServer"]((sys.argv[1], 8081), fixture["Fixture"]).serve_forever()
PY
provider=$!
wait_until 15 metadata curl -fsS --noproxy '*' "$ENDPOINT/"
for m in "${MACHINES[@]}"; do
  mx "$m" cat /etc/docker/daemon.json </dev/null |
    python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$registry" >"$WORK/config"
  mx "$m" sh -c 'cat >/etc/docker/daemon.json' <"$WORK/config"
  mx "$m" systemctl restart docker
  wait_until 90 "inner Docker on $m" inner_docker_up "$m"
  mx "$m" docker pull "$image" >>"$LOG" 2>&1
  mx "$m" sh -ec 'umask 077; mkdir -p /etc/nca; cat >/etc/nca/config.json' <<EOF
{"metadata_url":"$ENDPOINT","fake_block_devices":"/fixture-disks"}
EOF
  mx "$m" sh -ec 'mkdir -p /etc/systemd/system/nca.service.d; cat >/etc/systemd/system/nca.service.d/fixture.conf' <<EOF
[Service]
Environment=NCA_TEST_METADATA_URL=$ENDPOINT
Environment=NCA_TEST_EC2_ENDPOINT=$ENDPOINT
EOF
done
exec 9>/tmp/nca1210-timed.lock
flock 9
until awk '$1 < 8 { ok=1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
cat /proc/loadavg >>"$out/environment.txt"
PYTHONPATH="$ROOT/sdk/python/src" python3 -uB "$here/check.py" "$image" | tee "$out/events.jsonl"
