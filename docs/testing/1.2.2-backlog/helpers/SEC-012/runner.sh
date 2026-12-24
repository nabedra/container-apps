#!/usr/bin/env bash
# SEC-012 on a GitHub-hosted runner. Never on a laptop or any machine that matters: it runs a fork bomb.
#
#   runner.sh OUT product    the counted run: the bomb for 300 s on the leader's machine, judged by analyze.py
#   runner.sh OUT control    the same on a build without the process limit, built here; nothing cuts the bomb
#   runner.sh OUT shake      both with short bombs (60 s, 40 s), to prove the harness; not counted
#
# Through .github/workflows/record.yml:
#   gh workflow run record.yml -f record=SEC-012 -f ref=BRANCH -f command='sudo apparmor_parser -R /etc/apparmor.d/wg;
#     bash docs/testing/1.2.2-backlog/helpers/SEC-012/runner.sh "$RECORD_OUT" product'          (all on one line)
set -uo pipefail
if [ "${GITHUB_ACTIONS:-}" != true ]; then
    echo "runner.sh: only on a GitHub-hosted runner: it runs a fork bomb" >&2
    exit 2
fi
export LIVE_PREFIX=nca-pp-t7 LIVE_SUBNET_PREFIX=172.31.116 LIVE_CLONE=t7
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
LIVE=$HOME/nca123/bin/live
mkdir -p "${1:?output directory}"
TOP=$(cd "$1" && pwd)
PART=${2:?product, control or shake}
MUTANT=$HOME/nca123/rel/mut-SEC-012

python3 "$HERE/stall.py" --out "$TOP/stall.jsonl" &
STALL=$!
trap 'kill $STALL 2>/dev/null' EXIT

build_mutant() {
    cd "$ROOT" || exit 1
    git apply "$HERE/no-pids-limit.patch" || { echo "the control patch does not apply"; exit 1; }
    git diff --stat
    (cd daemon && cargo build --release --locked) || exit 1
    install -m 0755 daemon/target/release/nca "$MUTANT"
    git apply -R "$HERE/no-pids-limit.patch" || exit 1
    echo "control binary: $(sha256sum "$MUTANT" | cut -d' ' -f1)"
}

cluster() { # BINARY OUT CONTROL(0|1)
    local bin=$1 out=$2 control=$3 m L
    mkdir -p "$out"
    NCA_BIN=$bin "$LIVE" prepare || exit 1
    # The same outer caps as in the earlier run, set from outside on the machine containers.
    for m in m1 m2 m3 m4; do
        docker update --cpus 3 --memory 3g --memory-swap 3g --pids-limit 9000 "$LIVE_PREFIX-$m" >/dev/null || exit 1
        docker inspect -f "$m NanoCpus={{.HostConfig.NanoCpus}} Memory={{.HostConfig.Memory}} MemorySwap={{.HostConfig.MemorySwap}} PidsLimit={{.HostConfig.PidsLimit}}" "$LIVE_PREFIX-$m" | tee -a "$out/caps.txt"
        if [ "$control" = 1 ]; then
            # Without it systemd's own per-scope default (15 % of the outer cap) stands in for the missing limit.
            docker exec "$LIVE_PREFIX-$m" sh -c 'mkdir -p /etc/systemd/system.conf.d && printf "[Manager]\nDefaultTasksMax=infinity\n" > /etc/systemd/system.conf.d/tasks.conf && systemctl daemon-reexec' || exit 1
        fi
    done
    NCA_BIN=$bin "$LIVE" enroll || exit 1
    if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q 'wg could not configure'; then
        echo "runner without WireGuard" | tee "$out/wireguard.txt"
        exit 97
    fi
    cp "$HOME/nca123/live-$LIVE_PREFIX/candidate.sha256" "$out/binary.sha256"
    OUT=$out bash "$HERE/run.sh" build-bomb || exit 1
    L=$("$LIVE" cli m2 cluster status | python3 -c 'import json,sys; print(json.load(sys.stdin)["leader_id"])')
    "$LIVE" client m2 python3 - prep "$L" <"$HERE/client.py" 2>&1 | tee "$out/prep.log"
    [ "${PIPESTATUS[0]}" = 0 ] || exit 1
}

judge() { # OUT MODE SECONDS
    local out=$1 mode=$2 seconds=$3 machine rc
    machine=$(sed -n 's/^MACHINE=//p' "$out/leaderrun.log" | tail -1)
    [ -n "$machine" ] || { echo "no run: see leaderrun.log"; return 6; }
    python3 "$HERE/analyze.py" "$out/$mode" --machine "$machine" --seconds "$seconds" --stall "$TOP/stall.jsonl" \
        --setup "$out/$mode/containers-during.jsonl" 2>&1 | tee "$out/$mode/analysis.txt"
    rc=${PIPESTATUS[0]}
    return "$rc"
}

product_run() { # OUT SECONDS
    cluster "$(cat "$HOME/nca123/rel/CURRENT")" "$1" 0
    OUT=$1 SECS=$2 bash "$HERE/leaderrun.sh" full 2>&1 | tee "$1/leaderrun.log"
    judge "$1" full "$2"
}

control_run() { # OUT SECONDS
    cluster "$MUTANT" "$1" 1
    OUT=$1 SECS=$2 bash "$HERE/leaderrun.sh" mutant 2>&1 | tee "$1/leaderrun.log"
    judge "$1" mutant "$2"
    local rc=$?
    if [ $rc = 1 ]; then
        echo "CONTROL the build without the limit failed: $(sed -n 's/^RESULT FAIL //p' "$1/mutant/analysis.txt")"
        return 0
    fi
    echo "CONTROL not shown: analyze.py exit $rc"
    return 1
}

case $PART in
product) product_run "$TOP" 300 ;;
control)
    build_mutant
    control_run "$TOP" 300
    ;;
shake)
    build_mutant
    product_run "$TOP/product" 60
    echo "shake: product part exit $?"
    "$LIVE" clean
    control_run "$TOP/control" 40
    ;;
*) echo "runner.sh: unknown part $PART" >&2; exit 2 ;;
esac
