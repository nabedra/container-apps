#!/usr/bin/env bash
# IDM-001, final round on the commit that ships, on a GitHub-hosted runner. See EXPECTED.md.
#   run.sh host OUT         the committed runner check: `sudo nca setup` run again and again on the runner
#   run.sh containers OUT   the committed check on machine containers (m1, m2 and m3 joined to it)
#   run.sh control OUT      builds the control once; runs it on a machine container, then on the runner
#
# Through .github/workflows/record.yml:
#   gh workflow run record.yml --ref final/IDM-001 -f record=IDM-001 -f ref=final/IDM-001 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/IDM-001/final/run.sh host "$RECORD_OUT"'
set -euo pipefail
mode=${1:?host, containers or control}
mkdir -p "${2:?output directory}"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
helpers=$(cd "$here/.." && pwd)
root=$(cd "$here/../../../../../../.." && pwd)
product_sha=982a4fc91a42772c5fa132d4d274b8cabb553455
shipping=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
[ "$mode" = host ] || [ "$mode" = containers ] || [ "$mode" = control ] || { echo "host, containers or control" >&2; exit 2; }
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner: it sets up NCA on this host" >&2; exit 2; }
export PYTHONDONTWRITEBYTECODE=1

echo "RESULT runner: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $(nproc) CPUs, RUNNER_ENVIRONMENT=$RUNNER_ENVIRONMENT, image ${ImageOS:-?} ${ImageVersion:-?}"
echo "RESULT runner: PID 1 is $(ps -p 1 -o comm=), $(systemctl --version | head -1), is-system-running: $(systemctl is-system-running || true), docker $(docker version --format '{{.Server.Version}}')"
echo "RESULT run: ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
git -C "$root" cat-file -e "$product_sha^{commit}" 2>/dev/null || git -C "$root" fetch -q --depth=1 origin "$product_sha"
echo "RESULT commit built: $(git -C "$root" rev-parse HEAD); files that differ from $product_sha outside docs/: [$(git -C "$root" diff --name-only "$product_sha" HEAD -- . ':!docs' | tr '\n' ' ')]"

built=$(cat "$HOME/nca123/rel/CURRENT")
sum=$(sha256sum "$built" | cut -c1-64)
echo "RESULT product binary: $(stat -L -c %s "$built") bytes, sha256 $sum, $("$built" version); the shipping build's: $([ "$sum" = "$shipping" ] && echo "the same" || echo "another ($shipping)")"

redact() {
    sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'
}

build_control() {
    local wt=${RUNNER_TEMP:?}/idm001-control start=$SECONDS
    git -C "$root" worktree add -q --detach "$wt" HEAD
    git -C "$wt" apply "$helpers/runner/control.patch"
    git -C "$wt" diff --stat
    (cd "$wt/daemon" && CARGO_TARGET_DIR="$root/daemon/target" cargo build --release --locked) >"$out/build-control.log" 2>&1 ||
        { tail -30 "$out/build-control.log"; exit 1; }
    mkdir -p "$HOME/idm001-bin"
    install -m 0755 "$root/daemon/target/release/nca" "$HOME/idm001-bin/nca-control"
    echo "RESULT control binary: built in $((SECONDS - start)) s, sha256 $(sha256sum "$HOME/idm001-bin/nca-control" | cut -c1-64), $("$HOME/idm001-bin/nca-control" version)"
}

# ../check.py (mode product or control) on the fixture's machine containers; then their journals, and down.
on_containers() { # mode binary
    local m=$1 binary=$2 rc=0 work=$HOME/nca127/live-nca-o5 name
    [ -d /mnt/c ] || sudo mkdir -p /mnt/c
    command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null
    mkdir -p "$HOME/nca127"
    python3 -I -B "$helpers/check.py" "$m" "$binary" "$out/containers-$m" || rc=$?
    for name in $(docker ps -a --format '{{.Names}}' | grep -E '^nca-o5-m[0-9]+$' | sort); do
        timeout 60 docker exec "$name" journalctl -u nca -u nca-update-guard --no-pager -o short-precise 2>&1 |
            redact >"$out/containers-$m/journal-${name#nca-o5-}.log" || true
    done
    if [ -f "$work/fixture.log" ]; then redact <"$work/fixture.log" >"$out/containers-$m/fixture.log"; fi
    FIX_PREFIX=nca-o5 FIX_SUBNET=172.31.166 bash "$helpers/../shared/cluster.sh" down || rc=1
    echo "RESULT containers $m: check.py and clean-up ended $rc; Docker objects left with prefix nca-o5: $({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c '^nca-o5-' || true)"
    return "$rc"
}

# ../runner/check.py on the runner itself, as ../runner/run.sh does it.
on_host() { # mode binary
    local m=$1 binary=$2 rc=0
    local missing=() pair
    for pair in wg:wireguard-tools nft:nftables ip:iproute2 sqlite3:sqlite3 openssl:openssl; do
        if sudo sh -c "command -v ${pair%:*}" >/dev/null; then
            echo "RESULT runner program ${pair%:*}: present on the image"
        else
            echo "RESULT runner program ${pair%:*}: missing, installing ${pair#*:}"
            missing+=("${pair#*:}")
        fi
    done
    if [ ${#missing[@]} -gt 0 ]; then
        sudo apt-get update -qq
        sudo apt-get install -y -qq --no-install-recommends "${missing[@]}" >/dev/null
    fi
    sudo install -m 0755 "$binary" /usr/local/bin/nca

    # The app image, from a registry on the runner: no pull from outside during a counted part.
    docker run -d --name idm001-registry -p 127.0.0.1:5000:5000 registry:2.8.3 >/dev/null
    timeout 60 sh -c 'until curl -fsS --noproxy "*" http://127.0.0.1:5000/v2/ >/dev/null 2>&1; do sleep 1; done'
    docker tag busybox:stable 127.0.0.1:5000/live/busybox:stable
    docker push -q 127.0.0.1:5000/live/busybox:stable >/dev/null

    mkdir -p "$out/host-$m"
    python3 -I -B "$helpers/runner/check.py" "$m" "$binary" "$out/host-$m" || rc=$?
    sudo journalctl -u nca -u nca-update-guard --no-pager -o short-precise 2>&1 | redact >"$out/host-$m/journal-runner.log" || true
    return "$rc"
}

case $mode in
host) on_host product "$built" ;;
containers) on_containers product "$built" ;;
control)
    build_control
    rc=0
    on_containers control "$HOME/idm001-bin/nca-control" || rc=$?
    on_host control "$HOME/idm001-bin/nca-control" || rc=$?
    exit "$rc"
    ;;
esac
