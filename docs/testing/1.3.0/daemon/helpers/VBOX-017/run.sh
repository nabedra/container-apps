#!/bin/bash
# Usage: bash run.sh BUILD_DIR WP0_FIXTURE STAGE FOUR_CPUS
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common="$here/../VBOX-024"
if [[ $1 == --kvm-only ]]; then
    bin=$(realpath "$2")/target/debug
    work=$(mktemp -d /var/tmp/vbox017.XXXXXXXX)
    trap '[[ $work =~ ^/var/tmp/vbox017\.[a-zA-Z0-9]{8}$ ]] && sudo -n rm -rf -- "$work"' EXIT
    git rev-parse HEAD
    uname -mr
    ln -s "$bin/nca" "$work/nca"
    ln -s "$bin/vbox017" "$work/host"
    cd "$work"
    sha256sum nca host
    sudo -n unshare --net bash -eu -s "$here" <<'KVM'
ip link set lo up
ip addr add 10.90.17.1/32 dev lo
python3 -I -u "$1/check.py" --kvm-only
KVM
    exit
fi
if [[ $1 != --inside ]]; then
    bin=$(realpath "$1")/target/debug
    work=$(mktemp -d /var/tmp/vbox024.XXXXXXXX)/work
    trap 'bash "$common/run.sh" "$work" cleanup' EXIT
    bash "$common/image.sh" "$work" "$2"
    bash "$common/prepare.sh" "$work" "$3" "$bin/nca" "$bin/vbox017" >"$work/build-info"
    git rev-parse HEAD
    uname -mr
    systemctl --version | head -1
    docker version --format '{{.Server.Version}}'
    (cd "$work" && sha256sum nca host good/nca-sandbox-x86_64.tar.zst)
    sudo -n unshare --net bash "$here/run.sh" --inside "$work" "$4"
    exit
fi
cd "$2"
export CPUS=$3
export SSL_CERT_FILE="$PWD/ca.crt"
umask 077
mkdir bin ready ready/data
ln -s "$PWD/formatter" bin/mkfs.xfs
truncate -s 16G ready/volume
./formatter -q -m reflink=1 ready/volume
mount -t xfs -o loop,nodev,nosuid ready/volume ready/data
cleanup() {
    for box in ready/data/sandboxes/boxes/sb_*; do
        id=$(basename "$box")
        if [[ $id =~ ^sb_[0-9a-f]{12}$ ]] && systemctl is-active --quiet "nca-sandbox@$id.service"; then
            systemctl stop "nca-sandbox@$id.service"
        fi
    done
    umount ready/data
}
trap cleanup EXIT
ip link set lo up
for ip in 10.90.17.1 10.90.17.2 10.90.24.1; do ip addr add "$ip/32" dev lo; done
python3 -I -u "$here/check.py"
