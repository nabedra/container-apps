#!/usr/bin/env bash
# VUSE-001, final round, on a GitHub-hosted runner through .github/workflows/record.yml. See EXPECTED.md.
#   runner.sh OUT     the live repeat on the release binary the workflow built, then the two tests of
#                     v3_usage_records, then the control (meter-at-readiness.patch, one test)
#
#   gh workflow run record.yml --ref final/VUSE-001 -f record=VUSE-001 -f ref=final/VUSE-001 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-001/final/runner.sh "$RECORD_OUT"'
set -uo pipefail
OUT=${1:?output directory}
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PATCH=$ROOT/docs/testing/1.2.3/daemon/helpers/VUSE-001/meter-at-readiness.patch
F=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPING=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT/live" "$OUT/tests" "$OUT/control"
OUT=$(cd "$OUT" && pwd)
STATUS=$OUT/status.txt
: >"$STATUS"

stamp() { echo "== $* at $(date -u +%FT%TZ) $(uptime); free on /: $(df -BG --output=avail / | tail -1 | tr -d ' ')"; }

{
    echo "RESULT run: ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    stamp start
    . /etc/os-release && echo "$PRETTY_NAME, kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    echo "docker $(docker version --format '{{.Server.Version}}'), $(python3 --version), $(cd "$ROOT/daemon" && rustc --version)"
    echo "runner firmware vendor: $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null)"
    git -C "$ROOT" cat-file -e "$F^{commit}" 2>/dev/null || git -C "$ROOT" fetch -q --depth=1 origin "$F"
    echo "RESULT check commit $(git -C "$ROOT" rev-parse HEAD); files that differ from F outside docs/: $(git -C "$ROOT" diff --name-only "$F" HEAD -- . ':!docs' | wc -l)"
} 2>&1 | tee "$OUT/runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
sha=$(sha256sum "$BIN" | cut -d' ' -f1)
echo "RESULT release binary built here: $(stat -c %s "$BIN") bytes, sha256 $sha, $("$BIN" --version); equals the shipping binary's: $([ "$sha" = "$SHIPPING" ] && echo yes || echo no)" |
    tee -a "$OUT/runner.txt"

# ── 1. the record's repeat of the first scenario on 3 Docker machines ────────────────────────────
docker tag nca-live-machine:1 nca-rel-vnet-machine:1
export NCA_BIN=$BIN LIVE_WORK=$RUNNER_TEMP/vuse001-live LIVE_ASSETS=$OUT/live
stamp "live: up"
timeout 900 bash "$HERE/run.sh" up
rc=$?
echo "live-up exit $rc" >>"$STATUS"
if [ "$rc" = 0 ]; then
    stamp "live: scenario"
    docker ps --format '{{.Names}}' | tr '\n' ' '
    echo
    timeout 900 bash "$HERE/run.sh" vuse
    echo "live-scenario exit $?" >>"$STATUS"
fi
cp "$LIVE_WORK/live.log" "$OUT/live/up-log.txt" 2>/dev/null
stamp "live: down"
timeout 300 bash "$HERE/run.sh" down
echo "live-down exit $?" >>"$STATUS"
left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c '^nca-rel-live')
echo "RESULT Docker objects left with prefix nca-rel-live: $left" | tee -a "$OUT/runner.txt"

# ── 2. the record's in-process cluster: the repository's test binary v3_usage_records ────────────
tests() { # DIR CARGO-TEST-ARGUMENTS...
    local dir=$1
    shift
    (cd "$ROOT/daemon" && timeout 1200 cargo test --locked --features integration-faults --test v3_usage_records --no-run) >"$dir/build.log" 2>&1
    local rc=$?
    tail -n 4 "$dir/build.log"
    [ "$rc" = 0 ] || return "$rc"
    local bin
    bin=$(grep -o 'target/debug/deps/v3_usage_records-[0-9a-f]*' "$dir/build.log" | head -1)
    echo "RESULT test binary daemon/$bin, sha256 $(sha256sum "$ROOT/daemon/$bin" | cut -d' ' -f1)" | tee "$dir/binary.txt"
    "$ROOT/daemon/$bin" --list 2>/dev/null | tee -a "$dir/binary.txt"
    (cd "$ROOT/daemon" && timeout 1200 cargo test --locked --features integration-faults --test v3_usage_records -- "$@") >"$dir/run.log" 2>&1
    rc=$?
    grep -aE '(OBS|OK|FAIL) |^test |test result|panicked|Running ' "$dir/run.log" | cut -c1-900
    return "$rc"
}

stamp "tests: both"
tests "$OUT/tests" --nocapture --test-threads=1
echo "tests exit $?" >>"$STATUS"

# ── 3. the control: a build that starts the meter at readiness ───────────────────────────────────
stamp "control"
if git -C "$ROOT" apply "$PATCH"; then
    git -C "$ROOT" diff --stat | tee "$OUT/control/patch.txt"
    tests "$OUT/control" --nocapture records_carry_exact_usage_and_every_label
    # A failure is what is expected of the control: written so that the workflow does not count it.
    echo "control test exit status: $?" | tee -a "$STATUS"
    git -C "$ROOT" apply -R "$PATCH"
    echo "after revert, changed files under daemon/: $(git -C "$ROOT" status --porcelain -- daemon | wc -l)" | tee -a "$OUT/control/patch.txt"
else
    echo "control-apply exit 1" >>"$STATUS"
fi

stamp end
cat "$STATUS"
exit 0
