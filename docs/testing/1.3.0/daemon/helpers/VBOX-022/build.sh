#!/bin/bash
# bash build.sh OUT_DIR, from the candidate checkout on the EC2 machine.
set -euo pipefail
out=$(realpath -m "$1")
tag=v1.2.12
binary=fec462439cefbecd107591e11b11a56039a3313d72897bb99ce52731a4d67928
new=$(git rev-parse HEAD)
key=daemon/release-keys/release-2026-12.pub.pem
umask 077
mkdir -p "$out"/{published,1.2.12,1.3.0,1.3.1}
echo "$tag $(git rev-parse "$tag^{commit}")"
echo "candidate $new"

# The starting version is the published program, checked against the release's own signature.
for file in nca-linux-amd64 release.json release.json.sig; do
    curl -fsSL --retry 5 --retry-all-errors -o "$out/published/$file" \
        "https://github.com/nabedra/container-apps/releases/download/$tag/$file"
done
git show "$tag:$key" >"$out/published/key.pem"
base64 -d "$out/published/release.json.sig" >"$out/published/signature"
openssl pkeyutl -verify -rawin -pubin -inkey "$out/published/key.pem" -in "$out/published/release.json" \
    -sigfile "$out/published/signature"
[[ $(jq -r '.assets["linux-amd64"].sha256' "$out/published/release.json") == "$binary" ]]
(cd "$out/published" && echo "$binary  nca-linux-amd64" | sha256sum -c -)

# It accepts only releases of that key. Put a private key of the same length in its place and
# leave every other byte as published, its daily check included.
openssl genpkey -algorithm ed25519 -out "$out/local.key"
openssl pkey -in "$out/local.key" -pubout -out "$out/local.pem"
python3 -I - "$out" <<'PY'
from pathlib import Path
import sys
out = Path(sys.argv[1])
old, new = (out / "published/key.pem").read_bytes(), (out / "local.pem").read_bytes()
data = (out / "published/nca-linux-amd64").read_bytes()
assert data.count(old) == 1 and len(old) == len(new)
(out / "1.2.12/nca-linux-amd64").write_bytes(data.replace(old, new))
print("replaced", len(old), "bytes of the release key, no other byte")
PY
chmod 755 "$out/1.2.12/nca-linux-amd64"
mkdir "$out/src-1.2.12"
git archive "$tag" sdk/python | tar -C "$out/src-1.2.12" -xf -

# Both targets are the candidate. They check every minute, so the second move need not wait a day.
export CARGO_TARGET_DIR="$out/target" CARGO_INCREMENTAL=0
export CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
for version in 1.3.0 1.3.1; do
    s="$out/src-$version"
    mkdir "$s"
    git archive "$new" daemon sdk/python .cargo rust-toolchain.toml LICENSE README.md | tar -C "$s" -xf -
    cp "$out/local.pem" "$s/$key"
    sed -i '/pub const CHECK_INTERVAL:/s/24 \* 60 \* 60/60/' "$s/daemon/src/update/cluster.rs"
    grep 'pub const CHECK_INTERVAL: Duration = Duration::from_secs(60);' "$s/daemon/src/update/cluster.rs"
    if [[ $version == 1.3.1 ]]; then
        sed -i '/^name = "nabedra-container-apps"$/ {n;s/"1.3.0"/"1.3.1"/;}' "$s/daemon"/Cargo.{lock,toml}
    fi
    (cd "$s/daemon" && cargo build --offline --locked --release --bin nca)
    install -m755 "$CARGO_TARGET_DIR/release/nca" "$out/$version/nca-linux-amd64"
done
cd "$out"
for version in 1.2.12 1.3.0 1.3.1; do
    [[ $("$version/nca-linux-amd64" version) == *"$version"* ]]
    sha256sum "$version/nca-linux-amd64"
done
