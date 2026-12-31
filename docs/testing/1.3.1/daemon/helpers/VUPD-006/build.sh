#!/bin/bash
# bash build.sh OUT NCA [CONTROL]: the published 1.2.12 and the given builds of 1.3.1, all with one release key of this run.
set -euo pipefail
out=$(realpath -m "$1") new=$(realpath "$2") control=${3:-}
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
tag=v1.2.12
binary=fec462439cefbecd107591e11b11a56039a3313d72897bb99ce52731a4d67928
umask 077
mkdir -p "$out"/{published,1.2.12,1.3.1}
git rev-parse -q --verify "$tag^{commit}" >/dev/null ||
    git fetch -q --depth 1 https://github.com/nabedra/container-apps "refs/tags/$tag:refs/tags/$tag"
echo "$tag $(git rev-parse "$tag^{commit}")"
echo "candidate $(git rev-parse HEAD), daemon $(git rev-parse HEAD:daemon)"

# The starting version is the published program, checked against the release's own signature.
for file in nca-linux-amd64 release.json release.json.sig; do
    curl -fsSL --retry 5 --retry-all-errors -o "$out/published/$file" \
        "https://github.com/nabedra/container-apps/releases/download/$tag/$file"
done
git show "$tag:daemon/release-keys/release-2026-12.pub.pem" >"$out/published/key.pem"
base64 -d "$out/published/release.json.sig" >"$out/published/signature"
openssl pkeyutl -verify -rawin -pubin -inkey "$out/published/key.pem" -in "$out/published/release.json" \
    -sigfile "$out/published/signature"
[[ $(jq -r '.assets["linux-amd64"].sha256' "$out/published/release.json") == "$binary" ]]
(cd "$out/published" && echo "$binary  nca-linux-amd64" | sha256sum -c -)

# Each accepts only releases of the key it holds. Put the key of this run in its place, which is as
# long, and leave every other byte.
openssl genpkey -algorithm ed25519 -out "$out/local.key"
openssl pkey -in "$out/local.key" -pubout -out "$out/local.pem"
own() {
    mkdir -p "$(dirname "$2")"
    python3 -I - "$out" "$1" "$2" <<'PY'
from pathlib import Path
import sys
out, source, target = map(Path, sys.argv[1:])
old, new = (out / "published/key.pem").read_bytes(), (out / "local.pem").read_bytes()
data = source.read_bytes()
assert data.count(old) == 1 and len(old) == len(new)
target.write_bytes(data.replace(old, new))
PY
    chmod 755 "$2"
    echo "$("$2" version) from $(sha256sum <"$1" | cut -d' ' -f1), with the key of this run $(sha256sum <"$2" | cut -d' ' -f1), $(stat -c %s "$2") bytes"
}
own "$out/published/nca-linux-amd64" "$out/1.2.12/nca-linux-amd64"
own "$new" "$out/1.3.1/nca-linux-amd64"
[[ -z $control ]] || own "$control" "$out/control/nca-linux-amd64"
mkdir "$out/src-1.2.12"
git archive "$tag" sdk/python | tar -C "$out/src-1.2.12" -xf -
