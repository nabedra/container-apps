#!/usr/bin/env bash
# Ten measured arms, alternating the first version across successive pairs.
set -euo pipefail
umask 077

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
BUILD=$(realpath "${1:?directory containing nca-1.1, nca-1.2 and legacy/}")
OUT=$(realpath -m "${2:?new output directory}")
WORK=${VPERF_WORK:-/tmp/nca-v3batch-vperf}
mkdir "$OUT"
test ! -e "$WORK/api_key"
export PYTHONDONTWRITEBYTECODE=1

{
    date -u --iso-8601=seconds
    git -C "$ROOT" -c safe.directory="$ROOT" rev-parse 9b8f5b2 HEAD
    printf '1.2 working-source fingerprint (daemon and SDK files):\n'
    (cd "$ROOT" && git -c safe.directory="$ROOT" ls-files -co --exclude-standard -z daemon sdk/python |
        LC_ALL=C sort -z | while IFS= read -r -d '' path; do
            if [ -f "$path" ]; then sha256sum "$path"; fi
        done | sha256sum)
    printf '1.1 build: cargo build --offline --locked --release --jobs 3 --bin nca\n'
    printf '1.2 build: cargo build --offline --locked --release --jobs 2\n'
    rustc --version
    cargo --version
    python3 --version
    sha256sum "$BUILD/nca-1.1" "$BUILD/nca-1.2" | sed "s@  $BUILD/@  @"
    (cd "$HERE" && sha256sum fixture.sh run.sh benchmark.py dns_probe.py compare.py)
    uname -srmo
    lscpu | awk -F: '/^Architecture:|^CPU\(s\):|^Model name:|^Thread\(s\) per core:|^Core\(s\) per socket:/ {print}'
    free -m
    printf 'Clock source: '
    cat /sys/devices/system/clocksource/clocksource0/current_clocksource
    docker version --format 'Host Docker {{.Server.Version}}'
    docker inspect --format 'Machine image {{.Id}}' nca-live-machine:1
    docker inspect --format 'Registry image {{.Id}}' registry:2.8.3
    docker network inspect nca-v3batch-net --format 'Bridge internal={{.Internal}}'
    cat "$WORK/images.txt"
} >"$OUT/provenance.txt"

observe_proxies() {
    local deadline=$((SECONDS + 30)) remaining machine container observation status records
    local -A inspected=([m1]="" [m2]="")
    while :; do
        status=ready
        records=
        for machine in m1 m2; do
            remaining=$((deadline - SECONDS))
            if (( remaining > 0 )); then
                inspected[$machine]=$(timeout "$remaining" docker exec "nca-v3batch-$machine" \
                    docker container inspect --format '{{.Name}} {{.State.Running}} {{.Image}}' \
                    nca-caddy nca-caddy-dns 2>/dev/null) || true
            fi
            for container in nca-caddy nca-caddy-dns; do
                observation=$(awk -v name="/$container" '$1 == name {print $2, $3}' <<<"${inspected[$machine]}")
                if [[ $observation != 'true sha256:'* ]]; then status=not_ready; fi
                records+="$machine $container ${observation:-unobserved -}"$'\n'
            done
        done
        if [[ $status == ready ]] || (( SECONDS >= deadline )); then
            printf 'Proxy observation at %s: %s\nMachine Container Running Image ID\n%s' \
                "$(date -u --iso-8601=seconds)" "$status" "$records"
            return
        fi
        sleep 1
    done
}

run_arm() {
    local pair=$1 version=$2 label dest source binary exit_code
    label=pair-$pair-$version
    dest=$OUT/$label.ndjson
    binary=$BUILD/nca-$version
    source=$ROOT/sdk/python/src
    if [ "$version" = 1.1 ]; then source=$BUILD/legacy/sdk/python/src; fi

    printf 'Starting %s at %s\n' "$label" "$(date -u --iso-8601=seconds)"
    printf '{"kind":"orchestration_start","version":"%s","pair":%s,"utc_ns":%s}\n' \
        "$version" "$pair" "$(date +%s%N)" >"$dest"
    exit_code=0
    if NCA_BIN="$binary" bash "$HERE/fixture.sh" enroll >"$OUT/$label.setup.txt" 2>&1; then
        observe_proxies >>"$OUT/$label.setup.txt" 2>&1 ||
            printf 'Proxy observation failed at %s\n' "$(date -u --iso-8601=seconds)" >>"$OUT/$label.setup.txt"
        PYTHONPATH="$source" python3 "$HERE/benchmark.py" "$version" "$WORK" "$binary" \
            >>"$dest" 2>"$OUT/$label.stderr" || exit_code=$?
    else
        exit_code=$?
        printf '{"kind":"stage_error","stage":"enroll","exit_code":%d}\n' "$exit_code" >>"$dest"
    fi
    if bash "$HERE/fixture.sh" reset >>"$OUT/$label.setup.txt" 2>&1; then
        :
    else
        printf '{"kind":"stage_error","stage":"reset","exit_code":%d}\n' "$?" >>"$dest"
        exit_code=255
    fi
    printf '{"kind":"orchestration_end","exit_code":%s,"utc_ns":%s}\n' \
        "$exit_code" "$(date +%s%N)" >>"$dest"
    printf 'Finished %s with exit %s at %s\n' "$label" "$exit_code" "$(date -u --iso-8601=seconds)"
    # A guest timing failure stays in the record. A failed reset invalidates all later arms.
    if [ "$exit_code" -eq 255 ]; then return 1; fi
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
python3 "$HERE/compare.py" "$OUT" >"$OUT/comparison.json"
