#!/usr/bin/env bash
# VUSE-002 and VUSE-003 on the merged branch, in one job on a GitHub-hosted runner (record.yml).
#   run.sh OUT
# The tests, arguments, patches and pass rules are those of ../../VUSE-002/final/run.sh and
# ../../VUSE-003/final/run.sh. What differs: the test binaries are built first, one tree after the
# other, and the two checks and two controls then run side by side (they are in-process and mostly
# wait), and the pin of VUSE-003 to the product of 982a4fc9 is gone.
set -uo pipefail
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
ROOT=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
OUT=$(realpath -m "$1")
mkdir -p "$OUT"/{v2-check,v2-control,v3-check,v3-control,bin}
export PYTHONDONTWRITEBYTECODE=1 CARGO_TERM_COLOR=never
P2=$ROOT/docs/testing/1.2.3/daemon/helpers/VUSE-002/delete-on-send.patch
P3=$ROOT/docs/testing/1.2.3/daemon/helpers/VUSE-003/cut-record-while-undelivered.patch
say() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$OUT/run.log"; }
cd "$ROOT/daemon" || exit 1
say "commit $(git rev-parse HEAD), $(nproc) CPUs, $(. /etc/os-release && echo "$PRETTY_NAME"), $(rustc --version)"

build() { # test-name label
    cargo test --locked --features integration-faults --test "$1" --no-run >"$OUT/bin/$2.build.log" 2>&1 ||
        { tail -40 "$OUT/bin/$2.build.log"; say "STEP build $2 failed"; exit 4; }
    local exe
    exe=$(sed -n 's/.*Executable .*(\(.*\))$/\1/p' "$OUT/bin/$2.build.log" | tail -1)
    cp "$exe" "$OUT/../exe-$2"
    say "test binary $2 sha256 $(sha256sum "$OUT/../exe-$2" | cut -d' ' -f1)"
}
build v3_usage_delivery v2-check
build v3_usage_backlog v3-check
git -C "$ROOT" apply "$P2" || { say "STEP patch 2 does not apply"; exit 3; }
git diff -- src >"$OUT/v2-control/applied.diff"
build v3_usage_delivery v2-control
git -C "$ROOT" checkout -q -- daemon/src
git -C "$ROOT" apply "$P3" || { say "STEP patch 3 does not apply"; exit 3; }
git diff -- src >"$OUT/v3-control/applied.diff"
build v3_usage_backlog v3-control
git -C "$ROOT" checkout -q -- daemon/src

export CARGO_MANIFEST_DIR=$ROOT/daemon
run() { # label, then the test binary's arguments
    local label=$1
    shift
    say "$label start, uptime:$(uptime)"
    "$OUT/../exe-$label" "$@" >"$OUT/$label/test.log" 2>&1
    echo $? >"$OUT/$label/status"
    say "$label end, status $(cat "$OUT/$label/status"), uptime:$(uptime)"
}
run v2-check --nocapture --test-threads=1 &
VUSE002_SEEDS=1 run v2-control --nocapture --test-threads=1 delivery_at_least_once_counted_once_over_ten_seeds &
run v3-check --nocapture --test-threads=1 &
run v3-control --nocapture a_receiver_that_is_down &
wait

for label in v2-check v2-control v3-check v3-control; do
    log=$OUT/$label/test.log
    grep -aE '^test [a-z0-9_]+ \.\.\.|^test result|^(ok|FAILED)$' "$log" >"$OUT/$label/tests.txt"
    say "$label: status $(cat "$OUT/$label/status"), OK lines $(grep -ac '^OK ' "$log"), FAIL lines $(grep -ac '^FAIL ' "$log")"
    cat "$OUT/$label/tests.txt"
    grep -a '^FAIL ' "$log" | cut -c1-300 | head -12
    grep -aE '^(OK|FAIL|OBS) |^test |seed' "$log" | grep -avE ' WARN | INFO ' | gzip -9 >"$OUT/$label/results.txt.gz"
    gzip -9 "$log"
done

c2=1
[ "$(cat "$OUT/v2-control/status")" != 0 ] &&
    zgrep -aq '^FAIL \[seed 1\] (2) over the acknowledged (2xx) bodies' "$OUT/v2-control/test.log.gz" && c2=0
c3=1
[ "$(cat "$OUT/v3-control/status")" != 0 ] &&
    zgrep -aq '^FAIL .*rows of usage_outbox changed' "$OUT/v3-control/test.log.gz" && c3=0
say "VUSE-002 control caught: $([ $c2 = 0 ] && echo yes || echo no); VUSE-003 control caught: $([ $c3 = 0 ] && echo yes || echo no)"
[ "$(cat "$OUT/v2-check/status")" = 0 ] && [ "$(cat "$OUT/v3-check/status")" = 0 ] && [ $c2 = 0 ] && [ $c3 = 0 ]
