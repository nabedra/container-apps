#!/usr/bin/env bash
# FT-017: what the "write by root" probe of check.py prints on a full ext4 filesystem. check.py runs
# `{ printf x > FILE; } 2>&1` with the machine's `sh` (dash). This script makes its own 8 MiB ext4 filesystem (no reserved
# blocks) on its own loop device on the WSL host, fills it to 0 bytes, runs the same probe and, for comparison, `dd`, and
# removes the filesystem and the one loop device it made. Usage: bash calibrate-probe.sh
set -u
W=$(mktemp -d "$HOME/nca123/ft017-cal.XXXXXX")
truncate -s 8M "$W/img"
sudo mkfs.ext4 -q -F -m 0 "$W/img"
dev=$(sudo losetup -f --show "$W/img")
mkdir "$W/mnt"
sudo mount "$dev" "$W/mnt"
sudo sh -c "dd if=/dev/zero of=$W/mnt/fill bs=4096 2>/dev/null"
echo "available bytes: $(df -B1 --output=avail "$W/mnt" | tail -n 1 | tr -d ' ')"
echo "--- sh -c '{ printf x > FILE; } 2>&1; echo rc=\$?' (as root; sh is $(readlink -f /bin/sh))"
sudo sh -c "{ printf x > $W/mnt/probe; } 2>&1; echo rc=\$?"
echo "--- bash, the same line"
sudo bash -c "{ printf x > $W/mnt/probe2; } 2>&1; echo rc=\$?"
echo "--- dd if=/dev/zero of=FILE bs=1 count=1"
sudo dd if=/dev/zero of="$W/mnt/probe3" bs=1 count=1 2>&1
echo "--- the same file written with a here-document by dash"
sudo sh -c "{ echo x > $W/mnt/probe4; } 2>&1; echo rc=\$?"
sudo umount "$W/mnt"
if sudo losetup -nO BACK-FILE "$dev" | grep -qx "$W/img"; then sudo losetup -d "$dev"; fi
rm -rf "$W"
echo "removed $dev and $W"
