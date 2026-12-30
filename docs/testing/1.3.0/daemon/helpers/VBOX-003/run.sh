#!/bin/bash
# bash run.sh BUILD_DIR WP0_FIXTURE STAGE PYTHON_IMAGE [all|rehearse|wakes|wakes-rehearse]
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common="$here/../VBOX-024"
if [[ $1 == --check ]]; then
    # Keep systemd's view of /run/netns and the VM cgroup counters.
    mount --make-private /
    mount --make-private /run
    mount --make-rprivate /sys
    mkdir cgroups
    mount --bind /sys/fs/cgroup cgroups
    mount -t sysfs sysfs /sys
    mount --bind cgroups /sys/fs/cgroup
    test -r /sys/fs/cgroup/cpu.stat
    for target in /etc/systemd/system /usr/local /var/lib /run/nca-ingress; do
        mount -t tmpfs -o mode=0700 tmpfs "$target"
    done
    mkdir -p /var/lib/nca-ingress
    # Ingress uses inherited sockets on this private loopback. Keep the
    # daemon from enabling ingress units on the outer system manager.
    cat >bin/systemctl <<'SH'
#!/bin/bash
case "$*" in
  *nca-ingress*|daemon-reload) exit 1 ;;
  *) exec /usr/bin/systemctl "$@" ;;
esac
SH
    chmod 700 bin/systemctl
    export HOME="$PWD/home" NCA_SOCKET="$PWD/ready/nca.sock" TOKIO_WORKER_THREADS=2
    mkdir "$HOME"
    # Strict clients refuse the release root, which has no key usage.
    bash "$here/../VBOX-019/web-root.sh"
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj '/CN=*.wake.test' \
        -keyout web.key -out web.csr 2>/dev/null
    printf '%s\n' 'subjectAltName=DNS:*.wake.test' 'basicConstraints=critical,CA:FALSE' \
        'extendedKeyUsage=serverAuth' >web.ext
    openssl x509 -req -in web.csr -CA web-root.crt -CAkey web-root.key -CAcreateserial -days 2 \
        -extfile web.ext -out web.crt 2>/dev/null
    exec python3 -I -B -u "$here/check.py" "$2"
fi
if [[ $1 != --inside ]]; then
    bin=$(realpath "$1")/target/debug
    proof=$(realpath "$2")
    stage=$(realpath "$3")
    image=$4
    work=$(mktemp -d /var/tmp/vbox024.XXXXXXXX)/work
    mkdir "$work"
    reg=vbox024-registry-$$
    docker run --pull=never -d --name "$reg" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null
    addr=$(docker port "$reg" 5000/tcp)
    repo=$addr/wp1/base
    echo "$reg" >"$work/registry"
    echo "$repo" >"$work/repository"
    trap 'bash "$common/run.sh" "$work" cleanup' EXIT
    curl -fsS --retry 10 --retry-all-errors "http://$addr/v2/" >/dev/null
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
    bash "$common/prepare.sh" "$work" "$stage" "$bin/nca" "$bin/vbox003" >"$work/build-info"
    git rev-parse HEAD
    uname -mr
    systemctl --version | head -n 1
    docker version --format '{{.Server.Version}}'
    echo "fixture image $pin"
    sha256sum "$bin/vbox003" | cut -d' ' -f1
    (cd "$work" && sha256sum host good/nca-linux-amd64 good/nca-sandbox-x86_64.tar.zst)
    (cd "$stage" && sha256sum cloud-hypervisor vmlinux tools.ext4)
    debugfs -R 'cat /nca-guest' "$stage/tools.ext4" 2>/dev/null | sha256sum
    grep -E '^tag now sha256:' "$work/build-info"
    sudo -n env RECORD_OUT="${RECORD_OUT:-$work}" unshare --net bash "$here/run.sh" --inside "$work" "${5:-all}"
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
test ! -e /run/nca-ingress && test ! -e /run/nca-ingress.serving || exit 1
truncate -s 40G ready/volume
./formatter -q -m reflink=1 ready/volume
mount -t xfs -o loop,nodev,nosuid ready/volume ready/data
mkdir /run/nca-ingress
cleanup() {
    set +e
    rmdir /run/nca-ingress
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
ip netns add "vbox003-$$"
ip netns del "vbox003-$$"
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
unshare --mount --propagation unchanged bash "$here/run.sh" --check "$3"
