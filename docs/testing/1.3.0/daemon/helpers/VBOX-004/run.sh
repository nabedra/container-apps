#!/bin/bash
# bash run.sh BUILD_DIR WP0_FIXTURE STAGE IMAGE fork|control [--copies N --forks N]. record.sh runs both.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common="$here/../VBOX-024"
if [[ $1 == --check ]]; then
    # sysfs must report links from the controller netns. Keep /run shared
    # with systemd for NetworkNamespacePath. XFS is already mounted outside.
    mount --make-rprivate /sys
    mount -t sysfs sysfs /sys
    mount -t cgroup2 cgroup2 /sys/fs/cgroup
    # A desktop image takes longer than the 180 s of the shared fixture.
    sed 's/time.monotonic() + 180/time.monotonic() + 600/' "$here/../VBOX-023/fixture.py" >fixture.py
    grep -q '+ 600$' fixture.py
    exec python3 -I -B -u "$here/check.py" "${@:2}"
fi
if [[ $1 != --inside ]]; then
    bin=$(realpath "$1")/target/debug
    proof=$(realpath "$2")
    stage=$(realpath "$3")
    image=$4
    mode=$5
    out=${RECORD_OUT:-$(mktemp -d)}/$mode
    work=$(mktemp -d /var/tmp/vbox024.XXXXXXXX)/work
    mkdir "$work"
    reg=vbox024-registry-$$
    docker run --pull=never -d --name "$reg" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null
    addr=$(docker port "$reg" 5000/tcp)
    repo=$addr/wp1/base
    echo "$reg" >"$work/registry"
    echo "$repo" >"$work/repository"
    trap 'bash "$common/run.sh" "$work" cleanup' EXIT
    curl -fs --retry 10 --retry-all-errors --retry-delay 1 "http://$addr/v2/" >/dev/null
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
    echo "== $mode, commit $(git rev-parse HEAD)"
    uname -mr
    systemctl --version | head -n 1
    echo "docker $(docker version --format '{{.Server.Version}}'), $(nproc) CPUs, $(grep MemTotal /proc/meminfo)"
    echo "fixture image $image $pin"
    (cd "$bin" && sha256sum nca vbox013)
    (cd "$work" && sha256sum host good/nca-linux-amd64 good/nca-sandbox-x86_64.tar.zst)
    (cd "$stage" && sha256sum cloud-hypervisor vmlinux tools.ext4)
    sha256sum <"$stage/cloud-hypervisor" | cut -d' ' -f1 >"$work/engine"
    echo "nca-guest $(debugfs -R 'cat /nca-guest' "$stage/tools.ext4" 2>/dev/null | sha256sum)"
    ls -l /dev/kvm /dev/net/tun
    sudo -n unshare --net bash "$here/run.sh" --inside "$work" "$mode" "$out" "${@:6}"
    exit
fi
cd "$2"
export PATH="$PWD/bin:/usr/sbin:/usr/bin:/sbin:/bin" SSL_CERT_FILE="$PWD/ca.crt"
umask 077
export ORIGIN=vbox004-origin-$$
mkdir bin ready ready/data
if compgen -G '/run/netns/nca-sb_*' >/dev/null ||
    systemctl is-active --quiet 'nca-sandbox@*.service'; then
    echo 'another cluster owns the first sandbox unit' >&2
    exit 1
fi
# Sparse. Six disks of 8 GiB, a saved memory of 2 GiB for each fork, and the default image.
truncate -s 120G ready/volume
./formatter -q -m reflink=1 ready/volume
mount -t xfs -o loop,nodev,nosuid ready/volume ready/data
cleanup() {
    set +e
    for box in ready/data/sandboxes/boxes/sb_*; do
        id=$(basename "$box")
        if [[ $id =~ ^sb_[0-9a-f]{12}$ ]] && systemctl is-active --quiet "nca-sandbox@$id.service"; then
            systemctl stop "nca-sandbox@$id.service"
        fi
    done
    for ns in /run/netns/nca-sb_*; do
        if [[ ${ns##*/} =~ ^nca-sb_[0-9a-f]{12}-[0-9]+$ ]]; then ip netns del "${ns##*/}"; fi
    done
    ip netns del "$ORIGIN"
    umount ready/data
}
trap cleanup EXIT
ip link set lo up
ip addr add 10.90.23.1/32 dev lo
ip addr add 10.90.24.1/32 dev lo
# Where the heartbeat arrives. A public-looking address one hop away, without a default route.
ip netns add "$ORIGIN"
ip -n "$ORIGIN" link set lo up
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
ip link add outside type veth peer name origin netns "$ORIGIN"
ip addr add 10.95.0.1/24 dev outside
ip link set outside up
ip -n "$ORIGIN" addr add 10.95.0.2/24 dev origin
ip -n "$ORIGIN" link set origin up
ip -n "$ORIGIN" addr add 11.55.0.1/32 dev lo
ip route add 11.55.0.1/32 via 10.95.0.2
sysctl -qw net.ipv4.ip_forward=1
unshare --mount --propagation unchanged bash "$here/run.sh" --check "${@:3}"
