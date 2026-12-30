#!/bin/bash
# bash run.sh BUILD_DIR WP0_FIXTURE STAGE DESKTOP_IMAGE PYTHON WHO. handover.sh starts it and brings the viewer.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common="$here/../VBOX-024"
if [[ $1 == --check ]]; then
    # sysfs must report links from the controller netns. Keep /run shared
    # with systemd for NetworkNamespacePath. XFS is already mounted outside.
    mount --make-rprivate /sys
    mount -t sysfs sysfs /sys
    sed 's/time.monotonic() + 180/time.monotonic() + 600/' "$here/../VBOX-023/fixture.py" >fixture.py
    exec "$2" -I -B -u "$here/check.py"
fi
if [[ $1 != --inside ]]; then
    bin=$(realpath "$1")/target/debug
    proof=$(realpath "$2")
    stage=$(realpath "$3")
    image=$4
    python=$(realpath -s "$5")
    by=$6
    "$python" -I -c 'from playwright.sync_api import sync_playwright; from PIL import Image'
    work=$(mktemp -d /var/tmp/vbox024.XXXXXXXX)/work
    mkdir "$work"
    echo "$by" >"$work/by"
    reg=vbox024-registry-$$
    docker run --pull=never -d --name "$reg" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null
    addr=$(docker port "$reg" 5000/tcp)
    repo=$addr/wp1/base
    echo "$reg" >"$work/registry"
    echo "$repo" >"$work/repository"
    trap 'bash "$common/run.sh" "$work" cleanup' EXIT
    curl -fs --retry 10 --retry-all-errors "http://$addr/v2/" >/dev/null
    docker tag "$image" "$repo:default"
    docker push "$repo:default" >"$work/push.log"
    pin=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$work/push.log" | tail -n 1)
    [[ $pin =~ ^sha256:[0-9a-f]{64}$ ]]
    echo "$repo@$pin" >"$work/image"
    mkdir "$work"/{good,corrupt,untrusted}
    ln -s "$proof/tools" "$work/tools"
    printf '#!/bin/sh\nexport LD_LIBRARY_PATH=%s/tools/usr/lib/x86_64-linux-gnu\nexec %s/tools/usr/sbin/mkfs.xfs "$@"\n' "$work" "$work" >"$work/formatter"
    chmod 700 "$work/formatter"
    "$work/formatter" -V
    bash "$common/prepare.sh" "$work" "$stage" "$bin/nca" "$bin/vbox013" >"$work/build-info"
    git rev-parse HEAD
    uname -mr
    systemctl --version | head -n 1
    docker version --format '{{.Server.Version}}'
    echo "fixture image $pin"
    sha256sum "$bin/vbox013" | cut -d' ' -f1
    (cd "$work" && sha256sum host nca good/nca-linux-amd64 good/nca-sandbox-x86_64.tar.zst)
    (cd "$stage" && sha256sum cloud-hypervisor vmlinux tools.ext4)
    debugfs -R 'cat /nca-guest' "$stage/tools.ext4" 2>/dev/null | sha256sum
    grep -E '^tag now sha256:' "$work/build-info"
    umask 077
    echo "$work" >"$here/.active"
    trap 'rm -f -- "$here/.active"; bash "$common/run.sh" "$work" cleanup' EXIT
    sudo -n unshare --net bash "$here/run.sh" --inside "$work" "$python"
    exit
fi
cd "$2"
export PATH="$PWD/bin:/usr/sbin:/usr/bin:/sbin:/bin" SSL_CERT_FILE="$PWD/ca.crt"
umask 077
mkdir bin ready ready/data
if compgen -G '/run/netns/nca-sb_*' >/dev/null ||
    systemctl is-active --quiet 'nca-sandbox@*.service'; then
    echo 'another cluster owns the first sandbox unit' >&2
    exit 1
fi
truncate -s 32G ready/volume
./formatter -q -m reflink=1 ready/volume
mount -t xfs -o loop,nodev,nosuid ready/volume ready/data
cleanup() {
    for box in ready/data/sandboxes/boxes/sb_*; do
        id=$(basename "$box")
        if [[ $id =~ ^sb_[0-9a-f]{12}$ ]] && systemctl is-active --quiet "nca-sandbox@$id.service"; then
            systemctl stop "nca-sandbox@$id.service"
        fi
    done
    for ns in /run/netns/nca-sb_*; do
        if [[ ${ns##*/} =~ ^nca-sb_[0-9a-f]{12}-[0-9]+$ ]]; then ip netns del "${ns##*/}"; fi
    done
    umount ready/data
}
trap cleanup EXIT
ip link set lo up
ip addr add 10.90.23.1/32 dev lo
ip addr add 10.90.24.1/32 dev lo
ip netns add "vbox009-$$"
ip netns del "vbox009-$$"
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
unshare --mount --propagation unchanged bash "$here/run.sh" --check "$3"
