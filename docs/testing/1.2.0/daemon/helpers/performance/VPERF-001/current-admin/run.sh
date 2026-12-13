#!/usr/bin/env bash
# Alternate five local 1.1/current-1.2 pairs on an already prepared VPERF fixture.
set -euo pipefail
umask 077

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SUITE=$(cd "$HERE/.." && pwd)
ROOT=$(cd "$SUITE/../../../../../../.." && pwd)
BUILD=$(realpath "${1:?original build directory containing nca-1.1 and legacy/}")
CANDIDATE=$(realpath "${2:?current Linux candidate binary}")
EXPECTED=${3:?expected candidate SHA-256}
OUT=$(realpath -m "${4:?new output directory}")
WORK=${VPERF_WORK:-/tmp/nca-v3batch-vperf}
BASELINE_SDK=$BUILD/legacy/sdk/python/src
CANDIDATE_SDK=$ROOT/sdk/python/src
export PYTHONDONTWRITEBYTECODE=1
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock

test ! -e "$WORK/api_key"
test -r "$WORK/images.txt"
test -d "$BASELINE_SDK/nabedra_container_apps"
test -d "$CANDIDATE_SDK/nabedra_container_apps"
test "$(docker network inspect nca-v3batch-net --format '{{.Internal}}')" = true
printf '%s  %s\n' 93473f948270800860438c69840cbc844707b45c33c290805c5b3d830b59721f \
    "$BUILD/nca-1.1" | sha256sum --check --status

scratch=$(mktemp -d "${TMPDIR:-/tmp}/nca-vperf-admin.XXXXXXXX")
active_arm=
cleanup() {
    if [ -n "$active_arm" ]; then
        bash "$SUITE/fixture.sh" reset >>"$OUT/$active_arm.setup.txt" 2>&1 ||
            printf 'Reset failed during cleanup of %s\n' "$active_arm" >&2
    fi
    rm -f "$scratch/nca-1.2"
    rmdir "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
install -m 700 "$CANDIDATE" "$scratch/nca-1.2"
printf '%s  %s\n' "$EXPECTED" "$scratch/nca-1.2" | sha256sum --check --status
mkdir "$OUT"

fingerprint_sources() {
    (cd "$ROOT" && git -c safe.directory="$ROOT" ls-files -co --exclude-standard -z daemon sdk/python |
        LC_ALL=C sort -z | while IFS= read -r -d '' path; do
            if [ -f "$path" ]; then sha256sum "$path"; fi
        done | sha256sum)
}

fingerprint=$(fingerprint_sources)
{
    date -u --iso-8601=seconds
    git -C "$ROOT" -c safe.directory="$ROOT" rev-parse 9b8f5b2 HEAD
    printf '1.2 working-source fingerprint (daemon and SDK files):\n%s\n' "$fingerprint"
    printf 'Selected benchmark stages: admin sdk\n'
    rustc --version
    cargo --version
    python3 --version
    (cd "$BUILD" && sha256sum nca-1.1)
    (cd "$scratch" && sha256sum nca-1.2)
    (cd "$SUITE" && sha256sum fixture.sh benchmark.py compare.py current-admin/{run.sh,report.py,health.py})
    uname -srmo
    lscpu | awk -F: '/^Architecture:|^CPU\(s\):|^Model name:|^Thread\(s\) per core:|^Core\(s\) per socket:/ {print}'
    free -m
    printf 'Clock source: '
    cat /sys/devices/system/clocksource/clocksource0/current_clocksource
    docker version --format 'Host Docker {{.Server.Version}}'
    docker inspect --format 'Machine image {{.Id}}' nca-live-machine:1
    docker inspect --format 'Registry image {{.Id}}' registry:2.8.3
    docker inspect --format 'Machine container {{.Name}} {{.Id}}' nca-v3batch-m{1,2,3,4}
    docker network inspect nca-v3batch-net --format 'Bridge internal={{.Internal}}'
    cat "$WORK/images.txt"
} >"$OUT/provenance.txt"

run_arm() {
    local pair=$1 version=$2 label dest source binary exit_code start
    local health_args=()
    label=pair-$pair-$version
    dest=$OUT/$label.ndjson
    source=$CANDIDATE_SDK
    binary=$scratch/nca-1.2
    if [ "$version" = 1.1 ]; then
        source=$BASELINE_SDK
        binary=$BUILD/nca-1.1
    fi

    active_arm=$label
    start=$(date +%s%N)
    printf 'Starting %s at %s\n' "$label" "$(date -u --iso-8601=seconds)"
    printf '{"kind":"orchestration_start","version":"%s","pair":%s,"utc_ns":%s}\n' \
        "$version" "$pair" "$start" >"$dest"
    exit_code=0
    if NCA_BIN="$binary" bash "$SUITE/fixture.sh" enroll >"$OUT/$label.setup.txt" 2>&1; then
        health_args+=(--enrolled)
        PYTHONPATH="$source" python3 "$SUITE/benchmark.py" "$version" "$WORK" "$binary" \
            --stages admin sdk >>"$dest" 2>"$OUT/$label.stderr" || exit_code=$?
        if [ ! -s "$OUT/$label.stderr" ]; then rm -f "$OUT/$label.stderr"; fi
    else
        exit_code=$?
        printf '{"kind":"stage_error","stage":"enroll","exit_code":%d}\n' "$exit_code" >>"$dest"
    fi

    # Collect after the benchmark exits and before reset, when the measured cluster is still available.
    if ! python3 "$HERE/health.py" "$WORK" "$start" "$label" "${health_args[@]}" \
        >>"$OUT/health.ndjson" 2>>"$OUT/$label.setup.txt"; then
        printf 'Health collection failed for %s\n' "$label" >&2
    fi
    if bash "$SUITE/fixture.sh" reset >>"$OUT/$label.setup.txt" 2>&1; then
        active_arm=
    else
        printf '{"kind":"stage_error","stage":"reset","exit_code":%d}\n' "$?" >>"$dest"
        exit_code=255
    fi
    printf '{"kind":"orchestration_end","exit_code":%s,"utc_ns":%s}\n' \
        "$exit_code" "$(date +%s%N)" >>"$dest"
    printf 'Finished %s with exit %s at %s\n' "$label" "$exit_code" "$(date -u --iso-8601=seconds)"
    python3 "$HERE/report.py" "$OUT" --arm "$pair" "$version"
    # A failed reset invalidates later arms. Measured failures stay in the comparison.
    if [ -n "$active_arm" ]; then return 1; fi
}

for pair in 1 2 3 4 5; do
    if (( pair % 2 == 1 )); then
        run_arm "$pair" 1.1
        run_arm "$pair" 1.2
    else
        run_arm "$pair" 1.2
        run_arm "$pair" 1.1
    fi
done
final_fingerprint=$(fingerprint_sources)
printf '1.2 working-source fingerprint after measurement:\n%s\n' "$final_fingerprint" >>"$OUT/provenance.txt"
comparison_exit=0
python3 "$HERE/report.py" "$OUT" >"$OUT/comparison.json" || comparison_exit=$?
if [ "$fingerprint" != "$final_fingerprint" ]; then
    printf '1.2 working-source fingerprint changed during measurement.\n' >&2
    exit 2
fi
exit "$comparison_exit"
