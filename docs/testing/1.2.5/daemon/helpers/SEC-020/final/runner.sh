#!/usr/bin/env bash
# SEC-020, final round, on a GitHub-hosted runner through .github/workflows/record.yml. EXPECTED.md says
# what is expected; this only prepares what the runner lacks and calls the check's scripts.
#   runner.sh product OUT   the live check (3 machine containers), the same-line probe, the install smoke
#   runner.sh control OUT   builds flush-ruleset.patch on the runner; the live control and the smoke control
#
#   gh workflow run record.yml --ref final/SEC-020 -f record=SEC-020 -f ref=final/SEC-020 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/SEC-020/final/runner.sh product "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?product or control}
[ "$MODE" = product ] || [ "$MODE" = control ] || exit 2
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner: it sets up NCA on this host" >&2; exit 2; }
mkdir -p "${2:?output directory}"
OUT=$(cd "$2" && pwd)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPING=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
export PYTHONDONTWRITEBYTECODE=1

# What the check expects of the laptop: the fixture reads the free space of /mnt/c (a runner has none, so the
# figure is that of the runner's disk), and run.sh asks ~/nca127/bin/quiet and ~/nca127/bin/clusters (nothing
# holds a runner, and no other cluster runs on it).
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
mkdir -p "$HOME/nca127/bin"
printf '#!/bin/sh\nexit 0\n' >"$HOME/nca127/bin/quiet"
printf '#!/bin/sh\necho 0\n' >"$HOME/nca127/bin/clusters"
chmod 755 "$HOME/nca127/bin/quiet" "$HOME/nca127/bin/clusters"
missing=()
command -v bc >/dev/null || missing+=(bc)
sudo sh -c 'command -v wg' >/dev/null || missing+=(wireguard-tools)
if [ ${#missing[@]} -gt 0 ]; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq --no-install-recommends "${missing[@]}" >/dev/null
fi
# The legacy firewall of the machine containers and of the host.
for module in ip_tables iptable_filter ip6_tables ip6table_filter; do
    sudo modprobe "$module" || echo "modprobe $module failed"
done

{
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    echo "start $(date -u +%FT%TZ) $(uptime)"
    grep PRETTY_NAME /etc/os-release
    echo "image ${ImageOS:-?} ${ImageVersion:-?}"
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    echo "free where the fixture looks: $(df -BG --output=avail /mnt/c | tail -1 | tr -d ' ')"
    docker version --format 'docker {{.Server.Version}}'
    sudo iptables --version
    sudo iptables-legacy --version
    sudo nft --version
    python3 --version
    echo "firmware vendor: $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null)"
    echo "AppArmor on the host: $(sudo grep -s '^wg ' /sys/kernel/security/apparmor/profiles || echo 'no wg profile')"
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | wc -l)"
    echo "of them outside docs/: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD | grep -vc '^docs/')"
} 2>&1 | tee "$OUT/$MODE-runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
sha=$(sha256sum "$BIN" | cut -d' ' -f1)
echo "built binary: $(stat -c %s "$BIN") bytes, sha256 $sha, $("$BIN" version); the shipping binary's sha256 is" \
    "$SHIPPING; the same: $([ "$sha" = "$SHIPPING" ] && echo yes || echo no)" | tee -a "$OUT/$MODE-runner.txt"

worst=0
# part NAME COMMAND...: one part of the check, its console kept and its exit status written down.
part() {
    local name=$1 rc
    shift
    echo "== $name: start $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/$MODE-runner.txt"
    "$@" 2>&1 | tee "$OUT/$name.console.txt"
    rc=${PIPESTATUS[0]}
    echo "== $name: end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/$MODE-runner.txt"
    echo "$name exit $rc" | tee -a "$OUT/$MODE-runner.txt"
    [ "$rc" = 0 ] || worst=1
}

smoke() { # binary mode
    sudo install -m 0755 "$1" /usr/local/bin/nca
    # GITHUB_ACTIONS emptied: the script would print the key in a `::add-mask::` line, which this workflow
    # keeps in check.log. The key is then never printed.
    env GITHUB_ACTIONS= SMOKE_OUT="$OUT/smoke-$2" PRODUCT_DIR="$ROOT" timeout -s INT 900 \
        python3 -B "$HERE/smoke/smoke.py" "$2"
    local rc=$?
    sudo journalctl -u nca --no-pager -o short-precise >"$OUT/smoke-$2/journal.log" 2>&1 || true
    sudo systemctl stop nca 2>/dev/null || true
    return "$rc"
}

if [ "$MODE" = product ]; then
    part live-product timeout -s INT 1500 bash "$HERE/run.sh" product "$BIN" "$OUT/live-product"
    mkdir -p "$OUT/same-line"
    part same-line timeout -s INT 900 bash "$HERE/same_line_probe.sh" "$BIN" "$OUT/same-line"
    part smoke-product smoke "$BIN" product
else
    WT=$HOME/nca127/wt-control
    git -C "$ROOT" worktree add -q --detach "$WT" HEAD || exit 1
    git -C "$WT" apply "$HERE/flush-ruleset.patch" || exit 1
    git -C "$WT" diff --stat | tee -a "$OUT/$MODE-runner.txt"
    start=$SECONDS
    (cd "$WT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target" cargo build --release --locked) 2>&1 |
        tee "$OUT/control-build.log" | tail -5
    [ "${PIPESTATUS[0]}" = 0 ] || exit 1
    mkdir -p "$HOME/nca127/control"
    install -m 755 "$ROOT/daemon/target/release/nca" "$HOME/nca127/control/nca"
    CTL=$HOME/nca127/control/nca
    echo "control build: $((SECONDS - start)) s, sha256 $(sha256sum "$CTL" | cut -d' ' -f1)" | tee -a "$OUT/$MODE-runner.txt"
    part live-control timeout -s INT 900 bash "$HERE/run.sh" control "$CTL" "$OUT/live-control"
    part smoke-control smoke "$CTL" control
fi

left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c '^nca-o8')
echo "end $(date -u +%FT%TZ) $(uptime); Docker objects left with prefix nca-o8: $left" | tee -a "$OUT/$MODE-runner.txt"
# Nothing that looks like a credential is uploaded.
find "$OUT" -type f ! -name '*.gz' -exec sudo sed -i -E \
    's/nca_v1\.[A-Za-z0-9_.=-]{16,}/<admin key>/g; s/ncal_[A-Za-z0-9_-]{16,}/<link token>/g; s/ncaj_[A-Za-z0-9_=-]{16,}/<join token>/g' {} +
exit "$worst"
