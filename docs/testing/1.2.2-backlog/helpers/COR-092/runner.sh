#!/usr/bin/env bash
# COR-092 on a GitHub-hosted runner, through .github/workflows/record.yml, which has built the release binary of
# the checkout. Usage: runner.sh product|control OUT_DIR [check.py arguments...]
#   product   the fleet of `live prepare && live enroll` on the built binary, then run.sh
#   control   the same on a build of restart-policy.patch
#   gh workflow run record.yml -f record=COR-092 -f ref=pp/COR-092 -f command='sudo apparmor_parser -R
#     /etc/apparmor.d/wg; bash docs/testing/1.2.2-backlog/helpers/COR-092/runner.sh product "$RECORD_OUT"'
set -uo pipefail
mode=${1:?product or control}
mkdir -p "${2:?output directory}"
out=$(cd "$2" && pwd)
shift 2
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "only on a GitHub-hosted runner" >&2; exit 2; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../../.." && pwd)
export LIVE_PREFIX=nca-pp-t10 LIVE_SUBNET_PREFIX=172.31.118 LIVE_CLONE=t10
product_commit=b1995a73780bead7887bb0ba0b4d3241a0c45d4c

{
    echo "mode $mode"
    echo "commit $(git -C "$root" rev-parse HEAD)"
    git -C "$root" fetch -q --depth=1 origin "$product_commit"
    if git -C "$root" diff --quiet "$product_commit" HEAD -- daemon sdk aws-handler rust-toolchain.toml; then
        echo "daemon/, sdk/, aws-handler/ and the toolchain are those of $product_commit"
    else
        echo "DIFFERENT from $product_commit:"
        git -C "$root" diff --stat "$product_commit" HEAD -- daemon sdk aws-handler
    fi
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    python3 --version
    uptime
} 2>&1 | tee "$out/runner.txt"

if [ "$mode" = control ]; then
    git -C "$root" apply "$here/restart-policy.patch" || exit 1
    (cd "$root/daemon" && cargo build --release --locked) >"$out/build-control.log" 2>&1 ||
        { tail -30 "$out/build-control.log"; exit 1; }
    install -m 755 "$root/daemon/target/release/nca" "$RUNNER_TEMP/nca-control"
    git -C "$root" checkout -q -- daemon
    export NCA_BIN=$RUNNER_TEMP/nca-control
fi
echo "binary $(sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" | cut -c1-64) ($mode)" | tee -a "$out/runner.txt"

~/nca123/bin/live prepare && ~/nca123/bin/live enroll || exit 1
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q 'wg could not configure'; then
    echo "runner without WireGuard" | tee -a "$out/runner.txt"
    exit 97
fi
bash "$here/run.sh" "$out" "$@"
