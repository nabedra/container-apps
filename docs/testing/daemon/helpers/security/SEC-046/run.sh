#!/usr/bin/env bash
# Disposable fixture setup only. Requires a frozen candidate and an exercise script.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
LIVE="$ROOT/scripts/live"
: "${NCA_BIN:?Set NCA_BIN to the frozen Linux candidate}"
: "${SEC046_ARTIFACTS:?Set SEC046_ARTIFACTS to a new directory}"
: "${SEC046_EXERCISE:?Set SEC046_EXERCISE to the complete live exercise}"
[[ -x $NCA_BIN && -f $SEC046_EXERCISE && ! -e $SEC046_ARTIFACTS ]] || exit 2
mkdir -p "$SEC046_ARTIFACTS"
SEC046_ARTIFACTS=$(cd "$SEC046_ARTIFACTS" && pwd)
export LIVE_PREFIX="nca-sec046-$(date +%s)-$$" LIVE_SUBNET_PREFIX=${SEC046_SUBNET_PREFIX:-172.31.245}
WORK="$SEC046_ARTIFACTS" LOG="$SEC046_ARTIFACTS/setup.log" HERE="$LIVE"
source "$LIVE/lib.sh"
MACHINES=(m1 m2 m3 m4 m5)
LIVE_IMAGES=(python:3.13.5-slim-bookworm "$CADDY_IMAGE")
docker network inspect "$LIVE_NET" >/dev/null 2>&1 && { echo 'network already exists' >&2; exit 2; }
for m in "${MACHINES[@]}"; do
    docker inspect "$(ctr "$m")" >/dev/null 2>&1 && { echo 'machine already exists' >&2; exit 2; }
done
REGISTRY_WORK=$(mktemp -d /home/dev/nca-sec046-registry-XXXXXXXX)
export REGISTRY_WORK
REGISTRY_TAGS=()
cleanup() {
    rm -f -- "$WORK/images.tar"
    docker rm -f "$LIVE_PREFIX-reg4" "$LIVE_PREFIX-reg5" >/dev/null 2>&1 || true
    for tag in "${REGISTRY_TAGS[@]}"; do docker image rm "$tag" >/dev/null 2>&1 || true; done
    teardown
    rm -rf -- "$REGISTRY_WORK"
}
trap cleanup EXIT
{
  printf 'prefix=%s subnet=%s\n' "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX"
  sha256sum "$NCA_BIN" "$SEC046_EXERCISE" "$ROOT/docs/testing/daemon/helpers/security/SEC-046/run.sh" "$ROOT/docs/testing/daemon/helpers/security/SEC-046/peer_probe.py"
  git -C "$ROOT" rev-parse HEAD 2>/dev/null || true
  git -C "$ROOT" status --short 2>/dev/null || true
  uname -a
  docker version
} >"$WORK/manifest.log"
(cd "$ROOT" && find daemon -type f ! -path '*/target/*' -print0 | sort -z | xargs -0 sha256sum) >"$WORK/source-manifest.sha256"
sha256sum "$WORK/source-manifest.sha256" >>"$WORK/manifest.log"
build_machine_image
pull_and_save_images
start_machines
prepare_machines
if ! docker image inspect registry:2.8.3 >/dev/null 2>&1; then
    timeout 600 docker pull registry:2.8.3 >>"$LOG" 2>&1
fi
mkdir -p "$REGISTRY_WORK/docker-config"
export DOCKER_CONFIG="$REGISTRY_WORK/docker-config"
for i in 4 5; do
    auth="$REGISTRY_WORK/auth$i"
    mkdir -p "$auth"
    password="SEC046-reg${i}-v1-synthetic"
    hash=$(printf '%s\n' "$password" | docker run --rm -i "$CADDY_IMAGE" caddy hash-password --bcrypt-cost 4)
    printf 'fixture%s:%s\n' "$i" "$hash" >"$auth/htpasswd"
    chmod 644 "$auth/htpasswd"
    docker run -d --name "$LIVE_PREFIX-reg$i" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.$((25+i))" \
        -p 127.0.0.1::5000 -v "$auth:/auth:ro" \
        -e REGISTRY_AUTH=htpasswd -e REGISTRY_AUTH_HTPASSWD_REALM=fixture \
        -e REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd registry:2.8.3 >>"$LOG"
    bind=$(docker port "$LIVE_PREFIX-reg$i" 5000/tcp)
    wait_until 30 "registry $i listening" curl -sS "http://$bind/v2/"
    printf '%s' "$password" | docker login "$bind" -u "fixture$i" --password-stdin >>"$LOG" 2>&1
    tag="$bind/sec046:fixture"
    REGISTRY_TAGS+=("$tag")
    docker tag python:3.13.5-slim-bookworm "$tag"
    pushed=$(docker push "$tag")
    digest=$(awk '/digest: sha256:/ {print $3}' <<<"$pushed")
    [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]] || { echo 'fixture registry digest missing' >&2; exit 2; }
    printf -v "SEC046_REG$i" '%s' "$LIVE_SUBNET_PREFIX.$((25+i)):5000/sec046@$digest"
    export "SEC046_REG$i"
    unset password hash pushed
done
for m in "${MACHINES[@]}"; do
    config=$(mx "$m" cat /etc/docker/daemon.json)
    config=$(python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=sys.argv[1:]; print(json.dumps(c))' \
        "$LIVE_SUBNET_PREFIX.29:5000" "$LIVE_SUBNET_PREFIX.30:5000" <<<"$config")
    printf '%s\n' "$config" | mx "$m" sh -ec 'cat >/etc/docker/daemon.json.new; mv /etc/docker/daemon.json.new /etc/docker/daemon.json'
    mx "$m" systemctl restart docker
    wait_until 90 "inner Docker restarted on $m" inner_docker_up "$m"
done
for m in "${MACHINES[@]}"; do
    mx "$m" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock
    # Docker archive-copy does not reliably populate the container's /tmp tmpfs.
    mx "$m" sh -c 'cat > /tmp/sec046-probe.py' <"$ROOT/docs/testing/daemon/helpers/security/SEC-046/peer_probe.py"
done
nca_on m1 init --name sec046 --advertise "$(ip_of m1):7400" >/dev/null
for role in join-control-plane join; do
    token=$(nca_on m1 token create --scope "$role" --ttl 15m --max-uses 2 | python3 "$LIVE/lj.py" get token secret value join_token)
    if [[ $role == join-control-plane ]]; then targets=(m2 m3); else targets=(m4 m5); fi
    for m in "${targets[@]}"; do
        printf '%s' "$token" | nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" >/dev/null
    done
    unset token
done
rm -f -- "$WORK/images.tar"
wait_until 180 'five machines ready' bash -c 'docker exec "$1-m1" nca --json machines list | python3 "$2/lj.py" machines-ready 5' _ "$LIVE_PREFIX" "$LIVE"
export LIVE_PREFIX LIVE_SUBNET_PREFIX SEC046_ARTIFACTS
python3 "$SEC046_EXERCISE" 2>&1 | tee "$WORK/exercise.log"
