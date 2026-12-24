#!/usr/bin/env bash
# VLINK-005, scenario (4) once more, on a GitHub-hosted runner through .github/workflows/record.yml:
#   gh workflow run record.yml --ref check/VLINK-005-diagnose -f record=VLINK-005 \
#     -f ref=check/VLINK-005-diagnose \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-005/diagnose/runner.sh diagnose "$RECORD_OUT"'
#   runner.sh rehearse OUT    no fault: tries the recorders and the script
# It only prepares what the runner lacks and calls run.sh.
set -uo pipefail
MODE=${1:?diagnose or rehearse} OUT=${2:?output directory}
[ "$MODE" = diagnose ] || [ "$MODE" = rehearse ] || exit 2
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PRODUCT=0d32e2051e2b2356b13f3c0e874e1c6c1f7e3271
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)

# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk. It also uses `bc`.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files that differ from $PRODUCT outside docs/: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | grep -v '^docs/' | tr '\n' ' ')(end)"
} 2>&1 | tee "$OUT/runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
echo "binary under this run: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $("$BIN" version 2>&1)" | tee -a "$OUT/runner.txt"
bash "$HERE/run.sh" "$BIN" "$OUT" "$MODE"
rc=$?
echo "end $(date -u +%FT%TZ) $(uptime), run.sh exit $rc" | tee -a "$OUT/runner.txt"
exit "$rc"
