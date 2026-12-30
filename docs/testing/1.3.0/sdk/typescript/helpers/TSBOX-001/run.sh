#!/bin/bash
# run.sh BUILD XFS_TOOLS RUNTIME BASE_IMAGE PACKAGED_PROJECT [boot]
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common=$(realpath docs/testing/1.3.0/daemon/helpers)
build=$(realpath "$1")
project=$(realpath "$5")
cp "$here/client.mjs" "$project/"
# Allow image preparation to finish. Observe both SDKs when the host still
# lacks the formatter, before the fixture advertises its ready capability.
sed -e 's/+ 180$/+ 600/' -e '/^            Path("bin\/mkfs.xfs")/i\            before_ready()' \
    "$common/VBOX-023/fixture.py" >"$project/fixture.py"
launcher="$build/tsbox.sh"
sed -e "s|^here=.*|here=$common/VBOX-019|" \
    -e 's/vbox003/vbox019/g; s/wake\.test/links.test/g; s/40G/144G/g' \
    -e '/^    openssl req/i\    bash "$here/web-root.sh"' \
    -e 's/-CA ca.crt -CAkey ca.key/-CA web-root.crt -CAkey web-root.key/' \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    -e "s|bash \"\$here/run.sh\"|bash \"$launcher\"|g" \
    -e "s|python3 -I -B -u .*|python3 -I -B -u '$here/check.py' '$project' \"\$2\"|" \
    "$common/VBOX-003/run.sh" >"$launcher"
tag="tsbox001-$$:fixture"
docker build --network=none --pull=false --quiet --build-arg BASE="$4" -t "$tag" - <"$here/Dockerfile"
trap 'docker image rm "$tag" >/dev/null' EXIT
bash "$launcher" "$1" "$2" "$3" "$tag" "${6:-all}"
