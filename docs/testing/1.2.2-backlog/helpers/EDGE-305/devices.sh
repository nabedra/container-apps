#!/usr/bin/env bash
# EDGE-305: builds the disk images of the check in DIR (image files only; no device is left attached).
#   dev1-blank.img      128 MiB of zeros                                          (blank: gets one ext4)
#   dev2-xfs.img        512 MiB xfs holding known.bin (4 MiB, sha256 in known.sha256)
#   dev3-corrupt.img    128 MiB ext4 with files whose first group descriptor is overwritten (blkid: ext4, mount fails)
#   dev3b-nosig.img     128 MiB ext4 with files whose superblock magic is zeroed (blkid: nothing, the disk is not blank)
#   dev4-unrelated.img  128 MiB ext4 with files (never named by an external_id)
#   dev5-path.img       128 MiB of zeros                                          (found by the path of the ready answer)
#   dev7-decoy.img      128 MiB of zeros                                          (blank, never named: must stay blank)
# A loop device is taken only while an image is filled (`losetup -f --show`) and detached again by its exact name;
# the numbers are appended to DIR/loops.txt. Usage: bash devices.sh DIR
set -eu
D=$(realpath -m "${1:?usage: devices.sh DIR}")
mkdir -p "$D"
cd "$D"
: >loops.txt

truncate -s 128M dev1-blank.img dev5-path.img dev7-decoy.img dev3-corrupt.img dev3b-nosig.img dev4-unrelated.img
truncate -s 512M dev2-xfs.img

python3 - <<'EOF'
import hashlib
h = b"edge305"
out = bytearray()
for _ in range(131072):
    h = hashlib.sha256(h).digest()
    out += h
open("known.bin", "wb").write(out)
open("known.sha256", "w").write(hashlib.sha256(out).hexdigest() + "\n")
open("small.bin", "wb").write(bytes(out[:2 * 1048576]))
EOF

# fill IMG FSTYPE FILE...: mount the image on a loop device of its own, copy the files in, unmount, detach.
fill() {
    local img=$1 fs=$2 mnt dev
    shift 2
    mnt=$(mktemp -d "$D/mnt.XXXXXX")
    dev=$(sudo losetup -f --show "$img")
    echo "$dev $img (filled, detached again)" >>loops.txt
    sudo mount -t "$fs" -o noatime "$dev" "$mnt"
    for f in "$@"; do sudo cp "$f" "$mnt/$(basename "$f")"; done
    sync
    sudo umount "$mnt"
    sudo losetup -d "$dev"
    rmdir "$mnt"
}

# xfs: made in a throw-away container (the host has no xfsprogs and the daemon's machine must not get any)
docker run --rm -v "$D:/w" debian:trixie-slim sh -ec \
    'apt-get update -qq >/dev/null && apt-get install -y -qq xfsprogs >/dev/null && mkfs.xfs -q -f -L edge305x /w/dev2-xfs.img'
fill dev2-xfs.img xfs known.bin

for img in dev3-corrupt dev3b-nosig dev4-unrelated; do
    mkfs.ext4 -q -F -b 4096 -L "edge305-${img%%-*}" "$img.img"
    fill "$img.img" ext4 known.bin small.bin
done

# dev3: the first group descriptor (block 1 of a 4 KiB-block ext4, byte 4096) is overwritten: the superblock is intact,
# so blkid names ext4, and the kernel refuses to mount it.
python3 - <<'EOF'
with open("dev3-corrupt.img", "r+b") as f:
    f.seek(4096)
    f.write(b"\xff" * 64)
# dev3b: the superblock magic (0xEF53 at byte 1080) is zeroed: blkid sees no filesystem, the disk holds files.
with open("dev3b-nosig.img", "r+b") as f:
    f.seek(1080)
    f.write(b"\x00\x00")
EOF
sync
echo "images in $D:"
for f in dev*.img; do
    printf '%s sha256=%s first64MiB=%s ' "$f" "$(sha256sum "$f" | cut -d' ' -f1)" "$(head -c 67108864 "$f" | sha256sum | cut -d' ' -f1)"
    rc=0
    out=$(blkid -p -s TYPE -s UUID -o export "$f" 2>&1) || rc=$?
    echo "blkid=[$(echo "$out" | tr '\n' ' ')] exit=$rc"
done
echo "known.bin sha256 $(cat known.sha256)"
