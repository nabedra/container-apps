#!/usr/bin/env bash
# PYSTEP-001, from Linux or WSL with Docker, Python 3.11 or newer and openssl:
#
#   run.sh NCA NCA_1.2.11 OUT [options of check.py]
#
# Installs the SDK of this clone and the one of 1.2.11, each as its users do and into an environment of its own under
# OUT, and runs check.py with the first one. OUT is a new directory.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
nca=$(realpath "$1") old=$(realpath "$2")
mkdir -p "$3"
out=$(cd "$3" && pwd)
[ -z "$(ls -A "$out")" ] || { echo "$out is not empty" >&2; exit 2; }
shift 3

mkdir "$out/src-1.2.12" "$out/src-1.2.11"
cp -r "$root/sdk/python/." "$out/src-1.2.12" # pip builds in the folder that it is given
git -C "$root" archive "${OLD_SDK:-origin/release/1.2.11}" sdk/python | tar -x --strip-components=2 -C "$out/src-1.2.11"
for version in 1.2.12 1.2.11; do
    python3 -m venv "$out/sdk-$version"
    "$out/sdk-$version/bin/python" -m pip install -q --disable-pip-version-check "$out/src-$version"
done
rm -r "$out/src-1.2.12" "$out/src-1.2.11"
exec "$out/sdk-1.2.12/bin/python" -u "$here/check.py" "$nca" "$old" "$out" "$@"
