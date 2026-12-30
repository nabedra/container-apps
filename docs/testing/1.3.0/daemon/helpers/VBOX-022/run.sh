#!/bin/bash
# bash run.sh BUILD_DIR PROOF STAGE PYTHON_IMAGE [rehearse|second], on an EC2 machine of its own.
set -euo pipefail
umask 077
here=$(realpath "$(dirname "$0")")
cd "$(git rev-parse --show-toplevel)"
root=$PWD
build=$(realpath "$1")
proof=$(realpath "$2")
stage=$(realpath "$3")
image=$4
export MODE=${5:-count}
export FIX_PREFIX=nca-vbox022 FIX_SUBNET=172.31.222 FIX_WORK="$build/live" FIRST="$here/first.sh"
export LIVE_CPUS=4 LIVE_MEMORY=5g LIVE_DATA_PATH=/var/lib/nca
export RECORD_OUT=${RECORD_OUT:-$build/out}
mkdir -p "$RECORD_OUT"
mkdir "$FIX_WORK"

# The update fixture of 1.2.4, with a cluster whose daily check comes soon.
cp -r docs/testing/1.2.4/daemon/helpers/shared "$FIX_WORK/shared"
shared="$FIX_WORK/shared/final"
sed -i "s|^ROOT=.*|ROOT=$root|" "$shared/common.sh"
patch -s "$shared/cluster.sh" "$here/cluster.patch"

cd "$build"
function sign() {
    local v=$1
    shift
    python3 -I "$root/scripts/release/sign_release.py" "$v" --version "$v" \
        --key local.key --trusted local.pem "$@" >/dev/null
}
sign 1.2.12
start=1.2.12 serve=1.2.12
if [[ $MODE == second ]]; then
    start=1.3.0 serve=boot
    mkdir boot
    cp 1.3.0/nca-linux-amd64 boot/
    python3 -I "$root/scripts/release/sign_release.py" boot --version 1.3.0 --key local.key --trusted local.pem >/dev/null
fi
# The second release brings an engine of its own: the same program with one more byte at its end.
stage_files=(cloud-hypervisor ch-remote vmlinux tools.ext4 NOTICE)
archive=nca-sandbox-x86_64.tar.zst
mkdir engine-1.3.0 engine-1.3.1
for v in 1.3.0 1.3.1; do
    (cd "$stage" && cp "${stage_files[@]}" "$build/engine-$v/")
    if [[ $v == 1.3.1 ]]; then printf '\0' >>"engine-$v/cloud-hypervisor"; fi
    tar -C "engine-$v" -cf - "${stage_files[@]}" | zstd -q -T4 >"$v/$archive"
done
sha256sum published/nca-linux-amd64 1.*/nca-linux-amd64 1.3.?/"$archive" engine-*/cloud-hypervisor
(cd "$stage" && sha256sum "${stage_files[@]:1}")
uname -mr
echo "docker $(docker version --format '{{.Server.Version}}')"

# One XFS filesystem for one worker. The other machines have no XFS tools, so both guests land on it.
truncate -s 20G "$FIX_WORK/disk"
LD_LIBRARY_PATH="$proof/tools/usr/lib/x86_64-linux-gnu" \
    "$proof/tools/usr/sbin/mkfs.xfs" -q -m reflink=1 "$FIX_WORK/disk"
mkdir "$FIX_WORK/xfs"
sudo -n mount -t xfs -o loop,nosuid,nodev "$FIX_WORK/disk" "$FIX_WORK/xfs"
cleanup() {
    set +e
    for n in 1 2 3 4 5; do
        docker exec "$FIX_PREFIX-m$n" journalctl --no-pager -o short-precise -u nca -u 'nca-sandbox@*' \
            2>/dev/null | tail -c 6000000 >"$RECORD_OUT/m$n.journal.txt"
    done
    cp "$FIX_WORK/setup.log" "$FIX_WORK/fixture.log" "$FIX_WORK/first.log" "$RECORD_OUT/" 2>/dev/null
    cp "$FIX_WORK/src/source/access.log" "$RECORD_OUT/source.log" 2>/dev/null
    bash "$shared/cluster.sh" down >/dev/null
    sudo -n umount "$FIX_WORK/xfs"
}
trap cleanup EXIT
export LIVE_RUN_EXTRA="-v $FIX_WORK/xfs:/opt/vbox-xfs"

# Debian slim lacks both formatters. Carry their runtime with them, under /usr so that the image
# converter can see mkfs.ext4 inside its jail.
mkdir "$FIX_WORK/format"
export LD_LIBRARY_PATH="$proof/tools/usr/lib/x86_64-linux-gnu"
for tool in /usr/sbin/mkfs.ext4 "$proof/tools/usr/sbin/mkfs.xfs"; do
    cp -L "$tool" /lib64/ld-linux-x86-64.so.2 "$FIX_WORK/format/"
    while read -r lib; do cp -L "$lib" "$FIX_WORK/format/"; done < <(ldd "$tool" | awk '$3 ~ /^\// {print $3}')
done
unset LD_LIBRARY_PATH
chmod 755 "$FIX_WORK/format" "$FIX_WORK/format/"*

while ! awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 2; done
echo "load before setup $(cut -d' ' -f1 /proc/loadavg) at $(cut -d. -f1 /proc/uptime) s"
if ! bash "$shared/cluster.sh" up --controllers 3 --workers 2 --binary "$build/$start/nca-linux-amd64" \
    --serve "$build/$serve" >"$FIX_WORK/setup.log" 2>&1; then
    tail -n 30 "$FIX_WORK/setup.log"
    exit 3
fi
grep '^up ' "$FIX_WORK/setup.log"
grep 'daily check in' "$FIX_WORK/first.log"
worker="$FIX_PREFIX-m4"
docker cp -q "$FIX_WORK/format" "$worker:/usr/lib/vbox022"
docker cp -q /etc/mke2fs.conf "$worker:/etc/mke2fs.conf"
docker exec -i "$worker" sh -eu <<'SH'
mkdir -p /var/lib/nca/sandboxes /run/netns
mount --bind /opt/vbox-xfs /var/lib/nca/sandboxes
mount --bind /run/netns /run/netns
mount --make-shared /run/netns
for f in mkfs.ext4 mkfs.xfs; do
    printf '%s\n' '#!/bin/sh' 'd=/usr/lib/vbox022' \
        'exec "$d/ld-linux-x86-64.so.2" --library-path "$d" "$d/${0##*/}" "$@"' >"/usr/sbin/$f"
    chmod 755 "/usr/sbin/$f"
done
# What #1068 repaired: a KVM group without a name, and a TUN node only for root.
chmod 600 /dev/net/tun
stat -c '%n %a %u:%g' /dev/kvm /dev/net/tun
if getent group "$(stat -c %g /dev/kvm)"; then
    echo 'the KVM group has a name here, which hides the old defect' >&2
    exit 1
fi
echo "the KVM group has no name; $(findmnt -no FSTYPE /var/lib/nca/sandboxes); $(systemctl --version | head -1)"
SH
local_image="$(docker port "$FIX_PREFIX-registry" 5000/tcp)/vbox/python:default"
docker tag "$image" "$local_image"
docker push "$local_image" >"$FIX_WORK/push.log"
docker image rm "$local_image" >/dev/null
pin=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$FIX_WORK/push.log" | tail -1)
[[ $pin =~ ^sha256:[0-9a-f]{64}$ ]]
echo "guest image $pin"
repo="$FIX_SUBNET.29:5000/vbox/python@$pin"
# The versions that may move to 1.3.0 are the ones the real release names.
sign 1.3.0 --sandbox-image "$repo"
sign 1.3.1 --updates-from 1.3.0 --sandbox-image "$repo"
jq -c '[.version, .updates_from]' 1.3.0/release.json
bash "$shared/source.sh" rate 8000000
if [[ $MODE == second ]]; then bash "$shared/source.sh" publish "$build/1.3.0"; fi
python3 -I -B -u "$here/check.py" "$shared"
