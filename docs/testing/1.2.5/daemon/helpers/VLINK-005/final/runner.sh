#!/usr/bin/env bash
# VLINK-005 on the commit that ships, on a GitHub-hosted runner through .github/workflows/record.yml:
#   gh workflow run record.yml --ref final/VLINK-005 -f record=VLINK-005 -f ref=final/VLINK-005 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-005/final/runner.sh check "$RECORD_OUT"'
#   runner.sh check OUT       scenarios 1 to 5 on one cluster
#   runner.sh control OUT     builds ../control.patch on the runner and runs scenario 3 on it
#   runner.sh rehearse OUT    no scenario: tries the harness
# It only prepares what the runner lacks and calls run.sh.
set -uo pipefail
MODE=${1:?check, control or rehearse} OUT=${2:?output directory}
[[ $MODE =~ ^(check|control|rehearse)$ ]] || exit 2
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPED=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT" "$HOME/nca127/bin"
OUT=$(cd "$OUT" && pwd)

# The fixture reads the free space of the laptop's Windows disk and uses `bc`; the check waits for the
# laptop's hold, which a runner does not have.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null
printf '#!/bin/sh\nexit 0\n' >"$HOME/nca127/bin/quiet"
chmod 755 "$HOME/nca127/bin/quiet"

{
    echo "mode $MODE, start $(date -u +%FT%TZ) $(uptime)"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files that differ from $PRODUCT outside docs/: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | grep -v '^docs/' | tr '\n' ' ')(end)"
} 2>&1 | tee "$OUT/runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
sum=$(sha256sum "$BIN" | cut -d' ' -f1)
{
    echo "binary of F built by the workflow: sha256 $sum, $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)"
    [ "$sum" = "$SHIPPED" ] && echo "it is the shipping binary's SHA-256" || echo "it is NOT the shipping binary's SHA-256 $SHIPPED"
} | tee -a "$OUT/runner.txt"

only=1,2,3,4,5
case $MODE in
rehearse)
    only=0
    export VL5_REHEARSE=1
    ;;
control)
    only=3
    WT=$HOME/nca127/wt-control
    git -C "$ROOT" worktree add -q --detach "$WT" HEAD || exit 1
    git -C "$WT" apply -v "$HERE/../control.patch" || exit 1
    git -C "$WT" diff | tee "$OUT/control-applied.patch"
    start=$SECONDS
    (cd "$WT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target" cargo build --release --locked) >"$OUT/control-build.log" 2>&1 ||
        { tail -30 "$OUT/control-build.log"; exit 1; }
    tail -3 "$OUT/control-build.log"
    install -m 755 "$ROOT/daemon/target/release/nca" "$HOME/nca127/nca-control"
    BIN=$HOME/nca127/nca-control
    echo "control build: $((SECONDS - start)) s, sha256 $(sha256sum "$BIN" | cut -d' ' -f1)" | tee -a "$OUT/runner.txt"
    ;;
esac

bash "$HERE/run.sh" "$BIN" "$OUT" "$only"
rc=$?
left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c '^nca-l5')
echo "end $(date -u +%FT%TZ) $(uptime), run.sh exit $rc, Docker objects left with prefix nca-l5: $left" | tee -a "$OUT/runner.txt"
exit "$rc"
