#!/usr/bin/env bash
# One disposable SEC-048 campaign. No product modifications.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
LIVE="$ROOT/scripts/live"
: "${NCA_BIN:?Set NCA_BIN to the frozen candidate}"
: "${SEC048_ARTIFACTS:?Set SEC048_ARTIFACTS to a new directory}"
: "${SEC048_EXERCISE:?Set SEC048_EXERCISE to the exercise}"
[[ -x $NCA_BIN && -f $SEC048_EXERCISE && ! -e $SEC048_ARTIFACTS ]] || exit 2
mkdir -p "$SEC048_ARTIFACTS"
SEC048_ARTIFACTS=$(cd "$SEC048_ARTIFACTS" && pwd)
export SEC048_ARTIFACTS LIVE_PREFIX="nca-sec048-$(date +%s)-$$" LIVE_SUBNET_PREFIX=${SEC048_SUBNET_PREFIX:-172.31.244}
WORK="$SEC048_ARTIFACTS" LOG="$SEC048_ARTIFACTS/setup.log" HERE="$LIVE"
source "$LIVE/lib.sh"
MACHINES=(m1 m2 m3 m4 m5 m6 m7)
LIVE_IMAGES=(python:3.13.5-slim-bookworm "$CADDY_IMAGE")
docker network inspect "$LIVE_NET" >/dev/null 2>&1 && exit 2
for m in "${MACHINES[@]}"; do docker inspect "$(ctr "$m")" >/dev/null 2>&1 && exit 2; done
trap 'rm -f -- "$WORK/images.tar"; teardown' EXIT
{
    printf 'prefix=%s subnet=%s\n' "$LIVE_PREFIX" "$LIVE_SUBNET_PREFIX"
    sha256sum "$NCA_BIN" "$SEC048_EXERCISE" "$ROOT/docs/testing/daemon/helpers/security/SEC-048/run.sh" "$ROOT/docs/testing/daemon/helpers/security/SEC-048/tls_probe.py"
    uname -a
    docker version
} >"$WORK/manifest.log"
(cd "$ROOT" && find daemon -type f ! -path '*/target/*' -print0 | sort -z | xargs -0 sha256sum) >"$WORK/source-manifest.sha256"
sha256sum "$WORK/source-manifest.sha256" >>"$WORK/manifest.log"
build_machine_image
pull_and_save_images
start_machines
prepare_machines
rm -f -- "$WORK/images.tar"
for m in "${MACHINES[@]}"; do
    mx "$m" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock
    mx "$m" sh -c 'cat > /var/lib/nca-live/tls_probe.py' <"$ROOT/docs/testing/daemon/helpers/security/SEC-048/tls_probe.py"
done
python3 "$SEC048_EXERCISE" 2>&1 | tee "$WORK/exercise.log"
