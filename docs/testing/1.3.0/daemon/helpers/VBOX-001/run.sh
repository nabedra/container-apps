#!/bin/bash
# bash run.sh BUILD_DIR WP0_FIXTURE STAGE DEFAULT_IMAGE [rehearse]
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common="$here/../VBOX-024"
if [[ $1 == --check ]]; then
    # sysfs must report links from the controller netns. Keep /run shared
    # with systemd for NetworkNamespacePath. XFS is already mounted outside.
    mount --make-rprivate /sys
    mount -t sysfs sysfs /sys
    exec python3 -I -B -u "$here/check.py" "$2"
fi
if [[ $1 != --inside ]]; then
    bin=$(realpath "$1")/target/release
    proof=$(realpath "$2")
    stage=$(realpath "$3")
    image=$4
    mode=${5:-count}
    [[ $mode =~ ^(count|rehearse)$ ]]
    work=$(mktemp -d /var/tmp/vbox024.XXXXXXXX)/work
    mkdir "$work"
    reg=vbox024-registry-$$
    docker run --pull=never -d --name "$reg" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null
    addr=$(docker port "$reg" 5000/tcp)
    repo=$addr/wp1/base
    echo "$reg" >"$work/registry"
    echo "$repo" >"$work/repository"
    cleanup() {
        if [[ -n ${slow:-} ]]; then kill "$slow"; fi
        docker rm vbox001-cold >/dev/null 2>&1 || true
        bash "$common/run.sh" "$work" cleanup
    }
    trap cleanup EXIT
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
    bash "$common/prepare.sh" "$work" "$stage" "$bin/nca" "$bin/vbox001" >"$work/build-info"
    git rev-parse HEAD
    uname -mr
    systemctl --version | head -n 1
    docker version --format '{{.Server.Version}}'
    echo "default image $image $pin"
    (cd "$work" && sha256sum host good/nca-linux-amd64 good/nca-sandbox-x86_64.tar.zst)
    # Docker runs this one inside the guest, which stays offline for it.
    docker save hello-world:latest -o "$work/hello-world.tar"
    # The control's image has one layer nobody has seen before.
    docker create --name vbox001-cold busybox:latest /bin/sh >/dev/null
    printf 'slow\n' >"$work/cold"
    docker cp "$work/cold" vbox001-cold:/cold
    docker export vbox001-cold >"$work/cold.tar"
    (cd "$work" && exec python3 -I -B "$here/registry.py") &
    slow=$!
    for _ in {1..100}; do test -s "$work/control" || sleep .1; done
    curl -fsS "http://$(cut -d/ -f1 "$work/control")/v2/" >/dev/null
    sudo -n unshare --net bash "$here/run.sh" --inside "$work" "$mode"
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
# The controller must first see a machine without this program.
if command -v mkfs.xfs; then exit 1; fi
truncate -s 210G ready/volume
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
ip netns add "vbox001-$$"
ip netns del "vbox001-$$"
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
unshare --mount --propagation unchanged bash "$here/run.sh" --check "$3"
