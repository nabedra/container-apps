#!/usr/bin/env bash
# Time the CLI and its write/ready conditions on fresh, preloaded machines.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live/perf-bootstrap"
export LIVE_PREFIX=nca-review-perf-bootstrap LIVE_SUBNET_PREFIX=172.31.243 LIVE_CPUS=4 LIVE_MEMORY=4g
source "$HERE/lib.sh"
LOG="$WORK/setup.log"
mkdir -p "$WORK"
: >"$LOG"
export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
results="$PERF_ARTIFACTS/perf004.tsv"
printf 'product\trun\tstep\tseconds\n' >"$results"
trap teardown EXIT
LIVE_IMAGES=("$CADDY_IMAGE" "$RESOLVER_IMAGE")

# One wall clock shared by the client and machines. Poll intervals remain outside the
# administrative requests' durations and no filesystem access occurs in the timed setup.
now_us() { printf '%s\n' "${EPOCHREALTIME/./}"; }
record() {
    local product=$1 repetition=$2 step=$3 start=$4 elapsed
    [[ $repetition != 0 ]] || return 0
    elapsed=$(( $(now_us) - start ))
    printf '%s\t%s\t%s\t%d.%06d\n' "$product" "$repetition" "$step" \
        "$((elapsed / 1000000))" "$((elapsed % 1000000))" | tee -a "$results"
}
until_ready() {
    local ends=$((SECONDS + ${PERF_BOOTSTRAP_WAIT:-30}))
    until "$@"; do
        ((SECONDS < ends)) || return 1
        sleep .1
    done
}
m_ready() {
    nca_on m1 machines list |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(not any(
          m["info"]["hostname"]==sys.argv[1] and m["joined"] and m["reachable"]
          and m["state"].lower()=="active" for m in items))' "$1" 2>>"$LOG"
}

build_machine_image
pull_and_save_images
for ((run=0; run<=7; run++)); do
    start_machines
    prepare_machines
    for machine in "${MACHINES[@]}"; do
        mx "$machine" test ! -f /var/lib/nca/raft.db
        mx "$machine" nca install >>"$LOG" 2>&1
        wait_until 60 "socket on $machine" mx "$machine" test -S /run/nca/nca.sock
        mx "$machine" test ! -f /var/lib/nca/raft.db
    done
    start=$(now_us)
    nca_on m1 init --name perf-bootstrap --advertise "$(ip_of m1):7400" >/dev/null
    token=
    mint_join() {
        local value
        value=$(nca_on m1 token create --scope join-control-plane --ttl 5m --max-uses 2 |
            python3 "$HERE/lj.py" get token) || return 1
        [[ -n $value ]] || return 1
        token=$value
    }
    until_ready mint_join
    record nca "$run" init "$start"
    for machine in m2 m3; do
        start=$(now_us)
        printf '%s' "$token" | nca_on "$machine" join --peer "$(ip_of m1):7400" \
            --token-stdin --advertise "$(ip_of "$machine"):7400" >/dev/null
        until_ready m_ready "$machine"
        record nca "$run" "join-$machine" "$start"
    done
    unset token
    teardown
done

if [[ ${PERF_COMPARE_KUBE_BOOTSTRAP:-0} == 1 ]]; then
    source "$HERE/perf_kube_bootstrap.sh"
    collect_kube_bootstrap
fi

python3 - "$results" <<'PY'
import csv, statistics, sys
with open(sys.argv[1]) as file:
    rows = list(csv.DictReader(file, delimiter="\t"))
passed = True
for step, median_cap, max_cap in (("init", 3, 5), ("join-m2", 5, 10), ("join-m3", 5, 10)):
    samples = [float(r["seconds"]) for r in rows if r["product"] == "nca" and r["step"] == step]
    assert len(samples) == 7
    minimum, median, maximum = min(samples), statistics.median(samples), max(samples)
    verdict = median <= median_cap and maximum <= max_cap
    passed &= verdict
    print(f"PERF-004 product=nca step={step} n={len(samples)} min_s={minimum:.6f} "
          f"median_s={median:.6f} max_s={maximum:.6f} absolute_pass={verdict}")
    other = [float(r["seconds"]) for r in rows if r["product"] == "k3s" and r["step"] == step]
    if other:
        assert len(other) == 7
        k3s_median = statistics.median(other)
        ratio = median / k3s_median
        passed &= ratio <= .5
        print(f"PERF-004 product=k3s step={step} n=7 min_s={min(other):.6f} "
              f"median_s={k3s_median:.6f} max_s={max(other):.6f} nca_ratio={ratio:.5f} pass={ratio <= .5}")
sys.exit(not passed)
PY
