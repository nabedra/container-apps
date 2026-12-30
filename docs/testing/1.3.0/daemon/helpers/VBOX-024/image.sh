#!/bin/bash
# image.sh EMPTY_WORK_DIR WP0_FIXTURE
set -euo pipefail
umask 077
dir=$(realpath -m "$1")

proof=$(realpath "$2")
mkdir "$dir"
cd "$dir"
mkdir good corrupt untrusted mount
ln -s "$proof/tools" tools
printf 'original\n' >vbox024
printf '#!/bin/sh\nexport LD_LIBRARY_PATH=%s/tools/usr/lib/x86_64-linux-gnu\nexec %s/tools/usr/sbin/mkfs.xfs "$@"\n' "$dir" "$dir" >formatter
chmod 700 formatter
./formatter -V
reg=vbox024-registry-$$
echo "$reg" >registry
docker run --pull=never -d --name "$reg" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null
addr=$(docker port "$reg" 5000/tcp)
repo=$addr/wp1/base
echo "$repo" >repository
curl -fs --retry 10 --retry-connrefused "http://$addr/v2/" >/dev/null
# Only a known, offline WP0 fixture is mounted, never a disk written by a VM.
(cd "$proof" && grep ' rootfs.ext4$' SHA256SUMS | sha256sum --check)
sudo -n mount -o loop,ro,noload,nodev,nosuid,noexec "$proof/rootfs.ext4" mount
trap 'sudo -n umount mount' EXIT
sudo -n tar --numeric-owner --exclude='wp0-*' --exclude='wp0.service' --exclude='busybox.tar' \
    -C mount -cf - . -C "$dir" vbox024 | docker import - "$repo:default" >/dev/null
sudo -n umount mount
trap - EXIT
push() {
    docker push "$repo:default" >push.log
    sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' push.log | tail -n 1
}
pin=$(push)
[[ $pin =~ ^sha256:[0-9a-f]{64}$ ]]
echo "$repo@$pin" >image
