#!/usr/bin/env bash
# VLINK-001, final round, on a GitHub-hosted runner through .github/workflows/record.yml.
#   runner.sh check OUT      the whole record on the release binary the workflow built, the cluster
#                            without a link of (4), and the machine with the firmware left visible
#   runner.sh control OUT    builds control.patch on the runner and runs the control on it
# It only prepares what the runner lacks and calls check.py. EXPECTED.md says what is expected.
set -uo pipefail
MODE=${1:?check or control} OUT=${2:?output directory}
[ "$MODE" = check ] || [ "$MODE" = control ] || exit 2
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

# The firmware of the runner's virtual machine. Values that identify it (the board asset tag on AWS,
# the serial number, the UUID) are only tested, never printed.
firmware_of_the_runner() {
    local d=/sys/class/dmi/id f value
    for f in sys_vendor bios_vendor product_name bios_version; do
        echo "runner firmware, $f: $(cat $d/$f 2>/dev/null)"
    done
    case $(cat $d/chassis_asset_tag 2>/dev/null) in
    7783-7084-3265-9085-8269-3286-77) echo "runner firmware, chassis_asset_tag: the fixed tag of Azure" ;;
    "Amazon EC2") echo "runner firmware, chassis_asset_tag: Amazon EC2" ;;
    "") echo "runner firmware, chassis_asset_tag: empty" ;;
    *) echo "runner firmware, chassis_asset_tag: another value" ;;
    esac
    value=$(cat $d/board_asset_tag 2>/dev/null)
    if [[ $value =~ ^i-([0-9a-f]{8}|[0-9a-f]{17})$ ]]; then value=yes; else value=no; fi
    echo "runner firmware, board_asset_tag has the form of an instance ID: $value"
    value=$(sudo cat $d/product_serial 2>/dev/null)
    if [[ $value == GoogleCloud-* ]]; then value=yes; else value=no; fi
    echo "runner firmware, product_serial starts GoogleCloud-: $value"
    value=$(sudo cat $d/product_uuid 2>/dev/null)
    value=${value,,}
    value=${value%%-*}
    if [[ $value == ec2* || $value =~ ^....2.ec$ ]]; then value=yes; else value=no; fi
    echo "runner firmware, product_uuid starts ec2 (either byte order): $value"
    echo "runner, /sys/hypervisor/uuid: $([ -e /sys/hypervisor/uuid ] && echo present || echo absent)"
}

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    echo "free where the fixture looks: $(df -BG --output=avail /mnt/c | tail -1 | tr -d ' ')"
    docker version --format 'docker {{.Server.Version}}'
    python3 --version
    echo "AppArmor on the host: $(sudo grep -s '^wg ' /sys/kernel/security/apparmor/profiles || echo 'no wg profile')"
    firmware_of_the_runner
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | wc -l)"
    echo "of them outside docs/: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | grep -vc '^docs/')"
} 2>&1 | tee "$OUT/$MODE-runner.txt"

# run MODE PREFIX BINARY: one mode of check.py; its results go to OUT/MODE.
run() {
    local mode=$1 prefix=$2 binary=$3
    echo "== $mode: start $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/$MODE-runner.txt"
    echo "== $mode: binary sha256 $(sha256sum "$binary" | cut -d' ' -f1), $("$binary" version 2>&1)" |
        tee -a "$OUT/$MODE-runner.txt"
    timeout -s INT "${LIMIT:-1800}" python3 -B "$HERE/check.py" "$mode" "$binary"
    echo "== $mode: check.py ended $? at $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/$MODE-runner.txt"
    mkdir -p "$OUT/$mode"
    cp -r "$HOME/nca127/live-$prefix/vl1/." "$OUT/$mode/"
}

BIN=$(cat "$HOME/nca123/rel/CURRENT")
echo "built binary: $(stat -c %s "$BIN") bytes, sha256 $(sha256sum "$BIN" | cut -d' ' -f1); the shipping binary's" \
    "sha256 is $SHIPPING; the same: $([ "$(sha256sum "$BIN" | cut -d' ' -f1)" = "$SHIPPING" ] && echo yes || echo no)" |
    tee -a "$OUT/$MODE-runner.txt"
if [ "$MODE" = check ]; then
    LIMIT=2400 run check nca-l1 "$BIN"
    LIMIT=600 run unlinked nca-l1b "$BIN"
    for tag in linked-1 linked-2 linked-late; do
        python3 -B "$HERE/check.py" compare "$HOME/nca127/live-nca-l1b/vl1/listening-unlinked" \
            "$HOME/nca127/live-nca-l1/vl1/listening-$tag" >"$OUT/compare-unlinked-$tag.json"
        echo "== listening sockets, without a link against $tag: $(tr -d ' \n' <"$OUT/compare-unlinked-$tag.json")" |
            tee -a "$OUT/$MODE-runner.txt"
    done
    LIMIT=600 run visible nca-l1v "$BIN"
else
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
    echo "control build: $((SECONDS - start)) s" | tee -a "$OUT/$MODE-runner.txt"
    run control nca-l1c "$HOME/nca127/control/nca"
fi
left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c '^nca-l1')
echo "end $(date -u +%FT%TZ) $(uptime); Docker objects left with prefix nca-l1: $left" | tee -a "$OUT/$MODE-runner.txt"
exit 0
