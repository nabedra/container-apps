#!/bin/bash
# Read back the host volume after an interrupted provision. Only
# fixture-owned host filesystems are mounted. Never open a guest disk.
set -euo pipefail
cd "$1"
for case in xfs ext4; do
    opts=ro,nodev,nosuid,noexec,loop
    if [[ $case == ext4 ]]; then opts+=,noload; else opts+=,norecovery; fi
    mount -t "$case" -o "$opts" "$case-host/volume" mount
    trap 'umount mount' EXIT
    echo "$case host readback $(findmnt -no FSTYPE --target mount)"
    if [[ $case == ext4 ]]; then test -f mount/sandboxes.xfs; else test ! -f mount/sandboxes.xfs; fi
    python3 - <<'PY'
from pathlib import Path
import hashlib,json
root=Path("mount/sandbox-runtime/1.3.0")
assert (root/"release.json").read_bytes()==Path("manifest.json").read_bytes()
for name,sha in json.loads(Path("manifest.json").read_text())["sandbox"]["files"].items():
    assert hashlib.sha256((root/name).read_bytes()).hexdigest()==sha
    print(name,sha)
PY
    umount mount
    trap - EXIT
done
