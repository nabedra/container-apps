#!/usr/bin/env bash
# Run in a private Linux clone. All images must already be local.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=nca-vctl005-$$ LIVE_SUBNET_PREFIX=172.31.185
daily=$(realpath "$1")
candidate=$(realpath "$2")
out=$(mkdir -p "$3" && realpath "$3")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
MACHINES+=(m5 m6 m7 m8 m9 m10)
ip_of() { printf '%s.%d' "$LIVE_SUBNET_PREFIX" "$((10+${1#m}))"; }
export FIX_PREFIX=$LIVE_PREFIX FIX_SUBNET=$LIVE_SUBNET_PREFIX FIX_WORK=$WORK
src=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final/source.sh
export NCA_BIN="$WORK/nca" PYTHONDONTWRITEBYTECODE=1
cleanup() {
  bash "$src" remove >/dev/null 2>&1 || true
  docker rm -fv "$(ctr registry)" >/dev/null 2>&1 || true
  if [[ -n ${push_ref:-} ]]; then docker image rm "$push_ref" >/dev/null 2>&1 || true; fi
  teardown
  rm -rf "$WORK"
}
trap cleanup EXIT
docker image inspect "$LIVE_IMAGE" registry:2.8.3 busybox:stable "$CLIENT_IMAGE" >/dev/null
# Only the old binary needs to trust the temporary release key.
openssl genpkey -algorithm ed25519 -out "$WORK/local.key"
openssl pkey -in "$WORK/local.key" -pubout -out "$WORK/local.pem"
python3 - "$ROOT/daemon/release-keys/release-2026-12.pub.pem" "$WORK/local.pem" "$daily" "$NCA_BIN" <<'PY'
from pathlib import Path
import sys
old, public, src, dest = map(Path, sys.argv[1:])
pem = old.read_bytes()
data = src.read_bytes()
assert data.count(pem) == 1 and len(pem) == len(public.read_bytes())
dest.write_bytes(data.replace(pem, public.read_bytes()))
dest.chmod(0o755)
PY
mkdir "$WORK/release"
cp "$candidate" "$WORK/release/nca-linux-amd64"
python3 -I "$ROOT/scripts/release/sign_release.py" "$WORK/release" --version 1.2.10 \
    --updates-from 1.2.9 --key "$WORK/local.key" --trusted "$WORK/local.pem" >"$out/release.json"
git -C "$ROOT" rev-parse HEAD >"$out/environment.txt"
sha256sum "$daily" "$NCA_BIN" "$candidate" | cut -d' ' -f1 >>"$out/environment.txt"
uname -r >>"$out/environment.txt"
docker version --format '{{.Server.Version}}' >>"$out/environment.txt"
pull_and_save_images
start_machines
prepare_machines
registry=$LIVE_SUBNET_PREFIX.29:5000
docker run --pull=never -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.29" \
  -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG"
port=$(docker port "$(ctr registry)" 5000/tcp)
push_ref=$port/vctl005/busybox:stable
docker tag busybox:stable "$push_ref"
wait_until 30 registry curl -fsS --noproxy '*' "http://$port/v2/"
docker push "$push_ref" >"$WORK/push"
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$WORK/push" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="$registry/vctl005/busybox@$digest"
echo "$image" >>"$out/environment.txt"
bash "$src" start
bash "$src" publish "$WORK/release"
# Simulate one zone through the metadata endpoint. No cloud requests.
mkdir -p "$WORK/signals/hetzner/v1/metadata"
echo 101 >"$WORK/signals/hetzner/v1/metadata/instance-id"
echo local-a >"$WORK/signals/hetzner/v1/metadata/availability-zone"
start_client
docker exec -d "$(ctr client)" python -m http.server 8080 --directory /signals
wait_until 15 metadata curl -fsS --noproxy '*' "http://$CLIENT_IP:8080/hetzner/v1/metadata/availability-zone"
for m in "${MACHINES[@]}"; do
  case $m in
    m1|m2|m3|m4) bash "$src" trust "$(ctr "$m")" ;;
    *) docker cp "$candidate" "$(ctr "$m"):/usr/local/bin/nca" ;;
  esac
  if [[ $m == m6 ]]; then
    printf '{"metadata_url":"http://%s:8080"}\n' "$CLIENT_IP" |
      mx "$m" sh -ec 'umask 077; mkdir -p /etc/nca; cat >/etc/nca/config.json'
  else
    printf '{"metadata_url":"http://127.0.0.1:1"}\n' |
      mx "$m" sh -ec 'umask 077; mkdir -p /etc/nca; cat >/etc/nca/config.json'
  fi
  # The first scheduled check must not contact a public release host.
  mx "$m" sh -ec 'printf "127.0.0.1 github.com api.github.com\n" >>/etc/hosts'
  mx "$m" cat /etc/docker/daemon.json </dev/null |
    python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$registry" >"$WORK/config"
  mx "$m" sh -c 'cat >/etc/docker/daemon.json' <"$WORK/config"
  mx "$m" systemctl restart docker
  wait_until 90 "inner Docker on $m" inner_docker_up "$m"
  mx "$m" docker pull "$image" >>"$LOG" 2>&1
done
docker cp "$NCA_BIN" "$(ctr m1):/usr/local/bin/nca-old"
exec 9>/tmp/nca1210-timed.lock
flock 9
until awk '$1 < 8 { ok=1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
cat /proc/loadavg >>"$out/environment.txt"
PYTHONPATH="$ROOT/sdk/python/src" python3 -u "$here/check.py" "$image" "$(sha256sum "$candidate" | cut -d' ' -f1)" | tee "$out/events.jsonl"
