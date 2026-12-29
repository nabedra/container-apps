#!/bin/bash
# Authorized second attempt only. Reuse the original registry, test trust root,
# guest files and moved tag. Only the host binaries and data volumes are fresh.
set -euo pipefail
umask 077
here=$(realpath "$(dirname "$0")")
root=$(git rev-parse --show-toplevel)
work=$(realpath "$1")
build=$(realpath "$2")
cd "$work"
mkdir second
cd second
mkdir good mount
for file in registry repository image formatter ca.crt server.crt server.key; do
    ln -s "../$file" "$file"
done
cp "$build/target/debug/nca" good/nca-linux-amd64
ln ../good/nca-sandbox-x86_64.tar.zst good/
python3 - "$root/daemon/release-keys/release-2026-12.pub.pem" "$build/target/debug/vbox024" <<'PY'
from pathlib import Path
import sys
old,driver = map(Path,sys.argv[1:])
pem,local = old.read_bytes(),Path("../trusted.pem").read_bytes()
data=driver.read_bytes()
assert data.count(pem)==1 and len(pem)==len(local)
Path("host").write_bytes(data.replace(pem,local))
Path("host").chmod(0o755)
PY
python3 -I "$root/scripts/release/sign_release.py" good --version 1.3.0 --updates-from 1.2.12 \
    --key ../trusted.key --trusted ../trusted.pem --sandbox-image "$(cat image)" >manifest.json
git -C "$root" rev-parse HEAD
sha256sum good/nca-linux-amd64 host good/nca-sandbox-x86_64.tar.zst
echo "Unmodified integration driver"
sha256sum "$build/target/debug/vbox024" | cut -d' ' -f1
cat manifest.json
rc=0
for case in xfs ext4; do
    if bash "$here/run.sh" "$PWD" "$case"; then
        echo "$case boot passed"
    else
        echo "$case boot failed"
        rc=1
    fi
done
exit "$rc"
