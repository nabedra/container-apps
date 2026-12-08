#!/usr/bin/env bash
# One isolated SEC-047 subfixture, launched by run_all.sh after candidate freeze.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
LIVE="$ROOT/scripts/live"
: "${NCA_BIN:?Set NCA_BIN to the frozen candidate}"
: "${SEC047_ARTIFACTS:?Set SEC047_ARTIFACTS to a new directory}"
: "${SEC047_SCENARIO:?Set SEC047_SCENARIO to isolated or connected}"
[[ $SEC047_SCENARIO == isolated || $SEC047_SCENARIO == connected ]] || exit 2
[[ -x $NCA_BIN && ! -e $SEC047_ARTIFACTS ]] || exit 2
mkdir -p "$SEC047_ARTIFACTS"
SEC047_ARTIFACTS=$(cd "$SEC047_ARTIFACTS" && pwd)
export LIVE_PREFIX="nca-sec047-${SEC047_SCENARIO}-$(date +%s)-$$"
export LIVE_SUBNET_PREFIX=${SEC047_SUBNET_PREFIX:-172.31.244}
WORK="$SEC047_ARTIFACTS" LOG="$SEC047_ARTIFACTS/setup.log" HERE="$LIVE"
source "$LIVE/lib.sh"
MACHINES=(m1 m2 m3 m4 m5 m6 m7)
LIVE_IMAGES=(python:3.13.5-slim-bookworm "$CADDY_IMAGE")
docker network inspect "$LIVE_NET" >/dev/null 2>&1 && { echo 'fixture network exists' >&2; exit 2; }
for m in "${MACHINES[@]}"; do
    docker inspect "$(ctr "$m")" >/dev/null 2>&1 && { echo 'fixture container exists' >&2; exit 2; }
done
cleanup() {
    local status=$? m
    for m in "${MACHINES[@]}"; do
        printf '%s\n' "machine=$m" >>"$WORK/service-status.log"
        docker exec "$(ctr "$m")" systemctl show nca.service -p ActiveState -p SubState -p Result \
            >>"$WORK/service-status.log" 2>/dev/null || true
        docker exec "$(ctr "$m")" journalctl -u nca.service -n 40 --no-pager -o cat 2>/dev/null |
            grep -F 'invalid: the machine signing key is not P-256' >>"$WORK/service-status.log" || true
    done
    rm -f -- "$WORK/images.tar"
    teardown
    exit "$status"
}
trap cleanup EXIT
{
    printf 'scenario=%s prefix=%s subnet=%s\n' "$SEC047_SCENARIO" "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX"
    sha256sum "$NCA_BIN" "$ROOT/docs/testing/daemon/helpers/security/SEC-047/"{run.sh,exercise.py,stream_rpc.py,rollback_clock.c}
    uname -a
    docker version
} >"$WORK/environment.log"
(cd "$ROOT" && find daemon/src docs/testing/daemon/helpers/security/SEC-047 scripts/live -type f -print0 | sort -z | xargs -0 sha256sum) >"$WORK/source-manifest.sha256"
cc -shared -fPIC -O2 -Wall -Wextra -Werror -o "$WORK/rollback_clock.so" \
    "$ROOT/docs/testing/daemon/helpers/security/SEC-047/rollback_clock.c" -ldl -pthread
sha256sum "$WORK/rollback_clock.so" >>"$WORK/environment.log"
build_machine_image
pull_and_save_images
start_machines
prepare_machines
for m in "${MACHINES[@]}"; do
    mx "$m" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock
done
docker cp "$WORK/rollback_clock.so" "$(ctr m5):/usr/local/lib/sec047-clock.so"
nca_on m1 init --name sec047 --advertise "$(ip_of m1):7400" >/dev/null
for role in join-control-plane join; do
    if [[ $role == join-control-plane ]]; then targets=(m2 m3); else targets=(m4 m5 m6 m7); fi
    token=$(nca_on m1 token create --scope "$role" --ttl 15m --max-uses "${#targets[@]}" | python3 "$LIVE/lj.py" get token secret value join_token)
    for m in "${targets[@]}"; do
        printf '%s' "$token" | nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" >/dev/null
    done
    unset token
done
rm -f -- "$WORK/images.tar"
wait_until 180 'seven machines ready' bash -c 'docker exec "$1-m1" nca --json machines list | python3 "$2/lj.py" machines-ready 7' _ "$LIVE_PREFIX" "$LIVE"
export LIVE_PREFIX LIVE_SUBNET_PREFIX SEC047_ARTIFACTS SEC047_SCENARIO
python3 "$ROOT/docs/testing/daemon/helpers/security/SEC-047/exercise.py" 2>&1 | tee "$WORK/exercise.log"
