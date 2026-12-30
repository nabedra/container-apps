#!/bin/bash
# Keep VBOX-003's KVM, bridge and mount isolation. Its owner wildcard is
# supplied after both automatic certificates, or alone in a fresh cluster (owner).
set -euo pipefail
here=$(realpath "$(dirname "$0")")
launcher=$(realpath "$1")/vbox019.sh
[[ ${5:-all} =~ ^(all|remaining|owner)$ ]]
sed -e "s|^here=.*|here=$here|" \
    -e 's/vbox003/vbox019/g; s/wake\.test/links.test/g; s/40G/16G/g' \
    -e '/^    openssl req/i\    bash "$here/web-root.sh"' \
    -e 's/-CA ca.crt -CAkey ca.key/-CA web-root.crt -CAkey web-root.key/' \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    -e "s|bash \"\$here/run.sh\"|bash \"$launcher\"|g" \
    "$here/../VBOX-003/run.sh" >"$launcher"
exec bash "$launcher" "$@"
