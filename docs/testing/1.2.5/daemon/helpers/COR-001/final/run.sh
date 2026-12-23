#!/usr/bin/env bash
# COR-001 on the commit that ships, with a GitHub-hosted runner itself as the host (see EXPECTED.md).
# Made from ../run.sh. It records; it decides nothing.
#   run.sh product OUT    host A (the runner as it is), then host B (the runner with wireguard-tools)
#   run.sh control OUT    host C (a runner of its own, with wireguard-tools, the build of ../control.patch)
# Through .github/workflows/record.yml:
#   gh workflow run record.yml --ref final/COR-001 -f record=COR-001 -f ref=final/COR-001 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/COR-001/final/run.sh product "$RECORD_OUT"'
set -uo pipefail
mode=${1:?product or control}
mkdir -p "${2:?output directory}"
OUT=$(realpath "$2")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
F=982a4fc9
[ "$mode" = product ] || [ "$mode" = control ] || { echo "product or control" >&2; exit 2; }
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner: it sets up NCA on this host" >&2; exit 2; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
note() { echo "$(date -u +%H:%M:%SZ) $* | $(uptime)" | tee -a "$OUT/times.txt"; }

quiet_load() { # label: load below 8, checked every 30 s up to 30 minutes
    local i
    for i in $(seq 60); do
        awk '{ exit !($1 < 8) }' /proc/loadavg && { note "$1: load below 8"; return 0; }
        sleep 30
    done
    note "$1: load NOT below 8 after 30 minutes, running anyway"
}

{
    echo "run: ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    echo "runner: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $(nproc) CPUs, $RUNNER_ENVIRONMENT, image ${ImageOS:-?} ${ImageVersion:-?}"
    echo "PID 1: $(cat /proc/1/comm); $(systemctl --version | head -1); is-system-running: $(systemctl is-system-running || true)"
    git -C "$ROOT" cat-file -e "$F^{commit}" 2>/dev/null || git -C "$ROOT" fetch -q origin "$(git -C "$ROOT" rev-parse HEAD)" --depth=300
    echo "commit built: $(git -C "$ROOT" rev-parse HEAD)"
    if git -C "$ROOT" cat-file -e "$F^{commit}" 2>/dev/null; then
        echo "product files that differ from $F: [$(git -C "$ROOT" diff --name-only "$F" HEAD -- daemon sdk scripts aws-handler | tr '\n' ' ')]"
    else
        echo "product files that differ from $F: NOT READ (commit not in the checkout)"
    fi
    echo "AppArmor profile of wg loaded: $(sudo grep -c '^wg (' /sys/kernel/security/apparmor/profiles) "
    echo "modules loaded by the workflow's host.sh or the image: $(lsmod | awk '{print $1}' | grep -xE 'wireguard|vxlan|br_netfilter' | tr '\n' ' ')"
    echo "wg on the image: $(sudo sh -c 'command -v wg' || echo absent)"
    echo "daemon.json before: $(sudo sha256sum /etc/docker/daemon.json 2>/dev/null | cut -c1-64)"
} 2>&1 | tee "$OUT/runner.log"

# The workflow preloads images for other checks; a host with only Docker holds none.
{
    echo "images before: $(docker image ls --format '{{.Repository}}:{{.Tag}}' | tr '\n' ' ')"
    docker image prune -af | tail -1
    echo "images after: $(docker image ls -q | wc -l); containers: $(docker ps -aq | wc -l)"
} 2>&1 | tee -a "$OUT/runner.log"

built=$(cat "$HOME/nca123/rel/CURRENT")
echo "product binary: sha256 $(sha256sum "$built" | cut -c1-64), $(stat -c %s "$built") bytes, $("$built" version)" | tee -a "$OUT/runner.log"
binary=$built
if [ "$mode" = control ]; then
    wt=${RUNNER_TEMP:?}/cor001-control
    git -C "$ROOT" worktree add -q --detach "$wt" HEAD || exit 1
    git -C "$wt" apply -v "$HERE/../control.patch" 2>&1 | tee -a "$OUT/runner.log"
    git -C "$wt" diff | tee "$OUT/control-applied.diff"
    [ -s "$OUT/control-applied.diff" ] || { echo "control patch changed nothing" >&2; exit 1; }
    start=$SECONDS
    (cd "$wt/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target" cargo build --release --locked) >"$OUT/control-build.log" 2>&1 ||
        { tail -30 "$OUT/control-build.log"; exit 1; }
    mkdir -p "$HOME/cor001-bin"
    binary=$HOME/cor001-bin/nca-control
    install -m 0755 "$ROOT/daemon/target/release/nca" "$binary"
    echo "control binary: built in $((SECONDS - start)) s, sha256 $(sha256sum "$binary" | cut -c1-64), $("$binary" version)" | tee -a "$OUT/runner.log"
fi
sudo install -m 0755 "$binary" /usr/local/bin/nca

journal() {
    sudo journalctl -u nca --no-pager -o short-precise 2>&1 | redact >"$OUT/journal-runner.log" || true
}
trap journal EXIT

host() { # LETTER
    quiet_load "host $1"
    note "host $1 (the runner) starts"
    timeout 600 sudo -H bash "$HERE/inhost.sh" "$(id -un)" </dev/null 2>&1 | redact | tee "$OUT/$1.log"
    note "host $1 (the runner) ends"
}

later_check() { # LETTER: the part of the committed reboot_check that needs no reboot
    {
        echo "== 60 s and more after nca setup: containers"
        sleep 45
        docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'
        echo "nca.alloc: $(docker ps --filter label=nca.alloc -q | wc -l)"
        echo "unit: $(systemctl is-active nca) / $(systemctl is-enabled nca 2>&1)"
        if [ "$1" = B ]; then
            echo "== kill -9 of the daemon"
            old=$(systemctl show -p MainPID --value nca)
            sudo kill -9 "$old"
            begin=$SECONDS new=0
            while [ $((SECONDS - begin)) -lt 30 ]; do
                new=$(systemctl show -p MainPID --value nca)
                [ "$new" != 0 ] && [ "$new" != "$old" ] && sudo test -S /run/nca/nca.sock && break
                sleep 1
            done
            echo "PID $old -> $new after $((SECONDS - begin)) s; is-active $(systemctl is-active nca); NRestarts $(systemctl show -p NRestarts --value nca)"
            sleep 5
        fi
        echo '$ sudo nca cluster status'
        sudo nca cluster status 2>&1
        echo "exit $?"
        echo "daemon.json now: $(sudo sha256sum /etc/docker/daemon.json 2>/dev/null | cut -c1-64)"
    } 2>&1 | redact | tee "$OUT/$1-later.log"
}

install_wg() {
    {
        echo '$ sudo apt-get install -y --no-install-recommends wireguard-tools'
        sudo apt-get update -qq && sudo apt-get install -y --no-install-recommends wireguard-tools
        echo "exit $?"
        echo "wg: $(sudo sh -c 'command -v wg' || echo absent); AppArmor profile of wg loaded: $(sudo grep -c '^wg (' /sys/kernel/security/apparmor/profiles)"
    } 2>&1 | tee "$OUT/wg-install.log"
}

if [ "$mode" = product ]; then
    if sudo sh -c 'command -v wg' >/dev/null; then
        sudo dpkg --purge wireguard-tools 2>&1 | tee "$OUT/A-purge.log"
    fi
    host A
    echo "daemon.json after A: $(sudo sha256sum /etc/docker/daemon.json 2>/dev/null | cut -c1-64)" | tee -a "$OUT/runner.log"
    install_wg
    host B
    later_check B
else
    install_wg
    host C
    later_check C
fi
note "parts done"
