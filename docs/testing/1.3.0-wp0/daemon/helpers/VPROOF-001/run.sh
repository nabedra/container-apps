#!/bin/bash
# sudo bash run.sh /absolute/path/to/stage [disk|start|1|4 ...]
set -euo pipefail
export LC_ALL=C
here=$(dirname "$(realpath "$0")")
stage=$(realpath "$1")
shift
test -n "$SUDO_UID"
test "$SUDO_UID" != 0
test -c /dev/kvm
[[ $PWD != /mnt/c/* ]]
[[ $stage != /mnt/c/* ]]
(cd "$stage" && sha256sum -c SHA256SUMS >&2)
tmp=$(mktemp -d "$PWD/wp0.XXXXXX")
cleanup() {
    cd /
    if mountpoint -q "$tmp/store"; then umount "$tmp/store" || return; fi
    rmdir "$tmp/store"
    rm -f -- "$tmp/backing"
    rmdir "$tmp"
}
mkdir "$tmp/store"
trap cleanup EXIT
truncate -s 24G "$tmp/backing"
if [[ -x "$stage/tools/usr/sbin/mkfs.xfs" ]]; then
    LD_LIBRARY_PATH="$stage/tools/usr/lib/x86_64-linux-gnu" \
        "$stage/tools/usr/sbin/mkfs.xfs" -m reflink=1 "$tmp/backing" >&2
else
    mkfs.xfs -m reflink=1 "$tmp/backing" >&2
fi
mount -t xfs -o loop,noatime "$tmp/backing" "$tmp/store"
chown "$SUDO_UID:$SUDO_GID" "$tmp/store"
chmod 711 "$tmp"
cd "$tmp/store"
setpriv --reuid="$SUDO_UID" --regid="$SUDO_GID" \
    --groups="$(getent group kvm | cut -d: -f3)" --no-new-privs \
    python3 -u "$here/proof.py" "$stage" "$@"
