#!/usr/bin/env bash
# EDGE-002, final round, on a GitHub-hosted runner through .github/workflows/record.yml.
#   runner.sh check OUT      the product run and the worker run on the release binary the workflow built
#   runner.sh control OUT    builds voters-only.patch (debug, as the committed check did) and runs the control
# It only prepares what the runner lacks and calls run.sh. EXPECTED.md says what is expected.
#
#   gh workflow run record.yml --ref final/EDGE-002 -f record=EDGE-002 -f ref=final/EDGE-002 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/EDGE-002/final/runner.sh check "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?check or control} OUT=${2:?output directory}
[ "$MODE" = check ] || [ "$MODE" = control ] || exit 2
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
# The shipping build (FINAL-NOTES): two runner builds of the same files gave these bytes.
SHIPPING=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)

# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    echo "free where the fixture looks: $(df -BG --output=avail /mnt/c | tail -1 | tr -d ' ')"
    docker version --format 'docker {{.Server.Version}}'
    python3 --version
    echo "AppArmor on the host: $(sudo grep -s '^wg ' /sys/kernel/security/apparmor/profiles || echo 'no wg profile')"
    echo "runner firmware, sys_vendor: $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null)"
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files outside docs/ that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- . ':!docs' | wc -l)"
} 2>&1 | tee "$OUT/runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
echo "built binary: $(stat -c %s "$BIN") bytes, sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $("$BIN" version 2>&1);" \
    "the shipping binary's sha256 is $SHIPPING; the same: $([ "$(sha256sum "$BIN" | cut -d' ' -f1)" = "$SHIPPING" ] && echo yes || echo no)" |
    tee -a "$OUT/runner.txt"

# run MODE BINARY
run() {
    echo "== $1: start $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"
    NCA_BIN=$2 bash "$HERE/run.sh" "$1" "$OUT/$1"
    echo "RESULT $1: run.sh ended $? at $(date -u +%FT%TZ)" | tee -a "$OUT/runner.txt"
}

if [ "$MODE" = check ]; then
    run product "$BIN"
    run worker "$BIN"
else
    WT=$HOME/nca127/wt-control
    git -C "$ROOT" worktree add -q --detach "$WT" HEAD || exit 1
    git -C "$WT" apply "$HERE/voters-only.patch" || exit 1
    git -C "$WT" diff --stat | tee -a "$OUT/runner.txt"
    start=$SECONDS
    (cd "$WT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target-control" cargo build --locked) \
        >"$OUT/control-build.log" 2>&1 || { tail -30 "$OUT/control-build.log"; exit 1; }
    echo "control build (debug): $((SECONDS - start)) s" | tee -a "$OUT/runner.txt"
    mkdir -p "$HOME/nca127/control"
    install -m 755 "$ROOT/daemon/target-control/debug/nca" "$HOME/nca127/control/nca"
    echo "control binary sha256 $(sha256sum "$HOME/nca127/control/nca" | cut -d' ' -f1)" | tee -a "$OUT/runner.txt"
    run control "$HOME/nca127/control/nca"
fi
left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c '^nca-e2')
echo "end $(date -u +%FT%TZ) $(uptime); Docker objects left with prefix nca-e2: $left" | tee -a "$OUT/runner.txt"
exit 0
