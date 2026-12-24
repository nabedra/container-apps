#!/usr/bin/env bash
# COR-007 on a GitHub-hosted runner. EXPECTED.md says what is expected.
#
#   run.sh product OUT   the runner half (check.py), then the live half (../check.py on a machine container)
#   run.sh control OUT   the runner half with the build of control.patch
#   run.sh runner OUT    the runner half alone (the rerun after a fault of check.py)
#
# Through .github/workflows/record.yml, which has built the release binary of the checkout:
#   gh workflow run record.yml --ref check/125-COR-007-runner -f record=COR-007 -f ref=check/125-COR-007-runner \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/COR-007/runner/run.sh product "$RECORD_OUT"'
set -uo pipefail
mode=${1:?product, control or runner}
mkdir -p "${2:?output directory}"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../../../../.." && pwd)
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "only on a GitHub-hosted runner: it installs nca on the host" >&2; exit 2; }
product_commit=3b5e15ada0f87cafcbd99911d75ec3fcf58ade64
work=${RUNNER_TEMP:?}/cor007
mkdir -p "$work"
export PYTHONDONTWRITEBYTECODE=1
bin=$root/daemon/target/release/nca
images=(caddy:2.11.3 coredns/coredns:1.13.1 busybox:stable nginx:stable-alpine nginx:mainline-alpine)

{
    echo "commit $(git -C "$root" rev-parse HEAD)"
    git -C "$root" fetch -q --depth=1 origin "$product_commit"
    if git -C "$root" diff --quiet "$product_commit" HEAD -- daemon sdk Cargo.toml rust-toolchain.toml; then
        echo "daemon/, sdk/ and the toolchain are those of $product_commit"
    else
        echo "DIFFERENT from $product_commit:"
        git -C "$root" diff --stat "$product_commit" HEAD -- daemon sdk
    fi
    echo "product binary sha256 $(sha256sum "$bin" | cut -c1-64), $("$bin" --version)"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs"
    docker version --format 'docker {{.Server.Version}}'
    uptime
    df -h /
    echo "programs: $(for p in sudo wg nft ip tcpdump python3; do printf '%s=%s ' "$p" "$(command -v "$p" || echo absent)"; done)"
    echo "modules: $(lsmod | awk '$1 ~ /^(wireguard|vxlan|br_netfilter)$/ {print $1}' | tr '\n' ' ')"
    echo "listening: $(sudo ss -lntuH | awk '{print $5}' | tr '\n' ' ')"
    echo "images as the workflow left them: $(docker image ls --format '{{.Repository}}:{{.Tag}}' | tr '\n' ' ')"
} 2>&1 | tee "$out/runner.txt"

if [ "$mode" = control ]; then
    git -C "$root" apply "$here/control.patch" || exit 1
    (cd "$root/daemon" && cargo build --release --locked) >"$work/build-control.log" 2>&1 ||
        { tail -30 "$work/build-control.log"; exit 1; }
    install -m 755 "$bin" "$work/nca-control"
    git -C "$root" checkout -q -- daemon
    bin=$work/nca-control
    echo "control binary sha256 $(sha256sum "$bin" | cut -c1-64), patch control.patch" | tee -a "$out/runner.txt"
fi

missing=()
command -v wg >/dev/null || missing+=(wireguard-tools)
command -v nft >/dev/null || missing+=(nftables)
command -v tcpdump >/dev/null || missing+=(tcpdump)
if [ ${#missing[@]} -gt 0 ]; then
    sudo apt-get update -qq && sudo apt-get install -y -qq --no-install-recommends "${missing[@]}" >/dev/null || exit 1
    echo "installed before the check: ${missing[*]}" | tee -a "$out/runner.txt"
else
    echo "installed before the check: nothing (wg, nft, tcpdump are on the runner)" | tee -a "$out/runner.txt"
fi

sudo install -m 0755 "$bin" /usr/local/bin/nca
# A fresh runner has none of the images the product runs.
for image in "${images[@]}"; do docker image rm -f "$image" >/dev/null 2>&1; done

echo "== runner half"
rc=0
COR007_WORK=$work timeout 1500 python3 -I "$here/check.py" "$out/runner" || rc=$?
echo "runner half: check.py ended $rc"

echo "== clean the runner"
docker rm -f nca-o3b-client nca-o3b-tracer >/dev/null 2>&1
sudo timeout 300 nca uninstall --purge 2>&1 | tail -n 12
{
    echo "units: $(systemctl list-unit-files 'nca*' --no-legend | tr '\n' ' ')"
    for d in /etc/nca /var/lib/nca; do if sudo test -e "$d"; then echo "$d: present"; else echo "$d: absent"; fi; done
    echo "containers: $(docker ps -a --format '{{.Names}}' | tr '\n' ' ')"
    echo "nft tables of nca: $(sudo nft list tables | grep -i nca | tr '\n' ' ')"
} | tee "$out/runner-after-uninstall.txt"

if [ "$mode" = product ]; then
    echo "== live half: machine 1 of the live cluster, a machine container"
    export FIX_PREFIX=nca-o3b FIX_SUBNET=172.31.164 FIX_WORK=$work/live
    shared=$here/../../shared
    for image in caddy:2.11.3 coredns/coredns:1.13.1 busybox:stable; do
        docker pull -q "$image" >/dev/null || docker pull -q "$image" >/dev/null || rc=1
    done
    # The fixture refuses to start with less than 35 GB free on the laptop's /mnt/c.
    sudo mkdir -p /mnt/c
    df -BG --output=avail /mnt/c | tail -1
    live=0
    if bash "$shared/cluster.sh" machines 1 --binary "$bin"; then
        timeout 900 python3 "$here/../check.py" "$out/live-m1" || live=$?
    else
        live=1
        tail -n 30 "$FIX_WORK/fixture.log"
    fi
    echo "live half: ended $live"
    [ -f "$out/live-m1/journal-nca.txt" ] && gzip -f "$out/live-m1/journal-nca.txt"
    bash "$shared/cluster.sh" down || live=1
    [ "$live" = 0 ] || rc=$live
fi
exit "$rc"
