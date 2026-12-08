#!/usr/bin/env bash
# One SEC-044 attempt. Requires an already-built NCA_BIN; runs an isolated Docker fixture.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
LIVE="$ROOT/scripts/live"
: "${NCA_BIN:?Set NCA_BIN to the candidate Linux executable}"
: "${SEC044_ARTIFACTS:?Set SEC044_ARTIFACTS to a new evidence directory}"
[[ -x $NCA_BIN && ! -e $SEC044_ARTIFACTS ]] || { echo 'candidate missing or evidence path exists' >&2; exit 2; }
mkdir -p "$SEC044_ARTIFACTS"
SEC044_ARTIFACTS=$(cd "$SEC044_ARTIFACTS" && pwd)
export LIVE_PREFIX="nca-sec044-$$" LIVE_SUBNET_PREFIX=${SEC044_SUBNET_PREFIX:-172.31.246}
WORK="$SEC044_ARTIFACTS" LOG="$SEC044_ARTIFACTS/setup.log" HERE="$LIVE"
source "$LIVE/lib.sh"
LIVE_IMAGES=(python:3.13.5-slim-bookworm "$CADDY_IMAGE")
docker network inspect "$LIVE_NET" >/dev/null 2>&1 && { echo 'fixture network already exists' >&2; exit 2; }
for m in "${MACHINES[@]}"; do
    docker inspect "$(ctr "$m")" >/dev/null 2>&1 && { echo 'fixture name already exists' >&2; exit 2; }
done
trap 'rm -f -- "$WORK/images.tar"; teardown' EXIT
printf 'SEC-044 fixture prefix=%s subnet=%s candidate_sha256=' "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX" | tee "$WORK/environment.log"
sha256sum "$NCA_BIN" | tee -a "$WORK/environment.log"
uname -a >>"$WORK/environment.log"
docker version >>"$WORK/environment.log"
build_machine_image
pull_and_save_images
start_machines
prepare_machines
for m in "${MACHINES[@]}"; do
    mx "$m" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock
done
nca_on m1 init --name sec044 --advertise "$(ip_of m1):7400" >/dev/null
join=$(nca_on m1 token create --scope join-control-plane --ttl 15m --max-uses 2 | python3 "$LIVE/lj.py" get token secret value join_token)
for m in m2 m3; do
    printf '%s' "$join" | nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" >>"$LOG"
done
unset join
rm -f -- "$WORK/images.tar"
wait_until 180 'three machines ready' bash -c 'docker exec "$1-m1" nca --json machines list | python3 "$2/lj.py" machines-ready 3' _ "$LIVE_PREFIX" "$LIVE"
python3 "$(dirname "${BASH_SOURCE[0]}")/exercise.py" "$SEC044_ARTIFACTS" "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX" 2>&1 | tee "$SEC044_ARTIFACTS/exercise.log"
