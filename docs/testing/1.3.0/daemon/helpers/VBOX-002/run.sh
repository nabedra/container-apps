#!/bin/bash
# bash run.sh BUILD_DIR WP0_FIXTURE STAGE [PYTHON_IMAGE] [rehearse]
set -euo pipefail
umask 077
here=$(realpath "$(dirname "$0")")
cd "$(git rev-parse --show-toplevel)"
shared=$PWD/docs/testing/1.2.4/daemon/helpers/shared/final
build=$(realpath "$1")
proof=$(realpath "$2")
stage=$(realpath "$3")
image=${4:-vbox023-python:da3428a54}
mode=${5:-count}
[[ $mode =~ ^(count|rehearse)$ ]]
export FIX_PREFIX=nca-vbox002-$$ FIX_SUBNET=172.31.202 FIX_WORK="$build/live"
export LIVE_CPUS=4 LIVE_MEMORY=5g LIVE_DATA_PATH=/var/lib/nca
exec 9>/tmp/nca-timed.lock
flock 9
mkdir "$FIX_WORK"
git rev-parse HEAD
cd "$build"
function sign() {
    local v=$1
    shift
    python3 -I "$here/../../../../../../scripts/release/sign_release.py" "$v" --version "$v" \
        --key local.key --trusted local.pem --updates-from "$@" >/dev/null
}
sign 1.3.0
# cluster.sh needs the initial daemon release before its registry exists.
# Keep the worker formatter unavailable until the pinned image is signed.
mkdir bootstrap
cp 1.3.0/* bootstrap/
stage_files=(cloud-hypervisor ch-remote vmlinux tools.ext4 NOTICE)
archive=nca-sandbox-x86_64.tar.zst
tar -C "$stage" -cf - "${stage_files[@]}" | zstd -q -T2 > "1.3.0/$archive"
# A separate runtime installation of the same compatible engine.
cp "1.3.0/$archive" "1.3.1/$archive"
sha256sum 1.3.*/nca-linux-amd64 "1.3.0/$archive"
(cd "$stage" && sha256sum "${stage_files[@]}")
uname -mr
docker version --format '{{.Server.Version}}'
# Prepare one XFS filesystem on the isolated worker. The other machines
# do not have xfsprogs, so the guest must land on this worker.
truncate -s 16G "$FIX_WORK/disk"
LD_LIBRARY_PATH="$proof/tools/usr/lib/x86_64-linux-gnu" \
    "$proof/tools/usr/sbin/mkfs.xfs" -q -m reflink=1 "$FIX_WORK/disk"
mkdir "$FIX_WORK/xfs"
sudo -n mount -t xfs -o loop,nosuid,nodev "$FIX_WORK/disk" "$FIX_WORK/xfs"
cleanup() {
    if [[ -n ${local_image:-} ]]; then docker image rm "$local_image" >/dev/null 2>&1 || true; fi
    bash "$shared/cluster.sh" down >/dev/null
    sudo -n umount "$FIX_WORK/xfs"
}
trap cleanup EXIT
export LIVE_RUN_EXTRA="-v $FIX_WORK/xfs:/opt/vbox-xfs"
while ! awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 2; done
echo "load before setup $(cut -d' ' -f1 /proc/loadavg)"
bash "$shared/cluster.sh" up --controllers 3 --workers 1 --manual --binary "$build/1.3.0/nca-linux-amd64" \
    --serve "$build/bootstrap" >"$FIX_WORK/setup.log" 2>&1
worker="$FIX_PREFIX-m4"
local_image="$(docker port "$FIX_PREFIX-registry" 5000/tcp)/vbox/python:default"
docker tag "$image" "$local_image"
docker push "$local_image" >"$FIX_WORK/push.log"
pin=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$FIX_WORK/push.log" | tail -1)
[[ $pin =~ ^sha256:[0-9a-f]{64}$ ]]
echo "guest image $pin"
repo="$FIX_SUBNET.29:5000/vbox/python@$pin"
sign 1.3.0 --sandbox-image "$repo"
sign 1.3.1 1.3.0 --sandbox-image "$repo"

bash "$shared/source.sh" publish "$build/1.3.0" >/dev/null
# Debian slim lacks both formatters. Carry their runtime with them, under
# /usr so the normal image converter can see mkfs.ext4 inside its jail.
mkdir "$FIX_WORK/format"
export LD_LIBRARY_PATH="$proof/tools/usr/lib/x86_64-linux-gnu"
for tool in /usr/sbin/mkfs.ext4 "$proof/tools/usr/sbin/mkfs.xfs"; do
    cp -L "$tool" /lib64/ld-linux-x86-64.so.2 "$FIX_WORK/format/"
    while read -r lib; do cp -L "$lib" "$FIX_WORK/format/"; done < <(ldd "$tool" | awk '$3 ~ /^\// {print $3}')
done
unset LD_LIBRARY_PATH
chmod 755 "$FIX_WORK/format" "$FIX_WORK/format/"*
docker cp "$FIX_WORK/format" "$worker:/usr/lib/vbox002"
docker cp /etc/mke2fs.conf "$worker:/etc/mke2fs.conf"
docker exec -i "$worker" sh -eu <<'SH'
mkdir -p /var/lib/nca/sandboxes /run/netns
mount --bind /opt/vbox-xfs /var/lib/nca/sandboxes
mount --bind /run/netns /run/netns
mount --make-shared /run/netns
test -c /dev/kvm
test -c /dev/net/tun
# The two things that stopped an engine before: a KVM group without a name
# on the machine, and a TUN device that only root may open. These are the
# container's own device nodes, so nothing outside it changes.
gid=$(stat -c %g /dev/kvm)
if test "$gid" = 0 || getent group "$gid" >/dev/null; then gid=64123; fi
if getent group "$gid"; then exit 1; fi
chown "0:$gid" /dev/kvm
chmod 660 /dev/kvm
chown 0:0 /dev/net/tun
chmod 600 /dev/net/tun
stat -c '%n mode %a owner %u:%g' /dev/kvm /dev/net/tun
echo "group $gid has no name on this machine"
for f in mkfs.ext4 mkfs.xfs; do
    printf '%s\n' '#!/bin/sh' 'd=/usr/lib/vbox002' \
        'exec "$d/ld-linux-x86-64.so.2" --library-path "$d" "$d/${0##*/}" "$@"' >"/usr/sbin/$f"
    chmod 755 "/usr/sbin/$f"
    "/usr/sbin/$f" -V
done
findmnt -no FSTYPE /var/lib/nca/sandboxes
findmnt -no PROPAGATION /run/netns
systemctl --version | head -1
SH
code=0
python3 -I -B -u "$here/check.py" "$shared" "$mode" || code=$?
if [[ -n ${RECORD_OUT:-} ]]; then
    cp "$FIX_WORK/setup.log" "$FIX_WORK/src/source/access.log" "$RECORD_OUT/"
    for m in m1 m2 m3 m4; do
        docker exec "$FIX_PREFIX-$m" journalctl -u nca -u 'nca-sandbox@*' --no-pager -o short-iso-precise \
            >"$RECORD_OUT/journal-$m.txt" || true
    done
fi
exit "$code"
