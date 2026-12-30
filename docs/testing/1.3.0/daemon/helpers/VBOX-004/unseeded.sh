#!/bin/bash
# bash unseeded.sh STAGE BUILD_DIR OUT. A copy of the staged runtime whose guest keeps its random state in a copy.
# Two things reseed a real one: the kernel's VMGENID driver and the guest agent. The control has neither.
set -euo pipefail
stage=$(realpath "$1")
guest=$(realpath "$2")/target-guest/x86_64-unknown-linux-musl/release/nca-guest
out=$(realpath -m "$3")
rm -rf "$out"
mkdir "$out"
cp "$stage"/* "$out/"
chmod u+w "$out"/*
rm -f "$out/SHA256SUMS" # two of its files change below
python3 -I - "$out/vmlinux" <<'PY'
from pathlib import Path
import sys
path = Path(sys.argv[1])
data = path.read_bytes()
for name in (b"VMGENCTR\0", b"VM_GEN_COUNTER\0"):  # the ACPI names the driver answers to
    assert data.count(name) >= 1
    print("kernel: renamed", name[:-1].decode(), data.count(name), "times")
    data = data.replace(name, b"X" + name[1:])
path.write_bytes(data)
PY
debugfs -w -f - "$out/tools.ext4" >/dev/null 2>&1 <<COMMANDS
rm /nca-guest
write $guest /nca-guest
set_inode_field /nca-guest mode 0100755
set_inode_field /nca-guest uid 0
set_inode_field /nca-guest gid 0
COMMANDS
[[ $(debugfs -R 'cat /nca-guest' "$out/tools.ext4" 2>/dev/null | sha256sum) == "$(sha256sum <"$guest")" ]]
e2fsck -fn "$out/tools.ext4" >/dev/null
sha256sum "$stage"/{vmlinux,tools.ext4} "$out"/{vmlinux,tools.ext4}
