#!/bin/bash
set -euo pipefail
here=$(realpath "$(dirname "$0")")
launcher=$(realpath "$1")/vbox011.sh
# Reuse the VBOX-019 host, CLI, web root and ingress with the VBOX-003
# isolation and cleanup. Extend only the fixture's image preparation window.
sed -e "s|^here=.*|here=$here|" \
    -e 's/vbox003/vbox019/g; s/wake\.test/links.test/g' \
    -e '/^    openssl req/i\    bash "$here/../VBOX-019/web-root.sh"' \
    -e '/^    openssl x509/i\    echo "authorityKeyIdentifier=keyid:always" >>web.ext' \
    -e 's/-CA ca.crt -CAkey ca.key/-CA web-root.crt -CAkey web-root.key/' \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    -e '/^    exec python3/i\    sed "s/time.monotonic() + 180/time.monotonic() + 600/" "$here/../VBOX-023/fixture.py" >fixture.py' \
    -e "s|bash \"\$here/run.sh\"|bash \"$launcher\"|g" \
    "$here/../VBOX-003/run.sh" >"$launcher"
exec bash "$launcher" "$@"
