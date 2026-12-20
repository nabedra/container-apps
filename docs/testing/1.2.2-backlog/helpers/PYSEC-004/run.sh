#!/usr/bin/env bash
# PYSEC-004, scripted part and its negative control. Usage: bash run.sh      (python3 = 3.14; about 8 minutes)
#   1. the check on a copy of this clone's SDK installed into a venv (proof + scripted)  -> evidence/assets/PYSEC-004/scripted
#   2. the same check on a copy whose TransportError carries the request head            -> evidence/assets/PYSEC-004/control/scripted
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
W="${PYSEC004_WORK:-$HOME/nca123/pysec004-work}"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-004"
mkdir -p "$W" "$OUT/scripted" "$OUT/control/scripted"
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
CSITE=$(mkvenv control)
python3 "$HERE/mutate.py" "$CSITE"
diff -u "$SITE/nabedra_container_apps/_transport.py" "$CSITE/nabedra_container_apps/_transport.py" > "$OUT/control/mutant.diff"
NCA_SDK_SRC="$CSITE" "$W/venv-control/bin/python" -B "$HERE/check.py" --part proof,scripted --out "$OUT/control/scripted" --tag "control: TransportError carries the request head" > /dev/null
echo "control: exit $? (must not be 0)"
rm -rf "$W/venv-control"
echo "uptime $(uptime)"
git status --short sdk daemon
echo "(an empty list above: the product tree is unchanged)"
