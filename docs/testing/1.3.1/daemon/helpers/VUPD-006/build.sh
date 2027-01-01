#!/bin/bash
# bash build.sh OUT NCA [CONTROL]: the published 1.2.12 and the given builds of 1.3.1, all with one release key of this run.
#   FROM=1.3.1       another published version to start from
#   FROM_NCA=FILE    a build to start from, instead of a published version
# The version of NCA is what its program says.
set -euo pipefail
out=$(realpath -m "$1") new=$(realpath "$2") control=${3:-}
target=$("$new" version | awk '{print $2}')
from=${FROM:-1.2.12}
[[ -z ${FROM_NCA:-} ]] || from=$("$FROM_NCA" version | awk '{print $2}')
[[ $from != "$target" ]]
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
# With a build to start from, the published program only gives the place of the release key.
case $from in
1.3.1) tag=v1.3.1 binary=d02255cb80b806230fcc551ccd2587d6bb9fc7bccb11486abaff190dbaa1a33f ;;
*) tag=v1.2.12 binary=fec462439cefbecd107591e11b11a56039a3313d72897bb99ce52731a4d67928 ;;
esac
umask 077
mkdir -p "$out/published" "$out/$from" "$out/$target"
echo "$from $target" >"$out/VERSIONS"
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
own "${FROM_NCA:-$out/published/nca-linux-amd64}" "$out/$from/nca-linux-amd64"
own "$new" "$out/$target/nca-linux-amd64"
[[ -z $control ]] || own "$control" "$out/control/nca-linux-amd64"
mkdir "$out/src-$from"
sdk=$tag
[[ -z ${FROM_NCA:-} ]] || sdk=HEAD
git archive "$sdk" sdk/python | tar -C "$out/src-$from" -xf -
