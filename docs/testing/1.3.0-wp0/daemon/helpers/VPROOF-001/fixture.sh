#!/bin/bash
# Build the WP0 throwaway image on Ubuntu x86_64. The destination must be
# private, on a Linux filesystem, with room for an expanded Ubuntu root.
set -euo pipefail
out=${1:-"$HOME/nca130-fixture"}
helper=${2:-}
if [[ -n $helper ]]; then helper=$(realpath "$helper"); fi
mkdir -p "$out"
cd "$out"
out=$PWD
[[ $out != /mnt/* && $(uname -m) == x86_64 ]] || exit 1
fetch() {
    local url=$1 file=$2 hash=$3
    if [[ ! -f $file ]]; then
        curl -fsSL --retry 3 "$url" -o "$file.part"
        echo "$hash  $file.part" | sha256sum -c -
        mv "$file.part" "$file"
    fi
    echo "$hash  $file" | sha256sum -c -
}
base=https://github.com/cloud-hypervisor
engine=$base/cloud-hypervisor/releases/download/v55.0
kernel=$base/linux/releases/download/ch-release-v7.2.8-20261223
fetch "$engine/cloud-hypervisor-static" cloud-hypervisor ce7133bf535ed5a4e2a63ea1f26025445a5b1241f73ddfb81ff2fbcb2e803a59
fetch "$engine/ch-remote-static" ch-remote 2a77651c6a628a5a0edf9ec07b79a2996104577662489ec670ae65511f17ba69
fetch "$kernel/vmlinux-x86_64" vmlinux 411c9a182248585659abd47edfdd5e385e712a2b6883353f7c0d594d0dfdff6c
chmod 755 cloud-hypervisor ch-remote
./cloud-hypervisor --version
./ch-remote --version

ubuntu=ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
work=$(mktemp -d "$out/build.XXXXXX")
container=
cleanup() {
    if [[ -n $container ]]; then docker rm -f "$container" >/dev/null; fi
    if [[ $work == "$out"/build.?????? ]]; then sudo -n rm -rf -- "$work"; fi
}
trap cleanup EXIT
mkdir "$work/root"
container=$(docker create -i --hostname wp0 --env DEBIAN_FRONTEND=noninteractive "$ubuntu" /bin/bash -se)
docker start -ai "$container" <<'GUEST'
export LC_ALL=C
printf '#!/bin/sh\nexit 101\n' >/usr/sbin/policy-rc.d
chmod +x /usr/sbin/policy-rc.d
apt-get -qq update
apt-get -q install -y --no-install-recommends systemd systemd-sysv docker.io busybox-static
apt-get clean
rm -rf /var/lib/apt/lists/* /var/log/* /var/cache/apt/*
rm -f /usr/sbin/policy-rc.d
: >/etc/machine-id
mkdir -p /var/lib/dbus
rm -f /var/lib/dbus/machine-id
ln -s /etc/machine-id /var/lib/dbus/machine-id
printf 'wp0\n' > /etc/hostname
printf '127.0.0.1 localhost wp0\n' > /etc/hosts
mkdir -p /etc/docker
echo '{"bridge":"none","iptables":false,"ip6tables":false,"ip-forward":false,"ip-masq":false,"storage-driver":"overlay2"}' > /etc/docker/daemon.json
mkdir -p /tmp/offline/bin
cp /bin/busybox /tmp/offline/bin/busybox
ln -s busybox /tmp/offline/bin/sh
tar -C /tmp/offline -cf /busybox.tar bin
rm -rf /tmp/offline
cat > /wp0-init <<'INIT'
#!/bin/sh
[ -e /dev/ttyS0 ] || mount -t devtmpfs devtmpfs /dev
[ -e /proc/self ] || mount -t proc proc /proc
[ -e /sys/kernel ] || mount -t sysfs sysfs /sys
/wp0-shell WP0_READY
exec /sbin/init
INIT
cat > /wp0-shell <<'SHELL'
#!/bin/sh
exec </dev/ttyS0 >/dev/ttyS0 2>&1
stty raw -echo
printf '%s\n' "$1"
while IFS= read -r command; do
    eval "$command"
done
SHELL
cat > /wp0-docker <<'DOCKER'
#!/bin/sh
set -eu
test "$(cat /proc/1/comm)" = systemd
systemctl is-active docker.service
docker import /busybox.tar wp0-busybox:local
docker run --pull=never --rm --network=none wp0-busybox:local /bin/busybox echo WP0_DOCKER_OK
DOCKER
chmod +x /wp0-init /wp0-shell /wp0-docker
cat > /etc/systemd/system/wp0.service <<'UNIT'
[Unit]
After=docker.service
Wants=docker.service
[Service]
ExecStart=/wp0-shell WP0_SYSTEMD
[Install]
WantedBy=multi-user.target
UNIT
ln -s ../wp0.service /etc/systemd/system/multi-user.target.wants/wp0.service
ln -sf /dev/null /etc/systemd/system/serial-getty@ttyS0.service
ln -sf /dev/null /etc/systemd/system/console-getty.service
dpkg-query -W >/wp0-packages
GUEST
[[ $(docker inspect --format '{{.State.ExitCode}}' "$container") == 0 ]]
docker export "$container" | sudo -n tar -C "$work/root" --numeric-owner -xpf -
sudo -n rm -f -- "$work/root/.dockerenv"
docker rm "$container" >/dev/null
container=
cp "$work/root/wp0-packages" packages.txt
if [[ -n $helper ]]; then sudo -n install -m755 "$helper" "$work/root/wp0-helper"; fi
truncate -s 2G "$work/rootfs.ext4"
sudo -n mkfs.ext4 -q -F -d "$work/root" "$work/rootfs.ext4"
mv "$work/rootfs.ext4" rootfs.ext4
sha256sum cloud-hypervisor ch-remote vmlinux rootfs.ext4 packages.txt > SHA256SUMS
