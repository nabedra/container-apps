#!/usr/bin/env bash
# PYSEC-004, scripted part and its negative controls. Usage: bash run.sh      (python3 = 3.14; about 10 minutes)
# Second attempt: output under evidence/assets/PYSEC-004/rerun (the first attempt's files stay in evidence/assets/PYSEC-004)
#   1. the check on a copy of this clone's SDK installed into a venv (proof + scripted)  -> rerun/scripted
#   2. control A: the same check on a copy whose TransportError carries the request head -> rerun/control-a/scripted
#   3. control B: as A, and Transport.mask_error leaves a TransportError as it is        -> rerun/control-b/scripted
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
W="${PYSEC004_WORK:-$HOME/nca123/pysec004-work}"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-004/rerun"
mkdir -p "$W" "$OUT/scripted" "$OUT/control-a/scripted" "$OUT/control-b/scripted"
cd "$REPO"
mkvenv() {  # NAME: a venv without pip that holds a copy of the SDK (cp -rL, never a link)
    rm -rf "$W/venv-$1"
    python3 -m venv --without-pip "$W/venv-$1"
    local site
    site="$("$W/venv-$1/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
    cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$site/"
    find "$site/nabedra_container_apps" -name __pycache__ -prune -exec rm -rf {} +
    echo "$site"
}
echo "commit $(git rev-parse HEAD)  uptime $(uptime)"
SITE=$(mkvenv real)
( cd "$SITE" && find nabedra_container_apps -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1 | sed 's/^/package tree sha256 (names and file hashes): /' )
NCA_SDK_SRC="$SITE" "$W/venv-real/bin/python" -B "$HERE/check.py" --part proof,scripted --out "$OUT/scripted" --tag "real SDK" > /dev/null
echo "check on this clone's SDK: exit $?"
for MODE in a b; do
    if [ "$MODE" = a ]; then WHAT=head; TAG="control A: TransportError carries the request head"; else WHAT=head-unmasked; TAG="control B: TransportError carries the request head and no mask touches a TransportError"; fi
    CSITE=$(mkvenv control)
    python3 "$HERE/mutate.py" "$CSITE" "$WHAT"
    diff -u "$SITE/nabedra_container_apps/_transport.py" "$CSITE/nabedra_container_apps/_transport.py" > "$OUT/control-$MODE/mutant.diff"
    NCA_SDK_SRC="$CSITE" "$W/venv-control/bin/python" -B "$HERE/check.py" --part proof,scripted --out "$OUT/control-$MODE/scripted" --tag "$TAG" > /dev/null
    echo "control $MODE: exit $?"
    rm -rf "$W/venv-control"
done
echo "uptime $(uptime)"
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
