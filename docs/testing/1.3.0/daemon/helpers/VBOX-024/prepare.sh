#!/bin/bash
# prepare.sh WORK_DIR STAGED_RUNTIME INTEGRATION_NCA DRIVER
set -euo pipefail
umask 077
root=$(git rev-parse --show-toplevel)
dir=$(realpath -m "$1")
stage=$(realpath "$2")

nca=$(realpath "$3")
driver=$(realpath "$4")
cd "$dir"
repo=$(cat repository)
pin=$(cut -d@ -f2 image)
push() {
    docker push "$repo:default" >push.log
    sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' push.log | tail -n 1
}
cp "$nca" good/nca-linux-amd64
bundle=nca-sandbox-x86_64.tar.zst
tar -C "$stage" -cf - cloud-hypervisor ch-remote vmlinux tools.ext4 NOTICE | zstd -q -T2 >"good/$bundle"
for name in trusted foreign; do
    openssl genpkey -algorithm ed25519 -out "$name.key"
    openssl pkey -in "$name.key" -pubout -out "$name.pem"
done
# Same temporary public-key substitution as VCTL-005. Leave both build outputs intact.
python3 - "$root/daemon/release-keys/release-2026-12.pub.pem" "$driver" "$nca" <<'PY'
from pathlib import Path
import sys
old,driver,nca = map(Path,sys.argv[1:])
pem,local = old.read_bytes(),Path("trusted.pem").read_bytes()
for src,name in [(driver,"host"),(nca,"nca")]:
    data = src.read_bytes()
    assert data.count(pem) == 1 and len(pem) == len(local)
    Path(name).write_bytes(data.replace(pem,local))
    Path(name).chmod(0o755)
PY
python3 -I "$root/scripts/release/sign_release.py" good --version 1.3.0 --updates-from 1.2.12 \
    --key trusted.key --trusted trusted.pem --sandbox-image "$repo@$pin" >manifest.json
cp good/release.json* corrupt/
cp "good/$bundle" corrupt/
python3 - "corrupt/$bundle" <<'PY'
from pathlib import Path
import sys
p=Path(sys.argv[1])
with p.open("r+b") as f:
    b=f.read(1)[0]
    f.seek(0)
    f.write(bytes([b^1]))
PY
cp good/release.json "good/$bundle" untrusted/
openssl pkeyutl -sign -rawin -inkey foreign.key -in good/release.json | base64 -w0 >untrusted/release.json.sig
docker image rm "$repo:default" >/dev/null
docker tag busybox:latest "$repo:default"
moved=$(push)
[[ $moved =~ ^sha256:[0-9a-f]{64}$ && $moved != "$pin" ]]
echo "tag now $moved"
if docker image inspect "$repo@$pin" >/dev/null 2>&1; then docker image rm "$repo@$pin" >/dev/null; fi
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 1 -subj /CN=fixture \
    -keyout ca.key -out ca.crt -addext "basicConstraints=critical,CA:TRUE" 2>/dev/null
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=release \
    -keyout server.key -out server.csr 2>/dev/null
printf '%s\n' 'subjectAltName=IP:10.90.24.1' 'basicConstraints=critical,CA:FALSE' 'extendedKeyUsage=serverAuth' >server.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 1 \
    -extfile server.ext -out server.crt 2>/dev/null
git -C "$root" rev-parse HEAD
uname -r
systemctl --version | head -n 1
docker version --format '{{.Server.Version}}'
wc -c good/nca-linux-amd64
sha256sum good/nca-linux-amd64 nca host "corrupt/$bundle"
cat manifest.json
debugfs -R 'cat /nca-guest' "$stage/tools.ext4" 2>/dev/null | sha256sum
