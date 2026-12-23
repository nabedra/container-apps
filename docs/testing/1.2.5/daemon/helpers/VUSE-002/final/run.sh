#!/usr/bin/env bash
# VUSE-002 on a GitHub-hosted runner through .github/workflows/record.yml.
#   run.sh check OUT      the three tests of daemon/tests/v3_usage_delivery.rs
#   run.sh control OUT    the same binary with delete-on-send.patch applied, seed 1 of the seeded test
# EXPECTED.md says what is expected.
#
#   gh workflow run record.yml --ref final/VUSE-002 -f record=VUSE-002 -f ref=final/VUSE-002 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-002/final/run.sh check "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?check or control} OUT=${2:?output directory}
[ "$MODE" = check ] || [ "$MODE" = control ] || exit 2
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(git -C "$HERE" rev-parse --show-toplevel)
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
PATCH=$ROOT/docs/testing/1.2.3/daemon/helpers/VUSE-002/delete-on-send.patch
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1 CARGO_TERM_COLOR=never

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    python3 --version
    (cd "$ROOT/daemon" && rustc --version)
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files of daemon sdk scripts aws-handler that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- daemon sdk scripts aws-handler | wc -l)"
    bin=$(cat "$HOME/nca123/rel/CURRENT")
    echo "release binary built by the workflow: $(stat -c %s "$bin") bytes, $("$bin" --version), sha256 $(sha256sum "$bin" | cut -d' ' -f1)"
} 2>&1 | tee "$OUT/runner.txt"

cd "$ROOT/daemon"
args=(--locked --features integration-faults --test v3_usage_delivery)

if [ "$MODE" = control ]; then
    git -C "$ROOT" apply --check "$PATCH" && git -C "$ROOT" apply "$PATCH" || { echo "control exit 1" >>"$OUT/steps.txt"; exit 1; }
    git -C "$ROOT" diff -- daemon/src | tee "$OUT/control-applied.diff"
fi

cargo test "${args[@]}" --no-run 2>&1 | tee "$OUT/build.txt"
rc=${PIPESTATUS[0]}
echo "build exit $rc" | tee -a "$OUT/steps.txt"
[ "$rc" -eq 0 ] || exit 1
exe=$(sed -n 's/.*Executable .*(\(.*\))$/\1/p' "$OUT/build.txt" | tail -n 1)
{
    echo "test binary $exe, sha256 $(sha256sum "$exe" | cut -d' ' -f1)"
    echo "tests in it:"
    "$exe" --list
} 2>&1 | tee "$OUT/binary.txt"

echo "test start $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"
if [ "$MODE" = check ]; then
    cargo test "${args[@]}" -- --nocapture --test-threads=1 2>&1 | tee "$OUT/check.log"
else
    VUSE002_SEEDS=1 cargo test "${args[@]}" -- --nocapture --test-threads=1 \
        delivery_at_least_once_counted_once_over_ten_seeds 2>&1 | tee "$OUT/control.log"
fi
rc=${PIPESTATUS[0]}
echo "test end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"
echo "cargo test status=$rc" | tee -a "$OUT/runner.txt"

if [ "$MODE" = check ]; then
    echo "OK lines $(grep -c '^OK ' "$OUT/check.log"), FAIL lines $(grep -c '^FAIL ' "$OUT/check.log")" | tee -a "$OUT/runner.txt"
    echo "check exit $rc" | tee -a "$OUT/steps.txt"
    exit "$rc"
fi
# The control holds when the test fails and names sum (2) over the acknowledged bodies.
git -C "$ROOT" checkout -q -- daemon/src
if [ "$rc" -ne 0 ] && grep -q '^FAIL \[seed 1\] (2) over the acknowledged (2xx) bodies' "$OUT/control.log"; then
    echo "control exit 0" | tee -a "$OUT/steps.txt"
else
    echo "control exit 1" | tee -a "$OUT/steps.txt"
    exit 1
fi
