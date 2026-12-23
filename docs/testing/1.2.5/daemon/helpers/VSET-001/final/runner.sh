#!/usr/bin/env bash
# VSET-001, the check of the commit that ships (second/runner.sh on 982a4fc9), on a GitHub-hosted
# runner through .github/workflows/record.yml.
#   runner.sh check OUT      the whole record on the release binary the workflow built
#   runner.sh control OUT    builds control.patch on the runner; (1) and (2) on that build
# It only prepares what the runner lacks and calls run.sh.
set -uo pipefail
MODE=${1:?check or control} OUT=${2:?output directory}
[ "$MODE" = check ] || [ "$MODE" = control ] || exit 2
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPING=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
export FIX_WORK=$HOME/nca127/live-nca-s1 VSET_OUT=$OUT
mkdir -p "$FIX_WORK"

# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    echo "free where the fixture looks: $(df -BG --output=avail /mnt/c | tail -1 | tr -d ' ')"
    docker version --format 'docker {{.Server.Version}}'
    echo "AppArmor on the host: $(sudo grep -s '^wg ' /sys/kernel/security/apparmor/profiles || echo 'no wg profile')"
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files that differ from $PRODUCT:"
    git -C "$ROOT" diff --name-only "$PRODUCT" HEAD
    echo "of them outside docs/: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | grep -vc '^docs/')"
} 2>&1 | tee "$OUT/$MODE-runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
if [ "$MODE" = control ]; then
    WT=$HOME/nca127/wt-control
    git -C "$ROOT" worktree add -q --detach "$WT" HEAD || exit 1
    git -C "$WT" apply "$HERE/control.patch" || exit 1
    git -C "$WT" diff --stat | tee -a "$OUT/$MODE-runner.txt"
    start=$SECONDS
    (cd "$WT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target" cargo build --release --locked) 2>&1 |
        tee "$OUT/control-build.log" | tail -5
    [ "${PIPESTATUS[0]}" = 0 ] || exit 1
    mkdir -p "$HOME/nca127/control"
    install -m 755 "$ROOT/daemon/target/release/nca" "$HOME/nca127/control/nca"
    BIN=$HOME/nca127/control/nca
    echo "control build: $((SECONDS - start)) s" | tee -a "$OUT/$MODE-runner.txt"
fi
echo "binary under this run: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $("$BIN" version 2>&1)" |
    tee -a "$OUT/$MODE-runner.txt"
echo "the workflow's build of the checkout: sha256 $(sha256sum "$(cat "$HOME/nca123/rel/CURRENT")" | cut -d' ' -f1); the shipping binary: $SHIPPING" |
    tee -a "$OUT/$MODE-runner.txt"

bash "$HERE/run.sh" "$MODE" "$BIN"
rc=$?
sleep 2
cp "$FIX_WORK/transcript-$MODE.txt" "$OUT/$MODE.txt"
sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' "$FIX_WORK/fixture.log" \
    >"$OUT/$MODE-fixture.log"
echo "end $(date -u +%FT%TZ) $(uptime), run.sh exit $rc" | tee -a "$OUT/$MODE-runner.txt"
exit "$rc"
